#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""SynACK: admin API showing whether every configured server name works."""

from http import HTTPStatus
from typing import TYPE_CHECKING

from synapse.http.servlet import RestServlet, parse_boolean
from synapse.http.site import SynapseRequest
from synapse.rest.admin._base import admin_patterns, assert_requester_is_admin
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
        await assert_requester_is_admin(self.auth, request)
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
