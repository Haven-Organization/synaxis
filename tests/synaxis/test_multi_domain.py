#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: one deployment serving several server names (MULTI_DOMAIN.md)."""

import json
import urllib.parse
from typing import Callable
from unittest.mock import AsyncMock, Mock

import canonicaljson
import signedjson.key
import signedjson.sign
import unpaddedbase64
from signedjson.key import encode_verify_key_base64, get_verify_key

from twisted.internet import defer
from twisted.internet.defer import Deferred
from twisted.internet.testing import MemoryReactor
from twisted.web.resource import Resource

from synapse.api.constants import APP_SERVICE_REGISTRATION_TYPE, EduTypes
from synapse.api.errors import SynapseError
from synapse.api.room_versions import KNOWN_ROOM_VERSIONS
from synapse.appservice import ApplicationService
from synapse.config._base import ConfigError
from synapse.config.homeserver import HomeServerConfig
from synapse.crypto.keyring import VerifyJsonRequest
from synapse.events import EventBase, make_event_from_dict
from synapse.events.utils import prune_event
from synapse.federation.sender.per_destination_queue import PerDestinationQueue
from synapse.federation.sender.transaction_manager import TransactionManager
from synapse.federation.units import Edu, Transaction
from synapse.http.matrixfederationclient import (
    MatrixFederationRequest,
    current_federation_origin,
    federation_origin,
)
from synapse.logging.context import make_deferred_yieldable
from synapse.push.mailer import Mailer
from synapse.push.pusher import PusherFactory
from synapse.rest import admin
from synapse.rest.client import (
    account,
    delayed_events,
    directory,
    filter,
    keys,
    login,
    matrixrtc,
    media,
    openid,
    profile,
    register,
    reporting,
    room,
    user_directory,
    voip,
)
from synapse.rest.key.v2 import KeyResource
from synapse.rest.key.v2.local_key_resource import LocalKey
from synapse.rest.well_known import WellKnownBuilder, well_known_resource
from synapse.server import HomeServer
from synapse.storage.keys import FetchKeyResult
from synapse.types import (
    JsonDict,
    RoomAlias,
    UserID,
    create_requester,
    get_domain_from_id,
)
from synapse.util.clock import Clock
from synapse.util.duration import Duration

from tests import unittest
from tests.server import FakeChannel
from tests.utils import default_config

PRIMARY = "test"
SECOND = "second.example"


def _write_key(path: str, key_id: str) -> signedjson.key.SigningKey:
    key = signedjson.key.generate_signing_key(key_id)
    with open(path, "w") as f:
        signedjson.key.write_signing_keys(f, [key])
    return key


class MultiDomainConfigTestCase(unittest.TestCase):
    def _parse(self, additional: object, **extra: object) -> HomeServerConfig:
        config_dict = default_config(server_name=PRIMARY)
        config_dict["additional_server_names"] = additional
        # The test default (open, unverified registration) would not validate
        config_dict["enable_registration"] = False
        config_dict.update(extra)
        config = HomeServerConfig()
        config.parse_config_dict(config_dict, "", "")
        config.validate_config()
        return config

    def test_no_additional_names_is_stock(self) -> None:
        config = self._parse([])
        self.assertEqual(config.multi_domain.server_names, {PRIMARY})
        self.assertEqual(config.multi_domain.additional_server_names, {})
        self.assertEqual(
            config.multi_domain.signing_keys[PRIMARY], config.key.signing_key
        )

    def test_additional_name(self) -> None:
        key_path = self.mktemp()
        key = _write_key(key_path, "b_1")
        config = self._parse([{"server_name": SECOND, "signing_key_path": key_path}])
        md = config.multi_domain
        self.assertEqual(md.server_names, {PRIMARY, SECOND})
        self.assertEqual(md.signing_keys[SECOND][0].version, key.version)
        self.assertEqual(md.public_baseurls[SECOND], f"https://{SECOND}/")
        self.assertEqual(md.server_name_by_host[SECOND], SECOND)
        self.assertEqual(md.server_name_by_host[PRIMARY], PRIMARY)

    def test_rejects_duplicates_and_shared_hosts(self) -> None:
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        bad = [
            [{"server_name": PRIMARY, "signing_key_path": key_path}],
            [
                {"server_name": SECOND, "signing_key_path": key_path},
                {"server_name": SECOND, "signing_key_path": key_path},
            ],
            # The second name claims the primary's host
            [{"server_name": SECOND, "signing_key_path": key_path, "hosts": [PRIMARY]}],
            [{"server_name": "not a name!", "signing_key_path": key_path}],
            {"server_name": SECOND},
        ]
        for additional in bad:
            with self.assertRaises(ConfigError, msg=repr(additional)):
                self._parse(additional)

    def test_registration_per_name(self) -> None:
        """An additional name keeps the top-level registration options unless
        its `registration` mapping overrides them."""
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config = self._parse(
            [
                {
                    "server_name": SECOND,
                    "signing_key_path": key_path,
                    "registration": {
                        "enable_registration": True,
                        "registration_requires_token": True,
                    },
                }
            ]
        )
        registration = config.multi_domain.registration
        self.assertFalse(registration[PRIMARY].enable_registration)
        self.assertTrue(registration[SECOND].enable_registration)
        self.assertTrue(registration[SECOND].registration_requires_token)

        config = self._parse([{"server_name": SECOND, "signing_key_path": key_path}])
        self.assertEqual(
            config.multi_domain.registration[SECOND],
            config.multi_domain.registration[PRIMARY],
        )

    def test_registration_per_name_is_checked(self) -> None:
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        bad = [
            {"enable_registration": "yes"},
            {"enable_registraton": True},
            ["enable_registration"],
            # Open registration without any verification, on the second name
            {"enable_registration": True},
        ]
        for registration in bad:
            with self.assertRaises(ConfigError, msg=repr(registration)):
                self._parse(
                    [
                        {
                            "server_name": SECOND,
                            "signing_key_path": key_path,
                            "registration": registration,
                        }
                    ]
                )
        # Allowed when explicitly asked for, as at the top level
        self._parse(
            [
                {
                    "server_name": SECOND,
                    "signing_key_path": key_path,
                    "registration": {
                        "enable_registration": True,
                        "enable_registration_without_verification": True,
                    },
                }
            ]
        )


class MultiDomainTestCase(unittest.FederatingHomeserverTestCase):
    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def create_resource_dict(self) -> dict[str, Resource]:
        resources = super().create_resource_dict()
        resources["/_matrix/key/v2"] = KeyResource(self.hs)
        return resources

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        # Deliberately the same key id as the primary's test key (tests/utils.py),
        # the case where a keyring keyed by key id alone mixes the names up.
        self.second_key = _write_key(key_path, "a_lPym")
        config["additional_server_names"] = [
            {
                "server_name": SECOND,
                "signing_key_path": key_path,
                "hosts": ["matrix.second.example"],
            }
        ]
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)
        self.primary_key = hs.signing_key

    def test_is_mine(self) -> None:
        self.assertEqual(self.hs.hostname, PRIMARY)
        self.assertTrue(self.hs.is_mine_server_name(SECOND))
        self.assertTrue(self.hs.is_mine_id(f"@alice:{SECOND}"))
        self.assertFalse(self.hs.is_mine_server_name("other.example.com"))
        self.assertEqual(
            self.hs.get_signing_key(SECOND).version, self.second_key.version
        )

    def _verify(
        self, server_name: str, signed_as: str, key: signedjson.key.SigningKey
    ) -> None:
        json_object = signedjson.sign.sign_json({"foo": "bar"}, signed_as, key)
        # Pretend the object claims to be signed by `server_name`
        json_object["signatures"] = {server_name: json_object["signatures"][signed_as]}
        keyring = self.hs.get_keyring()
        self.get_success(
            keyring.process_request(
                VerifyJsonRequest.from_json_object(
                    server_name, json_object, self.clock.time_msec()
                )
            )
        )

    def test_keyring_verifies_each_name_with_its_own_key(self) -> None:
        self._verify(PRIMARY, PRIMARY, self.primary_key)
        self._verify(SECOND, SECOND, self.second_key)

    def test_keyring_rejects_key_of_another_local_name(self) -> None:
        # A signature by the second name's key must not pass as the primary's,
        # and vice versa, although both keys have the same key id.
        keyring = self.hs.get_keyring()
        for claimed, key in ((PRIMARY, self.second_key), (SECOND, self.primary_key)):
            json_object = signedjson.sign.sign_json({"foo": "bar"}, claimed, key)
            self.get_failure(
                keyring.process_request(
                    VerifyJsonRequest.from_json_object(
                        claimed, json_object, self.clock.time_msec()
                    )
                ),
                SynapseError,
            )

    def _get_keys(self, host: str) -> FakeChannel:
        return self.make_request(
            "GET",
            "/_matrix/key/v2/server",
            shorthand=False,
            custom_headers=[("Host", host)],
        )

    def test_notary_signs_as_the_name_asked(self) -> None:
        """Key queries for other servers are signed as the name whose host
        they were sent to, not always as the primary."""
        remote_key = signedjson.key.generate_signing_key("r1")
        key_id = f"ed25519:{remote_key.version}"
        valid_until = self.clock.time_msec() + 3_600_000
        response = signedjson.sign.sign_json(
            {
                "server_name": "remote.example",
                "valid_until_ts": valid_until,
                "verify_keys": {
                    key_id: {
                        "key": encode_verify_key_base64(get_verify_key(remote_key))
                    }
                },
                "old_verify_keys": {},
            },
            "remote.example",
            remote_key,
        )
        self.get_success(
            self.hs.get_datastores().main.store_server_keys_response(
                "remote.example",
                "remote.example",
                self.clock.time_msec(),
                {
                    key_id: FetchKeyResult(
                        verify_key=get_verify_key(remote_key),
                        valid_until_ts=valid_until,
                    )
                },
                response,
            )
        )
        for host, name, key in (
            (PRIMARY, PRIMARY, self.primary_key),
            ("matrix.second.example", SECOND, self.second_key),
        ):
            channel = self.make_request(
                "GET",
                "/_matrix/key/v2/query/remote.example",
                shorthand=False,
                custom_headers=[("Host", host)],
            )
            self.assertEqual(channel.code, 200, channel.json_body)
            (keys,) = channel.json_body["server_keys"]
            self.assertEqual(
                sorted(keys["signatures"]), sorted(["remote.example", name])
            )
            signedjson.sign.verify_signed_json(keys, name, get_verify_key(key))

    def test_key_endpoint_answers_per_host(self) -> None:
        for host, name, key in (
            (PRIMARY, PRIMARY, self.primary_key),
            ("matrix.second.example", SECOND, self.second_key),
            (f"{SECOND}:8448", SECOND, self.second_key),
            ("unknown.example", PRIMARY, self.primary_key),
        ):
            channel = self._get_keys(host)
            self.assertEqual(channel.code, 200, channel.json_body)
            body = channel.json_body
            self.assertEqual(body["server_name"], name, host)
            key_id = f"{key.alg}:{key.version}"
            self.assertEqual(
                body["verify_keys"],
                {key_id: {"key": encode_verify_key_base64(get_verify_key(key))}},
            )
            # Self-signed by that name's key
            signedjson.sign.verify_signed_json(body, name, get_verify_key(key))

    def _signed_request(
        self,
        signed_for: str,
        host: str,
        destination_in_header: bool = True,
        path: str | None = None,
    ) -> FakeChannel:
        if path is None:
            # A profile query about the user alice of the name signed for
            path = "/_matrix/federation/v1/query/profile?" + urllib.parse.urlencode(
                {"user_id": f"@alice:{signed_for}"}
            )
        description: JsonDict = {
            "method": "GET",
            "uri": path,
            "destination": signed_for,
            "origin": self.OTHER_SERVER_NAME,
        }
        key = self.OTHER_SERVER_SIGNATURE_KEY
        sig = unpaddedbase64.encode_base64(
            key.sign(canonicaljson.encode_canonical_json(description)).signature
        )
        header = (
            f"X-Matrix origin={self.OTHER_SERVER_NAME},"
            f"key={key.alg}:{key.version},sig={sig}"
        )
        if destination_in_header:
            header += f",destination={signed_for}"
        return self.make_request(
            "GET",
            path,
            shorthand=False,
            custom_headers=[("Authorization", header), ("Host", host)],
        )

    def test_inbound_request_verified_for_addressed_name(self) -> None:
        self.register_user("alice", "pass")
        self.get_success(
            self.hs.get_registration_handler().register_user(
                localpart="alice", server_name=SECOND
            )
        )
        # Signed for the second name, with the destination in the header. Before
        # Synaxis this failed: the signature was checked as if sent to the primary.
        channel = self._signed_request(SECOND, "matrix.second.example")
        self.assertEqual(channel.code, 200, channel.json_body)
        # Old-style headers without a destination: the host decides which name
        # the signature is checked for.
        for signed_for, host in ((SECOND, "matrix.second.example"), (PRIMARY, PRIMARY)):
            channel = self._signed_request(
                signed_for, host, destination_in_header=False
            )
            self.assertEqual(channel.code, 200, (host, channel.json_body))
        # ... so a signature for the second name sent to the primary's host fails
        channel = self._signed_request(SECOND, PRIMARY, destination_in_header=False)
        self.assertEqual(channel.code, 401, channel.json_body)
        # Signed for a name that is not ours
        channel = self._signed_request("elsewhere.example", PRIMARY)
        self.assertEqual(channel.code, 401, channel.json_body)

    def test_user_requests_only_for_the_name_asked(self) -> None:
        """Queries about a user or alias of another of our names than the one
        asked are refused as not hosted here."""
        self.register_user("alice", "pass")
        query = urllib.parse.urlencode({"user_id": f"@alice:{PRIMARY}"})
        for path in (
            f"/_matrix/federation/v1/query/profile?{query}",
            f"/_matrix/federation/v1/user/devices/{urllib.parse.quote(f'@alice:{PRIMARY}')}",
            "/_matrix/federation/v1/query/directory?"
            + urllib.parse.urlencode({"room_alias": f"#hall:{PRIMARY}"}),
        ):
            channel = self._signed_request(SECOND, "matrix.second.example", path=path)
            self.assertEqual(channel.code, 400, (path, channel.json_body))
            self.assertIn("not hosted on this homeserver", channel.json_body["error"])
        # Asked of its own name, the user is found
        channel = self._signed_request(
            PRIMARY, PRIMARY, path=f"/_matrix/federation/v1/query/profile?{query}"
        )
        self.assertEqual(channel.code, 200, channel.json_body)

    def test_openid_token_only_on_its_users_name(self) -> None:
        user_id = self.register_user("alice", "pass")
        self.get_success(
            self.hs.get_datastores().main.insert_open_id_token(
                "tok", self.clock.time_msec() + 60_000, user_id
            )
        )
        for host, code in ((PRIMARY, 200), ("matrix.second.example", 401)):
            channel = self.make_request(
                "GET",
                "/_matrix/federation/v1/openid/userinfo?access_token=tok",
                shorthand=False,
                custom_headers=[("Host", host)],
            )
            self.assertEqual(channel.code, code, (host, channel.json_body))

    def test_room_requests_only_for_names_in_the_room(self) -> None:
        """Room-scoped federation requests sent to a name that has never been
        in the room get what a server of its own would answer."""
        self.register_user("alice", "pass")
        tok = self.login("alice", "pass")
        room_id = self.helper.create_room_as(
            f"@alice:{PRIMARY}",
            is_public=True,
            tok=tok,
            extra_content={
                "initial_state": [
                    {
                        "type": "m.room.history_visibility",
                        "state_key": "",
                        "content": {"history_visibility": "world_readable"},
                    }
                ]
            },
        )
        event_id = self.helper.send(room_id, "hi", tok=tok)["event_id"]
        store = self.hs.get_datastores().main
        self.assertTrue(self.get_success(store.has_host_membership(room_id, PRIMARY)))
        self.assertFalse(self.get_success(store.has_host_membership(room_id, SECOND)))

        for path, primary_code, second_code in (
            (f"/_matrix/federation/unstable/rooms/{room_id}/complexity", 200, 404),
            (f"/_matrix/federation/v1/hierarchy/{room_id}", 200, 404),
            # Stock refuses a server that is not in the room; the name that
            # never was answers as if it did not know the event
            (f"/_matrix/federation/v1/event/{event_id}", 403, 404),
            # The requesting server is in neither name's view of the room
            (
                f"/_matrix/federation/v1/state_ids/{room_id}?event_id={event_id}",
                403,
                403,
            ),
        ):
            for name, host, code in (
                (PRIMARY, PRIMARY, primary_code),
                (SECOND, "matrix.second.example", second_code),
            ):
                channel = self._signed_request(name, host, path=path)
                self.assertEqual(channel.code, code, (path, name, channel.result))


