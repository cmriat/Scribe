"""fMP4 muxing: every frame survives, in order, at exactly `k * sample_duration`."""

import json
import tempfile
import unittest
import subprocess
from pathlib import Path

from scribe import fmp4
from scribe.lance_backend import FFMPEG_BIN, FFPROBE_BIN

TIMESCALE = 90000
SAMPLE_DURATION = 3000


def encode_annexb(frames: int, size: str = "160x120", extra: tuple[str, ...] = ()) -> bytes:
    """Encode a synthetic clip to raw H.264 (no B-frames, a keyframe every 10 frames)."""
    cmd = [FFMPEG_BIN, "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=30"]
    cmd += ["-frames:v", str(frames), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-bf", "0", "-g", "10"]
    cmd += ["-keyint_min", "10", "-sc_threshold", "0", *extra, "-f", "h264", "-"]
    return subprocess.run(cmd, capture_output=True, check=True).stdout


def probe_pts(mp4: bytes) -> list[int]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "clip.mp4"
        path.write_bytes(mp4)
        cmd = [FFPROBE_BIN, "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts", "-of", "json"]
        out = subprocess.run([*cmd, str(path)], capture_output=True, check=True, text=True).stdout
    return [int(packet["pts"]) for packet in json.loads(out)["packets"]]


class SplitAccessUnitsTest(unittest.TestCase):
    def check(self, extra: tuple[str, ...]) -> None:
        units = fmp4.split_access_units(encode_annexb(20, extra=extra))
        self.assertEqual(len(units), 20)
        self.assertEqual([i for i, unit in enumerate(units) if unit.is_idr], [0, 10])

    def test_stream_with_access_unit_delimiters(self):
        self.check(("-x264-params", "aud=1"))

    def test_stream_without_access_unit_delimiters(self):
        self.check(())

    def test_multi_slice_frames_stay_one_unit(self):
        self.check(("-x264-params", "slices=4:aud=1"))
        self.check(("-x264-params", "slices=4"))


class HasBSlicesTest(unittest.TestCase):
    def test_detects_b_frames(self):
        self.assertFalse(fmp4.has_b_slices(encode_annexb(20)))
        self.assertTrue(fmp4.has_b_slices(encode_annexb(20, extra=("-bf", "2", "-x264-params", "b-adapt=0"))))


class ParseSpsTest(unittest.TestCase):
    def test_size_for_high_and_baseline_profiles(self):
        for extra in ((), ("-profile:v", "baseline")):
            sps, _pps = fmp4.find_parameter_sets(encode_annexb(1, extra=extra))
            info = fmp4.parse_sps(sps)
            self.assertEqual((info.width, info.height), (160, 120))
            self.assertRegex(fmp4.codec_string(sps), r"^avc1\.[0-9a-f]{6}$")

    def test_cropped_size(self):
        sps, _pps = fmp4.find_parameter_sets(encode_annexb(1, size="150x100"))
        info = fmp4.parse_sps(sps)
        self.assertEqual((info.width, info.height), (150, 100))


class MediaSegmentTest(unittest.TestCase):
    def test_segments_decode_with_exact_timestamps(self):
        annexb = encode_annexb(30, extra=("-x264-params", "aud=1"))
        units = fmp4.split_access_units(annexb)
        sps, pps = fmp4.find_parameter_sets(annexb)
        mp4 = fmp4.init_segment(sps, pps, TIMESCALE)
        for sequence, first in enumerate(range(0, 30, 10), start=1):  # one segment per GOP
            mp4 += fmp4.media_segment(units[first : first + 10], sequence, first, SAMPLE_DURATION)
        self.assertEqual(probe_pts(mp4), [k * SAMPLE_DURATION for k in range(30)])

    def test_segment_start_is_independent_of_append_order(self):
        annexb = encode_annexb(20, extra=("-x264-params", "aud=1"))
        units = fmp4.split_access_units(annexb)
        sps, pps = fmp4.find_parameter_sets(annexb)
        # Only the second GOP, as after a seek: its frames keep their absolute time.
        mp4 = fmp4.init_segment(sps, pps, TIMESCALE) + fmp4.media_segment(units[10:], 1, 10, SAMPLE_DURATION)
        self.assertEqual(probe_pts(mp4), [k * SAMPLE_DURATION for k in range(10, 20)])


if __name__ == "__main__":
    unittest.main()
