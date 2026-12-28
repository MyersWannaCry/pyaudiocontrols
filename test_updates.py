import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock
import zipfile

import psutil

import updates
from settings import SettingsStore


class UpdateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.target = self.root / "S0AC.exe"
        self.target.write_bytes(b"previous")
        self.meta = dict(tag_name="release1.4.10", draft=False, prerelease=False, assets=[])

    def release(self):
        with patch("updates.fetch", return_value=json.dumps(self.meta).encode()):
            return updates.latest_release()

    def package(self, filename="S0AC.exe"):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as z:
            z.writestr(filename, b"replacement")
        data = output.getvalue()
        self.meta["assets"] = [dict(name="S0AC-1.4.10.zip", size=len(data),
            digest="sha256:" + hashlib.sha256(data).hexdigest(),
            browser_download_url=f"https://github.com/{updates.REPO}/releases/download/release1.4.10/S0AC-1.4.10.zip")]
        return self.release(), data

    def test_stable_only_numeric_order(self):
        self.assertGreater(self.release().version, (1, 4, 9, 0))
        for change in (dict(prerelease=True), dict(draft=True), dict(tag_name="v1.4.6-beta")):
            with self.subTest(change=change), patch.dict(self.meta, change), self.assertRaises(ValueError):
                self.release()

    def test_untrusted_artifacts(self):
        release, data = self.package()
        with patch("updates.fetch", return_value=b"x" * len(data)), self.assertRaises(ValueError):
            updates.download(release, self.target)
        for digest in (None, "bad"):
            release.asset["digest"] = digest
            with self.assertRaises(ValueError):
                updates.download(release, self.target)
        release, data = self.package("../S0AC.exe")
        with patch("updates.fetch", return_value=data), self.assertRaises(ValueError):
            updates.download(release, self.target)
        self.assertEqual(self.target.read_bytes(), b"previous")

    def test_downgrade(self):
        self.meta["tag_name"] = "release1.4.4"
        with self.assertRaises(ValueError):
            updates.download(self.release(), self.target)

    def test_settings(self):
        store = SettingsStore(self.root / "settings.json", self.root / "old", [], [])
        self.assertFalse(store.load().auto_update)
        self.assertFalse(store.validate({"auto_update": "false"}).auto_update)
        prefs = store.load()
        prefs.auto_update = True
        store.save(prefs)
        self.assertTrue(store.load().auto_update)

    def stage(self):
        release, data = self.package()
        with patch("updates.fetch", return_value=data), patch("updates.verify_exe"):
            return updates.download(release, self.target)

    def simulate(self, status, tamper=False):
        stage, checksum = self.stage()
        if tamper:
            (stage / "new.bin").write_bytes(b"modified")
        with (
            patch("updates.verify_exe"),
            patch("psutil.Process", side_effect=psutil.NoSuchProcess(1)),
            patch("updates.spawn_independent", return_value=Mock(**{"wait.return_value": status})) as spawn,
        ):
            updates.install(stage, checksum, 1)
            return spawn.call_args.args[0][1]

    def test_success(self):
        self.assertEqual(self.simulate(0), "--updated")
        self.assertEqual(self.target.read_bytes(), b"replacement")
        self.assertEqual(self.target.with_suffix(".previous.bak").read_bytes(), b"previous")

    def test_failed_launch(self):
        with self.assertLogs("updates"):
            self.assertEqual(self.simulate(1), "--update-failed")
        self.assertEqual(self.target.read_bytes(), b"previous")

    def test_tampered_stage(self):
        with self.assertLogs("updates"):
            self.assertEqual(self.simulate(0, True), "--update-failed")
        self.assertEqual(self.target.read_bytes(), b"previous")
