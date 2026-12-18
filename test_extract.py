"""Offline integration tests using FFmpeg and a local stand-in for yt-dlp."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ExtractionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "result"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            "color=white:s=320x180:r=5:d=5,drawbox=x=0:y=0:w=150:h=180:"
            "color=black:t=fill:enable='between(t,1,2.99)',drawbox=x=170:y=0:"
            "w=150:h=180:color=black:t=fill:enable='gte(t,3)'",
            "-movflags", "+faststart", "video.mp4",
        ], cwd=self.root, check=True)
        tool = self.root / "yt-dlp"
        tool.write_text("""#!/bin/sh
echo "$@" >> calls
case "$*" in
  *"-o - "*)
    cat video.mp4
    exit "${FAIL_STREAM:-0}" ;;
  *)
    if [ -n "$FAIL_FILE" ]; then exit 1; fi
    cp video.mp4 source.mp4
    echo "$PWD/source.mp4" ;;
esac
""")
        tool.chmod(0o755)

    def extract(self, *flags, **env):
        return subprocess.run([
            sys.executable, str(Path(__file__).with_name("extract_youtube_slides.py").resolve()),
            "--width", "320", "--out", str(self.out), *flags, "test-url",
        ], cwd=self.root, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}", **env})

    def test_stream_and_retry(self):
        result = self.extract()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list(self.out.rglob("*.jpg"))), 2)
        self.assertFalse((self.out / "work").exists())
        self.assertEqual(len((self.root / "calls").read_text().splitlines()), 1)
        pdf = self.out / "slides_reference.pdf"
        expected = pdf.read_bytes()
        result = self.extract(FAIL_STREAM="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Retrying", result.stderr)
        self.assertEqual(pdf.read_bytes(), expected)
        self.assertFalse(list(self.out.rglob("*.mp4")))

    def test_keep_video(self):
        result = self.extract("--keep-video")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.out / "work/source.mp4").exists())
        self.assertNotIn("-o - ", (self.root / "calls").read_text())

    def test_failed_retry_preserves_results(self):
        self.out.mkdir()
        pdf = self.out / "slides_reference.pdf"
        pdf.write_bytes(b"previous")
        result = self.extract(FAIL_STREAM="1", FAIL_FILE="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(self.out.iterdir()), [pdf])
        self.assertEqual(pdf.read_bytes(), b"previous")
