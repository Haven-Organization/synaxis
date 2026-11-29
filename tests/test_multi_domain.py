#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""SynACK: one deployment serving several server names (MULTI_DOMAIN.md)."""

import canonicaljson
import signedjson.key
import signedjson.sign
import unpaddedbase64
from signedjson.key import encode_verify_key_base64, get_verify_key

from twisted.internet.testing import MemoryReactor
from twisted.web.resource import Resource

from synapse.api.errors import SynapseError
from synapse.config._base import ConfigError
from synapse.config.homeserver import HomeServerConfig
from synapse.crypto.keyring import VerifyJsonRequest
from synapse.rest import admin
from synapse.rest.client import login
from synapse.rest.key.v2 import KeyResource
from synapse.rest.key.v2.local_key_resource import LocalKey
from synapse.rest.well_known import well_known_resource
from synapse.server import HomeServer
from synapse.types import JsonDict
from synapse.util.clock import Clock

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
    def _parse(self, additional: object) -> HomeServerConfig:
        config_dict = default_config(server_name=PRIMARY)
        config_dict["additional_server_names"] = additional
        config = HomeServerConfig()
        config.parse_config_dict(config_dict, "", "")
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


class MultiDomainTestCase(unittest.FederatingHomeserverTestCase):
    servlets = [admin.register_servlets, login.register_servlets]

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
        self, signed_for: str, host: str, destination_in_header: bool = True
    ) -> FakeChannel:
        path = "/_matrix/federation/v1/query/profile?user_id=%40alice%3Atest"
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
        # Signed for the second name, with the destination in the header. Before
        # SynACK this failed: the signature was checked as if sent to the primary.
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
    def test_no_warnings_without_additional_names(self) -> None:
        handler = self.hs.get_multi_domain_handler()
        self.assertFalse(handler.enabled)
        handler.note_unknown_host("anything.example")
        self.assertEqual(handler.unknown_hosts, {})
