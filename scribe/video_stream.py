"""
On-demand video streaming for Lance datasets.

Each camera GOP is served as one fragmented-MP4 segment (see `fmp4.py`) that
the browser appends through Media Source Extensions, so an episode opens
without first building a whole MP4. `LANCE_VIDEO_POLICY` keeps its meaning:

* ``copy``     — the stored GOP is repackaged as-is (a few ms, source bitrate).
  GOPs with B-frames are re-encoded anyway: segments carry no composition
  offsets, so only B-frame-free samples show in display order.
* ``reencode`` — the GOP is re-encoded with x264 (same settings as the MP4
  path, ~10-20x smaller) and the result kept in a size-bounded disk cache.

Frame mapping is unchanged: row N shows video frame `video_frame_indices[N]`,
and GOP `g` always occupies frames `[gop_starts[g], gop_starts[g] + gop_lengths[g])`.
"""

from __future__ import annotations

import os
import stat
import logging
import threading
import subprocess
from pathlib import Path
from collections import OrderedDict

from scribe import fmp4
from scribe.lance_backend import FFMPEG_BIN, LanceDataset, _env_int, _video_policy, reencode_h264_args

logger = logging.getLogger(__name__)

TIMESCALE = 90000
_DEFAULT_CACHE_GB = 20
# x264 runs at once across all requests: a seek abandons in-flight fetches, but
# their server-side encodes still run to completion (and land in the cache).
_MAX_PARALLEL_ENCODES = 6
_encode_slots = threading.BoundedSemaphore(_MAX_PARALLEL_ENCODES)
# Segment builds are serialised per key (striped) so concurrent requests for
# the same GOP encode it once; the second request finds it in the cache.
_LOCK_STRIPES = 64


def video_mode() -> str:
    """``stream`` (default): per-GOP segments. ``mp4``: whole-episode MP4 files."""
    raw = (os.environ.get("SCRIBE_VIDEO_MODE") or "stream").strip().lower()
    if raw not in ("stream", "mp4"):
        logger.warning("unknown SCRIBE_VIDEO_MODE=%r (allowed: stream, mp4); using stream", raw)
        return "stream"
    return raw


class SegmentCache:
    """Disk cache with a byte budget; least recently used files are deleted first."""

    def __init__(self, root: Path, max_bytes: int):
        self._root = Path(root)
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._sizes: OrderedDict[str, int] = OrderedDict()
        self._total = 0
        self._root.mkdir(parents=True, exist_ok=True)
        # Files from earlier runs are adopted in the background: a full cache holds
        # ~10^5 files, and listing them must not block the first video request.
        # Until then they are cache misses and get rebuilt.
        self.indexed = threading.Event()
        threading.Thread(target=self._index_existing, name="segment-cache-index", daemon=True).start()

    def _index_existing(self) -> None:
        found = []
        for path in self._root.rglob("*"):
            if path.name.endswith(".part"):
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                found.append((info.st_mtime, path.relative_to(self._root).as_posix(), info.st_size))
        found.sort()
        with self._lock:
            # Older than anything stored since start-up, so they go to the LRU front.
            adopted = OrderedDict((key, size) for _mtime, key, size in found if key not in self._sizes)
            self._total += sum(adopted.values())
            adopted.update(self._sizes)
            self._sizes = adopted
            self._evict_locked()
        self.indexed.set()

    def _evict_locked(self) -> None:
        while self._total > self._max_bytes and len(self._sizes) > 1:
            old_key, old_size = self._sizes.popitem(last=False)
            self._total -= old_size
            (self._root / old_key).unlink(missing_ok=True)

    def get(self, key: str) -> bytes | None:
        with self._lock:
            if key not in self._sizes:
                return None
            self._sizes.move_to_end(key)
        try:
            return (self._root / key).read_bytes()
        except OSError:
            with self._lock:
                self._total -= self._sizes.pop(key, 0)
            return None

    def put(self, key: str, data: bytes) -> None:
        path = self._root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{threading.get_ident()}.part")
        tmp.write_bytes(data)
        tmp.replace(path)
        with self._lock:
            self._total += len(data) - self._sizes.pop(key, 0)
            self._sizes[key] = len(data)
            self._evict_locked()


