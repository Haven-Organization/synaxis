#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""SynACK: checks that every configured server name is reachable as itself.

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

import logging
from typing import TYPE_CHECKING

import attr
from signedjson.key import encode_verify_key_base64, get_verify_key

from synapse.metrics.background_process_metrics import wrap_as_background_process
from synapse.types import JsonDict
from synapse.util.duration import Duration

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)

# How long after startup the first check runs, and how often it repeats.
CHECK_DELAY = Duration(seconds=30)
CHECK_INTERVAL = Duration(hours=6)
# How often the same unknown host is warned about.
UNKNOWN_HOST_WARN_INTERVAL_MS = 10 * 60 * 1000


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
            if hs.config.worker.run_background_tasks:
                self._clock.call_later(CHECK_DELAY, self._start_checks)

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
