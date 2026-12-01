"""Single instance per Windows user/session, with a show-window event."""
import ctypes
from ctypes import wintypes
import hashlib


class SingleInstance:
    def __init__(self, user_directory):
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

    def request_show(self):
        self.kernel.SetEvent(self.event)

    def show_requested(self):
        return self.kernel.WaitForSingleObject(self.event, 0) == 0

    def close(self):
        for handle in (self.event, self.mutex):
            if handle:
                self.kernel.CloseHandle(handle)
        self.event = self.mutex = None