class MultiDomainWellKnownTestCase(unittest.HomeserverTestCase):
    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["public_baseurl"] = "https://matrix.test/"
        config["serve_server_wellknown"] = True
        config["additional_server_names"] = [
            {
                "server_name": SECOND,
                "signing_key_path": key_path,
                "public_baseurl": "https://matrix.second.example/",
            }
        ]
        return config

    def create_test_resource(self) -> Resource:
        res = Resource()
        res.putChild(b".well-known", well_known_resource(self.hs))
        return res

    def _get(self, path: str, host: str) -> FakeChannel:
        return self.make_request(
            "GET", path, shorthand=False, custom_headers=[("Host", host)]
        )

    def test_client_well_known_per_host(self) -> None:
        for host, base_url in (
            (PRIMARY, "https://matrix.test/"),
            (SECOND, "https://matrix.second.example/"),
            ("matrix.second.example", "https://matrix.second.example/"),
        ):
            channel = self._get("/.well-known/matrix/client", host)
            self.assertEqual(channel.code, 200, channel.json_body)
            self.assertEqual(
                channel.json_body["m.homeserver"]["base_url"], base_url, host
            )

    def test_server_well_known_per_host(self) -> None:
        for host, server in ((PRIMARY, "test:443"), (SECOND, f"{SECOND}:443")):
            channel = self._get("/.well-known/matrix/server", host)
            self.assertEqual(channel.code, 200)
            self.assertEqual(channel.json_body, {"m.server": server}, host)


