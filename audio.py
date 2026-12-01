"""Audio operations; all COM objects stay on one worker thread."""
import logging
import queue
import threading

log = logging.getLogger(__name__)


class AudioEngine:
    def __init__(self, get_sessions):
        self.get_sessions = get_sessions
        self.saved = {}

    def sessions(self):
        # Re-enumerate for each action to recover after device/session replacement.
        # GetAllSessions operates on the default playback endpoint, as in v1.2.
        return list(self.get_sessions())

    @staticmethod
    def identity(session):
        return session.InstanceIdentifier

    def apply(self, action, process_name, amount=20, relative=False):
        sessions = self.sessions()  # A failed enumeration must not discard saved volumes.
        matches = []
        for session in sessions:
            try:
                identity = self.identity(session)
                process = session.Process
                if process is not None and process.name().casefold() == process_name.casefold():
                    matches.append((identity, session.SimpleAudioVolume))
            except Exception:
                log.debug("Audio session disappeared or is inaccessible", exc_info=True)
        log.info("Audio session lookup: action=%s target=%s sessions=%d matched=%d",
                 action, process_name, len(sessions), len(matches))
        # Preserve snapshots while an endpoint is disconnected/switched away.
        # Session instance identifiers are unique; cap retained history for long uptime.
        while len(self.saved) > 1024:
            self.saved.pop(next(iter(self.saved)))
        if action == "mute":
            volumes = []
            for _, interface in matches:
                try:
                    volumes.append((interface, bool(interface.GetMute())))
                except Exception:
                    log.warning("Cannot read mute state", exc_info=True)
            target = not all(muted for _, muted in volumes)
            for interface, _ in volumes:
                try:
                    interface.SetMute(int(target), None)
                except Exception:
                    log.warning("Cannot change one audio session's mute state", exc_info=True)
            return
        restoring = any(key in self.saved for key, _ in matches)
        for key, interface in matches:
            try:
                current = interface.GetMasterVolume()
                saved = self.saved.get(key)
                if restoring:
                    if saved is not None:
                        original, reduced = saved
                        # Respect changes made in Windows/another mixer since attenuation.
                        if abs(current - reduced) < 0.0001:
                            interface.SetMasterVolume(original, None)
                        self.saved.pop(key, None)
                else:
                    reduction = current * amount / 100 if relative else amount / 100
                    reduced = max(0.0, min(1.0, current - reduction))
                    interface.SetMasterVolume(reduced, None)
                    self.saved[key] = (current, reduced)
            except Exception:
                log.warning("Cannot change one audio session's volume", exc_info=True)

    def restore(self):
        try:
            for session in self.sessions():
                try:
                    saved = self.saved.get(self.identity(session))
                    if saved:
                        original, reduced = saved
                        interface = session.SimpleAudioVolume
                        if abs(interface.GetMasterVolume() - reduced) < 0.0001:
                            interface.SetMasterVolume(original, None)
                except Exception:
                    log.debug("Cannot restore an expired audio session", exc_info=True)
        except Exception:
            log.warning("Audio device unavailable while exiting", exc_info=True)
        self.saved.clear()


class AudioWorker:
    def __init__(self, engine, initialize, uninitialize):
        self.engine, self.initialize, self.uninitialize = engine, initialize, uninitialize
        self.jobs = queue.Queue(maxsize=32)
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.run, name="S0AC-audio", daemon=True)

    def start(self):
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
