"""Use only keyboard's public API; keep existing bindings on invalid edits."""
import logging
import threading
import time

log = logging.getLogger(__name__)
MODIFIERS = ("ctrl", "alt", "shift", "windows")


class HotkeyManager:
    def __init__(self, keyboard, callbacks):
        self.keyboard, self.callbacks = keyboard, callbacks
        self.bindings, self.key_groups = {}, {}
        self.event_hook = None
        self.pressed = set()
        self.active = set()
        self.game_mode = False
        self.triggers = {}
        self.capture_handle = None
        self.capturing = False
        self.suspended_until = 0
        self.lock = threading.RLock()
        self.generation = 0

    def canonical(self, key):
        parsed = self.keyboard.parse_hotkey(key)
        return tuple(tuple(sorted(tuple(sorted(codes)) for codes in step)) for step in parsed)

    def bind(self, action, key):
        if key == "":
            with self.lock:
                self.bindings.pop(action, None)
                self.key_groups.pop(action, None)
                self.triggers.pop(action, None)
                self.active.discard(action)
            return
        normalized = self.canonical(key)
        if len(normalized) != 1:
            raise ValueError("Use one key or a simultaneous key combination")
        with self.lock:
            if action in self.bindings and self.canonical(self.bindings[action]) == normalized:
                return
            for name, existing in self.bindings.items():
                if name != action and self.canonical(existing) == normalized:
                    raise ValueError("This hotkey is already assigned")
            if self.event_hook is None:
                # keyboard 0.13.5's nonblocking add_hotkey(on release) reads its
                # current pressed-key table AFTER native key-up has removed the
                # key. Use its public raw-event hook and track the event stream
                # ourselves; fast queued down/up events remain distinguishable.
                self.event_hook = self.keyboard.hook(self.process_event)
            self.triggers[action] = self.keyboard.parse_hotkey(key)[0][-1]
            self.bindings[action] = key
            self.key_groups[action] = normalized[0]
            self.active.discard(action)
        log.info("Hotkey assigned: %s = %s", action, key)

    def set_game_mode(self, enabled):
        with self.lock:
            self.game_mode = enabled

    def process_event(self, event):
        code = getattr(event, 'scan_code', None)
        if code is None or event.event_type not in ('down', 'up'):
            return
        candidates = []
        with self.lock:
            fresh_press = event.event_type == 'down' and code not in self.pressed
            if event.event_type == 'down':
                self.pressed.add(code)
            else:
                self.pressed.discard(code)
            for action, groups in self.key_groups.items():
                matches = (self.game_mode or len(self.pressed) == len(groups)) and all(
                    any(option in self.pressed for option in alternatives) for alternatives in groups)
                if matches:
                    if action not in self.active and fresh_press:
                        # In games a modifier pressed after a held key must not
                        # fire a second action. Capture stores the trigger last.
                        if not self.game_mode or code in self.triggers[action]:
                            candidates.append((len(groups), action))
                    self.active.add(action)
                else:
                    self.active.discard(action)
        if candidates:
            longest = max(size for size, _ in candidates)
            best = [name for size, name in candidates if size == longest]
            if len(best) == 1:
                self.invoke(best[0])
            else:
                log.info("Skipping ambiguous simultaneous bindings: %s", best)

    def invoke(self, action):
        if not self.capturing and time.monotonic() >= self.suspended_until:
            try:
                log.info("Hotkey triggered: %s", action)
                self.callbacks[action]()
            except Exception:
                log.exception("Hotkey callback failed")

    def capture(self, completed):
        self.cancel_capture()
        generation = self.generation
        pressed = set()
        candidate = None
        esc_start = None

        def event_received(event):
            nonlocal candidate, esc_start
            if not self.capturing or generation != self.generation or not event.name:
                return
            name = event.name.lower()
            name = {"left ctrl": "ctrl", "right ctrl": "ctrl", "left alt": "alt",
                    "right alt": "alt", "left shift": "shift", "right shift": "shift",
                    "left windows": "windows", "right windows": "windows"}.get(name, name)
            if name in ("esc", "escape"):
                if event.event_type == "down" and esc_start is None:
                    esc_start = time.monotonic()
                elif event.event_type == "up" and esc_start is not None:
                    clear = time.monotonic() - esc_start >= 1.0
                    self.cancel_capture()
                    completed("" if clear else None)
                return
            if esc_start is not None:
                return
            if event.event_type == "down":
                pressed.add(name)
                if name not in MODIFIERS:
                    candidate = "+".join([modifier for modifier in MODIFIERS if modifier in pressed] + [name])
            elif candidate and name not in MODIFIERS:
                self.cancel_capture()
                completed(candidate)
            else:
                pressed.discard(name)

        with self.lock:
            self.capturing = True
            try:
                self.capture_handle = self.keyboard.hook(event_received)
            except Exception:
                self.capturing = False
                raise

    def cancel_capture(self):
        with self.lock:
            if self.capturing:
                # Do not execute the old hotkey on the release that finished capture.
                self.suspended_until = time.monotonic() + 0.25
            self.capturing = False
            self.generation += 1
            handle = self.capture_handle
            self.capture_handle = None
        if handle is not None:
            self.keyboard.unhook(handle)

    def close(self):
        self.cancel_capture()
        if self.event_hook is not None:
            try:
                self.keyboard.unhook(self.event_hook)
            except Exception:
                log.warning("Unable to remove keyboard event hook", exc_info=True)
            self.event_hook = None
        with self.lock:
            self.bindings.clear()
            self.key_groups.clear()
            self.triggers.clear()
            self.pressed.clear()
            self.active.clear()
