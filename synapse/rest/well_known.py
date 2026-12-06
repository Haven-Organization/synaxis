#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2023 New Vector, Ltd
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#
# Originally licensed under the Apache License, Version 2.0:
# <http://www.apache.org/licenses/LICENSE-2.0>.
#
# [This file includes modifications made by New Vector Limited]
#
#
import logging
from typing import TYPE_CHECKING

from twisted.web.resource import Resource
from twisted.web.server import Request

from synapse.api.errors import NotFoundError
from synapse.http.server import DirectServeJsonResource
from synapse.http.site import SynapseRequest
from synapse.types import JsonDict
from synapse.util.json import json_encoder
from synapse.util.stringutils import parse_server_name

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)


class WellKnownBuilder:
    def __init__(self, hs: "HomeServer"):
        self._config = hs.config

    async def get_well_known(self, server_name: str | None = None) -> JsonDict | None:
        """
        Args:
            server_name: Synaxis: which of our server names to describe. Defaults to
                the primary.
        """
        if not self._config.server.serve_client_wellknown:
            return None

        if server_name is None:
            server_name = self._config.server.server_name
        base_url = self._config.multi_domain.public_baseurls[server_name]
        result = {"m.homeserver": {"base_url": base_url}}

        # Synaxis: the name's own settings, if it has its own
        option = self._config.multi_domain.client_option
        identity_server = option(
            server_name,
            "default_identity_server",
            self._config.registration.default_identity_server,
        )
        if identity_server:
            result["m.identity_server"] = {"base_url": identity_server}

        extra = option(
            server_name,
            "extra_well_known_client_content",
            self._config.server.extra_well_known_client_content,
        )
        if extra:
            for key, value in extra.items():
                if key not in result:
                    result[key] = value

        return result


class ClientWellKnownResource(DirectServeJsonResource):
    """A Twisted web resource which renders the .well-known/matrix/client file"""

    isLeaf = 1

    def __init__(self, hs: "HomeServer"):
        super().__init__(clock=hs.get_clock())
        self._hs = hs
        self._well_known_builder = WellKnownBuilder(hs)

    async def _async_render_GET(self, request: SynapseRequest) -> tuple[int, JsonDict]:
        r = await self._well_known_builder.get_well_known(
            self._hs.get_server_name_for_request(request)
        )
        if not r:
            raise NotFoundError(".well-known not available")

        logger.debug("returning: %s", r)
        return 200, r


class ServerWellKnownResource(Resource):
    """Resource for .well-known/matrix/server, redirecting to port 443"""

    isLeaf = 1

    def __init__(self, hs: "HomeServer"):
        super().__init__()
        self._hs = hs
        self._serve_server_wellknown = hs.config.server.serve_server_wellknown

        # Synaxis: one response per server name, chosen by the request's host.
        self._responses: dict[str, bytes] = {}
        for server_name in hs.hostnames:
            host, port = parse_server_name(server_name)

            # If we've got this far, then https://<server_name>/ must route to us, so
            # we just redirect the traffic to port 443 instead of 8448.
            if port is None:
                port = 443

            self._responses[server_name] = json_encoder.encode(
                {"m.server": f"{host}:{port}"}
            ).encode("utf-8")

    def render_GET(self, request: Request) -> bytes:
        if not self._serve_server_wellknown:
            request.setResponseCode(404)
            request.setHeader(b"Content-Type", b"text/plain")
            return b"404. Is anything ever truly *well* known?\n"

        request.setHeader(b"Content-Type", b"application/json")
        return self._responses[self._hs.get_server_name_for_request(request)]


def well_known_resource(hs: "HomeServer") -> Resource:
    """Returns a Twisted web resource which handles '.well-known' requests"""
    res = Resource()
    matrix_resource = Resource()
    res.putChild(b"matrix", matrix_resource)

    matrix_resource.putChild(b"server", ServerWellKnownResource(hs))
    matrix_resource.putChild(b"client", ClientWellKnownResource(hs))

    return res
