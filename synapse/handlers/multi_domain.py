#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: checks that every configured server name is reachable as itself.

An additional server name only works if requests for it reach us with a
`Host` header that addresses it (see MULTI_DOMAIN.md). A reverse proxy that
does not pass the header through makes every name look like the primary, and
nothing would fail on our side: other servers would just get the wrong keys.
So this module makes the problem loud:

- `check_all` fetches `/_matrix/key/v2/server` of each name through the public
  route, the way other servers do, and expects that name's own keys back. It
  runs shortly after startup and then periodically, and logs an error naming
  the likely cause when a name answers as another one.
- `note_unknown_host` warns (rate-limited) about requests whose host addresses
  none of our names.
"""

import functools
import inspect
import logging
from typing import TYPE_CHECKING, Any, Awaitable, Callable, TypeVar, cast

import attr
from signedjson.key import encode_verify_key_base64, get_verify_key

from synapse.api.errors import Codes, SynapseError
from synapse.http.matrixfederationclient import (
    current_federation_origin,
    federation_origin,
)
from synapse.metrics.background_process_metrics import wrap_as_background_process
from synapse.storage.database import LoggingTransaction, make_in_list_sql_clause
from synapse.types import JsonDict, UserID, get_domain_from_id, localpart_key
from synapse.util.duration import Duration
from synapse.util.iterutils import batch_iter
from synapse.util.stringutils import parse_server_name

if TYPE_CHECKING:
    from synapse.server import HomeServer
    from synapse.types import Requester

logger = logging.getLogger(__name__)

# How long after startup the first check runs, and how often it repeats.
CHECK_DELAY = Duration(seconds=30)
CHECK_INTERVAL = Duration(hours=6)
# How often the same unknown host is warned about.
UNKNOWN_HOST_WARN_INTERVAL_MS = 10 * 60 * 1000


F = TypeVar("F", bound=Callable[..., Awaitable[Any]])


def _keep_signature(wrapper: Callable[..., Any], signature: inspect.Signature) -> None:
    """Give a `*args, **kwargs` wrapper the wrapped method's signature.

    `functools.wraps` sets `__wrapped__`, but `inspect.getfullargspec` does not
    follow it, so decorators stacked on top that read the arguments (e.g.
    `@tag_args`) would see only `self` and fail on the real arguments.
    """
    wrapper.__signature__ = signature  # type: ignore[attr-defined]


def as_local_name_in_room(
    func: F | None = None,
    *,
    argument: str = "room_id",
    room_id_of: Callable[[Any], str] = lambda value: value,
) -> Any:
    """Synaxis: make the federation requests of a room-scoped method as one of our
    server names that is joined to the room.

    Remote servers answer requests about a room (history, state, missing events)
    only for servers in the room, and filter what they return by the requesting
    server. With several names, the primary may not be in the room at all.

    Use as `@as_local_name_in_room` on a method taking `room_id`, or as
    `@as_local_name_in_room(argument=..., room_id_of=...)` to take the room from
    another argument. The method must be on an object with an `hs` attribute.
    An origin already set by an enclosing `federation_origin()` (e.g. while
    joining as a particular name) wins.
    """

    def decorator(func: F) -> F:
        signature = inspect.signature(func)

        @functools.wraps(func)
        async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            hs: "HomeServer" = self.hs
            if len(hs.hostnames) == 1 or current_federation_origin() is not None:
                return await func(self, *args, **kwargs)
            value = signature.bind(self, *args, **kwargs).arguments[argument]
            room_id = room_id_of(value)
            origin = await hs.get_multi_domain_handler().server_name_for_room(room_id)
            with federation_origin(origin):
                return await func(self, *args, **kwargs)

        _keep_signature(wrapper, signature)
        return cast(F, wrapper)

    return decorator(func) if func is not None else decorator


def as_server_name_of(
    argument: str, user_id_of: Callable[[Any], str] = lambda value: value
) -> Callable[[F], F]:
    """Synaxis: make the federation requests of a method as the server name of a
    user, e.g. the user joining a room or the sender of an event.

    `argument` names the method's argument to take the user from, and
    `user_id_of` gets the user ID from its value. A user that is not one of ours
    leaves the origin as it is. The decorated method must be on an object with
    an `hs` attribute.
    """

    def decorator(func: F) -> F:
        signature = inspect.signature(func)

        @functools.wraps(func)
        async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            hs: "HomeServer" = self.hs
            if len(hs.hostnames) == 1:
                return await func(self, *args, **kwargs)
            value = signature.bind(self, *args, **kwargs).arguments[argument]
            origin = get_domain_from_id(user_id_of(value))
            with federation_origin(origin if hs.is_mine_server_name(origin) else None):
                return await func(self, *args, **kwargs)

        _keep_signature(wrapper, signature)
        return cast(F, wrapper)

    return decorator


def as_local_name_sharing_room_with(
    argument: str, user_ids_of: Callable[[Any], Any] = lambda value: [value]
) -> Callable[[F], F]:
    """Synaxis: make the federation requests of a method about some (remote) users
    as one of our server names that shares a room with them.

    Remote servers may answer profile queries only for servers sharing a room with
    the user (`limit_profile_requests_to_users_who_share_rooms`). The primary is
    used if it shares a room (or none does); otherwise another of our names that
    does. `user_ids_of` gets the user IDs from the argument's value; the first one
    decides. An origin set by an enclosing `federation_origin()` wins.
    """

    def decorator(func: F) -> F:
        signature = inspect.signature(func)

        @functools.wraps(func)
        async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            hs: "HomeServer" = self.hs
            if len(hs.hostnames) == 1 or current_federation_origin() is not None:
                return await func(self, *args, **kwargs)
            value = signature.bind(self, *args, **kwargs).arguments[argument]
            user_ids = [u for u in user_ids_of(value) if isinstance(u, str)]
            origin = None
            if user_ids:
                origin = await hs.get_multi_domain_handler().server_name_for_user(
                    user_ids[0]
                )
            with federation_origin(origin):
                return await func(self, *args, **kwargs)

        _keep_signature(wrapper, signature)
        return cast(F, wrapper)

    return decorator


# Synaxis: per-account tables whose rows `retire_server_name(delete_accounts=True)`
# deletes for the retired users, as (table, column holding the full user ID).
# Events, media, receipts and similar history stay, as for any departed user.
RETIRE_ACCOUNT_TABLES: tuple[tuple[str, str], ...] = (
    ("access_tokens", "user_id"),
    ("refresh_tokens", "user_id"),
    ("devices", "user_id"),
    ("e2e_device_keys_json", "user_id"),
    ("e2e_one_time_keys_json", "user_id"),
    ("e2e_fallback_keys_json", "user_id"),
    ("e2e_cross_signing_keys", "user_id"),
    ("e2e_room_keys", "user_id"),
    ("e2e_room_keys_versions", "user_id"),
    ("user_threepids", "user_id"),
    ("user_external_ids", "user_id"),
    ("user_ips", "user_id"),
    ("user_daily_visits", "user_id"),
    ("monthly_active_users", "user_id"),
    ("open_id_tokens", "user_id"),
    ("account_data", "user_id"),
    ("room_account_data", "user_id"),
    ("ignored_users", "ignorer_user_id"),
    ("push_rules", "user_name"),
    ("push_rules_enable", "user_name"),
    ("pushers", "user_name"),
    ("user_directory", "user_id"),
    ("user_directory_search", "user_id"),
    ("users_in_public_rooms", "user_id"),
    ("users_who_share_private_rooms", "user_id"),
    ("users_who_share_private_rooms", "other_user_id"),
    ("local_current_membership", "user_id"),
    ("user_stats_current", "user_id"),
    ("ratelimit_override", "user_id"),
    ("upload_size_override", "user_id"),
    ("download_size_override", "user_id"),
    ("users_pending_deactivation", "user_id"),
    ("profiles", "full_user_id"),
    ("user_filters", "full_user_id"),
    ("users", "name"),
)


@attr.s(slots=True, auto_attribs=True)
class NameStatus:
    ok: bool | None = None  # None: not checked yet
    checked_ts: int | None = None
    error: str | None = None


class MultiDomainHandler:
    def __init__(self, hs: "HomeServer"):
        self.hs = hs  # nb must be called this for @wrap_as_background_process
        self._clock = hs.get_clock()
        self._config = hs.config.multi_domain
        self._client = hs.get_federation_http_client()

        self.enabled = bool(self._config.additional_server_names)
        self.status: dict[str, NameStatus] = {
            name: NameStatus() for name in hs.hostnames
        }
        # host -> [requests seen, last warning ts or None]
        self.unknown_hosts: dict[str, list[int | None]] = {}

        if self.enabled:
            for name in sorted(hs.hostnames):
                hosts = sorted(
                    h for h, n in self._config.server_name_by_host.items() if n == name
                )
                logger.info(
                    "Serving server name %s%s, addressed by hosts: %s",
                    name,
                    " (primary)" if name == hs.hostname else "",
                    ", ".join(hosts),
                )
            if hs.config.worker.run_background_tasks and self._config.self_check:
                self._clock.call_later(CHECK_DELAY, self._start_checks)

    async def server_name_for_room(self, room_id: str) -> str | None:
        """Which of our server names to act as for `room_id`: the primary if it
        is joined (returned as None, meaning "the default"), else another of our
        names that is joined, else None.

        Names the room's server ACL denies are passed over: other servers refuse
        room requests (backfill, state, missing events, ...) from them, while a
        joined name that is not denied gets answers.
        """
        if not self.enabled:
            return None
        store = self.hs.get_datastores().main
        acl = await self.hs.get_storage_controllers().state.get_server_acl_for_room(
            room_id
        )

        def allowed(name: str) -> bool:
            host = parse_server_name(name)[0]
            return acl is None or acl.server_matches_acl_event(host)

        joined = [
            name
            for name in sorted(
                self.hs.hostnames, key=lambda n: (n != self.hs.hostname, n)
            )
            if await store.is_host_joined(room_id, name)
        ]
        for name in joined:
            if allowed(name):
                return None if name == self.hs.hostname else name
        # Every joined name is denied (or none is joined): keep the default.
        return None

    async def server_name_for_user(self, user_id: str) -> str | None:
        """Which of our server names to act as towards `user_id`: the primary if
        it shares a room with the user or no name does (returned as None), else
        another of our names that does."""
        if not self.enabled:
            return None
        store = self.hs.get_datastores().main
        rooms = await store.get_rooms_for_user(user_id)
        others = sorted(self.hs.hostnames - {self.hs.hostname})
        fallback = None
        for room_id in rooms:
            if await store.is_host_joined(room_id, self.hs.hostname):
                return None
            if fallback is None:
                for name in others:
                    if await store.is_host_joined(room_id, name):
                        fallback = name
                        break
        return fallback

    async def retire_server_name(
        self,
        server_name: str,
        requester: "Requester",
        dry_run: bool = True,
        erase: bool = False,
        delete_accounts: bool = False,
    ) -> JsonDict:
        """Take an additional server name out of use, e.g. before going back to
        stock Synapse with the primary only (MULTI_DOMAIN.md, "Migration").

        - `dry_run`: report what would happen, change nothing.
        - otherwise: deactivate every user of the name (which logs them out and,
          in the background, removes them from their rooms), with `erase` as in
          the admin deactivation API.
        - `delete_accounts`: also delete the users' per-account rows
          (RETIRE_ACCOUNT_TABLES), so that nothing but history refers to them.
          Only once none of them is in a room any more, so this is a second
          call after the deactivations have finished.

        The name itself stays configured until it is removed from the config.
        """
        if server_name == self.hs.hostname:
            raise SynapseError(400, "The primary server name cannot be retired")
        if server_name not in self._config.additional_server_names:
            raise SynapseError(
                400, f"{server_name} is not an additional server name of this server"
            )

        store = self.hs.get_datastores().main
        suffix = ":" + server_name

        def _survey_txn(txn: LoggingTransaction) -> tuple[list[str], list, list]:
            txn.execute("SELECT name FROM users WHERE name LIKE ?", ("%" + suffix,))
            users = sorted(r[0] for r in txn if r[0].endswith(suffix))
            if not users:
                return users, [], []
            clause, args = make_in_list_sql_clause(
                store.database_engine, "user_id", users
            )
            txn.execute(
                "SELECT user_id, room_id FROM local_current_membership"
                f" WHERE membership = 'join' AND {clause}",
                args,
            )
            joined = sorted(txn.fetchall())
            txn.execute(
                f"SELECT user_id FROM users_pending_deactivation WHERE {clause}", args
            )
            pending = sorted(r[0] for r in txn)
            return users, joined, pending

        users, joined, pending = await store.db_pool.runInteraction(
            "synaxis_retire_survey", _survey_txn
        )
        result: JsonDict = {
            "server_name": server_name,
            "dry_run": dry_run,
            "users": users,
            "rooms_still_joined": [{"user_id": u, "room_id": r} for u, r in joined],
            "users_still_leaving_rooms": pending,
        }
        if dry_run:
            return result

        deactivated = []
        deactivate_handler = self.hs.get_deactivate_account_handler()
        for user_id in users:
            if await store.get_user_deactivated_status(user_id):
                continue
            await deactivate_handler.deactivate_account(
                user_id, erase, requester, by_admin=True
            )
            deactivated.append(user_id)
        result["deactivated"] = deactivated

        if delete_accounts:
            if joined or pending or deactivated:
                raise SynapseError(
                    409,
                    "Some users of this name are still in rooms or still being "
                    "removed from them. Run this again with delete_accounts once "
                    "rooms_still_joined and users_still_leaving_rooms are empty.",
                    Codes.UNKNOWN,
                )

            def _delete_txn(txn: LoggingTransaction) -> dict[str, int]:
                counts: dict[str, int] = {}
                for table, column in RETIRE_ACCOUNT_TABLES:
                    for batch in batch_iter(users, 500):
                        clause, args = make_in_list_sql_clause(
                            store.database_engine, column, batch
                        )
                        txn.execute(f"DELETE FROM {table} WHERE {clause}", args)
                        counts[f"{table}.{column}"] = (
                            counts.get(f"{table}.{column}", 0) + txn.rowcount
                        )
                # Keyed by the localpart key (full user ID for additional names)
                keys = [
                    localpart_key(UserID.from_string(u), self.hs.hostname)
                    for u in users
                ]
                for batch in batch_iter(keys, 500):
                    clause, args = make_in_list_sql_clause(
                        store.database_engine, "user_localpart", batch
                    )
                    txn.execute(f"DELETE FROM delayed_events WHERE {clause}", args)
                    counts["delayed_events.user_localpart"] = (
                        counts.get("delayed_events.user_localpart", 0) + txn.rowcount
                    )
                return counts

            result["deleted_rows"] = await store.db_pool.runInteraction(
                "synaxis_retire_delete_accounts", _delete_txn
            )
            logger.warning(
                "Retired server name %s: deleted the accounts of %d users",
                server_name,
                len(users),
            )
        return result

    def _start_checks(self) -> None:
        self._clock.looping_call_now(self.check_all, CHECK_INTERVAL)

    @wrap_as_background_process("multi_domain_check")
    async def check_all(self) -> None:
        for name in sorted(self.hs.hostnames):
            await self.check(name)

    async def check(self, name: str) -> NameStatus:
        """Fetch `name`'s keys through the public route and compare them with ours."""
        status = self.status[name]
        error = None
        try:
            response = await self._client.get_json(
                destination=name,
                path="/_matrix/key/v2/server",
                ignore_backoff=True,
                timeout=30_000,
            )
            error = self._compare(name, response)
        except Exception as e:
            error = f"could not fetch its keys: {e}"

        status.checked_ts = self._clock.time_msec()
        status.ok = error is None
        status.error = error
        if error is None:
            logger.info("Server name %s answers with its own keys", name)
        else:
            logger.error(
                "Server name %s is not working: %s. Other servers cannot federate "
                "with it. Check that DNS and .well-known delegation for %s lead "
                "here, that the reverse proxy passes the Host header through "
                "unchanged, and that the host it arrives with is listed for %s "
                "(additional_server_names hosts).",
                name,
                error,
                name,
                name,
            )
        return status

    def _compare(self, name: str, response: JsonDict) -> str | None:
        answered_as = response.get("server_name")
        if answered_as != name:
            return f"it answered as {answered_as!r}"
        expected = {
            f"{key.alg}:{key.version}": encode_verify_key_base64(get_verify_key(key))
            for key in self._config.signing_keys[name]
        }
        served = {
            key_id: key.get("key")
            for key_id, key in (response.get("verify_keys") or {}).items()
            if isinstance(key, dict)
        }
        if served != expected:
            return "it served different keys than this server has for it"
        return None

    def note_unknown_host(self, host: str) -> None:
        """Called for a request whose host addresses none of our names."""
        if not self.enabled:
            return  # stock behaviour: every host is the one server name
        seen = self.unknown_hosts.setdefault(host, [0, None])
        count = (seen[0] or 0) + 1
        seen[0] = count
        now = self._clock.time_msec()
        last_warned = seen[1]
        if last_warned is None or now - last_warned >= UNKNOWN_HOST_WARN_INTERVAL_MS:
            seen[1] = now
            logger.warning(
                "Request for host %r, which addresses none of the configured server "
                "names, handled as the primary %s (%d such requests so far). If "
                "this is where clients or servers reach an additional name, the "
                "reverse proxy is not passing the Host header through, or the host "
                "is missing from additional_server_names hosts.",
                host,
                self.hs.hostname,
                count,
            )
