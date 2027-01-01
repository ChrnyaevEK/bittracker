"""Unit tests for local media storage helpers."""

from __future__ import annotations

import io
from pathlib import Path
import tempfile
import unittest

from bittracker.core.media import (
    delete_media_file,
    ensure_media_dirs,
    list_media,
    resolve_media_path,
    sanitize_filename,
    save_uploaded_file,
)


class TestMedia(unittest.TestCase):
    def test_sanitize_and_traversal_protection(self) -> None:
        self.assertEqual(sanitize_filename("../../my clip!!.mp4"), "my_clip_.mp4")
        self.assertEqual(sanitize_filename("rawfile.txt"), "rawfile.mp4")
        self.assertEqual(sanitize_filename("trace.csv"), "trace.mp4")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with self.assertRaises(ValueError):
                resolve_media_path("../secret.mp4", videos_dir=base)
            with self.assertRaises(ValueError):
                resolve_media_path("sub/dir.mp4", videos_dir=base)
            with self.assertRaises(ValueError):
                resolve_media_path("", videos_dir=base)

    def test_upload_list_and_delete_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _, res_dir = ensure_media_dirs(base)
            payload = b"fake-video-bytes"
            item1 = save_uploaded_file("sample.mp4", io.BytesIO(payload), len(payload), videos_dir=base)
            self.assertEqual(item1["name"], "sample.mp4")
            self.assertEqual(item1["size_bytes"], len(payload))

            # Duplicate filename gets timestamp suffix rather than overwriting.
            item2 = save_uploaded_file("sample.mp4", io.BytesIO(b"abc"), 3, videos_dir=base)
            self.assertNotEqual(item2["name"], "sample.mp4")
            self.assertTrue(item2["name"].startswith("sample_"))

            with self.assertRaises(ValueError):
                save_uploaded_file("empty.mp4", io.BytesIO(b""), 0, videos_dir=base)

            (res_dir / "sample_analyzed.mp4").write_bytes(b"vid")
            (res_dir / "ignored.csv").write_text("a,b\n1,2\n", encoding="utf-8")

            listing = list_media(base)
            self.assertEqual(len(listing["sources"]), 2)
            self.assertEqual([r["name"] for r in listing["results"]], ["sample_analyzed.mp4"])

            self.assertTrue(delete_media_file("sample.mp4", kind="source", videos_dir=base))
            self.assertFalse(delete_media_file("sample.mp4", kind="source", videos_dir=base))
            self.assertTrue(delete_media_file("sample_analyzed.mp4", kind="result", videos_dir=base))


if __name__ == "__main__":
    unittest.main()
