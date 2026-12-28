"""Validated settings, including one-time migration from the old config.txt."""
from dataclasses import asdict, dataclass
import json
import logging
import os
from pathlib import Path
import tempfile
import time

log = logging.getLogger(__name__)


@dataclass
class Settings:
    keybind_mute: str = "f11"
    keybind_decrease: str = "f10"
    decrease_percentage: int = 20
    checkbox_state: bool = False
    language: str = "English"
    theme: str = "Dark Metal"
    keybind_restart: str = "f12"
    keybind_increase: str = ""
    increase_percentage: int = 10
    game_mode: bool = False
    always_on_top: bool = False
    auto_update: bool = False


def data_directory():
    return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "S0AC"


class SettingsStore:
    def __init__(self, path, legacy_path, languages, themes):
        self.path = Path(path)
        self.legacy_path = Path(legacy_path)
        self.languages = languages
        self.themes = themes

    def validate(self, raw):
        result = Settings()
        if not isinstance(raw, dict):
            return result
        for name in ("keybind_mute", "keybind_decrease", "keybind_restart", "keybind_increase"):
            value = raw.get(name)
            if isinstance(value, str) and len(value) <= 100:
                setattr(result, name, value.strip().lower())
        value = raw.get("decrease_percentage")
        try:
            if not isinstance(value, bool) and 1 <= int(value) <= 100:
                result.decrease_percentage = int(value)
        except (TypeError, ValueError, OverflowError):
            pass
        step = raw.get("increase_percentage")
        if type(step) is int and 1 <= step <= 100:
            result.increase_percentage = step
        if type(raw.get("auto_update")) is bool:
            result.auto_update = raw["auto_update"]
        if type(raw.get("always_on_top")) is bool:
            result.always_on_top = raw["always_on_top"]
        if type(raw.get("game_mode")) is bool:
            result.game_mode = raw["game_mode"]
        if type(raw.get("checkbox_state")) is bool:
            result.checkbox_state = raw["checkbox_state"]
        if isinstance(raw.get("language"), str) and raw["language"] in self.languages:
            result.language = raw["language"]
        if isinstance(raw.get("theme"), str) and raw["theme"] in self.themes:
            result.theme = raw["theme"]
        return result

    def load(self):
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("Settings must be an object")
                return self.validate(raw)
            except (ValueError, UnicodeError):
                log.exception("Damaged settings; preserving original and using defaults")
                # If preservation fails, leave the original intact and report the failure.
                self.path.replace(self.path.with_name(self.path.name + f".corrupt-{time.time_ns()}"))
                return Settings()
        try:
            content = self.legacy_path.read_bytes()
            try:
                lines = content.decode("utf-8-sig").splitlines()
            except UnicodeError:
                lines = content.decode("cp1251").splitlines()
            names = tuple(asdict(Settings()))
            raw = dict(zip(names, lines))
            if raw.get("checkbox_state") in ("True", "False"):
                raw["checkbox_state"] = raw["checkbox_state"] == "True"
            result = self.validate(raw)
            self.save(result)
            return result
        except FileNotFoundError:
            return Settings()

    def save(self, settings):
        atomic_json(self.path, asdict(settings))


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=path.stem + "-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
