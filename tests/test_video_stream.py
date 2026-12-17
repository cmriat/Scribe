"""Row → video-frame mapping and the bounded segment cache."""

import io
import os
import tempfile
import unittest
from pathlib import Path

import av
import lance
import numpy as np
import pyarrow as pa

from scribe import fmp4
from tests.test_fmp4 import encode_annexb
from scribe.video_stream import SegmentCache, _reencode_gop
from scribe.lance_backend import _EpisodeLance


def decode(annexb: bytes) -> list[np.ndarray]:
    with av.open(io.BytesIO(annexb), format="h264") as container:
        return [frame.to_ndarray(format="gray").astype(np.int16) for frame in container.decode(video=0)]


class GopLayoutTest(unittest.TestCase):
    def test_rows_map_to_frames_of_concatenated_gops(self):
        # 100 Hz rows over 30 fps video: several rows share a frame, GOP ids need
        # not start at 0 and the first referenced frame of a GOP need not be 0.
        gop_index = [5, 5, 5, 5, 6, 6, 6, 8, 8]
        frame_in_gop = [1, 1, 2, 3, 0, 0, 1, 0, 2]
        table = pa.table({"mid_gop_index": gop_index, "mid_frame_index_in_gop": frame_in_gop})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "episode_0000.lance"
            lance.write_dataset(table, str(path))
            layout = _EpisodeLance.from_path(path)._gop_layout("mid")
        self.assertEqual(layout.gop_lengths, [4, 2, 3])
        self.assertEqual(layout.gop_starts, [0, 4, 6])
        self.assertEqual(layout.first_indices, [0, 4, 7])
        self.assertEqual(layout.video_frame_indices.tolist(), [1, 1, 2, 3, 4, 4, 5, 6, 8])


class ReencodeGopTest(unittest.TestCase):
    def test_b_frame_gop_keeps_every_frame_in_display_order(self):
        source = encode_annexb(30, size="320x240", extra=("-bf", "2", "-g", "30", "-x264-params", "b-adapt=0"))
        reencoded = _reencode_gop(source, 30.0)
        self.assertFalse(fmp4.has_b_slices(reencoded))
        self.assertEqual(len(fmp4.split_access_units(reencoded)), 30)
        expected, actual = decode(source), decode(reencoded)
        self.assertEqual(len(actual), len(expected))
        for k, frame in enumerate(actual):
            # testsrc changes every frame, so the closest source frame identifies it.
            closest = min(range(len(expected)), key=lambda j: np.abs(expected[j] - frame).mean())
            self.assertEqual(closest, k)


class SegmentCacheTest(unittest.TestCase):
    def test_evicts_least_recently_used_beyond_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = SegmentCache(Path(tmp), max_bytes=250)
            self.assertTrue(cache.indexed.wait(10))
            cache.put("ds/0/mid/0.m4s", b"a" * 100)
            cache.put("ds/0/mid/1.m4s", b"b" * 100)
            self.assertEqual(cache.get("ds/0/mid/0.m4s"), b"a" * 100)  # refreshes entry 0
            cache.put("ds/0/mid/2.m4s", b"c" * 100)
            self.assertIsNone(cache.get("ds/0/mid/1.m4s"))
            self.assertFalse((Path(tmp) / "ds/0/mid/1.m4s").exists())
            self.assertEqual(cache.get("ds/0/mid/0.m4s"), b"a" * 100)
            self.assertEqual(cache.get("ds/0/mid/2.m4s"), b"c" * 100)

    def test_budget_covers_files_left_by_an_earlier_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = SegmentCache(Path(tmp), max_bytes=1000)
            first.put("old.m4s", b"a" * 100)
            os.utime(Path(tmp) / "old.m4s", (1, 1))
            first.put("new.m4s", b"b" * 100)
            second = SegmentCache(Path(tmp), max_bytes=250)
            self.assertTrue(second.indexed.wait(10))
            second.put("extra.m4s", b"c" * 100)
            self.assertIsNone(second.get("old.m4s"))
            self.assertEqual(second.get("new.m4s"), b"b" * 100)


if __name__ == "__main__":
    unittest.main()
