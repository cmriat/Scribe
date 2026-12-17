"""BOS landing page: collection-day grouping and per-dataset recorded time."""

import time
import tempfile
import unittest
import threading
from pathlib import Path
from unittest import mock

import lance
import pyarrow as pa

from scribe import bos_discovery
from scribe.routes import _collection_day
from scribe.bos_discovery import DURATION_KEY, EPISODE_COUNT_KEY, read_dataset_meta


class CollectionDayTest(unittest.TestCase):
    def test_day_from_name_prefix(self):
        self.assertEqual(_collection_day("20261215_robot1_task_a_30HZ.lance"), "20261215")
        self.assertEqual(_collection_day("20260415-robot2-task-b"), "20260415")
        self.assertEqual(_collection_day("demo_small"), "")
        self.assertEqual(_collection_day("202612151_x"), "")  # more than 8 leading digits is not a date


class ReadDatasetMetaTest(unittest.TestCase):
    def write(self, path: Path, metadata: dict[str, str] | None = None) -> str:
        # Episode 0 spans 2.5 s, episode 1 spans 1.0 s.
        seconds = [0.0, 1.0, 2.5, 10.0, 11.0]
        table = pa.table(
            {
                "episode_index": [0, 0, 0, 1, 1],
                "timestamp": pa.array([int(s * 1e9) for s in seconds], type=pa.timestamp("ns")),
            }
        )
        if metadata:
            table = table.replace_schema_metadata(metadata)
        lance.write_dataset(table, str(path))
        return str(path)

    def test_scans_timestamps_when_metadata_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = read_dataset_meta(self.write(Path(tmp) / "old.lance"))
        self.assertEqual(meta["episode_count"], 2)
        self.assertAlmostEqual(meta["duration_s"], 3.5)

    def test_prefers_stamped_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            uri = self.write(Path(tmp) / "new.lance", {DURATION_KEY: "123.5", EPISODE_COUNT_KEY: "7"})
            meta = read_dataset_meta(uri)
        self.assertEqual(meta, {"episode_count": 7, "duration_s": 123.5})


class DatasetMetaCacheTest(unittest.TestCase):
    def test_refresh_discards_loads_started_before_it(self):
        release = threading.Event()
        calls = []

        def fake_read(uri):
            calls.append(uri)
            if len(calls) == 1:
                release.wait(5)  # the first load is still running when Refresh is clicked
                return {"episode_count": 1, "duration_s": 1.0}
            return {"episode_count": 2, "duration_s": 2.0}

        cache = bos_discovery._DatasetMetaCache(workers=2)
        with mock.patch.object(bos_discovery, "read_dataset_meta", fake_read):
            cache.request(["bos://b/a.lance"])
            cache.invalidate()
            cache.request(["bos://b/a.lance"])  # re-read after the refresh
            release.set()
            deadline = time.time() + 5
            while cache.snapshot(["bos://b/a.lance"])[1] and time.time() < deadline:
                time.sleep(0.01)
            time.sleep(0.05)  # let the stale load finish too
        items, pending = cache.snapshot(["bos://b/a.lance"])
        self.assertEqual(pending, 0)
        self.assertEqual(items["bos://b/a.lance"], {"episode_count": 2, "duration_s": 2.0})


if __name__ == "__main__":
    unittest.main()
