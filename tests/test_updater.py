import io
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))
import updater


class UpdaterTests(unittest.TestCase):
    def test_api_tls_failure_uses_official_release(self):
        path = f"/{updater.REPO}/releases/download/build-47/{updater.asset_name()}"
        page = io.BytesIO()
        page.geturl = lambda: f"https://github.com/{updater.REPO}/releases/tag/build-47"
        assets = io.BytesIO(f'<a href="{path}">'.encode())
        with patch.object(updater, "_open", side_effect=[URLError(ssl.SSLEOFError()), page, assets]):
            self.assertEqual(updater.latest(), (47, "https://github.com" + path, 0))

    def test_unexpected_redirect_rejected(self):
        page = io.BytesIO()
        page.geturl = lambda: "https://example.org/releases/tag/build-99"
        with patch.object(updater, "_open", side_effect=[TimeoutError(), page]):
            with self.assertRaises(ValueError):
                updater.latest()

    def test_retry_replaces_truncated_download(self):
        short, full = io.BytesIO(b"ab"), io.BytesIO(b"abcd")
        short.headers = full.headers = {"Content-Length": "4"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                updater, "_open", side_effect=[URLError(ssl.SSLEOFError()), short, full]):
            dest = Path(tmp) / "update.zip"
            updater.download("https://github.com/example", dest)
            self.assertEqual(dest.read_bytes(), b"abcd")
