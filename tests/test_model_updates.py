import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))
import core


class ModelUpdates(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(core, "DATA_DIR", tmp.name))
        self.enterContext(patch.object(core, "log"))
        self.model = core.OfflineModel("ru", "en")
        self.archive = self.root / "argos.zip"
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("metadata.json", json.dumps(dict(from_code="ru", to_code="en", package_version="1.9")))
            for name in ("model/model.bin", "model/config.json", "model/shared_vocabulary.json", "sentencepiece.model"):
                z.writestr(name, b"original")
        self.model.install_from_file(self.archive)

    def test_argos_version_and_unavailable_index(self):
        with patch.object(core.OfflineModel, "_fetch") as fetch:
            with patch.object(self.model, "_package", return_value={"package_version": "1.9"}):
                self.assertIs(self.model.download(), False)
            with patch.object(self.model, "_package", side_effect=TimeoutError):
                self.assertIsNone(self.model.download())
            fetch.assert_not_called()

    def test_bad_update_preserves_installed_model(self):
        self.archive.write_bytes(b"bad")
        with self.assertRaises(zipfile.BadZipFile):
            self.model.install_from_file(self.archive)
        self.assertTrue(self.model.is_installed())

    def test_first_host_fails_then_missing_package_is_repaired(self):
        (Path(self.model.dir) / "model/model.bin").unlink()
        def fetch(url, path, *args):
            if "data.argosopentech.com" in url:
                raise TimeoutError
            Path(path).write_bytes(self.archive.read_bytes())
        with patch.object(self.model, "_package", return_value={"package_version": "1.9"}), \
                patch.object(self.model, "_fetch", side_effect=fetch):
            self.assertTrue(self.model.download())
        self.assertTrue(self.model.is_installed())

    def test_resumes_ranges(self):
        dest = self.root / "partial"
        dest.write_bytes(b"ab")
        def respond(req, timeout):
            start = int(req.get_header("Range").split("=")[1].split("-")[0])
            r = io.BytesIO(b"abcdef"[start:start+2])
            r.status = 206
            r.headers = {"Content-Range": f"bytes {start}-{start+1}/6"}
            return r
        with patch.object(core, "_model_open", side_effect=respond):
            self.model._fetch("https://example.org/model", dest, lambda *args: None, "")
        self.assertEqual(dest.read_bytes(), b"abcdef")

    def test_hymt_check_and_corrupt_replacement(self):
        data = b"GGUFtest"
        with patch.object(core, "HYMT_SIZE", len(data)), patch.object(core, "HYMT_SHA", hashlib.sha256(data).hexdigest()):
            m = core.HyMTModel()
            self.archive.write_bytes(data)
            m.install_from_file(self.archive)
            with patch.object(core.OfflineModel, "_fetch") as fetch:
                self.assertIs(m.download(), False)
                fetch.assert_not_called()
            self.archive.write_bytes(b"GGUFbad!")
            with self.assertRaises(ValueError):
                m.install_from_file(self.archive)
            self.assertEqual(Path(m.path).read_bytes(), data)

    def test_sage_current_and_offline(self):
        m = core.OfflineSpeller()
        with zipfile.ZipFile(self.archive, "w") as z:
            for name in ("model.bin", "tokenizer.json", "config.json", "shared_vocabulary.json"):
                z.writestr("sage/" + name, b"data")
        m.install_from_file(self.archive)
        asset = {"name": "sage-ru-ct2-int8.zip", "digest": "sha256:" + core._sha256(self.archive)}
        with patch.object(core.OfflineModel, "_fetch") as fetch:
            with patch.object(core, "_model_json", return_value={"assets": [asset]}):
                self.assertIs(m.download(), False)
            with patch.object(core, "_model_json", side_effect=TimeoutError):
                self.assertIsNone(m.download())
            fetch.assert_not_called()
