#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: background deduplication of local media."""

import io
import os
import shutil
import tempfile
from unittest.mock import AsyncMock, patch

from twisted.internet.testing import MemoryReactor

from synapse.config import ConfigError
from synapse.config.homeserver import HomeServerConfig
from synapse.media import synaxis_dedup
from synapse.media.synaxis_dedup import MediaDeduplicator
from synapse.server import HomeServer
from synapse.types import JsonDict, UserID
from synapse.util.clock import Clock

from tests import unittest
from tests.utils import default_config

USER = UserID.from_string("@alice:test")


class MediaDedupDisabledTestCase(unittest.HomeserverTestCase):
    def test_off_by_default(self) -> None:
        self.assertFalse(self.hs.config.media.media_deduplication_enabled)
        self.assertIsNone(self.hs.get_media_repository().synaxis_deduplicator)

    def test_config_checks(self) -> None:
        for dedup, key in (
            ("yes", "media_deduplication"),
            ({"enabled": True, "interval": "0s"}, "interval"),
            ({"enabled": True, "hash_rate": 0}, "hash_rate"),
        ):
            config = default_config(server_name="test")
            config["media_deduplication"] = dedup
            with self.assertRaises(ConfigError) as e:
                HomeServerConfig().parse_config_dict(config, "", "")
            self.assertIn(key, e.exception.path)


class MediaDedupTestCase(unittest.HomeserverTestCase):
    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        self.media_dir = tempfile.mkdtemp(prefix="synaxis_dedup")
        self.addCleanup(shutil.rmtree, self.media_dir)
        return self.setup_test_homeserver()

    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["media_store_path"] = self.media_dir
        config["media_deduplication"] = {
            "enabled": True,
            "interval": "1m",
            "hash_older_media": True,
        }
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.repo = hs.get_media_repository()
        self.store = hs.get_datastores().main
        dedup = self.repo.synaxis_deduplicator
        assert dedup is not None
        self.dedup: MediaDeduplicator = dedup

    def _upload(self, data: bytes) -> str:
        mxc = self.get_success(
            self.repo.create_or_update_content(
                "image/png", None, io.BytesIO(data), len(data), USER
            )
        )
        # Uploads in the same millisecond are ordered by media ID
        self.reactor.advance(1)
        return mxc.media_id

    def _path(self, media_id: str) -> str:
        return self.repo.filepaths.local_media_filepath(media_id)

    def _read(self, media_id: str) -> bytes:
        with open(self._path(media_id), "rb") as f:
            return f.read()

    def _same(self, a: str, b: str) -> bool:
        return os.path.samefile(self._path(a), self._path(b))

    def test_duplicates_linked_in_background(self) -> None:
        first = self._upload(b"same contents")
        second = self._upload(b"same contents")
        other = self._upload(b"other contents")
        self.assertFalse(self._same(first, second))

        # The pass runs after one interval
        self.reactor.advance(61)
        self.assertTrue(self._same(first, second))
        self.assertFalse(self._same(first, other))
        self.assertEqual(self._read(second), b"same contents")
        self.assertEqual(os.stat(self._path(first)).st_nlink, 2)
        leftovers = [
            f
            for _, _, files in os.walk(self.media_dir)
            for f in files
            if f.endswith(".synaxis-dedup")
        ]
        self.assertEqual(leftovers, [])

        # A later upload is linked by the next pass, and passes are idempotent
        third = self._upload(b"same contents")
        self.get_success(self.dedup.run_pass())
        self.assertTrue(self._same(first, third))
        self.get_success(self.dedup.run_pass())
        self.assertEqual(os.stat(self._path(first)).st_nlink, 3)

    def test_deleting_one_keeps_the_others(self) -> None:
        first = self._upload(b"shared")
        second = self._upload(b"shared")
        self.get_success(self.dedup.run_pass())
        self.assertTrue(self._same(first, second))

        self.get_success(self.repo.delete_local_media_ids([first]))
        self.assertFalse(os.path.exists(self._path(first)))
        self.assertEqual(self._read(second), b"shared")

        # The earliest upload still on disk is the one others link to
        third = self._upload(b"shared")
        self.get_success(self.dedup.run_pass())
        self.assertTrue(self._same(second, third))

    def test_quarantined_and_changed_files_left_alone(self) -> None:
        first = self._upload(b"q")
        quarantined = self._upload(b"q")
        self.get_success(
            self.store.quarantine_media_by_id("test", quarantined, "@admin:test")
        )
        changed = self._upload(b"q")
        with open(self._path(changed), "wb") as f:
            f.write(b"different length")
        self.get_success(self.dedup.run_pass())
        self.assertFalse(self._same(first, quarantined))
        self.assertFalse(self._same(first, changed))

    def test_stale_temporary_link_replaced(self) -> None:
        first = self._upload(b"tmp")
        second = self._upload(b"tmp")
        with open(self._path(second) + ".synaxis-dedup", "wb") as f:
            f.write(b"stale")
        self.get_success(self.dedup.run_pass())
        self.assertTrue(self._same(first, second))
        self.assertFalse(os.path.exists(self._path(second) + ".synaxis-dedup"))

    def test_link_failure_leaves_file(self) -> None:
        first = self._upload(b"fail")
        second = self._upload(b"fail")
        with patch.object(synaxis_dedup.os, "link", side_effect=OSError("nope")):
            self.get_success(self.dedup.run_pass())
        self.assertFalse(self._same(first, second))
        self.assertEqual(self._read(second), b"fail")

    def test_link_removed_if_media_deleted_meanwhile(self) -> None:
        first = self._upload(b"race")
        second = self._upload(b"race")
        # As if the media's row was deleted after its file had been linked
        with patch.object(
            self.dedup._db_pool,
            "simple_select_many_batch",
            AsyncMock(return_value=[]),
        ):
            self.get_success(self.dedup.run_pass())
        self.assertTrue(os.path.exists(self._path(first)))
        self.assertFalse(os.path.exists(self._path(second)))

    def test_older_media_hashed_then_linked(self) -> None:
        first = self._upload(b"old")
        second = self._upload(b"old")
        missing = self._upload(b"gone")
        os.remove(self._path(missing))
        self.get_success(
            self.store.db_pool.simple_update(
                "local_media_repository",
                keyvalues={},
                updatevalues={"sha256": None},
                desc="test",
            )
        )
        self.get_success(self.dedup.run_pass())
        self.assertTrue(self._same(first, second))
        rows = self.get_success(
            self.store.db_pool.simple_select_list(
                "local_media_repository",
                keyvalues=None,
                retcols=("media_id", "sha256"),
            )
        )
        hashes = dict(rows)
        self.assertIsNotNone(hashes[first])
        self.assertEqual(hashes[first], hashes[second])
        self.assertIsNone(hashes[missing])

    def test_hashing_respects_rate(self) -> None:
        sleeps: list[float] = []
        with patch.object(synaxis_dedup.time, "sleep", sleeps.append):
            path = os.path.join(self.media_dir, "rate")
            with open(path, "wb") as f:
                f.write(b"x" * 3000)
            hashed = synaxis_dedup._hash_files([("m", 3000, path)], rate=1000)
        self.assertEqual(len(hashed), 1)
        self.assertGreater(sum(sleeps), 2.5)


