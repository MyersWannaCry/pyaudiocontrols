"""Per-user Windows startup registration. Importing this module has no side effects."""
from pathlib import Path
import os
import subprocess
import sys

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "S0AC"


def launch_arguments(executable=None, script=None, frozen=None, startup=False):
    executable = Path(executable or sys.executable).resolve()
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if frozen:
        arguments = [str(executable)]
    else:
        windowless = executable.with_name("pythonw.exe")
        if windowless.exists():
            executable = windowless
        entry_point = Path(script) if script is not None else Path(__file__).with_name("main.py")
        arguments = [str(executable), str(entry_point.resolve())]
    if startup:
        arguments.append("--startup")
    return arguments


def spawn_independent(arguments=None, cwd=None):
    """Restart as a fresh PyInstaller instance, never as a worker of the old EXE.

    Without this documented flag, onefile children may reuse the parent's
    _MEI directory, which the parent deletes as soon as it exits.
    """
    environment = os.environ.copy()
    if getattr(sys, 'frozen', False):
        environment['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
    return subprocess.Popen(arguments or launch_arguments(), cwd=cwd, env=environment)


class StartupManager:
    def __init__(self, arguments, registry=None):
        if registry is None:
            import winreg
            registry = winreg
        self.registry = registry
        self.command = subprocess.list2cmdline(arguments)

    def is_enabled(self):
        reg = self.registry
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_READ) as key:
                value, kind = reg.QueryValueEx(key, VALUE_NAME)
            return kind == reg.REG_SZ and value == self.command
        except FileNotFoundError:
            return False

    def set_enabled(self, enabled):
        reg = self.registry
        if enabled:
            with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as key:
                reg.SetValueEx(key, VALUE_NAME, 0, reg.REG_SZ, self.command)
        else:
            try:
                with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as key:
                    reg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass
        if self.is_enabled() != bool(enabled):
            raise OSError("Windows did not retain the startup setting")

    def disabled_by_windows(self):
        """Read Task Manager's override; never silently change the user's override."""
        reg = self.registry
        approved = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, approved, 0, reg.KEY_READ) as key:
                value, _ = reg.QueryValueEx(key, VALUE_NAME)
            return isinstance(value, bytes) and len(value) >= 4 and int.from_bytes(value[:4], "little") in (3, 7)
        except FileNotFoundError:
            return False
