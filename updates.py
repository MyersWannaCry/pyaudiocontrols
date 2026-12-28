"""Stable S0AC releases only. Network operations run off the Tk thread."""
from dataclasses import dataclass
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zipfile import ZipFile

from instance import VERSION, VERSION_TEXT
from startup import spawn_independent

REPO = "MyersWannaCry/pyaudiocontrols"
LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
LIMIT = 64 * 1024 * 1024
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Release:
    version: tuple
    tag: str
    asset: dict

    @property
    def text(self):
        return ".".join(map(str, self.version[:3]))


def fetch(url, limit):
    request = Request(url, headers={"User-Agent": f"S0AC/{VERSION_TEXT}"})
    with urlopen(request, timeout=15) as response:
        final = urlsplit(response.url)
        if final.scheme != "https" or final.hostname not in (
                "api.github.com", "github.com", "release-assets.githubusercontent.com",
                "objects.githubusercontent.com"):
            raise ValueError("Unexpected release host")
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Oversized response")
        return data


def latest_release():
    metadata = json.loads(fetch(LATEST, 2_000_000))
    tag = metadata["tag_name"]
    match = re.fullmatch(r"(?:release|v)?([0-9]{1,3})[.]([0-9]{1,3})[.]([0-9]{1,3})", tag)
    if not match or metadata["draft"] or metadata["prerelease"]:
        raise ValueError("Not a stable release")
    version = tuple(map(int, match.groups())) + (0,)
    if max(version) > 255:
        raise ValueError("Unsupported version")
    name = "S0AC-" + ".".join(match.groups()) + ".zip"
    asset = next((item for item in metadata["assets"] if item["name"] == name), {})
    return Release(version, tag, asset)


def verify_exe(path, expected):
    import win32api
    info = win32api.GetFileVersionInfo(str(path), chr(92))
    high, low = info["FileVersionMS"], info["FileVersionLS"]
    if (high >> 16, high & 65535, low >> 16, low & 65535) != expected:
        raise ValueError("Executable version mismatch")


def download(release, target):
    if release.version <= VERSION or target.name.casefold() != "s0ac.exe":
        raise ValueError("Invalid update target")
    asset = release.asset
    digest = asset.get("digest") or ""
    if not re.fullmatch("sha256:[0-9a-f]{64}", digest) or not 0 < asset["size"] <= LIMIT:
        raise ValueError("Missing digest or invalid size")
    url = f"https://github.com/{REPO}/releases/download/{release.tag}/S0AC-{release.text}.zip"
    if asset["browser_download_url"] != url:
        raise ValueError("Unexpected asset URL")
    data = fetch(url, LIMIT)
    if len(data) != asset["size"] or "sha256:" + hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Release archive checksum mismatch")
    with ZipFile(io.BytesIO(data)) as archive:
        if archive.namelist() != ["S0AC.exe"] or not 0 < archive.getinfo("S0AC.exe").file_size <= LIMIT:
            raise ValueError("Unexpected release archive contents")
        payload = archive.read("S0AC.exe")
    stage = Path(tempfile.mkdtemp(prefix=".s0ac-update-", dir=target.parent))
    try:
        candidate = stage / "new.bin"
        candidate.write_bytes(payload)
        verify_exe(candidate, release.version)
        shutil.copyfile(target, stage / "installer.exe")
        return stage, hashlib.sha256(payload).hexdigest()
    except Exception:
        discard(stage)
        raise


def discard(stage):
    if not re.fullmatch(r"[.]s0ac-update-[a-z0-9_]{8}", stage.name) or stage.is_symlink() or stage.is_junction():
        return
    try:
        for name in ("new.bin", "installer.exe", "backup.bin"):
            (stage / name).unlink(missing_ok=True)
        stage.rmdir()
    except OSError:
        log.info("Staging directory still in use")


def replace_exe(source, target):
    # PyInstaller's onefile parent can briefly hold the EXE after Tk exits.
    for attempt in range(101):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 100:
                raise
            time.sleep(.1)


def install(stage, checksum, parent_pid):
    import psutil
    if not re.fullmatch(r"[.]s0ac-update-[a-z0-9_]{8}", stage.name):
        raise ValueError("Unexpected installer location")
    target = stage.parent / "S0AC.exe"
    candidate = stage / "new.bin"
    backup = target.with_suffix(".previous.bak")
    try:
        psutil.Process(parent_pid).wait(timeout=25)
    except psutil.NoSuchProcess:
        pass
    replaced = False
    try:
        if hashlib.sha256(candidate.read_bytes()).hexdigest() != checksum:
            raise ValueError("Staged executable changed")
        verify_exe(target, VERSION)
        shutil.copyfile(target, stage / "backup.bin")
        os.replace(stage / "backup.bin", backup)
        replace_exe(candidate, target)
        replaced = True
        process = spawn_independent([str(target), "--updated", stage.name], cwd=target.parent)
        try:
            status = process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            return
        if status:
            raise OSError("Updated application exited during startup")
    except Exception:
        log.exception("Update failed")
        if replaced:
            replace_exe(backup, target)
        spawn_independent([str(target), "--update-failed", stage.name], cwd=target.parent)