_caches: dict[Path, SegmentCache] = {}
_caches_lock = threading.Lock()


def _segment_cache(runtime_dir: Path) -> SegmentCache:
    """One cache per runtime dir, shared by every dataset so the budget is global."""
    root = Path(runtime_dir) / "segments"
    with _caches_lock:
        if root not in _caches:
            max_bytes = _env_int("SCRIBE_SEGMENT_CACHE_GB", _DEFAULT_CACHE_GB) * 1024**3
            _caches[root] = SegmentCache(root, max_bytes)
        return _caches[root]


def _reencode_gop(annexb: bytes, fps: float) -> bytes | None:
    """Re-encode one GOP to Annex-B H.264 with the MP4 path's frame-exact
    settings; returns None if ffmpeg fails."""
    cmd = [FFMPEG_BIN, "-loglevel", "error", "-fflags", "+genpts", "-f", "h264", "-framerate", f"{fps:.6f}"]
    cmd += ["-i", "-", *reencode_h264_args(fps), "-f", "h264", "-"]
    with _encode_slots:
        proc = subprocess.run(cmd, input=annexb, capture_output=True)
    if proc.returncode != 0:
        logger.warning("GOP reencode failed: %s", proc.stderr.decode(errors="replace")[:500])
        return None
    return proc.stdout