class MultiDomainSelfCheckTestCase(unittest.HomeserverTestCase):
    """The protections against a reverse proxy that does not pass Host through."""

    servlets = [admin.register_servlets, login.register_servlets]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        return config

    def create_resource_dict(self) -> dict[str, Resource]:
        resources = super().create_resource_dict()
        resources["/_matrix/key/v2"] = KeyResource(self.hs)
        return resources

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.handler = hs.get_multi_domain_handler()
        self.local_key = LocalKey(hs)

    def _fake_route(self, host_passed_through: bool) -> None:
        """Make the public route of every name lead back to us, with or without
        the Host header surviving the trip."""

        async def get_json(destination: str, path: str, **kwargs: object) -> JsonDict:
            self.assertEqual(path, "/_matrix/key/v2/server")
            answered_as = destination if host_passed_through else self.hs.hostname
            return self.local_key.response_bodies[answered_as]

        self.hs.get_federation_http_client().get_json = get_json  # type: ignore[method-assign,assignment]

    def test_check_passes_when_every_name_answers_as_itself(self) -> None:
        self._fake_route(host_passed_through=True)
        self.get_success(self.handler.check_all())
        for name in (PRIMARY, SECOND):
            self.assertTrue(self.handler.status[name].ok, name)

    def test_check_fails_loudly_when_host_is_not_passed(self) -> None:
        self._fake_route(host_passed_through=False)
        with self.assertLogs("synapse.handlers.multi_domain", level="ERROR") as logs:
            self.get_success(self.handler.check_all())
        self.assertTrue(self.handler.status[PRIMARY].ok)
        status = self.handler.status[SECOND]
        self.assertFalse(status.ok)
        self.assertEqual(status.error, "it answered as 'test'")
        self.assertIn("passes the Host header through", logs.output[0])

    def test_check_reports_unreachable_name(self) -> None:
        async def get_json(destination: str, path: str, **kwargs: object) -> JsonDict:
            raise OSError("connection refused")

        self.hs.get_federation_http_client().get_json = get_json  # type: ignore[method-assign,assignment]
        with self.assertLogs("synapse.handlers.multi_domain", level="ERROR"):
            self.get_success(self.handler.check(SECOND))
        self.assertIn("connection refused", self.handler.status[SECOND].error or "")

    def test_unknown_host_is_warned_about(self) -> None:
        with self.assertLogs("synapse.handlers.multi_domain", level="WARNING") as logs:
            for _ in range(3):
                channel = self.make_request(
                    "GET",
                    "/_matrix/key/v2/server",
                    shorthand=False,
                    custom_headers=[("Host", "127.0.0.1:8008")],
                )
                self.assertEqual(channel.json_body["server_name"], PRIMARY)
        # Counted every time, warned about once
        self.assertEqual(self.handler.unknown_hosts["127.0.0.1"][0], 3)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("not passing the Host header through", logs.output[0])

    def test_admin_api(self) -> None:
        self._fake_route(host_passed_through=False)
        self.register_user("admin", "pass", admin=True)
        tok = self.login("admin", "pass")
        channel = self.make_request(
            "GET", "/_synapse/admin/v1/multi_domain", access_token=tok
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertIsNone(channel.json_body["server_names"][SECOND]["ok"])

        channel = self.make_request(
            "GET", "/_synapse/admin/v1/multi_domain?check=true", access_token=tok
        )
        body = channel.json_body
        self.assertEqual(body["primary"], PRIMARY)
        self.assertTrue(body["server_names"][PRIMARY]["ok"])
        self.assertFalse(body["server_names"][SECOND]["ok"])


class SingleDomainIsQuietTestCase(unittest.HomeserverTestCase):
    def default_config(self) -> JsonDict:
        # One name, also when the suite runs with SYNAXIS_TEST_ADDITIONAL_NAME
        config = super().default_config()
        config.pop("additional_server_names", None)
        return config

    def test_no_warnings_without_additional_names(self) -> None:
        handler = self.hs.get_multi_domain_handler()
        self.assertFalse(handler.enabled)
        handler.note_unknown_host("anything.example")
        self.assertEqual(handler.unknown_hosts, {})


class MultiDomainAccountsTestCase(unittest.HomeserverTestCase):
    """Phase 1: accounts on additional server names."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        register.register_servlets,
        room.register_servlets,
        user_directory.register_servlets,
        media.register_servlets,
        profile.register_servlets,
        filter.register_servlets,
        delayed_events.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        config["user_directory"] = {"enabled": True, "search_all_users": True}
        # Re-enable user directory updates (off in the test default config)
        config["update_user_directory_from_worker"] = None
        return config

    def create_resource_dict(self) -> dict[str, Resource]:
        resources = super().create_resource_dict()
        resources["/_matrix/media"] = self.hs.get_media_repository_resource()
        return resources

    def _register(self, username: str, host: str) -> FakeChannel:
        return self.make_request(
            "POST",
            "/_matrix/client/v3/register",
            {
                "username": username,
                "password": "pass-123-xyz",
                "auth": {"type": "m.login.dummy"},
            },
            shorthand=False,
            custom_headers=[("Host", host)],
        )

    def _login(self, username: str, host: str = PRIMARY) -> FakeChannel:
        return self.make_request(
            "POST",
            "/_matrix/client/v3/login",
            {
                "type": "m.login.password",
                "identifier": {"type": "m.id.user", "user": username},
                "password": "pass-123-xyz",
            },
            shorthand=False,
            custom_headers=[("Host", host)],
        )

    def test_register_on_the_requested_host(self) -> None:
        channel = self._register("bob", SECOND)
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["user_id"], f"@bob:{SECOND}")
        self.assertEqual(channel.json_body["home_server"], SECOND)

        channel = self._register("alice", PRIMARY)
        self.assertEqual(channel.json_body["user_id"], f"@alice:{PRIMARY}")
        self.assertEqual(channel.json_body["home_server"], PRIMARY)

    def test_register_refuses_unknown_host(self) -> None:
        channel = self._register("carol", "127.0.0.1:8008")
        self.assertEqual(channel.code, 400, channel.json_body)
        self.assertIn("Host header", channel.json_body["error"])
        channel = self.make_request(
            "GET",
            "/_matrix/client/v3/register/available?username=carol",
            shorthand=False,
            custom_headers=[("Host", "127.0.0.1")],
        )
        self.assertEqual(channel.code, 400, channel.json_body)

    def test_same_localpart_on_each_name(self) -> None:
        """The same username can be registered on each of our names; each is a
        separate account (MULTI_DOMAIN.md, decision 2 revised)."""
        self.assertEqual(self._register("bob", SECOND).code, 200)
        channel = self.make_request(
            "GET",
            "/_matrix/client/v3/register/available?username=bob",
            shorthand=False,
            custom_headers=[("Host", PRIMARY)],
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        channel = self._register("bob", PRIMARY)
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["user_id"], f"@bob:{PRIMARY}")
        # Still unique per name
        channel = self._register("bob", SECOND)
        self.assertEqual(channel.json_body["errcode"], "M_USER_IN_USE")

    def test_admin_creates_user_on_its_own_name(self) -> None:
        self.register_user("admin", "pass", admin=True)
        tok = self.login("admin", "pass")
        channel = self.make_request(
            "PUT",
            f"/_synapse/admin/v2/users/@dave:{SECOND}",
            {"password": "pass-123-xyz"},
            access_token=tok,
        )
        self.assertEqual(channel.code, 201, channel.json_body)
        self.assertEqual(channel.json_body["name"], f"@dave:{SECOND}")
        self.assertIsNone(
            self.get_success(
                self.hs.get_datastores().main.get_user_by_id(f"@dave:{PRIMARY}")
            )
        )

    def test_login_with_bare_username(self) -> None:
        self._register("bob", SECOND)
        # Only the second name has "bob": found whichever host is used
        for host in (SECOND, PRIMARY):
            channel = self._login("bob", host)
            self.assertEqual(channel.code, 200, channel.json_body)
            self.assertEqual(channel.json_body["user_id"], f"@bob:{SECOND}")
            self.assertEqual(channel.json_body["home_server"], SECOND)

        # With "bob" on both names, the host decides
        self._register("bob", PRIMARY)
        for host, name in ((SECOND, SECOND), (PRIMARY, PRIMARY)):
            channel = self._login("bob", host)
            self.assertEqual(channel.code, 200, channel.json_body)
            self.assertEqual(channel.json_body["user_id"], f"@bob:{name}")
        # A full user ID always works
        channel = self._login(f"@bob:{SECOND}", PRIMARY)
        self.assertEqual(channel.json_body["user_id"], f"@bob:{SECOND}")

    def test_same_localpart_accounts_are_separate(self) -> None:
        """Profiles, filters and delayed events of @bob on each name never mix,
        although stock Synapse keys their tables by localpart."""
        tokens = {}
        for name in (PRIMARY, SECOND):
            tokens[name] = self._register("bob", name).json_body["access_token"]

        for name in (PRIMARY, SECOND):
            channel = self.make_request(
                "PUT",
                f"/_matrix/client/v3/profile/@bob:{name}/displayname",
                {"displayname": f"bob of {name}"},
                access_token=tokens[name],
            )
            self.assertEqual(channel.code, 200, channel.json_body)
        for name in (PRIMARY, SECOND):
            channel = self.make_request(
                "GET", f"/_matrix/client/v3/profile/@bob:{name}/displayname"
            )
            self.assertEqual(channel.json_body["displayname"], f"bob of {name}")

        # Both get filter id 0 without clashing, and each reads back its own
        for name in (PRIMARY, SECOND):
            channel = self.make_request(
                "POST",
                f"/_matrix/client/v3/user/@bob:{name}/filter",
                {"room": {"timeline": {"limit": 1 if name == PRIMARY else 2}}},
                access_token=tokens[name],
            )
            self.assertEqual(channel.code, 200, channel.json_body)
            self.assertEqual(channel.json_body["filter_id"], "0")
        for name, limit in ((PRIMARY, 1), (SECOND, 2)):
            channel = self.make_request(
                "GET",
                f"/_matrix/client/v3/user/@bob:{name}/filter/0",
                access_token=tokens[name],
            )
            self.assertEqual(channel.json_body["room"]["timeline"]["limit"], limit)

    def test_media_uri_carries_uploader_name(self) -> None:
        tok = self._register("bob", SECOND).json_body["access_token"]
        channel = self.make_request(
            "POST",
            "/_matrix/media/v3/upload",
            content=b"hello",
            content_type=b"text/plain",
            access_token=tok,
            shorthand=False,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        content_uri = channel.json_body["content_uri"]
        self.assertTrue(content_uri.startswith(f"mxc://{SECOND}/"), content_uri)

        # Only under the uploader's name, as on a server of its own
        media_id = content_uri.rsplit("/", 1)[1]
        for name, code in ((SECOND, 200), (PRIMARY, 404)):
            channel = self.make_request(
                "GET",
                f"/_matrix/client/v1/media/download/{name}/{media_id}",
                access_token=tok,
                shorthand=False,
            )
            self.assertEqual(channel.code, code, name)
        self.assertEqual(channel.code, 404)
        channel = self.make_request(
            "GET",
            f"/_matrix/client/v1/media/thumbnail/{PRIMARY}/{media_id}?width=32&height=32",
            access_token=tok,
            shorthand=False,
        )
        self.assertEqual(channel.code, 404)

    @unittest.override_config({"additional_server_names_shared_media": True})
    def test_shared_media(self) -> None:
        tok = self._register("bob", SECOND).json_body["access_token"]
        channel = self.make_request(
            "POST",
            "/_matrix/media/v3/upload",
            content=b"hello",
            content_type=b"text/plain",
            access_token=tok,
            shorthand=False,
        )
        media_id = channel.json_body["content_uri"].rsplit("/", 1)[1]
        for name in (SECOND, PRIMARY):
            channel = self.make_request(
                "GET",
                f"/_matrix/client/v1/media/download/{name}/{media_id}",
                access_token=tok,
                shorthand=False,
            )
            self.assertEqual(channel.code, 200, name)

    def _search(self, tok: str, term: str) -> list[str]:
        channel = self.make_request(
            "POST",
            "/_matrix/client/v3/user_directory/search",
            {"search_term": term},
            access_token=tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        return [r["user_id"] for r in channel.json_body["results"]]

    def test_user_directory_is_separate_per_name(self) -> None:
        bob_tok = self._register("bob", SECOND).json_body["access_token"]
        alice_tok = self._register("alice", PRIMARY).json_body["access_token"]
        self._register("bert", SECOND)
        # search_all_users finds local users of one's own name only
        self.assertEqual(self._search(bob_tok, "bert"), [f"@bert:{SECOND}"])
        self.assertEqual(self._search(alice_tok, "b"), [])

        # Sharing a private room makes them findable, like remote users
        room_id = self.helper.create_room_as(
            f"@alice:{PRIMARY}", tok=alice_tok, is_public=False
        )
        self.helper.invite(
            room_id, f"@alice:{PRIMARY}", f"@bob:{SECOND}", tok=alice_tok
        )
        self.helper.join(room_id, f"@bob:{SECOND}", tok=bob_tok)
        self.assertEqual(self._search(alice_tok, "bob"), [f"@bob:{SECOND}"])

    def test_users_of_both_names_chat_locally(self) -> None:
        """The phase 1 milestone: a room with users of two names and no other
        server works, and every event is signed by its sender's name."""
        bob_tok = self._register("bob", SECOND).json_body["access_token"]
        alice_tok = self._register("alice", PRIMARY).json_body["access_token"]
        room_id = self.helper.create_room_as(f"@bob:{SECOND}", tok=bob_tok)
        self.helper.invite(room_id, f"@bob:{SECOND}", f"@alice:{PRIMARY}", tok=bob_tok)
        self.helper.join(room_id, f"@alice:{PRIMARY}", tok=alice_tok)
        self.helper.send(room_id, "hi from second", tok=bob_tok)
        self.helper.send(room_id, "hi from primary", tok=alice_tok)

        store = self.hs.get_datastores().main
        events = self.get_success(
            store.get_events_as_list(
                self.get_success(store.get_latest_event_ids_in_room(room_id))
            )
        )
        self.assertTrue(events)
        all_ids = self.get_success(
            store.db_pool.simple_select_onecol(
                "events", {"room_id": room_id}, "event_id"
            )
        )
        for event in self.get_success(store.get_events_as_list(all_ids)):
            sender_name = get_domain_from_id(event.sender)
            self.assertIn(sender_name, event.signatures, event.type)
            self.assertEqual(len(event.signatures), 1, event.type)

    @unittest.override_config({"max_event_delay_duration": "24h"})
    def test_delayed_events_of_same_localpart_stay_apart(self) -> None:
        """Both @bob accounts schedule a delayed event; each is sent as its own
        user and listed only to its owner."""
        toks = {}
        rooms = {}
        for name in (PRIMARY, SECOND):
            toks[name] = self._register("bob", name).json_body["access_token"]
            rooms[name] = self.helper.create_room_as(f"@bob:{name}", tok=toks[name])
            channel = self.make_request(
                "PUT",
                self.helper.build_delayed_event_request_path(
                    room_id=rooms[name], event_type="m.room.message", txn_id="d"
                ),
                self.helper.build_delayed_event_request_body(
                    delay=Duration(milliseconds=900),
                    content={"msgtype": "m.text", "body": f"later {name}"},
                ),
                toks[name],
            )
            self.assertEqual(channel.code, 200, channel.json_body)
        for name in (PRIMARY, SECOND):
            channel = self.make_request(
                "GET",
                "/_matrix/client/unstable/org.matrix.msc4140/delayed_events",
                access_token=toks[name],
            )
            self.assertEqual(channel.code, 200, channel.json_body)
            delayed = channel.json_body.get("delayed_events") or (
                channel.json_body.get("scheduled", [])
                + channel.json_body.get("finalised", [])
            )
            self.assertEqual(len(delayed), 1, (name, channel.json_body))
        self.reactor.advance(1)
        store = self.hs.get_datastores().main
        for name in (PRIMARY, SECOND):
            ids = self.get_success(
                store.db_pool.simple_select_onecol(
                    "events", {"room_id": rooms[name]}, "event_id"
                )
            )
            sent = [
                e
                for e in self.get_success(store.get_events_as_list(ids))
                if e.content.get("body") == f"later {name}"
            ]
            self.assertEqual(len(sent), 1, name)
            self.assertEqual(sent[0].sender, f"@bob:{name}")

    @unittest.override_config({"max_event_delay_duration": "24h"})
    def test_delayed_event_sent_as_its_own_user(self) -> None:
        """Delayed events are stored by localpart alone; the sender must come back
        on its own name, not the primary."""
        bob_tok = self._register("bob", SECOND).json_body["access_token"]
        room_id = self.helper.create_room_as(f"@bob:{SECOND}", tok=bob_tok)
        channel = self.make_request(
            "PUT",
            self.helper.build_delayed_event_request_path(
                room_id=room_id, event_type="m.room.message", txn_id="d1"
            ),
            self.helper.build_delayed_event_request_body(
                delay=Duration(milliseconds=900),
                content={"msgtype": "m.text", "body": "later"},
            ),
            bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.reactor.advance(1)

        store = self.hs.get_datastores().main
        event_ids = self.get_success(
            store.db_pool.simple_select_onecol(
                "events", {"room_id": room_id}, "event_id"
            )
        )
        events = self.get_success(store.get_events_as_list(event_ids))
        delayed = [e for e in events if e.content.get("body") == "later"]
        self.assertEqual(len(delayed), 1)
        self.assertEqual(delayed[0].sender, f"@bob:{SECOND}")

    def test_appservice_users_on_its_sender_name(self) -> None:
        appservice = ApplicationService(
            "as_token_second",
            id="second-bridge",
            namespaces={"users": [{"regex": r"@bridge_.*", "exclusive": True}]},
            sender=UserID.from_string(f"@bridgebot:{SECOND}"),
        )
        self.hs.get_datastores().main.services_cache.append(appservice)
        channel = self.make_request(
            "POST",
            "/_matrix/client/v3/register",
            {"username": "bridge_kermit", "type": APP_SERVICE_REGISTRATION_TYPE},
            access_token="as_token_second",
            # A bridge usually talks to a local URL; the host does not matter.
            custom_headers=[("Host", "127.0.0.1")],
            shorthand=False,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["user_id"], f"@bridge_kermit:{SECOND}")


class MultiDomainSsoTestCase(unittest.HomeserverTestCase):
    servlets = [login.register_servlets]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        config["public_baseurl"] = "https://test/"
        config["cas_config"] = {
            "enabled": True,
            "server_url": "https://cas.example.com",
        }
        return config

    def _flows(self, host: str) -> list[str]:
        channel = self.make_request(
            "GET",
            "/_matrix/client/v3/login",
            shorthand=False,
            custom_headers=[("Host", host)],
        )
        return [f["type"] for f in channel.json_body["flows"]]

    def test_sso_only_on_primary(self) -> None:
        self.assertIn("m.login.sso", self._flows(PRIMARY))
        self.assertIn("m.login.cas", self._flows(PRIMARY))
        flows = self._flows(SECOND)
        self.assertNotIn("m.login.sso", flows)
        self.assertNotIn("m.login.cas", flows)
        self.assertIn("m.login.password", flows)

        channel = self.make_request(
            "GET",
            "/_matrix/client/v3/login/sso/redirect?redirectUrl=https%3A%2F%2Fapp",
            shorthand=False,
            custom_headers=[("Host", SECOND)],
        )
        self.assertEqual(channel.code, 400, channel.json_body)
        self.assertIn("not available", channel.json_body["error"])


class MultiDomainInboundCopiesTestCase(unittest.HomeserverTestCase):
    """Phase 3 (inbound): a remote sends every event and EDU of a room separately
    to each of our names in it. Each copy must be accepted without a 429 and
    without being mistaken for another transaction, and handled only once."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]
    REMOTE = "remote.example"

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        # These tests advance the clock past the startup self-check, which would
        # make real DNS lookups for our names; not what is tested here.
        async def no_check() -> None:
            pass

        hs.get_multi_domain_handler().check_all = no_check  # type: ignore[method-assign,assignment]
        self.fed_server = hs.get_federation_server()
        self.edus: list[tuple[str, JsonDict]] = []

        async def on_test_edu(origin: str, content: JsonDict) -> None:
            self.edus.append((origin, content))

        registry = hs.get_federation_registry()
        registry.register_edu_handler("org.synaxis.test", on_test_edu)
        registry.register_edu_handler(EduTypes.DIRECT_TO_DEVICE, on_test_edu)

        self.handled_pdus: list[str] = []
        self.pdu_gate: "Deferred[None] | None" = None

        async def handle_received_pdu(origin: str, pdu: EventBase) -> None:
            self.handled_pdus.append(pdu.event_id)
            if self.pdu_gate is not None:
                await make_deferred_yieldable(self.pdu_gate)

        self.fed_server._handle_received_pdu = handle_received_pdu  # type: ignore[method-assign]

        user = self.register_user("alice", "pass")
        tok = self.login("alice", "pass")
        self.room_id = self.helper.create_room_as(user, tok=tok)
        # Any event of the room will do as "a PDU sent to us" (the handling
        # itself is replaced above). Not the create event: in room version 12 it
        # has no room_id.
        member = self.get_success(
            hs.get_storage_controllers().state.get_current_state_event(
                self.room_id, "m.room.member", user
            )
        )
        assert member is not None
        self.event_id = member.event_id
        self.pdu = member.get_pdu_json()

    def _send(
        self,
        destination: str,
        txn_id: str,
        pdus: list[JsonDict] | None = None,
        edus: list[JsonDict] | None = None,
    ) -> "Deferred[tuple[int, JsonDict]]":
        return defer.ensureDeferred(
            self.fed_server.on_incoming_transaction(
                self.REMOTE,
                txn_id,
                destination,
                {
                    "origin": self.REMOTE,
                    "origin_server_ts": self.clock.time_msec(),
                    "pdus": pdus or [],
                    "edus": edus or [],
                },
            )
        )

    def test_concurrent_transactions_to_each_name_are_both_accepted(self) -> None:
        self.pdu_gate = Deferred()
        first = self._send(PRIMARY, "t1", pdus=[self.pdu])
        self.pump()
        self.assertFalse(first.called)  # still processing

        # Same remote, other name of ours, while the first is in flight
        second = self._send(
            SECOND, "t9", edus=[{"edu_type": "org.synaxis.test", "content": {"n": 1}}]
        )
        code, _ = self.get_success(second)
        self.assertEqual(code, 200)

        # Another transaction to the *same* name is still refused, as in stock
        third = self._send(
            PRIMARY, "t2", edus=[{"edu_type": "org.synaxis.test", "content": {"n": 2}}]
        )
        code, _ = self.get_success(third)
        self.assertEqual(code, 429)

        self.pdu_gate.callback(None)
        code, _ = self.get_success(first)
        self.assertEqual(code, 200)

    def test_same_transaction_id_to_each_name_is_not_mistaken_for_a_retry(self) -> None:
        # A remote numbering transactions per destination can reuse an ID.
        for destination, n in ((PRIMARY, 1), (SECOND, 2)):
            code, _ = self.get_success(
                self._send(
                    destination,
                    "1",
                    edus=[{"edu_type": "org.synaxis.test", "content": {"n": n}}],
                )
            )
            self.assertEqual(code, 200)
        self.assertEqual([c["n"] for _, c in self.edus], [1, 2])

        # A real retry (same destination, same ID) is still answered from the
        # stored response without handling anything again.
        self.reactor.advance(60)
        code, _ = self.get_success(
            self._send(
                SECOND,
                "1",
                edus=[{"edu_type": "org.synaxis.test", "content": {"n": 3}}],
            )
        )
        self.assertEqual(code, 200)
        self.assertEqual(len(self.edus), 2)

    def _duplicates_counted(self, type: str) -> float:
        from synapse.federation.federation_server import duplicate_copies_counter

        return duplicate_copies_counter.labels(
            type=type, server_name=self.hs.hostname
        )._value.get()

    def test_pdu_copies_are_handled_once(self) -> None:
        before = self._duplicates_counted("pdu")
        for destination, txn in ((PRIMARY, "a1"), (SECOND, "b1")):
            code, response = self.get_success(
                self._send(destination, txn, pdus=[self.pdu])
            )
            self.assertEqual(code, 200)
            # Every copy is acknowledged as fine
            self.assertEqual(response["pdus"], {self.event_id: {}})
        self.assertEqual(self.handled_pdus, [self.event_id])

        # A copy that comes much later (the sender's queue for one name was
        # backed off) is recognised too.
        self.reactor.advance(10 * 60)
        self.get_success(self._send(SECOND, "b2", pdus=[self.pdu]))
        self.assertEqual(self.handled_pdus, [self.event_id])
        # Both skipped copies are counted (for monitoring)
        self.assertEqual(self._duplicates_counted("pdu") - before, 2)

    def test_pdu_copy_arriving_while_first_is_handled(self) -> None:
        self.pdu_gate = Deferred()
        first = self._send(PRIMARY, "a1", pdus=[self.pdu])
        self.pump()
        code, response = self.get_success(self._send(SECOND, "b1", pdus=[self.pdu]))
        self.assertEqual(code, 200)
        self.assertEqual(response["pdus"], {self.event_id: {}})
        self.pdu_gate.callback(None)
        self.get_success(first)
        self.assertEqual(self.handled_pdus, [self.event_id])

    def test_edu_copies_are_handled_once(self) -> None:
        before = self._duplicates_counted("edu")
        edu = {
            "edu_type": "org.synaxis.test",
            "content": {"user_id": "@x:remote.example"},
        }
        self.get_success(self._send(PRIMARY, "a1", edus=[edu]))
        self.get_success(self._send(SECOND, "b1", edus=[edu]))
        self.assertEqual(len(self.edus), 1)
        self.assertEqual(self._duplicates_counted("edu") - before, 1)

        # Different content is a different EDU
        other = {
            "edu_type": "org.synaxis.test",
            "content": {"user_id": "@y:remote.example"},
        }
        self.get_success(self._send(SECOND, "b2", edus=[other]))
        self.assertEqual(len(self.edus), 2)

        # Identical EDUs repeated later (e.g. typing keep-alives) are handled
        self.reactor.advance(30)
        self.get_success(self._send(PRIMARY, "a2", edus=[edu]))
        self.assertEqual(len(self.edus), 3)

    def test_to_device_is_never_deduplicated(self) -> None:
        edu = {
            "edu_type": EduTypes.DIRECT_TO_DEVICE,
            "content": {
                "sender": "@x:remote.example",
                "type": "m.test",
                "message_id": "m1",
                "messages": {},
            },
        }
        self.get_success(self._send(PRIMARY, "a1", edus=[edu]))
        self.get_success(self._send(SECOND, "b1", edus=[edu]))
        self.assertEqual(len(self.edus), 2)


class SingleDomainInboundIsStockTestCase(unittest.HomeserverTestCase):
    def default_config(self) -> JsonDict:
        # One name, also when the suite runs with SYNAXIS_TEST_ADDITIONAL_NAME
        config = super().default_config()
        config.pop("additional_server_names", None)
        return config

    def test_no_deduplication_without_additional_names(self) -> None:
        fed_server = self.hs.get_federation_server()
        self.assertFalse(fed_server._dedupe_copies)


class MultiDomainOutboundTestCase(unittest.FederatingHomeserverTestCase):
    """Phase 2: outgoing federation acts as the right one of our names."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        self.second_key = _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)
        self.client = hs.get_federation_http_client()

    def _signed_origin(self, headers: list[bytes]) -> str:
        params = dict(
            part.split("=", 1)
            for part in headers[0].decode().removeprefix("X-Matrix ").split(",")
        )
        return params["origin"].strip('"')

    def test_requests_signed_as_acting_name(self) -> None:
        def sign() -> list[bytes]:
            return self.client.build_auth_headers(b"remote.example", b"GET", b"/x")

        self.assertEqual(self._signed_origin(sign()), PRIMARY)
        with federation_origin(SECOND):
            headers = sign()
        self.assertEqual(self._signed_origin(headers), SECOND)
        # ... and the signature verifies with the second name's key
        sig = headers[0].decode().split('sig="')[1].split('"')[0]
        signedjson.sign.verify_signed_json(
            {
                "method": "GET",
                "uri": "/x",
                "origin": SECOND,
                "destination": "remote.example",
                "signatures": {SECOND: {f"ed25519:{self.second_key.version}": sig}},
            },
            SECOND,
            get_verify_key(self.second_key),
        )
        # Never sign as a name that is not ours
        with federation_origin("stranger.example"):
            with self.assertRaises(KeyError):
                sign()

    def test_origin_is_captured_across_awaits(self) -> None:
        async def make_request_later() -> MatrixFederationRequest:
            await self.clock.sleep(Duration(seconds=1))
            return MatrixFederationRequest(
                method="GET", destination="remote.example", path="/x"
            )

        async def outer() -> MatrixFederationRequest:
            with federation_origin(SECOND):
                return await make_request_later()

        d = defer.ensureDeferred(outer())
        self.reactor.advance(2)
        request = self.get_success(d)
        self.assertEqual(request.origin, SECOND)
        self.assertIsNone(current_federation_origin())

    def _make_pdu(self, sender: str) -> EventBase:
        return make_event_from_dict(
            {
                "room_id": "!room:test",
                "type": "m.room.message",
                "sender": sender,
                "content": {"body": sender},
                "origin_server_ts": 1,
                "depth": 1,
                "prev_events": [],
                "auth_events": [],
                "hashes": {"sha256": "x"},
                "signatures": {},
            },
            KNOWN_ROOM_VERSIONS["10"],
        )

    def test_transactions_split_by_origin(self) -> None:
        manager = TransactionManager(self.hs)
        sent: list[tuple[str, str | None, list[str], list[str]]] = []

        async def send_transaction(
            transaction: Transaction, json_data_callback: Callable[[], JsonDict]
        ) -> JsonDict:
            data = json_data_callback()
            sent.append(
                (
                    transaction.origin,
                    current_federation_origin(),
                    [p["sender"] for p in data.get("pdus", [])],
                    [e["edu_type"] for e in data.get("edus", [])],
                )
            )
            return {"pdus": {}}

        manager._transport_layer.send_transaction = send_transaction  # type: ignore[method-assign,assignment]

        a, b = f"@a:{PRIMARY}", f"@b:{SECOND}"
        pdus = [
            self._make_pdu(a),
            self._make_pdu(a),
            self._make_pdu(b),
            self._make_pdu(a),
        ]
        edus = [
            Edu(
                origin=SECOND,
                destination="remote.example",
                edu_type="b.edu",
                content={},
            ),
            Edu(
                origin=PRIMARY,
                destination="remote.example",
                edu_type="a.edu",
                content={},
            ),
        ]
        self.get_success(manager.send_new_transaction("remote.example", pdus, edus))
        # Order of PDUs kept; each origin's EDUs ride with its first batch; each
        # transaction is sent (and signed) as its origin.
        self.assertEqual(
            sent,
            [
                (PRIMARY, PRIMARY, [a, a], ["a.edu"]),
                (SECOND, SECOND, [b], ["b.edu"]),
                (PRIMARY, PRIMARY, [a], []),
            ],
        )

    @unittest.override_config({"additional_server_names_self_check": False})
    def test_transaction_ids_per_origin(self) -> None:
        """Each name numbers its transactions on its own, following the clock,
        so a remote does not see one counter shared between our names."""
        manager = TransactionManager(self.hs)
        ids: list[tuple[str, int]] = []

        async def send_transaction(
            transaction: Transaction, json_data_callback: Callable[[], JsonDict]
        ) -> JsonDict:
            json_data_callback()
            ids.append((transaction.origin, int(transaction.transaction_id)))
            return {"pdus": {}}

        manager._transport_layer.send_transaction = send_transaction  # type: ignore[method-assign,assignment]

        self.reactor.advance(1000)
        now = self.clock.time_msec()
        a, b = f"@a:{PRIMARY}", f"@b:{SECOND}"
        for sender in (a, b, a, b, a):
            self.get_success(
                manager.send_new_transaction(
                    "remote.example", [self._make_pdu(sender)], []
                )
            )
        # Within one millisecond: each name counts up from the clock on its own
        self.assertEqual(
            ids,
            [
                (PRIMARY, now),
                (SECOND, now),
                (PRIMARY, now + 1),
                (SECOND, now + 1),
                (PRIMARY, now + 2),
            ],
        )
        # Later sends follow the clock again
        self.reactor.advance(10)
        self.get_success(
            manager.send_new_transaction("remote.example", [self._make_pdu(b)], [])
        )
        self.assertEqual(ids[-1], (SECOND, now + 10_000))

    def test_remote_senders_event_without_relay_name_goes_as_primary(self) -> None:
        # Events of remote senders we pass on (e.g. their membership in a room we
        # host) mostly have no name recorded to relay them as.
        manager = TransactionManager(self.hs)
        origins: list[str] = []

        async def send_transaction(
            transaction: Transaction, json_data_callback: Callable[[], JsonDict]
        ) -> JsonDict:
            json_data_callback()
            origins.append(transaction.origin)
            return {"pdus": {}}

        manager._transport_layer.send_transaction = send_transaction  # type: ignore[method-assign,assignment]

        pdu = self._make_pdu("@c:remote.example")
        self.assertIsNone(pdu.internal_metadata.get_send_on_behalf_of())
        self.get_success(manager.send_new_transaction("other.example", [pdu], []))
        self.assertEqual(origins, [PRIMARY])

    def test_queue_edus_carry_their_users_name(self) -> None:
        queue = PerDestinationQueue(
            self.hs, TransactionManager(self.hs), "remote.example"
        )
        content = {
            "!r:x": {
                "m.read": {
                    f"@a:{PRIMARY}": {"event_ids": ["$1"]},
                    f"@b:{SECOND}": {"event_ids": ["$2"]},
                }
            }
        }
        split = queue._split_receipts_by_origin(content)
        self.assertEqual(set(split), {PRIMARY, SECOND})
        self.assertEqual(list(split[SECOND]["!r:x"]["m.read"]), [f"@b:{SECOND}"])
        self.assertEqual(queue._origin_for_user(f"@b:{SECOND}"), SECOND)
        self.assertEqual(queue._origin_for_user("@x:remote.example"), PRIMARY)
        self.assertEqual(queue._origin_for_user("not-a-user-id"), PRIMARY)

    def test_make_and_send_join_as_the_joining_users_name(self) -> None:
        fed_client = self.hs.get_federation_client()
        seen: dict[str, str | None] = {}

        async def make_membership_event(
            destination: str,
            room_id: str,
            user_id: str,
            membership: str,
            params: object,
        ) -> JsonDict:
            seen["make"] = current_federation_origin()
            return {
                "room_version": "10",
                "event": {
                    "room_id": room_id,
                    "type": "m.room.member",
                    "state_key": user_id,
                    "sender": user_id,
                    "content": {"membership": "join"},
                    "origin_server_ts": 1,
                    "depth": 2,
                    "prev_events": [],
                    "auth_events": [],
                },
            }

        fed_client.transport_layer.make_membership_event = make_membership_event  # type: ignore[method-assign]
        _, event, _ = self.get_success(
            fed_client.make_membership_event(
                ["remote.example"],
                "!room:remote.example",
                f"@bob:{SECOND}",
                "join",
                {},
                None,
            )
        )
        self.assertEqual(seen["make"], SECOND)
        self.assertIn(SECOND, event.signatures)
        self.assertEqual(len(event.signatures), 1)

        async def send_join_v2(*args: object, **kwargs: object) -> object:
            seen["send"] = current_federation_origin()
            raise SynapseError(400, "stop here")

        fed_client.transport_layer.send_join_v2 = send_join_v2  # type: ignore[method-assign,assignment]
        self.get_failure(
            fed_client.send_join(["remote.example"], event, KNOWN_ROOM_VERSIONS["10"]),
            SynapseError,
        )
        self.assertEqual(seen["send"], SECOND)

    def test_room_requests_as_a_name_in_the_room(self) -> None:
        fed_client = self.hs.get_federation_client()
        seen: list[str | None] = []

        async def get_room_state_ids(
            destination: str, room_id: str, event_id: str
        ) -> JsonDict:
            seen.append(current_federation_origin())
            raise SynapseError(400, "stop here")

        fed_client.transport_layer.get_room_state_ids = get_room_state_ids  # type: ignore[method-assign]

        bob = self.register_user("bob", "pass")
        bob_room = self.helper.create_room_as(bob, tok=self.login("bob", "pass"))
        # bob is on the primary here; make one room where only the second name is
        alice_id = f"@alice:{SECOND}"
        self.get_success(
            self.hs.get_registration_handler().register_user(
                localpart="alice", password_hash=None, server_name=SECOND
            )
        )
        alice_tok = self.get_success(
            self.hs.get_auth_handler().create_access_token_for_user_id(
                alice_id, device_id=None, valid_until_ms=None
            )
        )
        alice_room = self.helper.create_room_as(alice_id, tok=alice_tok)

        for room_id in (bob_room, alice_room):
            self.get_failure(
                fed_client.get_room_state_ids("remote.example", room_id, "$e"),
                SynapseError,
            )
        self.assertEqual(seen, [None, SECOND])

    def test_room_ids_and_aliases_on_creators_name(self) -> None:
        alice_id = f"@alice:{SECOND}"
        self.get_success(
            self.hs.get_registration_handler().register_user(
                localpart="alice", password_hash=None, server_name=SECOND
            )
        )
        tok = self.get_success(
            self.hs.get_auth_handler().create_access_token_for_user_id(
                alice_id, device_id=None, valid_until_ms=None
            )
        )
        room_id = self.helper.create_room_as(
            alice_id,
            tok=tok,
            room_version="10",
            extra_content={"room_alias_name": "hangout"},
        )
        self.assertTrue(room_id.endswith(f":{SECOND}"), room_id)
        mapping = self.get_success(
            self.hs.get_datastores().main.get_association_from_room_alias(
                RoomAlias.from_string(f"#hangout:{SECOND}")
            )
        )
        assert mapping is not None
        self.assertEqual(mapping.room_id, room_id)

    def test_invite_countersigned_by_invitees_name(self) -> None:
        self.get_success(
            self.hs.get_registration_handler().register_user(
                localpart="bob2", password_hash=None, server_name=SECOND
            )
        )
        room_version = KNOWN_ROOM_VERSIONS["10"]
        event_dict = self.add_hashes_and_signatures_from_other_server(
            {
                "room_id": f"!room:{self.OTHER_SERVER_NAME}",
                "type": "m.room.member",
                "sender": f"@inviter:{self.OTHER_SERVER_NAME}",
                "state_key": f"@bob2:{SECOND}",
                "content": {"membership": "invite"},
                "origin_server_ts": self.clock.time_msec(),
                "depth": 10,
                "prev_events": [],
                "auth_events": [],
                "origin": self.OTHER_SERVER_NAME,
            },
            room_version,
        )
        event = make_event_from_dict(event_dict, room_version)
        signed = self.get_success(
            self.hs.get_federation_handler().on_invite_request(
                origin=self.OTHER_SERVER_NAME, event=event, room_version=room_version
            )
        )
        self.assertIn(SECOND, signed.signatures)
        self.assertNotIn(PRIMARY, signed.signatures)
        signedjson.sign.verify_signed_json(
            prune_event(signed).get_pdu_json(), SECOND, get_verify_key(self.second_key)
        )


class MultiDomainRoomsAndRemainderTestCase(unittest.HomeserverTestCase):
    """Phase 3 (rest) and the places that used to assume the primary."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        register.register_servlets,
        room.register_servlets,
        profile.register_servlets,
        openid.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        self.second_key = _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {
                "server_name": SECOND,
                "signing_key_path": key_path,
                "public_baseurl": "https://matrix.second.example/",
            }
        ]
        config["public_baseurl"] = "https://test/"
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        async def no_check() -> None:
            pass

        hs.get_multi_domain_handler().check_all = no_check  # type: ignore[method-assign,assignment]
        self.store = hs.get_datastores().main
        self.alice = self.register_user("alice", "pass")  # primary
        self.alice_tok = self.login("alice", "pass")
        self.bob = self._register_second("bob")
        self.bob_tok = self.login(self.bob, "pass")

    def _register_second(self, localpart: str) -> str:
        return self.get_success(
            self.hs.get_registration_handler().register_user(
                localpart=localpart,
                password_hash=self.get_success(self.hs.get_auth_handler().hash("pass")),
                server_name=SECOND,
            )
        )

    def _room_with_both(self) -> str:
        room_id = self.helper.create_room_as(self.alice, tok=self.alice_tok)
        self.helper.invite(room_id, self.alice, self.bob, tok=self.alice_tok)
        self.helper.join(room_id, self.bob, tok=self.bob_tok)
        return room_id

    def test_purge_keeps_events_of_every_local_name(self) -> None:
        room_id = self._room_with_both()
        self.helper.send(room_id, "from alice", tok=self.alice_tok)
        self.helper.send(room_id, "from bob", tok=self.bob_tok)
        last = self.helper.send(room_id, "last", tok=self.alice_tok)
        token = self.get_success(
            self.store.get_topological_token_for_event(last["event_id"])
        )
        token_str = self.get_success(token.to_string(self.store))
        self.get_success(
            self.hs.get_storage_controllers().purge_events.purge_history(
                room_id, token_str, delete_local_events=False
            )
        )
        bodies = {
            e.content.get("body")
            for e in self.get_success(
                self.store.get_events_as_list(
                    self.get_success(
                        self.store.db_pool.simple_select_onecol(
                            "events", {"room_id": room_id}, "event_id"
                        )
                    )
                )
            )
        }
        # Before Synaxis, the second name's events counted as remote and were
        # deleted by a purge that was told to keep local events.
        self.assertIn("from bob", bodies)
        self.assertIn("from alice", bodies)

    def test_media_retention_keeps_avatars_of_every_name(self) -> None:
        now = self.clock.time_msec()
        for media_id, user in (("aliceavatar", self.alice), ("bobavatar", self.bob)):
            self.get_success(
                self.store.store_local_media(
                    media_id=media_id,
                    media_type="image/png",
                    time_now_ms=now,
                    upload_name=None,
                    media_length=100,
                    user_id=UserID.from_string(user),
                )
            )
        for user, tok, url in (
            (self.alice, self.alice_tok, f"mxc://{PRIMARY}/aliceavatar"),
            (self.bob, self.bob_tok, f"mxc://{SECOND}/bobavatar"),
        ):
            channel = self.make_request(
                "PUT",
                f"/_matrix/client/v3/profile/{user}/avatar_url",
                {"avatar_url": url},
                access_token=tok,
            )
            self.assertEqual(channel.code, 200, channel.json_body)
        self.reactor.advance(10)
        old = self.get_success(
            self.store.get_local_media_ids(
                before_ts=self.clock.time_msec(),
                size_gt=0,
                keep_profiles=True,
                include_quarantined_media=True,
                include_protected_media=True,
            )
        )
        self.assertNotIn("aliceavatar", old)
        self.assertNotIn("bobavatar", old)

    def test_events_refused_when_acl_denies_senders_name(self) -> None:
        room_id = self._room_with_both()
        # alice (primary) bans the second name from the room
        self.helper.send_state(
            room_id,
            "m.room.server_acl",
            {"allow": ["*"], "deny": [SECOND]},
            tok=self.alice_tok,
        )
        channel = self.make_request(
            "PUT",
            f"/_matrix/client/v3/rooms/{room_id}/send/m.room.message/t1",
            {"msgtype": "m.text", "body": "nope"},
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 403, channel.json_body)
        self.assertIn("server ACL", channel.json_body["error"])
        # The primary's users carry on, and bob can still leave
        self.helper.send(room_id, "fine", tok=self.alice_tok)
        self.helper.leave(room_id, self.bob, tok=self.bob_tok)

    def test_acl_may_not_deny_its_senders_own_name(self) -> None:
        room_id = self._room_with_both()
        self.helper.send_state(
            room_id,
            "m.room.power_levels",
            {"users": {self.bob: 100}},
            tok=self.alice_tok,
        )
        channel = self.make_request(
            "PUT",
            f"/_matrix/client/v3/rooms/{room_id}/state/m.room.server_acl/",
            {"allow": ["*"], "deny": [SECOND]},
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 400, channel.json_body)

    def test_restricted_join_cosigned_by_authorising_name(self) -> None:
        # A restricted room (v10) on the primary, allowing members of a space.
        space_id = self.helper.create_room_as(self.alice, tok=self.alice_tok)
        room_id = self.helper.create_room_as(
            self.alice,
            tok=self.alice_tok,
            room_version="10",
            extra_content={
                "initial_state": [
                    {
                        "type": "m.room.join_rules",
                        "state_key": "",
                        "content": {
                            "join_rule": "restricted",
                            "allow": [
                                {"type": "m.room_membership", "room_id": space_id}
                            ],
                        },
                    }
                ]
            },
        )
        self.helper.invite(space_id, self.alice, self.bob, tok=self.alice_tok)
        self.helper.join(space_id, self.bob, tok=self.bob_tok)
        # bob (second name) joins; the only user who can authorise is alice
        self.helper.join(room_id, self.bob, tok=self.bob_tok)
        member = self.get_success(
            self.hs.get_storage_controllers().state.get_current_state_event(
                room_id, "m.room.member", self.bob
            )
        )
        assert member is not None
        self.assertEqual(member.content["join_authorised_via_users_server"], self.alice)
        # Signed by the joiner's name and co-signed by the authoriser's name, as
        # remote servers require.
        self.assertIn(SECOND, member.signatures)
        self.assertIn(PRIMARY, member.signatures)

    def test_queries_sent_as_a_name_sharing_a_room(self) -> None:
        handler = self.hs.get_multi_domain_handler()
        carol = "@carol:remote.example"
        # No shared room: the primary (None)
        self.assertIsNone(self.get_success(handler.server_name_for_user(carol)))
        # Pretend carol shares a room only with the second name
        room_id = self.helper.create_room_as(self.bob, tok=self.bob_tok)

        async def rooms_for(user_id: str) -> frozenset[str]:
            return frozenset([room_id])

        self.store.get_rooms_for_user = rooms_for  # type: ignore[assignment]
        self.assertEqual(self.get_success(handler.server_name_for_user(carol)), SECOND)

        fed_client = self.hs.get_federation_client()
        seen: list[str | None] = []

        async def make_query(*args: object, **kwargs: object) -> JsonDict:
            seen.append(current_federation_origin())
            return {}

        fed_client.transport_layer.make_query = make_query  # type: ignore[method-assign]
        self.get_success(
            fed_client.make_query(
                "remote.example", "profile", {"user_id": carol, "field": "displayname"}
            )
        )
        self.assertEqual(seen, [SECOND])

    def test_openid_token_names_users_own_server(self) -> None:
        channel = self.make_request(
            "POST",
            f"/_matrix/client/v3/user/{self.bob}/openid/request_token",
            {},
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["matrix_server_name"], SECOND)

    def test_startup_check_accepts_users_of_any_name(self) -> None:
        from synapse.storage.databases.main import check_database_before_upgrade

        class Cursor:
            def execute(self, sql: str) -> None:
                pass

            def fetchall(self) -> list[tuple[str]]:
                return [(f"@someone:{SECOND}",)]

        check_database_before_upgrade(
            Cursor(),  # type: ignore[arg-type]
            self.store.database_engine,
            self.hs.config,
        )

    def test_notification_mail_from_recipients_name(self) -> None:
        mailer = Mailer(
            hs=self.hs,
            app_name="Matrix",
            template_html=Mock(render=Mock(return_value="")),
            template_text=Mock(render=Mock(return_value="")),
        )
        link = mailer._make_unsubscribe_link(self.bob, "app", "bob@example.com")
        self.assertTrue(
            link.startswith("https://matrix.second.example/_synapse/client/"), link
        )
        link = mailer._make_unsubscribe_link(self.alice, "app", "a@example.com")
        self.assertTrue(link.startswith("https://test/_synapse/client/"), link)

    def test_primary_denied_by_acl(self) -> None:
        """If a room's ACL denies the primary, users of the other names carry on,
        and room requests over federation are made as a name that is allowed."""
        room_id = self._room_with_both()
        self.helper.send_state(
            room_id,
            "m.room.power_levels",
            {"users": {self.bob: 100}},
            tok=self.alice_tok,
        )
        handler = self.hs.get_multi_domain_handler()
        self.assertIsNone(self.get_success(handler.server_name_for_room(room_id)))

        # bob (second name) bans the primary
        self.helper.send_state(
            room_id,
            "m.room.server_acl",
            {"allow": ["*"], "deny": [PRIMARY]},
            tok=self.bob_tok,
        )
        self.assertEqual(
            self.get_success(handler.server_name_for_room(room_id)), SECOND
        )
        self.helper.send(room_id, "bob carries on", tok=self.bob_tok)
        channel = self.make_request(
            "PUT",
            f"/_matrix/client/v3/rooms/{room_id}/send/m.room.message/t2",
            {"msgtype": "m.text", "body": "nope"},
            access_token=self.alice_tok,
        )
        self.assertEqual(channel.code, 403, channel.json_body)
        # alice can still read what arrives, and leave
        channel = self.make_request(
            "GET",
            f"/_matrix/client/v3/rooms/{room_id}/messages?dir=b&limit=5",
            access_token=self.alice_tok,
        )
        self.assertIn(
            "bob carries on",
            [e["content"].get("body") for e in channel.json_body["chunk"]],
        )
        self.helper.leave(room_id, self.alice, tok=self.alice_tok)


class MultiDomainPortInNameAclTestCase(unittest.HomeserverTestCase):
    """ACLs match server names without their port, as federation does."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": "second.example:8448", "signing_key_path": key_path}
        ]
        return config

    def test_acl_on_host_denies_name_with_port(self) -> None:
        alice = self.register_user("alice", "pass")
        alice_tok = self.login("alice", "pass")
        bob = self.get_success(
            self.hs.get_registration_handler().register_user(
                localpart="bob",
                password_hash=self.get_success(self.hs.get_auth_handler().hash("pass")),
                server_name="second.example:8448",
            )
        )
        bob_tok = self.login(bob, "pass")
        room_id = self.helper.create_room_as(alice, tok=alice_tok)
        self.helper.invite(room_id, alice, bob, tok=alice_tok)
        self.helper.join(room_id, bob, tok=bob_tok)
        self.helper.send_state(
            room_id,
            "m.room.server_acl",
            {"allow": ["*"], "deny": [SECOND]},
            tok=alice_tok,
        )
        channel = self.make_request(
            "PUT",
            f"/_matrix/client/v3/rooms/{room_id}/send/m.room.message/t1",
            {"msgtype": "m.text", "body": "nope"},
            access_token=bob_tok,
        )
        self.assertEqual(channel.code, 403, channel.json_body)

    def test_acl_may_not_deny_host_of_senders_name_with_port(self) -> None:
        """Denying the host of the sender's own name is refused, port or not."""
        bob = self.get_success(
            self.hs.get_registration_handler().register_user(
                localpart="bob",
                password_hash=self.get_success(self.hs.get_auth_handler().hash("pass")),
                server_name="second.example:8448",
            )
        )
        bob_tok = self.login(bob, "pass")
        room_id = self.helper.create_room_as(bob, tok=bob_tok)
        channel = self.make_request(
            "PUT",
            f"/_matrix/client/v3/rooms/{room_id}/state/m.room.server_acl",
            {"allow": ["*"], "deny": ["second.example"]},
            access_token=bob_tok,
        )
        self.assertEqual(channel.code, 400, channel.json_body)


