#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: background deduplication of local media (README.md, "Media deduplication").

Uploads are stored as usual, one file per media ID. Later, in the background,
the file of an upload whose contents (SHA-256 and length) match an earlier
upload's is replaced with a hard link to the earlier file. Each media ID keeps
its own row and path, so serving, deleting, quarantining and media retention
work as before: deleting one media ID removes one link, and the data goes with
the last one.
"""

import hashlib
import logging
import os
import time
from typing import TYPE_CHECKING

from synapse.logging.context import defer_to_thread
from synapse.media.filepath import MediaFilePaths
from synapse.storage.database import LoggingTransaction, make_in_list_sql_clause
from synapse.types import JsonDict
from synapse.util.duration import Duration

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)

# Local media rows read per batch.
_BATCH_SIZE = 500
# Uploads (with an async upload, `created_ts` is when the media ID was made,
# and the hash is set when the file arrives) are looked at again for this long
# after the async upload window, so late files are deduplicated too.
_LOOKBACK_MARGIN_MS = Duration(hours=1).as_millis()
_READ_CHUNK = 1024 * 1024
_TMP_SUFFIX = ".synaxis-dedup"


class MediaDeduplicator:
    def __init__(self, hs: "HomeServer", filepaths: MediaFilePaths):
        self._hs = hs
        self._clock = hs.get_clock()
        self._reactor = hs.get_reactor()
        self._store = hs.get_datastores().main
        self._db_pool = self._store.db_pool
        self._filepaths = filepaths
        config = hs.config.media
        self._interval = Duration(milliseconds=config.media_deduplication_interval_ms)
        self._lookback_ms = config.unused_expiration_time + _LOOKBACK_MARGIN_MS
        # When the last pass started: uploads from before it (minus the
        # lookback) are done. None until the first pass, which covers all media.
        self._last_pass_ts: int | None = None
        # The admin API job's status, while it runs or after it finished.
        self._job: dict[str, int | bool] | None = None

    def start(self) -> None:
        """Run on the instance that runs media background jobs (by default the main
        process), if it stores media."""
        config = self._hs.config.media
        instance = config.media_instance_running_background_jobs
        if instance is None:
            # Any worker serving media, even federation ones, has a media
            # repository: run on one process only
            if self._hs.config.worker.worker_app is not None:
                return
        elif instance != self._hs.get_instance_name():
            return
        if not config.enable_local_media_storage:
            logger.warning(
                "media_deduplication is enabled, but local media storage is not"
            )
            return
        self._clock.looping_call(self._start_pass, self._interval)

    def _start_pass(self) -> object:
        return self._hs.run_as_background_process(
            "synaxis_media_deduplication", self.run_pass
        )

    async def run_pass(self) -> None:
        """Deduplicates media not yet looked at."""
        now = self._clock.time_msec()
        since = (
            -1 if self._last_pass_ts is None else self._last_pass_ts - self._lookback_ms
        )
        status = {"linked": 0, "freed_bytes": 0}
        await self._deduplicate_hashed(since, now, status)
        self._last_pass_ts = now
        if status["linked"]:
            logger.info(
                "Media deduplication: linked %d files, freeing %d bytes",
                status["linked"],
                status["freed_bytes"],
            )

    async def _deduplicate_hashed(
        self, since_ts: int, until_ts: int, status: dict[str, int | bool]
    ) -> None:
        """Deduplicates media with a hash uploaded in (since_ts, until_ts], adding
        to the counts in `status`."""
        cursor: tuple[int, str] = (since_ts, "")
        while True:
            rows = await self._db_pool.runInteraction(
                "synaxis_media_dedup_candidates",
                self._get_candidates_txn,
                cursor,
                until_ts,
            )
            if not rows:
                return
            linked, freed = await self._deduplicate([(r[0], r[1], r[2]) for r in rows])
            status["linked"] = int(status["linked"]) + linked
            status["freed_bytes"] = int(status["freed_bytes"]) + freed
            cursor = (rows[-1][3], rows[-1][0])

    @staticmethod
    def _get_candidates_txn(
        txn: LoggingTransaction, cursor: tuple[int, str], until_ts: int
    ) -> list[tuple[str, str, int, int]]:
        txn.execute(
            """
            SELECT media_id, sha256, media_length, created_ts
            FROM local_media_repository
            WHERE (created_ts > ? OR (created_ts = ? AND media_id > ?))
                AND created_ts <= ?
                AND sha256 IS NOT NULL
                AND url_cache IS NULL
                AND quarantined_by IS NULL
            ORDER BY created_ts, media_id
            LIMIT ?
            """,
            (cursor[0], cursor[0], cursor[1], until_ts, _BATCH_SIZE),
        )
        return [(r[0], r[1], r[2], r[3]) for r in txn]

    async def _deduplicate(
        self, candidates: list[tuple[str, str, int]], whole_groups: bool = False
    ) -> tuple[int, int]:
        """Links each candidate (media_id, sha256, length) to the earliest upload
        with the same contents. With `whole_groups`, links every upload with the
        same contents as a candidate, for when a candidate is older than uploads
        already linked. Returns how many files were linked and the bytes freed."""
        hashes = {sha256 for _, sha256, _ in candidates}

        def _get_groups_txn(txn: LoggingTransaction) -> list[tuple[str, str, int]]:
            clause, args = make_in_list_sql_clause(
                txn.database_engine, "sha256", list(hashes)
            )
            txn.execute(
                f"""
                SELECT media_id, sha256, media_length
                FROM local_media_repository
                WHERE {clause}
                    AND url_cache IS NULL
                    AND quarantined_by IS NULL
                ORDER BY created_ts, media_id
                """,
                args,
            )
            return [(r[0], r[1], r[2]) for r in txn]

        rows = await self._db_pool.runInteraction(
            "synaxis_media_dedup_groups", _get_groups_txn
        )
        groups: dict[tuple[str, int], list[str]] = {}
        for media_id, sha256, length in rows:
            groups.setdefault((sha256, length), []).append(media_id)

        if whole_groups:
            candidates = rows
        work = []
        for media_id, sha256, length in candidates:
            group = groups.get((sha256, length), [])
            if len(group) > 1 and media_id in group:
                work.append(
                    (
                        media_id,
                        length,
                        [self._filepaths.local_media_filepath(m) for m in group],
                    )
                )
        if not work:
            return 0, 0

        linked = await defer_to_thread(
            self._reactor, _link_files, work, self._filepaths
        )
        if not linked:
            return 0, 0

        # Media deleted meanwhile: Synapse removes the file before the row, so a
        # link made after that would leave a file nobody owns. Remove it again.
        remaining_ids = {
            r[0]
            for r in await self._db_pool.simple_select_many_batch(
                table="local_media_repository",
                column="media_id",
                iterable=[media_id for media_id, _ in linked],
                retcols=("media_id",),
                desc="synaxis_media_dedup_recheck",
            )
        }
        gone = [m for m, _ in linked if m not in remaining_ids]
        if gone:
            await defer_to_thread(
                self._reactor,
                _remove_files,
                [self._filepaths.local_media_filepath(m) for m in gone],
            )
        return (
            len(linked) - len(gone),
            sum(size for m, size in linked if m in remaining_ids),
        )

    def job_status(self) -> JsonDict:
        if self._job is None:
            return {"running": False}
        return dict(self._job)

    def start_job(self, hash_unhashed: bool, rate: int) -> bool:
        """Starts the admin API job: deduplicates all media with a hash, then, with
        `hash_unhashed`, hashes local media that has no hash (uploaded before
        Synapse 1.128 stored hashes) at most `rate` bytes a second, deduplicating
        it as it goes. Returns False if the job is already running."""
        if self._job is not None and self._job["running"]:
            return False
        self._job = {"running": True, "linked": 0, "freed_bytes": 0}
        if hash_unhashed:
            self._job.update({"hashed": 0, "missing": 0})
        self._hs.run_as_background_process(
            "synaxis_media_deduplication_job",
            self._run_job,
            self._job,
            hash_unhashed,
            rate,
        )
        return True

    async def _run_job(
        self, status: dict[str, int | bool], hash_unhashed: bool, rate: int
    ) -> None:
        try:
            await self._deduplicate_hashed(-1, self._clock.time_msec(), status)
            if hash_unhashed:
                await self._hash_unhashed(status, rate)
            logger.info("Media deduplication job done: %s", status)
        finally:
            status["running"] = False

    async def _hash_unhashed(self, status: dict[str, int | bool], rate: int) -> None:
        cursor: tuple[int, str] = (-1, "")
        while True:
            rows = await self._db_pool.runInteraction(
                "synaxis_media_dedup_unhashed", self._get_unhashed_txn, cursor
            )
            if not rows:
                break
            cursor = (rows[-1][2], rows[-1][0])
            hashed = await defer_to_thread(
                self._reactor,
                _hash_files,
                [
                    (m, length, self._filepaths.local_media_filepath(m))
                    for m, length, _ in rows
                ],
                rate,
            )
            status["missing"] = int(status["missing"]) + len(rows) - len(hashed)
            if not hashed:
                continue
            await self._db_pool.runInteraction(
                "synaxis_media_dedup_store_hashes",
                self._store_hashes_txn,
                hashed,
            )
            status["hashed"] = int(status["hashed"]) + len(hashed)
            lengths = {m: length for m, length, _ in rows}
            # Hashed media is older than media with a hash, which may already be
            # linked to a later upload: relink the whole group to the earliest
            linked, freed = await self._deduplicate(
                [(m, sha256, lengths[m]) for m, sha256 in hashed], whole_groups=True
            )
            status["linked"] = int(status["linked"]) + linked
            status["freed_bytes"] = int(status["freed_bytes"]) + freed

    @staticmethod
    def _get_unhashed_txn(
        txn: LoggingTransaction, cursor: tuple[int, str]
    ) -> list[tuple[str, int, int]]:
        txn.execute(
            """
            SELECT media_id, media_length, created_ts
            FROM local_media_repository
            WHERE (created_ts > ? OR (created_ts = ? AND media_id > ?))
                AND sha256 IS NULL
                AND url_cache IS NULL
                AND media_length IS NOT NULL
            ORDER BY created_ts, media_id
            LIMIT ?
            """,
            (cursor[0], cursor[0], cursor[1], 100),
        )
        return [(r[0], r[1], r[2]) for r in txn]

    @staticmethod
    def _store_hashes_txn(
        txn: LoggingTransaction, hashed: list[tuple[str, str]]
    ) -> None:
        txn.execute_batch(
            "UPDATE local_media_repository SET sha256 = ?"
            " WHERE media_id = ? AND sha256 IS NULL",
            [(sha256, media_id) for media_id, sha256 in hashed],
        )


def _link_files(
    work: list[tuple[str, int, list[str]]], filepaths: MediaFilePaths
) -> list[tuple[str, int]]:
    """For each (media_id, length, paths of its group in upload order), replaces
    the media's file with a hard link to the first file of the group that is on
    disk. Returns (media_id, bytes freed) for each file linked."""
    linked = []
    for media_id, length, group_paths in work:
        path = filepaths.local_media_filepath(media_id)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_size != length:
            continue
        original = None
        for p in group_paths:
            if p == path:
                break
            try:
                if os.stat(p).st_size == length:
                    original = p
                    break
            except OSError:
                continue
        if original is None or os.path.samefile(original, path):
            continue
        tmp = path + _TMP_SUFFIX
        try:
            # Left over if the process stopped between the two steps below
            if os.path.lexists(tmp):
                os.remove(tmp)
            os.link(original, tmp)
            os.replace(tmp, path)
        except OSError as e:
            logger.warning("Media deduplication: could not link %s: %s", media_id, e)
            try:
                os.remove(tmp)
            except OSError:
                pass
            continue
        linked.append((media_id, length if st.st_nlink == 1 else 0))
    return linked


def _remove_files(paths: list[str]) -> None:
    for path in paths:
        try:
            os.remove(path)
        except OSError:
            pass


def _hash_files(files: list[tuple[str, int, str]], rate: int) -> list[tuple[str, str]]:
    """Hashes each (media_id, length, path), reading at most `rate` bytes a
    second. Returns (media_id, sha256) for each file found with that length."""
    hashed = []
    start = time.monotonic()
    read = 0
    for media_id, length, path in files:
        try:
            with open(path, "rb") as f:
                if os.fstat(f.fileno()).st_size != length:
                    continue
                h = hashlib.sha256()
                while chunk := f.read(_READ_CHUNK):
                    h.update(chunk)
                    read += len(chunk)
                    ahead = read / rate - (time.monotonic() - start)
                    if ahead > 0:
                        time.sleep(ahead)
        except OSError:
            continue
        hashed.append((media_id, h.hexdigest()))
    return hashed