class GopStreamer:
    """Builds init / media segments for the episodes of one `LanceDataset`."""

    def __init__(self, dataset: LanceDataset):
        self._dataset = dataset
        self._cache = _segment_cache(dataset._runtime_dir)
        self._namespace = dataset.video_root.name  # unique per dataset URI + policy
        self._locks = [threading.Lock() for _ in range(_LOCK_STRIPES)]
        self._versions: dict[int, str] = {}

    def _lock(self, key: str) -> threading.Lock:
        return self._locks[hash(key) % _LOCK_STRIPES]

    def _episode(self, episode_index: int, cam: str):
        if not 0 <= episode_index < self._dataset.num_episodes:
            raise KeyError(f"unknown episode {episode_index}")
        ep = self._dataset._episodes[episode_index]
        if cam not in ep.cameras:
            raise KeyError(f"unknown camera {cam!r}")
        return ep

    def _version(self, episode_index: int) -> str:
        """Cache namespace for one episode: dataset URI + policy + the Lance
        version it was read at, so a dataset rewritten at the same URI never
        reuses segments (on disk or in the browser) built from old GOPs."""
        ds = self._dataset._episodes[episode_index].ds
        version = self._versions.get(id(ds))
        if version is None:
            stamp = next((v["timestamp"] for v in ds.versions() if v["version"] == ds.version), None)
            version = f"{self._namespace}_v{ds.version}" + (f"-{int(stamp.timestamp())}" if stamp else "")
            self._versions[id(ds)] = version
        return version

    def _segment_key(self, episode_index: int, cam: str, gop: int) -> str:
        return f"{self._version(episode_index)}/{episode_index}/{cam}/{gop}.m4s"

    def sample_duration(self, episode_index: int, cam: str) -> int:
        return max(1, round(TIMESCALE / self._episode(episode_index, cam).camera_fps(cam)))

    def stream_info(self, episode_index: int, cam: str) -> dict:
        """What the browser needs to schedule segment fetches for one camera."""
        layout = self._episode(episode_index, cam)._gop_layout(cam)
        return {
            "fps": TIMESCALE / self.sample_duration(episode_index, cam),
            "gop_starts": layout.gop_starts,
            "frame_count": layout.gop_starts[-1] + layout.gop_lengths[-1] if layout.gop_starts else 0,
            "version": self._version(episode_index),
        }

    def _gop_units(self, episode_index: int, cam: str, gop: int) -> tuple[list[fmp4.AccessUnit], bytes, bool]:
        """Return the frames of one GOP, the Annex-B stream they came from, and
        whether x264 produced them."""
        ep = self._episode(episode_index, cam)
        layout = ep._gop_layout(cam)
        if not 0 <= gop < len(layout.gop_starts):
            raise KeyError(f"unknown GOP {gop}")
        annexb = ep.read_gop(cam, gop)
        units = fmp4.split_access_units(annexb)
        b_frames = fmp4.has_b_slices(annexb)
        encoded = False
        if _video_policy() == "reencode" or b_frames:
            reencoded = _reencode_gop(annexb, ep.camera_fps(cam))
            reencoded_units = fmp4.split_access_units(reencoded) if reencoded else []
            if len(reencoded_units) == len(units):
                annexb, units, encoded = reencoded, reencoded_units, True
            else:
                # Never trade frames for size: serve the stored GOP instead.
                logger.log(
                    logging.ERROR if b_frames else logging.WARNING,
                    "reencode frame-count mismatch ep=%d cam=%s gop=%d: %d != %d; serving source GOP%s",
                    episode_index,
                    cam,
                    gop,
                    len(reencoded_units),
                    len(units),
                    " (has B-frames: shown in decode order)" if b_frames else "",
                )
        expected = layout.gop_lengths[gop]
        if len(units) < expected:
            logger.warning(
                "ep=%d cam=%s gop=%d holds %d frames but rows reference %d",
                episode_index,
                cam,
                gop,
                len(units),
                expected,
            )
        elif len(units) > expected and gop < len(layout.gop_starts) - 1:
            # Trailing frames no row points to would overlap the next GOP's slot.
            units = units[:expected]
        return units, annexb, encoded

    def _build_media_segment(self, episode_index: int, cam: str, gop: int) -> tuple[bytes, bytes]:
        """Build one GOP's segment (caching it when x264 made it); also return its Annex-B source."""
        units, annexb, encoded = self._gop_units(episode_index, cam, gop)
        layout = self._episode(episode_index, cam)._gop_layout(cam)
        data = fmp4.media_segment(units, gop + 1, layout.gop_starts[gop], self.sample_duration(episode_index, cam))
        if encoded:  # copy is cheaper to rebuild than to store
            self._cache.put(self._segment_key(episode_index, cam, gop), data)
        return data, annexb

    def init_segment(self, episode_index: int, cam: str) -> tuple[bytes, str]:
        """Return (init segment, codec string) for one episode camera."""
        key = f"{self._version(episode_index)}/{episode_index}/{cam}/init.mp4"
        # Same lock as segment 0: building the init segment builds (and caches) segment 0.
        with self._lock(self._segment_key(episode_index, cam, 0)):
            data = self._cache.get(key)
            if data is None:
                _segment, annexb = self._build_media_segment(episode_index, cam, 0)
                sps, pps = fmp4.find_parameter_sets(annexb)
                # The codec string rides along so a cache hit needs no blob read.
                data = fmp4.codec_string(sps).encode() + b"\n" + fmp4.init_segment(sps, pps, TIMESCALE)
                self._cache.put(key, data)
        codec, _, segment = data.partition(b"\n")
        return segment, codec.decode()

    def media_segment(self, episode_index: int, cam: str, gop: int) -> bytes:
        """Return the `moof+mdat` segment for one GOP."""
        key = self._segment_key(episode_index, cam, gop)
        with self._lock(key):
            data = self._cache.get(key)
            if data is None:
                data, _annexb = self._build_media_segment(episode_index, cam, gop)
        return data


def streamer_for(dataset: LanceDataset) -> GopStreamer:
    """The dataset's `GopStreamer`, created on first use."""
    streamer = getattr(dataset, "_gop_streamer", None)
    if streamer is None:
        streamer = dataset._gop_streamer = GopStreamer(dataset)
    return streamer
