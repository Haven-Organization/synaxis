#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: background deduplication of local media."""

import hashlib
import io
import os
import shutil
import tempfile
from unittest.mock import AsyncMock, patch

from twisted.internet.testing import MemoryReactor

import synapse.rest.admin as admin
from synapse.config import ConfigError
from synapse.config.homeserver import HomeServerConfig
from synapse.media import synaxis_dedup
from synapse.media.synaxis_dedup import MediaDeduplicator
from synapse.rest.client import login
from synapse.server import HomeServer
from synapse.types import JsonDict, UserID
from synapse.util.clock import Clock

from tests import unittest
from tests.server import FakeChannel
from tests.utils import default_config

USER = UserID.from_string("@alice:test")
URL = "/_synapse/admin/v1/media/deduplicate"


class MediaDedupDisabledTestCase(unittest.HomeserverTestCase):
    def test_off_by_default(self) -> None:
        self.assertFalse(self.hs.config.media.media_deduplication_enabled)
        dedup = self.hs.get_media_repository().synaxis_deduplicator
        with patch.object(dedup, "run_pass", AsyncMock()) as run_pass:
            self.reactor.advance(3601)
        run_pass.assert_not_called()

    def test_config_checks(self) -> None:
        for dedup, key in (
            ("yes", "media_deduplication"),
            ({"enabled": True, "interval": "0s"}, "interval"),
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
        config["media_deduplication"] = {"enabled": True, "interval": "1m"}
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.repo = hs.get_media_repository()
        self.store = hs.get_datastores().main
        self.dedup: MediaDeduplicator = self.repo.synaxis_deduplicator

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

    def test_original_missing_from_disk_skipped(self) -> None:
        missing = self._upload(b"next")
        first = self._upload(b"next")
        second = self._upload(b"next")
        os.remove(self._path(missing))
        self.get_success(self.dedup.run_pass())
        self.assertTrue(self._same(first, second))
        # Removing a file that is already gone is not an error
        synaxis_dedup._remove_files([self._path(missing)])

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
        with patch.object(dedup, "run_pass", AsyncMock()) as run_pass:
            self.reactor.advance(3601)
        run_pass.assert_not_called()


class DeduplicateJobTestCase(unittest.HomeserverTestCase):
    """The admin API job, with the background job off."""

    servlets = [admin.register_servlets, login.register_servlets]

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        self.media_dir = tempfile.mkdtemp(prefix="synaxis_dedup")
        self.addCleanup(shutil.rmtree, self.media_dir)
        return self.setup_test_homeserver()

    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["media_store_path"] = self.media_dir
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.repo = hs.get_media_repository()
        self.store = hs.get_datastores().main
        self.register_user("admin", "pass", admin=True)
        self.admin_tok = self.login("admin", "pass")
        self.register_user("user", "pass")
        self.user_tok = self.login("user", "pass")

    def _upload(self, data: bytes) -> str:
        mxc = self.get_success(
            self.repo.create_or_update_content(
                "image/png", None, io.BytesIO(data), len(data), USER
            )
        )
        self.reactor.advance(1)
        return mxc.media_id

    def _path(self, media_id: str) -> str:
        return self.repo.filepaths.local_media_filepath(media_id)

    def _call(
        self, method: str, body: JsonDict | bytes = b"", tok: str | None = None
    ) -> FakeChannel:
        return self.make_request(
            method,
            URL,
            body,
            access_token=tok or self.admin_tok,
        )

    def test_links_hashed_media(self) -> None:
        first = self._upload(b"hashed")
        second = self._upload(b"hashed")
        other = self._upload(b"other")
        self.assertFalse(os.path.samefile(self._path(first), self._path(second)))

        channel = self._call("POST")
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(
            self._call("GET").json_body,
            {"running": False, "linked": 1, "freed_bytes": 6},
        )
        self.assertTrue(os.path.samefile(self._path(first), self._path(second)))
        self.assertFalse(os.path.samefile(self._path(first), self._path(other)))

    def test_hashes_and_links_media_without_hash(self) -> None:
        first = self._upload(b"old")
        second = self._upload(b"old")
        other = self._upload(b"other")
        missing = self._upload(b"gone")
        os.remove(self._path(missing))
        changed = self._upload(b"changed")
        with open(self._path(changed), "wb") as f:
            f.write(b"another length")
        self.get_success(
            self.store.db_pool.simple_update(
                "local_media_repository",
                keyvalues={},
                updatevalues={"sha256": None},
                desc="test",
            )
        )
        self.assertEqual(self._call("GET").json_body, {"running": False})

        # Media with a hash, matching the media without one
        hashed = self._upload(b"old")
        channel = self._call("POST", {"hash_unhashed": True, "rate": 10_000_000})
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(
            self._call("GET").json_body,
            {
                "running": False,
                "hashed": 3,
                "missing": 2,
                "linked": 2,
                "freed_bytes": 6,
            },
        )
        self.assertTrue(os.path.samefile(self._path(first), self._path(second)))
        self.assertTrue(os.path.samefile(self._path(first), self._path(hashed)))
        self.assertFalse(os.path.samefile(self._path(first), self._path(other)))
        hashes = dict(
            self.get_success(
                self.store.db_pool.simple_select_list(
                    "local_media_repository",
                    keyvalues=None,
                    retcols=("media_id", "sha256"),
                )
            )
        )
        self.assertEqual(hashes[first], hashlib.sha256(b"old").hexdigest())
        self.assertEqual(hashes[first], hashes[second])
        self.assertIsNone(hashes[missing])
        self.assertIsNone(hashes[changed])

        # Run again: only the missing and changed files are still without a hash
        channel = self._call("POST", {"hash_unhashed": True})
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(
            self._call("GET").json_body,
            {
                "running": False,
                "hashed": 0,
                "missing": 2,
                "linked": 0,
                "freed_bytes": 0,
            },
        )

    def test_checks(self) -> None:
        self.assertEqual(self._call("GET", tok=self.user_tok).code, 403)
        self.assertEqual(self._call("POST", {}, tok=self.user_tok).code, 403)
        for body in (
            {"rate": 0},
            {"rate": -1},
            {"rate": "20M"},
            {"rate": 1.5},
            {"hash_unhashed": "yes"},
        ):
            channel = self._call("POST", body)
            self.assertEqual(channel.code, 400, body)

        dedup = self.repo.synaxis_deduplicator
        dedup._job = {"running": True}
        channel = self._call("POST")
        self.assertEqual(channel.code, 409, channel.json_body)