class IpLiteralServerNameAclTestCase(unittest.HomeserverTestCase):
    """A server named by an IP address and port may set an ACL that refuses IP
    literals, as in stock Synapse (sytest runs as 127.0.0.1:8800)."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["server_name"] = "127.0.0.1:8800"
        config.pop("additional_server_names", None)
        return config

    def test_acl_without_ip_literals_allowed(self) -> None:
        alice = self.register_user("alice", "pass")
        alice_tok = self.login("alice", "pass")
        room_id = self.helper.create_room_as(alice, tok=alice_tok)
        self.helper.send_state(
            room_id,
            "m.room.server_acl",
            {"allow": ["*"], "deny": ["evil.example"], "allow_ip_literals": False},
            tok=alice_tok,
        )
        self.helper.send_state(
            room_id,
            "m.room.server_acl",
            {"allow": ["*"], "deny": ["127.0.0.1"], "allow_ip_literals": True},
            tok=alice_tok,
        )


class MultiDomainRetireTestCase(unittest.HomeserverTestCase):
    """Phase 4: taking an additional server name out of use."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["additional_server_names"] = [
            {
                "server_name": SECOND,
                "signing_key": "ed25519 a_2nd BgNTXUAhiq7q+qaTrWBIA1zHPj16/ED58/KCzdph4U4",
            }
        ]
        config["additional_server_names_self_check"] = False
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.admin = self.register_user("admin", "pass", admin=True)
        self.admin_tok = self.login("admin", "pass")
        self.bob = self.get_success(
            hs.get_registration_handler().register_user(
                localpart="bob",
                password_hash=self.get_success(hs.get_auth_handler().hash("pass")),
                server_name=SECOND,
            )
        )
        self.bob_tok = self.login(self.bob, "pass")
        # Another @bob on the primary, which retiring the second name must not touch
        self.primary_bob = self.register_user("bob", "pass")
        self.room_id = self.helper.create_room_as(self.admin, tok=self.admin_tok)
        self.helper.invite(self.room_id, self.admin, self.bob, tok=self.admin_tok)
        self.helper.join(self.room_id, self.bob, tok=self.bob_tok)

    def _retire(self, **body: object) -> FakeChannel:
        return self.make_request(
            "POST",
            "/_synapse/admin/v1/multi_domain/retire",
            {"server_name": SECOND, **body},
            access_token=self.admin_tok,
        )

    def test_refuses_primary_and_unknown_names(self) -> None:
        for name in (PRIMARY, "elsewhere.example"):
            channel = self._retire(server_name=name)
            self.assertEqual(channel.code, 400, channel.json_body)

    def test_retire_flow(self) -> None:
        # Dry run: reports and changes nothing
        channel = self._retire()
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["users"], [self.bob])
        self.assertEqual(
            channel.json_body["rooms_still_joined"],
            [{"user_id": self.bob, "room_id": self.room_id}],
        )
        self.assertFalse(
            self.get_success(self.store.get_user_deactivated_status(self.bob))
        )

        # Deleting accounts right away is refused: bob is still in a room
        channel = self._retire(dry_run=False, delete_accounts=True)
        self.assertEqual(channel.code, 409, channel.json_body)
        self.assertTrue(
            self.get_success(self.store.get_user_deactivated_status(self.bob))
        )

        # Let the background parting finish
        self.reactor.advance(10)
        channel = self._retire()
        self.assertEqual(channel.json_body["rooms_still_joined"], [])
        self.assertEqual(channel.json_body["users_still_leaving_rooms"], [])

        channel = self._retire(dry_run=False, delete_accounts=True)
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["deleted_rows"]["users.name"], 1)
        self.assertIsNone(self.get_success(self.store.get_user_by_id(self.bob)))
        # The primary's users are untouched, the primary's @bob included, and
        # bob's history stays
        self.assertIsNotNone(self.get_success(self.store.get_user_by_id(self.admin)))
        self.assertIsNotNone(
            self.get_success(self.store.get_user_by_id(self.primary_bob))
        )
        profile = self.get_success(
            self.store.get_profileinfo(UserID.from_string(self.primary_bob))
        )
        self.assertEqual(profile.display_name, "bob")
        members = self.get_success(
            self.hs.get_storage_controllers().state.get_current_state_event(
                self.room_id, "m.room.member", self.bob
            )
        )
        assert members is not None
        self.assertEqual(members.membership, "leave")
        self.assertEqual(self._retire().json_body["users"], [])