class MediaDedupInstanceTestCase(unittest.HomeserverTestCase):
    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["media_deduplication"] = {"enabled": True}
        config["media_instance_running_background_jobs"] = "media1"
        return config

    def test_only_on_background_jobs_instance(self) -> None:
        dedup = self.hs.get_media_repository().synaxis_deduplicator
        assert dedup is not None
        with patch.object(dedup, "run_pass", AsyncMock()) as run_pass:
            self.reactor.advance(3601)
        run_pass.assert_not_called()


class MediaDedupWorkerTestCase(unittest.HomeserverTestCase):
    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["media_deduplication"] = {"enabled": True}
        return config

    def test_unset_instance_runs_on_main_process_only(self) -> None:
        repo = self.hs.get_media_repository()
        for worker_app, runs in (
            ("synapse.app.generic_worker", False),
            (None, True),
        ):
            with (
                patch.object(self.hs.config.worker, "worker_app", worker_app),
                patch.object(self.hs.get_clock(), "looping_call") as looping_call,
            ):
                MediaDeduplicator(self.hs, repo.filepaths).start()
            self.assertEqual(looping_call.called, runs, worker_app)


class MediaDedupNoLocalStorageTestCase(unittest.HomeserverTestCase):
    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["media_deduplication"] = {"enabled": True}
        config["enable_local_media_storage"] = False
        return config

    def test_not_run_without_local_storage(self) -> None:
        dedup = self.hs.get_media_repository().synaxis_deduplicator
        assert dedup is not None
        with patch.object(dedup, "run_pass", AsyncMock()) as run_pass:
            self.reactor.advance(3601)
        run_pass.assert_not_called()
