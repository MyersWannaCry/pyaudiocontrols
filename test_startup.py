import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from instance import SingleInstance
from startup import StartupManager


class StartupTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.entry = None
        self.reg = MagicMock()
        self.reg.QueryValueEx.side_effect = self.query
        self.reg.SetValueEx.side_effect = self.write
        self.old = self.manager("old app", (1, 4, 0, 0))
        self.new = self.manager("new app", (1, 5, 0, 0))

    def manager(self, folder, version):
        return StartupManager([str(self.root / folder / "S0AC.exe"), "--startup"],
                              self.reg, history=self.root / "startup.json", version=version)

    def query(self, key, name):
        self.assertEqual(name, "S0AC")
        if self.entry is None:
            raise FileNotFoundError
        return self.entry, self.reg.REG_SZ

    def write(self, key, name, reserved, kind, value):
        self.assertEqual(name, "S0AC")
        self.entry = value

    def test_legacy_update_move_and_downgrade(self):
        self.entry = self.old.command
        self.assertTrue(self.new.migrate())
        self.assertTrue(self.new.is_enabled())
        self.assertFalse(self.old.migrate())
        with self.assertRaises(OSError):
            self.old.set_enabled(True)
        moved = self.manager("moved", self.new.version)
        self.assertTrue(moved.migrate())
        self.assertTrue(moved.is_enabled())
        self.assertFalse(self.old.is_enabled())

    def test_consolidated_local_build(self):
        current = self.manager("S0AC-build/1.4.4", (1, 4, 4, 0))
        for patch in (5, 6):
            old = self.manager(f"S0AC-build/1.4.{patch}", (1, 4, patch, 0))
            old.executable.parent.mkdir(parents=True)
            old.executable.touch()
            self.entry = old.command
            self.assertTrue(old.migrate())
            self.assertFalse(current.migrate())
            old.executable.unlink()
            self.assertTrue(current.migrate())
            self.assertEqual(current.latest(), (current.version, current.command))
            self.assertTrue(current.is_enabled())

    def test_missing_and_unknown(self):
        self.assertTrue(self.new.migrate())
        self.assertIsNone(self.entry)
        self.entry = "other.exe --startup"
        self.assertFalse(self.new.migrate())
        self.reg.SetValueEx.assert_not_called()

    def test_write_failure_keeps_old_registration(self):
        self.entry = self.old.command
        self.reg.SetValueEx.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            self.new.migrate()
        self.assertTrue(self.old.is_enabled())
        self.assertTrue(self.old.migrate())

    def test_duplicate_and_older_only_show(self):
        owner = SingleInstance.acquire(self.root, self.new.version)
        self.addCleanup(owner.close)
        for version in (self.old.version, self.new.version):
            other = SingleInstance.acquire(self.root, version)
            self.addCleanup(other.close)
            self.assertTrue(other.already_running)
            other.request_show()
            self.assertTrue(owner.show_requested())
            self.assertFalse(owner.upgrade_requested())

    def test_handoff_across_processes(self):
        code = """
import sys, time
from instance import SingleInstance
owner = SingleInstance.acquire(sys.argv[1], (1, 4, 0, 0))
print("ready", flush=True)
until = time.monotonic() + 5
while not owner.upgrade_requested() and time.monotonic() < until:
    time.sleep(.02)
assert owner.upgrade_requested()
owner.close()
"""
        with subprocess.Popen([sys.executable, "-B", "-c", code, str(self.root)],
                              stdout=subprocess.PIPE, text=True) as child:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            owner = SingleInstance.acquire(self.root, self.new.version, timeout=3)
            self.addCleanup(owner.close)
            self.assertFalse(owner.already_running)
            self.assertEqual(child.wait(timeout=6), 0)
