#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: admin API showing whether every configured server name works."""

from http import HTTPStatus
from typing import TYPE_CHECKING

from synapse.api.errors import Codes, SynapseError
from synapse.http.servlet import (
    RestServlet,
    parse_boolean,
    parse_json_object_from_request,
)
from synapse.http.site import SynapseRequest
from synapse.rest.admin._base import admin_patterns, assert_user_is_admin
from synapse.types import JsonDict

if TYPE_CHECKING:
    from synapse.server import HomeServer


class MultiDomainStatusRestServlet(RestServlet):
    """The result of the multi-domain self-check (MULTI_DOMAIN.md).

    GET /_synapse/admin/v1/multi_domain[?check=true]

    `check=true` runs the check for every name now instead of returning the
    result of the last periodic run.
    """

    PATTERNS = admin_patterns("/multi_domain$")

    def __init__(self, hs: "HomeServer"):
        self.auth = hs.get_auth()
        self.primary = hs.hostname
        self.handler = hs.get_multi_domain_handler()

    async def on_GET(self, request: SynapseRequest) -> tuple[int, JsonDict]:
        requester = await self.auth.get_user_by_req(request)
        await assert_user_is_admin(self.auth, requester)
        if parse_boolean(request, "check", default=False):
            for name in sorted(self.handler.status):
                await self.handler.check(name)
        return HTTPStatus.OK, {
            "primary": self.primary,
            "server_names": {
                name: {
                    "ok": status.ok,
                    "checked_ts": status.checked_ts,
                    "error": status.error,
                }
                for name, status in self.handler.status.items()
            },
            "unknown_hosts": {
                host: seen[0] for host, seen in self.handler.unknown_hosts.items()
            },
        }


class MultiDomainRetireRestServlet(RestServlet):
    """Take an additional server name out of use (MULTI_DOMAIN.md, "Migration").

    POST /_synapse/admin/v1/multi_domain/retire
    {
        "server_name": "example.com",
        "dry_run": true,          # default: only report what would happen
        "erase": false,           # GDPR-erase the users, as in deactivation
        "delete_accounts": false  # also delete their account rows; only once
                                  # none of them is in a room any more
    }
    """

    PATTERNS = admin_patterns("/multi_domain/retire$")

    def __init__(self, hs: "HomeServer"):
        self.auth = hs.get_auth()
        self.handler = hs.get_multi_domain_handler()

    async def on_POST(self, request: SynapseRequest) -> tuple[int, JsonDict]:
        requester = await self.auth.get_user_by_req(request)
        await assert_user_is_admin(self.auth, requester)
        body = parse_json_object_from_request(request)
        server_name = body.get("server_name")
        if not isinstance(server_name, str):
            raise SynapseError(
                HTTPStatus.BAD_REQUEST, "server_name must be a string", Codes.BAD_JSON
            )
        flags = {}
        for name, default in (
            ("dry_run", True),
            ("erase", False),
            ("delete_accounts", False),
        ):
            value = body.get(name, default)
            if not isinstance(value, bool):
                raise SynapseError(
                    HTTPStatus.BAD_REQUEST,
                    f"{name} must be true or false",
                    Codes.BAD_JSON,
                )
            flags[name] = value
        result = await self.handler.retire_server_name(server_name, requester, **flags)
        return HTTPStatus.OK, result
