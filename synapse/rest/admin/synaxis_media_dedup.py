#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: admin API to deduplicate local media, hashing media without a hash."""

from http import HTTPStatus
from typing import TYPE_CHECKING

from synapse.api.errors import Codes, SynapseError
from synapse.http.servlet import RestServlet, parse_json_object_from_request
from synapse.http.site import SynapseRequest
from synapse.rest.admin._base import admin_patterns, assert_requester_is_admin
from synapse.types import JsonDict

if TYPE_CHECKING:
    from synapse.server import HomeServer

DEFAULT_RATE = 20 * 1000 * 1000


class DeduplicateMediaRestServlet(RestServlet):
    """Start or follow the job that deduplicates all local media with a hash and,
    with `hash_unhashed`, hashes and deduplicates media uploaded before Synapse
    stored hashes (1.128).

    Example:
        POST /_synapse/admin/v1/media/deduplicate
        {"hash_unhashed": true, "rate": 20000000}

        200 OK
        {"running": true, "linked": 0, "freed_bytes": 0, "hashed": 0, "missing": 0}
    """

    PATTERNS = admin_patterns("/media/deduplicate$")

    def __init__(self, hs: "HomeServer"):
        self.auth = hs.get_auth()
        self.deduplicator = hs.get_media_repository().synaxis_deduplicator

    async def on_GET(self, request: SynapseRequest) -> tuple[int, JsonDict]:
        await assert_requester_is_admin(self.auth, request)
        return HTTPStatus.OK, self.deduplicator.job_status()

    async def on_POST(self, request: SynapseRequest) -> tuple[int, JsonDict]:
        await assert_requester_is_admin(self.auth, request)
        body = parse_json_object_from_request(request, allow_empty_body=True)
        hash_unhashed = body.get("hash_unhashed", False)
        if type(hash_unhashed) is not bool:  # noqa: E721
            raise SynapseError(
                HTTPStatus.BAD_REQUEST,
                "hash_unhashed must be a boolean",
                errcode=Codes.INVALID_PARAM,
            )
        rate = body.get("rate", DEFAULT_RATE)
        if type(rate) is not int or rate <= 0:  # noqa: E721
            raise SynapseError(
                HTTPStatus.BAD_REQUEST,
                "rate must be a positive integer number of bytes a second",
                errcode=Codes.INVALID_PARAM,
            )
        if not self.deduplicator.start_job(hash_unhashed, rate):
            raise SynapseError(
                HTTPStatus.CONFLICT,
                "The job is already running",
                errcode=Codes.UNKNOWN,
            )
        return HTTPStatus.OK, self.deduplicator.job_status()
