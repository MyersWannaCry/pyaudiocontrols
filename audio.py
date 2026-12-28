"""Audio operations; all COM objects stay on one worker thread."""
from dataclasses import asdict, dataclass
import json
import logging
import queue
import threading
import time

from settings import atomic_json

log = logging.getLogger(__name__)
EPSILON = 0.0001


@dataclass(frozen=True)
class Snapshot:
    device: str
    process: str
    session: str
    instance: str
    original: float
    reduced: float

    def __post_init__(self):
        if not all(isinstance(v, str) and v for v in
                   (self.device, self.process, self.session, self.instance)):
            raise ValueError("Invalid session identity")
        if (any(type(v) not in (int, float) for v in (self.original, self.reduced))
                or not 0 <= self.reduced < self.original <= 1):
            raise ValueError("Invalid saved volume")


class AudioEngine:
    def __init__(self, get_sessions, path, device_id):
        self.get_sessions, self.path, self.device_id = get_sessions, path, device_id
        self.saved = []
        self.loaded = False

    def load(self):
        if self.loaded:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                raise ValueError("Expected a list of volume snapshots")
            self.saved = [Snapshot(**item) for item in data]
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, RecursionError):
            log.exception("Preserving corrupt recovery file")
            self.path.replace(self.path.with_suffix(f".corrupt-{time.time_ns()}"))
        self.loaded = True

    def commit(self, entries):
        if entries:
            atomic_json(self.path, [asdict(entry) for entry in entries])
        else:
            self.path.unlink(missing_ok=True)
        self.saved = entries

    def apply(self, action, process_name=None, amount=20, relative=False):
        if action not in ("mute", "decrease", "increase", "restore"):
            raise ValueError("Unknown audio action")
        if action in ("increase", "decrease") and (type(amount) is not int or not 1 <= amount <= 100):
            raise ValueError("Invalid volume step")
        if action != "restore" and not process_name:
            raise ValueError("Missing target")
        if action != "mute":
            try:
                self.load()
            except OSError:
                if action != "increase":
                    raise
                log.warning("Recovery unavailable during manual increase", exc_info=True)
            if action == "restore" and not self.saved:
                return
        device = self.device_id()
        sessions = list(self.get_sessions())
        if not device or device != self.device_id():
            log.warning("Playback device changed during lookup")
            return
        matches = []
        incomplete = False
        muted = []
        for session in sessions:
            try:
                process = session.Process
                if process is None:
                    continue
                name = process.name().casefold()
                if process_name and name != process_name.casefold():
                    continue
                interface = session.SimpleAudioVolume
                if action == "mute":
                    muted.append((interface, bool(interface.GetMute())))
                    continue
                sid, iid = session.Identifier, session.InstanceIdentifier
                current = interface.GetMasterVolume()
                if not 0 <= current <= 1:
                    raise ValueError("Invalid mixer level")
                records = [r for r in self.saved if (r.device, r.process, r.session) == (device, name, sid)]
                matches.append((interface, name, sid, iid, current, records))
            except Exception:
                incomplete = True
                log.warning("Cannot read audio session", exc_info=True)
        if action == "mute":
            target = not all(value for _, value in muted)
            for interface, _ in muted:
                try:
                    interface.SetMute(int(target), None)
                except Exception:
                    log.warning("Cannot change mute state", exc_info=True)
            return

        # A pending toggle consumes the whole press, even if only some sessions survived.
        restoring = action == "restore" or any(row[-1] for row in matches)
        completed = set()
        failed_groups = set()
        for interface, name, sid, iid, current, records in matches:
            group = (name, sid)
            try:
                exact = [r for r in records if r.instance == iid]
                candidates = exact or [r for r in records if abs(current - r.reduced) < EPSILON]
                if not abs(interface.GetMasterVolume() - current) < EPSILON:
                    failed_groups.add(group)
                    continue
                if action == "increase":
                    target = min(1.0, current + amount / 100)
                    if target > current:
                        interface.SetMasterVolume(target, None)
                elif restoring:
                    if not records:
                        continue
                    if len({r.original for r in candidates}) > 1:
                        failed_groups.add(group)
                        log.warning("Ambiguous restoration for %s", name)
                        continue
                    if candidates and abs(current - candidates[0].reduced) < EPSILON:
                        interface.SetMasterVolume(candidates[0].original, None)
                else:
                    step = amount / 100 * (current if relative else 1)
                    target = max(0.0, current - step)
                    if current == target:
                        continue
                    entry = Snapshot(device, name, sid, iid, current, target)
                    # Write ahead. A failed mixer call may have taken effect before raising.
                    self.commit(self.saved + [entry])
                    interface.SetMasterVolume(target, None)
                    continue

                completed.update(exact)
            except Exception:
                failed_groups.add(group)
                log.warning("Audio action %s failed for %s", action, name, exc_info=True)

        # Instances change after restart. Only retire shared records once the
        # whole matching group succeeded, including unchanged manual levels.
        if not incomplete:
            for _, name, sid, _, _, records in matches:
                if (name, sid) not in failed_groups:
                    completed.update(records)
        if completed:
            self.commit([r for r in self.saved if r not in completed])

    def restore(self):
        try:
            self.apply("restore")
        except Exception:
            log.warning("Volume recovery deferred", exc_info=True)


class AudioWorker:
    def __init__(self, engine, initialize, uninitialize):
        self.engine, self.initialize, self.uninitialize = engine, initialize, uninitialize
        self.jobs = queue.Queue(maxsize=32)
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.run, name="S0AC-audio", daemon=True)

    def start(self):
        self.submit("restore")
        self.thread.start()

    def submit(self, *job):
        if self.stopping.is_set():
            return
        try:
            self.jobs.put_nowait(job)
        except queue.Full:
            log.warning("Audio queue full; ignoring repeated hotkey")

    def run(self):
        initialized = False
        try:
            while not self.stopping.is_set():
                job = self.jobs.get()
                if job is None or self.stopping.is_set():
                    break
                try:
                    if not initialized:
                        self.initialize()
                        initialized = True
                    self.engine.apply(*job)
                except Exception:
                    log.warning("Audio action failed; next hotkey will retry", exc_info=True)
        finally:
            if initialized:
                try:
                    self.engine.restore()
                finally:
                    self.uninitialize()

    def close(self):
        self.stopping.set()
        try:
            self.jobs.put_nowait(None)
        except queue.Full:
            pass
        if self.thread.is_alive():
            self.thread.join(timeout=3)