class MultiDomainRegistrationOptionsTestCase(unittest.HomeserverTestCase):
    """Registration closed on the primary, open with a token on another name."""

    servlets = [register.register_servlets]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["enable_registration"] = False
        config["additional_server_names"] = [
            {
                "server_name": SECOND,
                "signing_key_path": key_path,
                "registration": {
                    "enable_registration": True,
                    "registration_requires_token": True,
                },
            }
        ]
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.get_success(
            hs.get_datastores().main.create_registration_token("abcd", 1, None)
        )

    def _request(
        self, method: str, path: str, host: str, body: JsonDict | None = None
    ) -> FakeChannel:
        return self.make_request(
            method,
            path,
            body if body is not None else b"",
            shorthand=False,
            custom_headers=[("Host", host)],
        )

    def _register(self, host: str, auth: JsonDict | None = None) -> FakeChannel:
        body: JsonDict = {"username": "kim", "password": "pass-123-xyz"}
        if auth is not None:
            body["auth"] = auth
        return self._request("POST", "/_matrix/client/v3/register", host, body)

    def test_closed_on_the_primary(self) -> None:
        channel = self._register(PRIMARY, {"type": "m.login.dummy"})
        self.assertEqual(channel.code, 403, channel.json_body)
        for path in (
            "/_matrix/client/v3/register/available?username=kim",
            "/_matrix/client/v1/register/m.login.registration_token/validity?token=abcd",
        ):
            channel = self._request("GET", path, PRIMARY)
            self.assertEqual(channel.code, 403, (path, channel.json_body))

    def test_token_on_the_second_name(self) -> None:
        channel = self._request(
            "GET",
            "/_matrix/client/v1/register/m.login.registration_token/validity?token=abcd",
            SECOND,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertTrue(channel.json_body["valid"])

        # Without a token: every flow asks for one
        channel = self._register(SECOND)
        self.assertEqual(channel.code, 401, channel.json_body)
        for flow in channel.json_body["flows"]:
            self.assertEqual(flow["stages"][0], "m.login.registration_token")
        session = channel.json_body["session"]

        # The dummy stage alone is not enough
        channel = self._register(SECOND, {"type": "m.login.dummy", "session": session})
        self.assertEqual(channel.code, 401, channel.json_body)

        channel = self._register(
            SECOND,
            {"type": "m.login.registration_token", "token": "abcd", "session": session},
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["user_id"], f"@kim:{SECOND}")

        # The token allowed one use
        channel = self._request(
            "GET",
            "/_matrix/client/v1/register/m.login.registration_token/validity?token=abcd",
            SECOND,
        )
        self.assertFalse(channel.json_body["valid"])


class MultiDomainAdminUserSearchTestCase(unittest.HomeserverTestCase):
    """The admin users list finds users by their whole ID when the search
    contains "@" or ":"."""

    servlets = [admin.register_servlets, login.register_servlets]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.admin = self.register_user("admin", "pass", admin=True)
        self.token = self.login("admin", "pass")
        handler = hs.get_registration_handler()
        for localpart, server_name in [
            ("q", PRIMARY),
            ("q", SECOND),
            ("q_test", PRIMARY),
            ("qxtest", SECOND),
            ("other", SECOND),
        ]:
            self.get_success(
                handler.register_user(localpart=localpart, server_name=server_name)
            )

    def _search(self, name: str) -> list[str]:
        channel = self.make_request(
            "GET",
            "/_synapse/admin/v2/users?" + urllib.parse.urlencode({"name": name}),
            access_token=self.token,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        return sorted(u["name"] for u in channel.json_body["users"])

    def test_search(self) -> None:
        self.assertEqual(self._search(f"@q:{SECOND}"), [f"@q:{SECOND}"])
        self.assertEqual(
            self._search(f":{SECOND}"),
            [f"@other:{SECOND}", f"@q:{SECOND}", f"@qxtest:{SECOND}"],
        )
        # `_` is matched literally, not as a wildcard
        self.assertEqual(self._search("@q_t"), [f"@q_test:{PRIMARY}"])
        # Without "@" or ":", the stock localpart and display name search
        self.assertEqual(
            self._search("q"),
            sorted(
                [
                    f"@q:{PRIMARY}",
                    f"@q:{SECOND}",
                    f"@q_test:{PRIMARY}",
                    f"@qxtest:{SECOND}",
                ]
            ),
        )
        self.assertEqual(self._search(SECOND.split(".")[0]), [])


class MultiDomainEmailTestCase(unittest.HomeserverTestCase):
    """An additional name may send mail through an SMTP account of its own."""

    servlets = [register.register_servlets]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        pass_path = self.mktemp()
        with open(pass_path, "w") as f:
            f.write("second-pass\n")
        config["public_baseurl"] = "https://test/"
        config["email"] = {
            "smtp_host": "smtp.primary.example",
            "smtp_port": 465,
            "smtp_user": "primary",
            "smtp_pass": "primary-pass",
            "force_tls": True,
            "notif_from": "%(app)s <noreply@primary.example>",
            "app_name": "Primary",
        }
        config["additional_server_names"] = [
            {
                "server_name": SECOND,
                "signing_key_path": key_path,
                "email": {
                    "smtp_host": "smtp.second.example",
                    "smtp_user": "second",
                    "smtp_pass_path": pass_path,
                    "notif_from": "%(app)s <noreply@second.example>",
                    "app_name": "Second",
                },
            }
        ]
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.sendmail = AsyncMock()
        hs.get_send_email_handler()._sendmail = self.sendmail

    def _sent(self) -> tuple[tuple, dict]:
        self.assertEqual(self.sendmail.call_count, 1)
        args, kwargs = self.sendmail.call_args
        self.sendmail.reset_mock()
        return args, kwargs

    def test_smtp_account_per_name(self) -> None:
        handler = self.hs.get_send_email_handler()
        for server_name, host, user, password, sender in [
            (None, "smtp.primary.example", b"primary", b"primary-pass", "primary"),
            (PRIMARY, "smtp.primary.example", b"primary", b"primary-pass", "primary"),
            (SECOND, "smtp.second.example", b"second", b"second-pass", "second"),
        ]:
            self.get_success(
                handler.send_email(
                    "user@example.com",
                    "subject",
                    "App",
                    "<p>hi</p>",
                    "hi",
                    server_name=server_name,
                )
            )
            args, kwargs = self._sent()
            self.assertEqual(args[1:4], (host, 465, f"noreply@{sender}.example"))
            self.assertEqual(kwargs["username"], user)
            self.assertEqual(kwargs["password"], password)
            # Options the name does not set come from the top-level section
            self.assertTrue(kwargs["force_tls"])
            self.assertIn(f"From: App <noreply@{sender}.example>", args[5].decode())

    def test_registration_mail_from_the_requested_name(self) -> None:
        for host, sender, app in [
            (PRIMARY, "primary", "Primary"),
            (SECOND, "second", "Second"),
        ]:
            channel = self.make_request(
                "POST",
                "/_matrix/client/v3/register/email/requestToken",
                {
                    "client_secret": "secret",
                    "email": f"kim@{sender}.example",
                    "send_attempt": 1,
                },
                shorthand=False,
                custom_headers=[("Host", host)],
            )
            self.assertEqual(channel.code, 200, channel.json_body)
            args, kwargs = self._sent()
            message = args[5].decode()
            self.assertEqual(args[1], f"smtp.{sender}.example")
            self.assertIn(f"From: {app} <noreply@{sender}.example>", message)

    def test_notification_app_name_per_name(self) -> None:
        factory = PusherFactory(self.hs)
        for user_id, app in [
            (f"@kim:{SECOND}", "Second"),
            (f"@kim:{PRIMARY}", "Primary"),
        ]:
            config = Mock(user_name=user_id, data={})
            self.assertEqual(factory._app_name_from_pusherdict(config), app)
        # A brand the client asked for wins
        config = Mock(user_name=f"@kim:{SECOND}", data={"brand": "Brand"})
        self.assertEqual(factory._app_name_from_pusherdict(config), "Brand")

    def test_options_are_checked(self) -> None:
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        for email_options in [
            {"smtp_host": 1},
            {"smtp_port": "465"},
            {"smtp_port": True},
            {"smtp_hots": "x"},
            {"smtp_pass": "a", "smtp_pass_path": "/nonexistent"},
            {"smtp_pass_path": "/nonexistent"},
            {"notif_from": "not an address"},
            ["smtp_host"],
        ]:
            config_dict = default_config(server_name=PRIMARY)
            config_dict["additional_server_names"] = [
                {
                    "server_name": SECOND,
                    "signing_key_path": key_path,
                    "email": email_options,
                }
            ]
            with self.assertRaises(ConfigError, msg=repr(email_options)):
                HomeServerConfig().parse_config_dict(config_dict, "", "")

    def test_single_name_is_stock(self) -> None:
        """Without overrides nothing changes: the top-level section is used."""
        config_dict = default_config(server_name=PRIMARY)
        config_dict.pop("additional_server_names", None)
        config = HomeServerConfig()
        config.parse_config_dict(config_dict, "", "")
        self.assertEqual(config.multi_domain.email_overrides, {})


class MultiDomainLocalAliasesTestCase(unittest.HomeserverTestCase):
    """A room's local addresses list only the requester's own name's aliases,
    unless `additional_server_names_list_all_local_aliases` is set; users
    create and delete aliases on their own name only."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        directory.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        handler = hs.get_registration_handler()
        auth = hs.get_auth_handler()
        self.toks: dict[str, str] = {}
        for name in (PRIMARY, SECOND):
            user_id = self.get_success(
                handler.register_user(localpart="alice", server_name=name)
            )
            self.toks[name] = self.get_success(
                auth.create_access_token_for_user_id(
                    user_id, device_id=None, valid_until_ms=None
                )
            )
        self.room_id = self.helper.create_room_as(
            f"@alice:{PRIMARY}", tok=self.toks[PRIMARY]
        )
        self.helper.join(self.room_id, f"@alice:{SECOND}", tok=self.toks[SECOND])
        store = hs.get_datastores().main
        for name in (PRIMARY, SECOND):
            self.get_success(
                store.create_room_alias_association(
                    RoomAlias("hall", name), self.room_id, [name]
                )
            )

    def _aliases(self, name: str) -> list[str]:
        channel = self.make_request(
            "GET",
            f"/_matrix/client/v3/rooms/{self.room_id}/aliases",
            access_token=self.toks[name],
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        return sorted(channel.json_body["aliases"])

    def test_own_name_only(self) -> None:
        self.assertEqual(self._aliases(PRIMARY), [f"#hall:{PRIMARY}"])
        self.assertEqual(self._aliases(SECOND), [f"#hall:{SECOND}"])

    def _put_alias(self, name: str, alias: str, tok: str | None = None) -> int:
        channel = self.make_request(
            "PUT",
            f"/_matrix/client/v3/directory/room/{urllib.parse.quote(alias)}",
            {"room_id": self.room_id},
            access_token=tok or self.toks[name],
        )
        return channel.code

    def test_aliases_on_own_name_only(self) -> None:
        # Creating or deleting an alias on another name is refused as non-local
        self.assertEqual(self._put_alias(SECOND, f"#x:{PRIMARY}"), 400)
        self.assertEqual(self._put_alias(SECOND, f"#x:{SECOND}"), 200)
        alias = urllib.parse.quote(f"#hall:{PRIMARY}")
        channel = self.make_request(
            "DELETE",
            f"/_matrix/client/v3/directory/room/{alias}",
            access_token=self.toks[SECOND],
        )
        self.assertEqual(channel.code, 400, channel.json_body)
        # Server admins manage every name
        self.register_user("admin", "pass", admin=True)
        admin_tok = self.login("admin", "pass")
        self.assertEqual(self._put_alias(PRIMARY, f"#y:{SECOND}", admin_tok), 200)

    def test_alias_lookup_lists_asking_name_first(self) -> None:
        for name in (PRIMARY, SECOND):
            alias = urllib.parse.quote(f"#hall:{PRIMARY}")
            channel = self.make_request(
                "GET",
                f"/_matrix/client/v3/directory/room/{alias}",
                shorthand=False,
                custom_headers=[("Host", name)],
            )
            self.assertEqual(channel.code, 200, channel.json_body)
            self.assertEqual(channel.json_body["servers"][0], name)

    @unittest.override_config({"additional_server_names_aliases_on_any_name": True})
    def test_aliases_on_any_name_setting(self) -> None:
        self.assertEqual(self._put_alias(SECOND, f"#x:{PRIMARY}"), 200)

    @unittest.override_config({"additional_server_names_list_all_local_aliases": True})
    def test_list_all(self) -> None:
        expected = sorted([f"#hall:{PRIMARY}", f"#hall:{SECOND}"])
        self.assertEqual(self._aliases(PRIMARY), expected)
        self.assertEqual(self._aliases(SECOND), expected)


class MultiDomainRoomDirectoryTestCase(unittest.HomeserverTestCase):
    """Each name has its own public room directory, unless
    `additional_server_names_shared_room_directory` is set. A room belongs to
    the name of its canonical alias, else of its creator."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        directory.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        config["allow_public_rooms_without_auth"] = True
        config["room_list_publication_rules"] = [{"action": "allow"}]
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        handler = hs.get_registration_handler()
        auth = hs.get_auth_handler()
        self.toks: dict[str, str] = {}
        for name in (PRIMARY, SECOND):
            user_id = self.get_success(
                handler.register_user(localpart="alice", server_name=name)
            )
            self.toks[name] = self.get_success(
                auth.create_access_token_for_user_id(
                    user_id, device_id=None, valid_until_ms=None
                )
            )

        def create(creator: str, alias: str | None) -> str:
            room_id = self.helper.create_room_as(
                f"@alice:{creator}", is_public=True, tok=self.toks[creator]
            )
            if alias is not None:
                self.get_success(
                    hs.get_datastores().main.create_room_alias_association(
                        RoomAlias.from_string(alias), room_id, [creator]
                    )
                )
                self.helper.send_state(
                    room_id,
                    "m.room.canonical_alias",
                    {"alias": alias},
                    tok=self.toks[creator],
                )
            return room_id

        # Canonical alias on the creator's name
        self.on_primary = create(PRIMARY, f"#a:{PRIMARY}")
        # Canonical alias on the other name than the creator's
        self.alias_on_second = create(PRIMARY, f"#c:{SECOND}")
        # No canonical alias: the creator's name
        self.creator_on_second = create(SECOND, None)
        # Neither on one of our names: the primary
        self.remote = create(SECOND, None)
        self.get_success(
            hs.get_datastores().main.db_pool.simple_update_one(
                "rooms",
                {"room_id": self.remote},
                {"creator": "@bob:remote.example"},
            )
        )

    def _list(
        self,
        tok: str | None = None,
        server: str | None = None,
        host: str | None = None,
        method: str = "GET",
    ) -> list[str]:
        path = "/_matrix/client/v3/publicRooms"
        if server is not None:
            path += "?server=" + server
        channel = self.make_request(
            method,
            path,
            {} if method == "POST" else b"",
            access_token=tok,
            custom_headers=[("Host", host)] if host else (),
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        rooms = sorted(r["room_id"] for r in channel.json_body["chunk"])
        self.assertEqual(channel.json_body["total_room_count_estimate"], len(rooms))
        return rooms

    def test_directory_per_name(self) -> None:
        primary = sorted([self.on_primary, self.remote])
        second = sorted([self.alias_on_second, self.creator_on_second])
        for method in ("GET", "POST"):
            self.assertEqual(self._list(self.toks[PRIMARY], method=method), primary)
            self.assertEqual(self._list(self.toks[SECOND], method=method), second)
        # Asking for a name lists that name's directory
        self.assertEqual(self._list(self.toks[PRIMARY], server=SECOND), second)
        # Without auth: the name of the host the request was sent to
        self.assertEqual(self._list(host=SECOND), second)
        self.assertEqual(self._list(host=PRIMARY), primary)

    def test_federation(self) -> None:
        handler = self.hs.get_room_list_handler()
        for name, expected in [
            (PRIMARY, sorted([self.on_primary, self.remote])),
            (SECOND, sorted([self.alias_on_second, self.creator_on_second])),
        ]:
            data = self.get_success(
                handler.get_local_public_room_list(
                    from_federation_origin="remote.example", server_name=name
                )
            )
            self.assertEqual(sorted(r["room_id"] for r in data["chunk"]), expected)

    @unittest.override_config({"additional_server_names_shared_room_directory": True})
    def test_shared(self) -> None:
        everything = sorted(
            [self.on_primary, self.alias_on_second, self.creator_on_second, self.remote]
        )
        self.assertEqual(self._list(self.toks[PRIMARY]), everything)
        self.assertEqual(self._list(self.toks[SECOND]), everything)


class MultiDomainDeviceListStreamTestCase(unittest.HomeserverTestCase):
    """Device-list stream IDs sent over federation are offset per name, so a
    remote does not see one sequence shared by two of our names."""

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        config["federation_sender_instances"] = ["master"]
        return config

    def test_offsets(self) -> None:
        store = self.hs.get_datastores().main
        offsets = self.hs.config.multi_domain.device_list_stream_offsets
        self.assertEqual(offsets[PRIMARY], 0)
        self.assertGreaterEqual(offsets[SECOND], 1_000_000_000)

        users = {name: f"@alice:{name}" for name in (PRIMARY, SECOND)}
        raw: dict[str, int] = {}
        for name, user_id in users.items():
            for device_id in ("D1", "D2"):
                self.get_success(store.store_device(user_id, device_id, None))
                stream_id = self.get_success(
                    store.add_device_change_to_streams(user_id, [device_id], ["!r:x"])
                )
                assert stream_id is not None
                raw[name] = stream_id
                self.get_success(
                    store.add_device_list_outbound_pokes(
                        user_id=user_id,
                        device_id=device_id,
                        room_id="!r:x",
                        hosts=["remote.example"],
                        context={},
                    )
                )

        _, edus = self.get_success(
            store.get_device_updates_by_remote("remote.example", 0, 100)
        )
        sent: dict[str, list[tuple[int, list[int]]]] = {}
        for edu_type, edu in edus:
            if edu_type == "m.device_list_update":
                sent.setdefault(edu["user_id"], []).append(
                    (edu["stream_id"], edu["prev_id"])
                )
        for name, user_id in users.items():
            (first, _), (second, prev) = sent[user_id]
            # Offset, and still a consistent chain for the remote
            self.assertEqual(prev, [first])
            self.assertLess(0, second - offsets[name])
            self.assertLess(second - offsets[name], 100)

        handler = self.hs.get_device_handler()
        for name, user_id in users.items():
            result = self.get_success(handler.on_federation_query_user_devices(user_id))
            self.assertLess(0, result["stream_id"] - offsets[name])
            self.assertLess(result["stream_id"] - offsets[name], 100)


class MultiDomainUrlPreviewTestCase(unittest.TestCase):
    """URL preview images are given in mxc URIs on the user's own name."""

    def test_image_on_users_name(self) -> None:
        from types import SimpleNamespace

        from synapse.media.url_previewer import UrlPreviewer

        previewer = SimpleNamespace(
            server_name=PRIMARY,
            _is_mine_server_name=lambda name: name in (PRIMARY, SECOND),
        )
        og = canonicaljson.encode_canonical_json(
            {"og:title": "t", "og:image": f"mxc://{PRIMARY}/abc"}
        )

        def for_user(name: str) -> JsonDict:
            out = UrlPreviewer._for_user(
                previewer,  # type: ignore[arg-type]
                og,
                UserID("alice", name),
            )
            return json.loads(out)

        self.assertEqual(for_user(PRIMARY)["og:image"], f"mxc://{PRIMARY}/abc")
        self.assertEqual(for_user(SECOND)["og:image"], f"mxc://{SECOND}/abc")
        self.assertEqual(for_user(SECOND)["og:title"], "t")
        # Never a URI on a name that is not ours, whoever asks.
        self.assertEqual(for_user("remote.example")["og:image"], f"mxc://{PRIMARY}/abc")


class MultiDomainUserInfoTestCase(unittest.HomeserverTestCase):
    """Users of another of our names see profiles, profile updates and device
    names as a remote server's users would."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        profile.register_servlets,
        keys.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        handler = hs.get_registration_handler()
        auth = hs.get_auth_handler()
        self.users: dict[str, str] = {}
        self.toks: dict[str, str] = {}
        for localpart, name in (
            ("alice", PRIMARY),
            ("carol", PRIMARY),
            ("bob", SECOND),
        ):
            user_id = self.get_success(
                handler.register_user(localpart=localpart, server_name=name)
            )
            self.users[localpart] = user_id
            self.get_success(
                hs.get_device_handler().check_device_registered(
                    user_id, "DEV", "Secret laptop"
                )
            )
            self.toks[localpart] = self.get_success(
                auth.create_access_token_for_user_id(
                    user_id, device_id="DEV", valid_until_ms=None
                )
            )
        room_id = self.helper.create_room_as(
            self.users["alice"], tok=self.toks["alice"]
        )
        for localpart in ("carol", "bob"):
            self.helper.join(room_id, self.users[localpart], tok=self.toks[localpart])

    @unittest.override_config({"allow_profile_lookup_over_federation": False})
    def test_profile_lookup_follows_federation_setting(self) -> None:
        for localpart, code in (("carol", 200), ("bob", 403)):
            channel = self.make_request(
                "GET",
                f"/_matrix/client/v3/profile/{self.users['alice']}",
                access_token=self.toks[localpart],
            )
            self.assertEqual(channel.code, code, channel.json_body)

    @unittest.override_config({"include_profile_updates_in_sync": True})
    def test_profile_updates_in_sync_own_name_only(self) -> None:
        self.get_success(
            self.hs.get_profile_handler().set_field(
                target_user=UserID.from_string(self.users["alice"]),
                requester=create_requester(self.users["alice"]),
                field_name="m.status",
                new_value={"text": "hi"},
            )
        )
        from synapse.api.filtering import FilterCollection

        from tests.handlers.test_sync import (
            generate_request_key,
            generate_sync_config,
        )

        def updates(localpart: str) -> set[str]:
            user_id = self.users[localpart]
            result = self.get_success(
                self.hs.get_sync_handler().wait_for_sync_for_user(
                    create_requester(user_id),
                    sync_config=generate_sync_config(
                        user_id=user_id,
                        filter_collection=FilterCollection(
                            hs=self.hs,
                            filter_json={
                                "org.matrix.msc4429.profile_fields": {
                                    "ids": ["m.status"]
                                }
                            },
                        ),
                    ),
                    request_key=generate_request_key(),
                )
            )
            return set(result.profile_updates)

        self.assertIn(self.users["alice"], updates("carol"))
        self.assertNotIn(self.users["alice"], updates("bob"))

    @unittest.override_config(
        {
            "additional_server_names_shared_profiles": True,
            "allow_profile_lookup_over_federation": False,
            "include_profile_updates_in_sync": True,
        }
    )
    def test_shared_profiles_setting(self) -> None:
        channel = self.make_request(
            "GET",
            f"/_matrix/client/v3/profile/{self.users['alice']}",
            access_token=self.toks["bob"],
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.test_device_names_hidden_from_other_names(shared=True)

    def test_device_names_hidden_from_other_names(self, shared: bool = False) -> None:
        def device(localpart: str) -> JsonDict:
            channel = self.make_request(
                "POST",
                "/_matrix/client/v3/keys/query",
                {"device_keys": {self.users["alice"]: []}},
                access_token=self.toks[localpart],
            )
            self.assertEqual(channel.code, 200, channel.json_body)
            return channel.json_body["device_keys"][self.users["alice"]]

        alice = self.users["alice"]
        self.get_success(
            self.hs.get_datastores().main.set_e2e_device_keys(
                alice,
                "DEV",
                self.clock.time_msec(),
                {
                    "user_id": alice,
                    "device_id": "DEV",
                    "algorithms": ["m.olm.v1.curve25519-aes-sha2"],
                    "keys": {"ed25519:DEV": "key"},
                    "signatures": {},
                },
            )
        )
        own = device("carol")["DEV"]
        self.assertEqual(own["unsigned"]["device_display_name"], "Secret laptop")
        other = device("bob")["DEV"]
        if shared:
            self.assertEqual(other["unsigned"]["device_display_name"], "Secret laptop")
        else:
            self.assertNotIn("device_display_name", other.get("unsigned", {}))


class MultiDomainConsentUriTestCase(unittest.HomeserverTestCase):
    """Consent links point at the user's own name."""

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {
                "server_name": SECOND,
                "signing_key_path": key_path,
                "public_baseurl": "https://matrix.second.example/",
            }
        ]
        config["form_secret"] = "secret"
        return config

    def test_consent_uri_per_name(self) -> None:
        from synapse.api.urls import ConsentURIBuilder

        builder = ConsentURIBuilder(self.hs.config)
        primary = builder.build_user_consent_uri(f"@alice:{PRIMARY}")
        # Primary users keep the stock URI, by localpart
        self.assertEqual(primary, builder.build_user_consent_uri("alice"))
        second = builder.build_user_consent_uri(f"@bob:{SECOND}")
        self.assertTrue(
            second.startswith("https://matrix.second.example/_matrix/consent?"),
            second,
        )
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(second).query)
        self.assertEqual(query["u"], [f"@bob:{SECOND}"])


class MultiDomainStrictHostsTestCase(unittest.HomeserverTestCase):
    """With `additional_server_names_strict_hosts`, accounts work only through
    their own name's hosts; by default they work through any."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        account.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {
                "server_name": SECOND,
                "signing_key_path": key_path,
                "hosts": ["matrix.second.example"],
            }
        ]
        return config

    HOSTS = {PRIMARY: PRIMARY, SECOND: "matrix.second.example"}

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.bob = self.get_success(
            hs.get_registration_handler().register_user(
                localpart="bob", password_hash=None, server_name=SECOND
            )
        )
        self.get_success(
            hs.get_set_password_handler().set_password(
                self.bob,
                self.get_success(hs.get_auth_handler().hash("pass")),
                logout_devices=False,
            )
        )
        self.get_success(
            hs.get_datastores().main.user_add_threepid(
                self.bob, "email", "bob@example.com", 0, 0
            )
        )

    def _login(self, identifier: JsonDict, host: str) -> FakeChannel:
        return self.make_request(
            "POST",
            "/_matrix/client/v3/login",
            {"type": "m.login.password", "identifier": identifier, "password": "pass"},
            custom_headers=[("Host", host)],
        )

    def _whoami(self, token: str, host: str) -> int:
        return self.make_request(
            "GET",
            "/_matrix/client/v3/account/whoami",
            access_token=token,
            custom_headers=[("Host", host)],
        ).code

    IDENTIFIERS = [
        {"type": "m.id.user", "user": f"@bob:{SECOND}"},
        # A bare username: falls back to the only account of that name
        {"type": "m.id.user", "user": "bob"},
        {"type": "m.id.thirdparty", "medium": "email", "address": "bob@example.com"},
    ]

    def test_default_works_through_any_host(self) -> None:
        for identifier in self.IDENTIFIERS:
            channel = self._login(identifier, PRIMARY)
            self.assertEqual(channel.code, 200, (identifier, channel.json_body))
            token = channel.json_body["access_token"]
            self.assertEqual(self._whoami(token, PRIMARY), 200)

    @unittest.override_config({"additional_server_names_strict_hosts": True})
    def test_strict(self) -> None:
        for identifier in self.IDENTIFIERS:
            channel = self._login(identifier, PRIMARY)
            self.assertEqual(channel.code, 403, (identifier, channel.json_body))
            channel = self._login(identifier, self.HOSTS[SECOND])
            self.assertEqual(channel.code, 200, (identifier, channel.json_body))
        token = channel.json_body["access_token"]
        self.assertEqual(self._whoami(token, self.HOSTS[SECOND]), 200)
        self.assertEqual(self._whoami(token, PRIMARY), 401)
        # Unknown hosts are not refused
        self.assertEqual(self._whoami(token, "unknown.example"), 200)


class MultiDomainRoomPreviewTestCase(unittest.HomeserverTestCase):
    """Users preview and report only rooms their own name has been in, unless
    `additional_server_names_shared_room_previews` is set."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        reporting.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        handler = hs.get_registration_handler()
        auth = hs.get_auth_handler()
        self.toks: dict[str, str] = {}
        for localpart, name in (
            ("alice", PRIMARY),
            ("carol", PRIMARY),
            ("bob", SECOND),
        ):
            user_id = self.get_success(
                handler.register_user(localpart=localpart, server_name=name)
            )
            self.toks[localpart] = self.get_success(
                auth.create_access_token_for_user_id(
                    user_id, device_id=None, valid_until_ms=None
                )
            )
        self.room_id = self.helper.create_room_as(
            f"@alice:{PRIMARY}",
            is_public=True,
            tok=self.toks["alice"],
            extra_content={
                "initial_state": [
                    {
                        "type": "m.room.history_visibility",
                        "state_key": "",
                        "content": {"history_visibility": "world_readable"},
                    }
                ]
            },
        )

    def _codes(self, localpart: str) -> tuple[int, int]:
        messages = self.make_request(
            "GET",
            f"/_matrix/client/v3/rooms/{self.room_id}/messages?dir=b",
            access_token=self.toks[localpart],
        ).code
        report = self.make_request(
            "POST",
            f"/_matrix/client/v3/rooms/{self.room_id}/report",
            {"reason": "x"},
            access_token=self.toks[localpart],
        ).code
        return messages, report

    def test_previews_own_name_only(self) -> None:
        # carol is not in the room, but her name is
        self.assertEqual(self._codes("carol"), (200, 200))
        self.assertEqual(self._codes("bob"), (403, 404))

    @unittest.override_config({"additional_server_names_shared_room_previews": True})
    def test_shared_room_previews(self) -> None:
        self.assertEqual(self._codes("bob"), (200, 200))


class MultiDomainClientOptionsTestCase(unittest.HomeserverTestCase):
    """An additional name may have TURN, MatrixRTC, well-known and admin
    contact settings of its own; options it leaves out keep the top level."""

    servlets = [
        login.register_servlets,
        voip.register_servlets,
        matrixrtc.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {
                "server_name": SECOND,
                "signing_key_path": key_path,
                "turn_uris": ["turn:turn.second.example"],
                "matrix_rtc": {
                    "transports": [
                        {"type": "livekit", "livekit_service_url": "https://rtc.second"}
                    ]
                },
                "extra_well_known_client_content": {"org.example": "second"},
                "admin_contact": "mailto:admin@second.example",
            }
        ]
        config["turn_uris"] = ["turn:turn.primary.example"]
        config["turn_shared_secret"] = "secret"
        config["matrix_rtc"] = {
            "transports": [
                {"type": "livekit", "livekit_service_url": "https://rtc.primary"}
            ]
        }
        config["extra_well_known_client_content"] = {"org.example": "primary"}
        config["admin_contact"] = "mailto:admin@primary.example"
        config["serve_client_wellknown"] = True
        config["public_baseurl"] = "https://test/"
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.toks: dict[str, str] = {}
        for name in (PRIMARY, SECOND):
            user_id = self.get_success(
                hs.get_registration_handler().register_user(
                    localpart="alice", server_name=name
                )
            )
            self.toks[name] = self.get_success(
                hs.get_auth_handler().create_access_token_for_user_id(
                    user_id, device_id=None, valid_until_ms=None
                )
            )

    def test_per_name(self) -> None:
        for name, suffix in ((PRIMARY, "primary"), (SECOND, "second")):
            channel = self.make_request(
                "GET",
                "/_matrix/client/v3/voip/turnServer",
                access_token=self.toks[name],
            )
            self.assertEqual(channel.code, 200, channel.json_body)
            self.assertEqual(channel.json_body["uris"], [f"turn:turn.{suffix}.example"])

            channel = self.make_request(
                "GET", "/_matrix/client/v1/rtc/transports", access_token=self.toks[name]
            )
            self.assertEqual(channel.code, 200, channel.json_body)
            self.assertEqual(
                channel.json_body["transports"][0]["livekit_service_url"],
                f"https://rtc.{suffix}",
            )

            well_known = self.get_success(
                WellKnownBuilder(self.hs).get_well_known(name)
            )
            assert well_known is not None
            self.assertEqual(well_known["org.example"], suffix)

            contact = self.hs.get_auth_blocking()._admin_contact_for(f"@alice:{name}")
            self.assertEqual(contact, f"mailto:admin@{suffix}.example")


class MultiDomainServerNoticesTestCase(unittest.HomeserverTestCase):
    """Each name has its own notices user, unless
    `additional_server_names_shared_server_notices` is set."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {
                "server_name": SECOND,
                "signing_key_path": key_path,
                "server_notices": {"system_mxid_display_name": "Second notices"},
            }
        ]
        config["server_notices"] = {
            "system_mxid_localpart": "notices",
            "system_mxid_display_name": "Primary notices",
            "room_name": "Notices",
        }
        return config

    def _notice_sender(self, localpart: str, name: str) -> tuple[str, str | None]:
        user_id = self.get_success(
            self.hs.get_registration_handler().register_user(
                localpart=localpart, server_name=name
            )
        )
        manager = self.hs.get_server_notices_manager()
        event = self.get_success(
            manager.send_notice(user_id, {"msgtype": "m.text", "body": "hi"})
        )
        member = self.get_success(
            self.hs.get_storage_controllers().state.get_current_state_event(
                event.room_id, "m.room.member", event.sender
            )
        )
        assert member is not None
        self.assertTrue(
            self.get_success(
                self.hs.get_datastores().main.is_server_notice_room(event.room_id)
            )
        )
        return event.sender, member.content.get("displayname")

    def test_notices_per_name(self) -> None:
        self.assertEqual(
            self._notice_sender("alice", PRIMARY),
            (f"@notices:{PRIMARY}", "Primary notices"),
        )
        self.assertEqual(
            self._notice_sender("bob", SECOND),
            (f"@notices:{SECOND}", "Second notices"),
        )
        # Every name's notices user is reserved
        self.get_failure(
            self.hs.get_registration_handler().register_user(
                localpart="notices", server_name=SECOND
            ),
            SynapseError,
        )

    @unittest.override_config({"additional_server_names_shared_server_notices": True})
    def test_shared_server_notices(self) -> None:
        sender, _ = self._notice_sender("bob", SECOND)
        self.assertEqual(sender, f"@notices:{PRIMARY}")


class MultiDomainBridgesTestCase(unittest.HomeserverTestCase):
    """Users see the bridges (application service protocols) of their own
    name, unless `additional_server_names_shared_bridges` is set."""

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        return config

    def _protocols(self, server_name: str) -> list[str]:
        services = []
        for name in (PRIMARY, SECOND):
            service = Mock()
            service.sender = UserID("bridge", name)
            service.protocols = {f"net-{name}"}
            services.append(service)
        handler = self.hs.get_application_service_handler()
        handler.store.get_app_services = Mock(return_value=services)  # type: ignore[method-assign]

        async def get_3pe_protocol(
            service: ApplicationService, protocol: str
        ) -> JsonDict | None:
            return {"instances": []}

        handler.appservice_api.get_3pe_protocol = get_3pe_protocol  # type: ignore[method-assign]
        return sorted(
            self.get_success(handler.get_3pe_protocols(server_name=server_name))
        )

    def test_own_bridges_only(self) -> None:
        self.assertEqual(self._protocols(SECOND), [f"net-{SECOND}"])
        self.assertEqual(self._protocols(PRIMARY), [f"net-{PRIMARY}"])

    @unittest.override_config({"additional_server_names_shared_bridges": True})
    def test_shared_bridges(self) -> None:
        self.assertEqual(
            self._protocols(SECOND), sorted([f"net-{PRIMARY}", f"net-{SECOND}"])
        )


class MultiDomainOutboundOriginTestCase(unittest.HomeserverTestCase):
    """Lookups a user makes of remote servers are made as the user's own name,
    as a server of its own would."""

    servlets = [
        login.register_servlets,
        room.register_servlets,
        directory.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        config["additional_server_names_self_check"] = False
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        user_id = self.get_success(
            hs.get_registration_handler().register_user(
                localpart="bob", server_name=SECOND
            )
        )
        self.tok = self.get_success(
            hs.get_auth_handler().create_access_token_for_user_id(
                user_id, device_id=None, valid_until_ms=None
            )
        )
        self.origins: list[str | None] = []
        client = hs.get_federation_client()

        async def make_query(*args: object, **kwargs: object) -> JsonDict:
            self.origins.append(current_federation_origin())
            return {"room_id": "!r:remote.example", "servers": ["remote.example"]}

        async def get_public_rooms(*args: object, **kwargs: object) -> JsonDict:
            self.origins.append(current_federation_origin())
            return {"chunk": []}

        client.make_query = make_query  # type: ignore[method-assign]
        client.get_public_rooms = get_public_rooms  # type: ignore[method-assign]

    def test_lookups_as_users_name(self) -> None:
        alias = urllib.parse.quote("#x:remote.example")
        channel = self.make_request(
            "GET", f"/_matrix/client/v3/directory/room/{alias}", access_token=self.tok
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        for method in ("GET", "POST"):
            channel = self.make_request(
                method,
                "/_matrix/client/v3/publicRooms?server=remote.example",
                b"{}" if method == "POST" else b"",
                access_token=self.tok,
            )
            self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(self.origins, [SECOND, SECOND, SECOND])


class MultiDomainThreepidsTestCase(unittest.HomeserverTestCase):
    """Each name's accounts may use the same email address, unless
    `additional_server_names_shared_threepids` is set."""

    servlets = [login.register_servlets, register.register_servlets]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.users: dict[str, str] = {}
        password_hash = self.get_success(hs.get_auth_handler().hash("pass-123-xyz"))
        for localpart, name in (
            ("alice", PRIMARY),
            ("carol", PRIMARY),
            ("bob", SECOND),
        ):
            self.users[localpart] = self.get_success(
                hs.get_registration_handler().register_user(
                    localpart=localpart,
                    server_name=name,
                    password_hash=password_hash,
                )
            )

    def _add(self, localpart: str, address: str = "same@example.org") -> None:
        self.get_success(
            self.store.user_add_threepid(self.users[localpart], "email", address, 1, 1)
        )

    def _owners(self, address: str = "same@example.org") -> list[str]:
        return sorted(
            self.get_success(self.store.get_user_ids_by_threepid("email", address))
        )

    def _login(self, host: str) -> str | None:
        channel = self.make_request(
            "POST",
            "/_matrix/client/v3/login",
            {
                "type": "m.login.password",
                "identifier": {
                    "type": "m.id.thirdparty",
                    "medium": "email",
                    "address": "same@example.org",
                },
                "password": "pass-123-xyz",
            },
            shorthand=False,
            custom_headers=[("Host", host)],
        )
        return channel.json_body.get("user_id")

    def test_same_address_on_each_name(self) -> None:
        self._add("alice")
        self._add("bob")
        self.assertEqual(
            self._owners(), sorted([self.users["alice"], self.users["bob"]])
        )
        get = self.store.get_user_id_by_threepid
        self.assertEqual(
            self.get_success(get("email", "same@example.org", server_name=SECOND)),
            self.users["bob"],
        )
        self.assertEqual(
            self.get_success(get("email", "same@example.org", server_name=PRIMARY)),
            self.users["alice"],
        )
        # Logging in by email gets the account of the name logged in to
        self.assertEqual(self._login(PRIMARY), self.users["alice"])
        self.assertEqual(self._login(SECOND), self.users["bob"])

        # Adding it to another account of the same name moves it, as in stock
        self._add("carol")
        self.assertEqual(
            self._owners(), sorted([self.users["carol"], self.users["bob"]])
        )

    def test_fallback_to_only_account(self) -> None:
        self._add("alice")
        self.assertEqual(self._login(SECOND), self.users["alice"])

    @unittest.override_config({"additional_server_names_strict_hosts": True})
    def test_no_fallback_with_strict_hosts(self) -> None:
        self._add("alice")
        self.assertIsNone(self._login(SECOND))
        self.assertEqual(self._login(PRIMARY), self.users["alice"])

    def _register_token(self, host: str) -> FakeChannel:
        self.hs.get_send_email_handler()._sendmail = AsyncMock()
        return self.make_request(
            "POST",
            "/_matrix/client/v3/register/email/requestToken",
            {"client_secret": "foobar", "email": "same@example.org", "send_attempt": 1},
            shorthand=False,
            custom_headers=[("Host", host)],
        )

    @unittest.override_config(
        {
            "public_baseurl": "https://test_server",
            "email": {
                "smtp_host": "mail_server",
                "smtp_port": 2525,
                "notif_from": "sender@host",
            },
            "request_token_inhibit_3pid_errors": False,
        }
    )
    def test_register_with_address_of_other_name(self) -> None:
        self._add("alice")
        channel = self._register_token(SECOND)
        self.assertEqual(channel.code, 200, channel.json_body)
        channel = self._register_token(PRIMARY)
        self.assertEqual(channel.code, 400, channel.json_body)
        self.assertEqual(channel.json_body["errcode"], "M_THREEPID_IN_USE")

    @unittest.override_config({"additional_server_names_shared_threepids": True})
    def test_shared_threepids(self) -> None:
        self._add("alice")
        self._add("bob")
        self.assertEqual(self._owners(), [self.users["bob"]])
