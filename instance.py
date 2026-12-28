"""Single instance per Windows user/session, with a show-window event."""
import ctypes
from ctypes import wintypes
import hashlib
import mmap
import time


VERSION = (1, 4, 5, 0)
VERSION_TEXT = ".".join(map(str, VERSION[:3]))


class SingleInstance:
    def __init__(self, user_directory, version=VERSION):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, args, result in (
            ("CreateMutexW", [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE),
            ("CreateEventW", [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE),
            ("SetEvent", [wintypes.HANDLE], wintypes.BOOL),
            ("WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
            ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
        ):
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = args, result
        suffix = hashlib.sha256(str(user_directory).casefold().encode()).hexdigest()[:24]
        # Create the event first so a very early duplicate cannot lose its show request.
        self.event = self.kernel.CreateEventW(None, False, False, "Local\\S0AC-show-" + suffix)
        if not self.event:
            raise ctypes.WinError(ctypes.get_last_error())
        self.mutex = self.kernel.CreateMutexW(None, False, "Local\\S0AC-" + suffix)
        error = ctypes.get_last_error()
        if not self.mutex:
            self.kernel.CloseHandle(self.event)
            raise ctypes.WinError(error)
        self.already_running = error == 183
        self.channel = None
        try:
            # Keep the original mutex and show event compatible with legacy builds.
            # Four version bytes and a one-byte graceful shutdown request.
            self.channel = mmap.mmap(-1, 5, tagname="Local\\S0AC-version-" + suffix)
            if not self.already_running:
                self.channel[:] = bytes(version) + bytes(1)
        except Exception:
            self.close()
            raise

    @classmethod
    def acquire(cls, directory, version=VERSION, timeout=8):
        deadline = time.monotonic() + timeout
        while True:
            current = cls(directory, version)
            if not current.already_running:
                return current
            running = current.running_version
            if running >= version or time.monotonic() >= deadline:
                return current
            if not any(running):
                # A pre-1.4 build, or a process still initializing the channel.
                time.sleep(.1)
                if not any(current.running_version):
                    return current
            elif current.running_version == running:
                current.channel[4] = 1
            # A duplicate's handle must not keep the original mutex alive.
            current.close()
            time.sleep(.075)

    @property
    def running_version(self):
        return tuple(self.channel[:4])

    def upgrade_requested(self):
        return bool(self.channel[4])

    def request_show(self):
        self.kernel.SetEvent(self.event)

    def show_requested(self):
        return self.kernel.WaitForSingleObject(self.event, 0) == 0

    def close(self):
        channel = getattr(self, "channel", None)
        if channel is not None:
            channel.close()
            self.channel = None
        for handle in (self.event, self.mutex):
            if handle:
                self.kernel.CloseHandle(handle)
        self.event = self.mutex = None
