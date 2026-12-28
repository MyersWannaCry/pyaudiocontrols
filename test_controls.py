import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from audio import AudioEngine
from hotkeys import HotkeyManager
from settings import Settings, SettingsStore


class Session:
    Identifier = "game-session"
    Process = SimpleNamespace(name=lambda: "game.exe")

    def __init__(self, volume, instance="first"):
        self.InstanceIdentifier = instance
        self.SimpleAudioVolume = self
        self.volume = volume
        self.muted = True

    def GetMasterVolume(self):
        return self.volume

    def SetMasterVolume(self, value, context):
        self.volume = value

    def SetMute(self, value, context):
        self.muted = value


class ControlsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "recovery.json"
        self.sessions = [Session(.8)]
        self.device = "speakers"
        self.engine = self.new_engine()

    def new_engine(self):
        return AudioEngine(lambda: self.sessions, self.path, lambda: self.device)

    def test_reboot(self):
        self.engine.apply("decrease", "Game.exe", 50, True)
        self.assertAlmostEqual(self.sessions[0].volume, .4)
        self.sessions = [Session(.4, "new")]
        self.new_engine().restore()
        self.assertAlmostEqual(self.sessions[0].volume, .8)
        self.assertFalse(self.path.exists())

    def test_late_launch_and_device_switch(self):
        self.engine.apply("decrease", "game.exe", 60)
        self.sessions.clear()
        engine = self.new_engine()
        engine.restore()
        self.sessions.append(Session(.2, "new"))
        self.device = "headphones"
        engine.restore()
        self.assertEqual(self.sessions[0].volume, .2)
        self.device = "speakers"
        engine.apply("decrease", "game.exe")
        self.assertEqual(self.sessions[0].volume, .8)

    def test_manual_edit(self):
        self.engine.apply("decrease", "game.exe")
        self.sessions[0].volume = .35
        self.new_engine().restore()
        self.assertEqual(self.sessions[0].volume, .35)
        self.assertFalse(self.path.exists())

    def test_raise_from_zero_and_cap_without_unmuting(self):
        self.engine.apply("decrease", "game.exe", 100)
        self.new_engine().apply("increase", "game.exe", 15)
        self.new_engine().restore()
        self.assertEqual(self.sessions[0].volume, .15)
        self.assertFalse(self.path.exists())
        self.new_engine().apply("increase", "game.exe", 95)
        self.assertEqual(self.sessions[0].volume, 1)
        self.assertTrue(self.sessions[0].muted)

    def test_bad_step(self):
        for step in (False, 0, 101, -1, "3", float("nan")):
            with self.assertRaises(ValueError):
                self.engine.apply("increase", "game.exe", step)
        self.assertEqual(self.sessions[0].volume, .8)

    def test_session_failure_does_not_block_siblings(self):
        self.sessions.append(Session(.5, "second"))
        self.engine.apply("decrease", "game.exe", 20)
        with patch.object(self.sessions[0], "SetMasterVolume", side_effect=OSError), self.assertLogs("audio"):
            self.engine.apply("increase", "game.exe", 10)
        self.new_engine().restore()
        self.assertEqual(self.sessions[0].volume, .8)
        self.assertAlmostEqual(self.sessions[1].volume, .4)

    def test_no_write_no_reduction(self):
        with patch("audio.atomic_json", side_effect=PermissionError), self.assertLogs("audio"):
            self.engine.apply("decrease", "game.exe")
        self.assertEqual(self.sessions[0].volume, .8)

    def test_clear_binding_and_reload(self):
        keyboard = Mock()
        keyboard.parse_hotkey.return_value = (((12,),),)
        manager = HotkeyManager(keyboard, {})
        manager.bind("keybind_restart", "f12")
        for duration, expected in ((.1, None), (1.1, "")):
            result = []
            manager.capture(result.append)
            send = keyboard.hook.call_args.args[0]
            with patch("hotkeys.time.monotonic", side_effect=[0, duration, duration]):
                for kind in ("down", "down", "up"):
                    send(SimpleNamespace(name="esc", event_type=kind))
            self.assertEqual(result, [expected])
        manager.bind("keybind_restart", result[0])
        self.assertFalse(manager.key_groups)
        store = SettingsStore(self.path.with_name("settings.json"), self.path, [], [])
        store.save(Settings(keybind_restart="", increase_percentage=37))
        prefs = store.load()
        self.assertEqual((prefs.keybind_restart, prefs.increase_percentage), ("", 37))


class HotkeyModeTest(unittest.TestCase):
    def setUp(self):
        import keyboard
        self.actions = []
        self.manager = HotkeyManager(keyboard, {
            name: lambda n=name: self.actions.append(n) for name in ("mute", "raise", "lower")
        })
        # Exercise the production keyboard parser without installing a global hook.
        self.manager.event_hook = object()
        self.manager.bind("mute", "f11")

    def press(self, *codes):
        for code in codes:
            self.manager.process_event(SimpleNamespace(
                scan_code=abs(code), event_type="down" if code > 0 else "up"))

    def test_sprint_and_mute(self):
        self.press(42, 17, 87, -87)  # Shift, W, F11
        self.assertEqual(self.actions, [])
        self.manager.set_game_mode(True)
        self.press(87, 87, 87, -17, 17, -87, 87)
        self.assertEqual(self.actions, ["mute", "mute"])
        self.manager.set_game_mode(False)
        self.press(-17, -42, -87, 87)
        self.assertEqual(self.actions, ["mute", "mute", "mute"])

    def test_specific_chord_and_late_modifier(self):
        self.manager.set_game_mode(True)
        self.manager.bind("raise", "shift+f11")
        self.press(17, 54, 87, -54, -87, 87, 42)
        self.assertEqual(self.actions, ["raise", "mute"])

    def test_ambiguous_chords(self):
        self.manager.set_game_mode(True)
        self.manager.bind("raise", "shift+f11")
        self.manager.bind("lower", "ctrl+f11")
        self.press(42, 29, 17, 87)
        self.assertEqual(self.actions, [])

    def test_persist_mode(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            store = SettingsStore(Path(folder) / "settings.json", Path(folder) / "legacy", [], [])
            self.assertFalse(store.load().game_mode)
            self.assertFalse(store.validate({"game_mode": "false"}).game_mode)
            store.save(Settings(game_mode=True))
            self.assertTrue(store.load().game_mode)
