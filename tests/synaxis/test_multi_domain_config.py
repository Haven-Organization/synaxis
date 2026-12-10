#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: configuration of several server names (MULTI_DOMAIN.md) and the
smaller configuration changes that go with it."""

import contextlib
import importlib.metadata
import io
import json
import os
import stat
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import signedjson.key

from twisted.internet import defer
from twisted.internet.testing import MemoryReactor

from synapse.config._base import ConfigError
from synapse.config.appservice import load_appservices
from synapse.config.homeserver import HomeServerConfig
from synapse.handlers.multi_domain import (
    as_local_name_in_room,
    as_local_name_sharing_room_with,
    as_server_name_of,
)
from synapse.http.matrixfederationclient import (
    current_federation_origin,
    federation_origin,
)
from synapse.rest.key.v2.local_key_resource import LocalKey
from synapse.server import HomeServer
from synapse.types import JsonDict
from synapse.util.clock import Clock

from tests import unittest
from tests.utils import default_config

PRIMARY = "test"
SECOND = "second.test"
REMOTE = "remote.example"


def _write_key(path: str, key_id: str) -> signedjson.key.SigningKey:
    key = signedjson.key.generate_signing_key(key_id)
    with open(path, "w") as f:
        signedjson.key.write_signing_keys(f, [key])
    return key


def _write_registration(path: str, **extra: Any) -> None:
    registration = {
        "id": "bridge",
        "url": None,
        "as_token": "as_token",
        "hs_token": "hs_token",
        "sender_localpart": "bot",
        "namespaces": {"users": [], "aliases": [], "rooms": []},
        **extra,
    }
    # JSON is YAML
    with open(path, "w") as f:
        json.dump(registration, f)


class MultiDomainConfigValidationTestCase(unittest.TestCase):
    """Errors and paths for bad `additional_server_names` entries and options."""

    def setUp(self) -> None:
        self.key_path = self.mktemp()
        _write_key(self.key_path, "b_1")

    def _config_dict(self, additional: object, **extra: object) -> JsonDict:
        config_dict = default_config(server_name=PRIMARY)
        config_dict["additional_server_names"] = additional
        config_dict["enable_registration"] = False
        config_dict.update(extra)
        return config_dict

    def _parse(self, additional: object, **extra: object) -> HomeServerConfig:
        config = HomeServerConfig()
        config.parse_config_dict(self._config_dict(additional, **extra), "", "")
        config.validate_config()
        return config

    def _entry(self, **options: object) -> JsonDict:
        return {"server_name": SECOND, "signing_key_path": self.key_path, **options}

    def _assert_error(
        self, additional: object, msg: str, path: tuple[str, ...], **extra: object
    ) -> None:
        with self.assertRaises(ConfigError, msg=repr(additional)) as cm:
            self._parse(additional, **extra)
        self.assertIn(msg, cm.exception.msg)
        self.assertEqual(tuple(cm.exception.path or ()), path)

    def test_entry_shape_errors(self) -> None:
        """An entry must be a mapping with a string `server_name`, a string
        `public_baseurl`, a valid inline key and a list of string hosts."""
        base = ("additional_server_names", "0")
        self._assert_error([SECOND], "Must be a mapping", base)
        self._assert_error(
            [{"server_name": 1}], "Must be a string", base + ("server_name",)
        )
        self._assert_error(
            [self._entry(public_baseurl=["https://second.test/"])],
            "Must be a string",
            base + ("public_baseurl",),
        )
        self._assert_error(
            [{"server_name": SECOND, "signing_key": "not a key"}],
            "Invalid signing key",
            base + ("signing_key",),
        )
        for hosts in ("second.test", [1]):
            self._assert_error(
                [self._entry(hosts=hosts)],
                "Must be a list of strings",
                base + ("hosts",),
            )

    def test_public_baseurl_gets_trailing_slash(self) -> None:
        """A configured `public_baseurl` without a trailing slash gets one,
        and its host addresses the name."""
        config = self._parse(
            [self._entry(public_baseurl="https://matrix.second.test/base")]
        )
        md = config.multi_domain
        self.assertEqual(md.public_baseurls[SECOND], "https://matrix.second.test/base/")
        self.assertEqual(md.server_name_by_host["matrix.second.test"], SECOND)

    def test_inline_signing_key(self) -> None:
        """An entry may give its key inline as `signing_key`."""
        config = self._parse(
            [
                {
                    "server_name": SECOND,
                    "signing_key": "ed25519 a_2nd BgNTXUAhiq7q+qaTrWBIA1zHPj16/ED58/KCzdph4U4",
                }
            ]
        )
        self.assertEqual(config.multi_domain.signing_keys[SECOND][0].version, "a_2nd")

    def test_flags_must_be_booleans(self) -> None:
        """Every top-level `additional_server_names_*` switch refuses a
        non-boolean value, naming the option."""
        for key in (
            "additional_server_names_self_check",
            "additional_server_names_list_all_local_aliases",
            "additional_server_names_shared_room_directory",
            "additional_server_names_strict_hosts",
            "additional_server_names_report_as_synapse",
            "additional_server_names_shared_media",
            "additional_server_names_shared_profiles",
            "additional_server_names_aliases_on_any_name",
            "additional_server_names_shared_room_previews",
            "additional_server_names_shared_server_notices",
            "additional_server_names_shared_bridges",
            "additional_server_names_shared_threepids",
        ):
            self._assert_error([], "Must be true or false", (key,), **{key: "yes"})

    def test_flags_are_read(self) -> None:
        """The switches are read into the multi-domain config."""
        config = self._parse(
            [],
            additional_server_names_self_check=False,
            additional_server_names_shared_media=True,
            additional_server_names_shared_threepids=True,
        )
        md = config.multi_domain
        self.assertFalse(md.self_check)
        self.assertTrue(md.shared_media)
        self.assertTrue(md.shared_threepids)
        self.assertFalse(md.shared_profiles)

    def test_client_option_types(self) -> None:
        """The per-name client options are type-checked, with the option's
        path in the error."""
        base = ("additional_server_names", "0")
        for key, value, msg in [
            ("turn_uris", "turn:second.test", "Must be a list of strings"),
            ("turn_uris", [1], "Must be a list of strings"),
            ("turn_username", 1, "Must be a string"),
            ("admin_contact", ["a"], "Must be a string"),
            ("extra_well_known_client_content", "x", "Must be a mapping"),
            ("server_notices", [], "Must be a mapping"),
        ]:
            self._assert_error([self._entry(**{key: value})], msg, base + (key,))

    def test_client_option_values(self) -> None:
        """Unknown `server_notices` keys and bad MatrixRTC transports are
        refused."""
        base = ("additional_server_names", "0")
        self._assert_error(
            [self._entry(server_notices={"system_mxid_localpart": "x"})],
            "Unknown option",
            base + ("server_notices", "system_mxid_localpart"),
        )
        self._assert_error(
            [self._entry(matrix_rtc={"transports": ["x"]})],
            "Must be a list of mappings",
            base + ("matrix_rtc", "transports"),
        )

    def test_client_option_lookup(self) -> None:
        """`client_option` gives a name's own value, else the default; with no
        name (None) the default."""
        config = self._parse(
            [
                self._entry(
                    admin_contact="mailto:admin@second.test",
                    matrix_rtc={"transports": [{"type": "livekit"}]},
                )
            ]
        )
        md = config.multi_domain
        self.assertEqual(
            md.client_option(SECOND, "admin_contact", "top"),
            "mailto:admin@second.test",
        )
        self.assertEqual(md.client_option(PRIMARY, "admin_contact", "top"), "top")
        self.assertEqual(md.client_option(None, "admin_contact", "top"), "top")
        self.assertEqual(
            md.client_option(SECOND, "matrix_rtc_transports", []),
            [{"type": "livekit"}],
        )

    def test_turn_shared_secret_path(self) -> None:
        """`turn_shared_secret_path` reads a name's TURN secret from a file,
        and cannot be combined with `turn_shared_secret`."""
        secret_path = self.mktemp()
        with open(secret_path, "w") as f:
            f.write("s3cret\n")
        config = self._parse([self._entry(turn_shared_secret_path=secret_path)])
        overrides = config.multi_domain.client_overrides[SECOND]
        self.assertEqual(overrides["turn_shared_secret"], "s3cret")
        self.assertNotIn("turn_shared_secret_path", overrides)

        self._assert_error(
            [self._entry(turn_shared_secret="x", turn_shared_secret_path=secret_path)],
            "not both",
            ("additional_server_names", "0"),
        )
        with self.assertRaises(ConfigError):
            self._parse([self._entry(turn_shared_secret_path="/nonexistent/secret")])

    def test_registration_refused_with_mas(self) -> None:
        """With MAS (OAuth delegation), registration may not be enabled on an
        additional name either."""
        mas = {
            "public_baseurl": "https://test/",
            "matrix_authentication_service": {
                "enabled": True,
                "endpoint": "http://localhost:1324/",
                "secret": "verysecret",
            },
        }
        self._parse([self._entry()], **mas)
        self._assert_error(
            [
                self._entry(
                    registration={
                        "enable_registration": True,
                        "enable_registration_without_verification": True,
                    }
                )
            ],
            "Registration cannot be enabled when OAuth delegation is enabled",
            ("enable_registration",),
            **mas,
        )


class MultiDomainGenerateFilesTestCase(unittest.TestCase):
    """`generate_files` creates signing keys for additional names."""

    def test_generates_missing_keys(self) -> None:
        """A key file is generated at the default path (next to the config)
        or the configured one, and then read by `read_config`; inline keys,
        existing files and malformed entries are left alone."""
        config_dir = self.mktemp()
        os.mkdir(config_dir)
        explicit_path = os.path.join(config_dir, "explicit.key")
        existing_path = os.path.join(config_dir, "existing.key")
        existing = _write_key(existing_path, "b_old")
        entries: list[object] = [
            {"server_name": SECOND},
            {"server_name": "third.test", "signing_key_path": explicit_path},
            {"server_name": "fourth.test", "signing_key_path": existing_path},
            {
                "server_name": "fifth.test",
                "signing_key": "ed25519 a_2nd BgNTXUAhiq7q+qaTrWBIA1zHPj16/ED58/KCzdph4U4",
            },
            "not a mapping",
            {"server_name": 1},
        ]
        config = HomeServerConfig()
        with contextlib.redirect_stdout(io.StringIO()):
            config.multi_domain.generate_files(
                {"additional_server_names": entries}, config_dir
            )

        default_path = os.path.join(config_dir, f"{SECOND}.signing.key")
        for path in (default_path, explicit_path):
            self.assertTrue(os.path.exists(path), path)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode) & 0o007, 0, path)
            with open(path) as f:
                (key,) = signedjson.key.read_signing_keys(f)
            self.assertTrue(key.version.startswith("a_"), key.version)
        with open(existing_path) as f:
            (key,) = signedjson.key.read_signing_keys(f)
        self.assertEqual(key.version, existing.version)
        self.assertEqual(
            sorted(os.listdir(config_dir)),
            sorted(["explicit.key", "existing.key", f"{SECOND}.signing.key"]),
        )

        # The generated default-path key is the one read for the name
        with open(default_path) as f:
            (generated,) = signedjson.key.read_signing_keys(f)
        config_dict = default_config(server_name=PRIMARY)
        config_dict["additional_server_names"] = [{"server_name": SECOND}]
        parsed = HomeServerConfig()
        parsed.parse_config_dict(config_dict, config_dir, "")
        self.assertEqual(
            parsed.multi_domain.signing_keys[SECOND][0].version, generated.version
        )


class AppserviceServerNameTestCase(unittest.TestCase):
    """`synaxis_server_name` in an appservice registration."""

    def test_registration_on_another_name(self) -> None:
        """The sender (and so the service's own user) is on the name given by
        `synaxis_server_name`; without it, on the primary."""
        path = self.mktemp()
        _write_registration(path, synaxis_server_name=SECOND)
        (service,) = load_appservices(PRIMARY, [path])
        self.assertEqual(service.sender.to_string(), f"@bot:{SECOND}")
        self.assertEqual(service.server_name, SECOND)
        self.assertTrue(service.is_interested_in_user(f"@bot:{SECOND}"))
        self.assertFalse(service.is_interested_in_user(f"@bot:{PRIMARY}"))

        _write_registration(path)
        (service,) = load_appservices(PRIMARY, [path])
        self.assertEqual(service.sender.to_string(), f"@bot:{PRIMARY}")

    def test_server_name_must_be_a_string(self) -> None:
        """A non-string `synaxis_server_name` is refused."""
        path = self.mktemp()
        _write_registration(path, synaxis_server_name=["second.test"])
        with self.assertRaises(KeyError) as cm:
            load_appservices(PRIMARY, [path])
        self.assertIn("synaxis_server_name", str(cm.exception))


class AppserviceStoreServerNameTestCase(unittest.HomeserverTestCase):
    """The appservice store accepts a sender on any of our names and refuses
    one on a name that is not ours."""

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        registration_path = self.mktemp()
        _write_registration(registration_path, synaxis_server_name=SECOND)
        config["app_service_config_files"] = [registration_path]
        return config

    def test_sender_on_additional_name(self) -> None:
        """A registration on an additional name loads into the store."""
        services = self.hs.get_datastores().main.services_cache
        self.assertEqual([s.sender.to_string() for s in services], [f"@bot:{SECOND}"])

    def test_sender_on_foreign_name_is_refused(self) -> None:
        """A registration whose `synaxis_server_name` is not one of ours stops
        the homeserver from starting."""
        config = self.default_config()
        registration_path = self.mktemp()
        _write_registration(registration_path, synaxis_server_name=REMOTE)
        config["app_service_config_files"] = [registration_path]
        # A name of its own: the homeserver that fails to start and this test's
        # homeserver would otherwise both remove the same metric labels at
        # cleanup, which older prometheus_client versions refuse.
        config["server_name"] = "refused.test"
        with self.assertRaises(ConfigError) as cm:
            self.setup_test_homeserver(config=config)
        self.assertIn("is not one of this homeserver's names", cm.exception.msg)


class SmallerConfigChangesTestCase(unittest.TestCase):
    """Config sections that Synaxis changed outside multi_domain.py."""

    def _parse(self, **extra: object) -> HomeServerConfig:
        config_dict = default_config(server_name=PRIMARY)
        config_dict.update(extra)
        config = HomeServerConfig()
        config.parse_config_dict(config_dict, "", "")
        return config

    def test_announcement_excluded_users_on_any_local_name(self) -> None:
        """Server announcement rooms may exclude readers on any of our names,
        but not remote users."""
        key_path = self.mktemp()
        _write_key(key_path, "b_1")

        def announcements(excluded: str) -> JsonDict:
            return {
                "additional_server_names": [
                    {"server_name": SECOND, "signing_key_path": key_path}
                ],
                "experimental_features": {
                    "server_announcements": {
                        "rooms": [
                            {
                                "id": "news",
                                "room_name": "News",
                                "excluded_user_ids": [excluded],
                            }
                        ]
                    }
                },
            }

        config = self._parse(**announcements(f"@kim:{SECOND}"))
        self.assertEqual(
            config.serverannouncements.rooms[0].excluded_user_ids, [f"@kim:{SECOND}"]
        )
        self._parse(**announcements(f"@kim:{PRIMARY}"))
        with self.assertRaises(ConfigError) as cm:
            self._parse(**announcements(f"@kim:{REMOTE}"))
        self.assertIn("Must be a local user", cm.exception.msg)

    def test_remote_media_fetch_fallback_needs_url_and_token(self) -> None:
        """Enabling the remote media fetch fallback without a homeserver URL
        or access token is refused."""
        for fallback in (
            {"enabled": True},
            {"enabled": True, "homeserver_url": f"https://{REMOTE}"},
            {"enabled": True, "access_token": "tok"},
        ):
            with self.assertRaises(ConfigError, msg=repr(fallback)) as cm:
                self._parse(remote_media_fetch_fallback=fallback)
            self.assertIn("remote_media_fetch_fallback", cm.exception.msg)
        config = self._parse(
            remote_media_fetch_fallback={
                "enabled": True,
                "homeserver_url": f"https://{REMOTE}/",
                "access_token": "tok",
            }
        )
        self.assertEqual(
            config.media.remote_media_fetch_fallback_homeserver_url,
            f"https://{REMOTE}",
        )

    def test_server_notices_mxid_for_without_notices(self) -> None:
        """`mxid_for` gives no notices user when server notices are off."""
        config = self._parse()
        self.assertIsNone(config.servernotices.mxid_for(f"@kim:{PRIMARY}"))

    def test_upstream_version_unknown_without_package(self) -> None:
        """The Synaxis full version falls back to "unknown" for the upstream
        part when the matrix-synapse package metadata is missing."""
        from synapse.util import synaxis_version

        with patch.object(
            importlib.metadata,
            "version",
            side_effect=importlib.metadata.PackageNotFoundError("matrix-synapse"),
        ):
            self.assertEqual(synaxis_version._upstream_version(), "unknown")

    def test_generic_worker_store_has_size_overrides(self) -> None:
        """The generic worker's store includes the per-user upload and
        download size override stores."""
        from synapse.app.generic_worker import GenericWorkerStore
        from synapse.storage.databases.main.download_size_override import (
            DownloadSizeOverrideStore,
        )
        from synapse.storage.databases.main.upload_size_override import (
            UploadSizeOverrideStore,
        )

        self.assertTrue(issubclass(GenericWorkerStore, UploadSizeOverrideStore))
        self.assertTrue(issubclass(GenericWorkerStore, DownloadSizeOverrideStore))


class _Decorated:
    def __init__(self, hs: Any):
        self.hs = hs

    @as_local_name_in_room
    async def in_room(self, room_id: str) -> str | None:
        return current_federation_origin()

    @as_server_name_of("user_id")
    async def as_user(self, user_id: str) -> str | None:
        return current_federation_origin()

    @as_local_name_sharing_room_with("user_id")
    async def sharing_room(self, user_id: str) -> str | None:
        return current_federation_origin()


class FederationOriginDecoratorsTestCase(unittest.TestCase):
    """The decorators that pick which of our names federation requests are
    made as leave the origin alone with one name, or when an enclosing
    `federation_origin()` has set one."""

    def _fake(self, hostnames: set[str]) -> tuple[_Decorated, Mock]:
        hs = Mock()
        hs.hostnames = frozenset(hostnames)
        hs.is_mine_server_name = lambda name: name in hostnames
        handler = Mock()
        handler.server_name_for_room = AsyncMock(return_value="third.test")
        handler.server_name_for_user = AsyncMock(return_value="third.test")
        hs.get_multi_domain_handler.return_value = handler
        return _Decorated(hs), handler

    def _call(self, coro: Any, origin: str | None = None) -> str | None:
        with federation_origin(origin):
            return self.successResultOf(defer.ensureDeferred(coro))

    def test_single_name_is_stock(self) -> None:
        """With one name no origin is set and the handler is not asked."""
        obj, handler = self._fake({PRIMARY})
        self.assertIsNone(self._call(obj.in_room("!r:test")))
        self.assertIsNone(self._call(obj.as_user(f"@kim:{PRIMARY}")))
        self.assertIsNone(self._call(obj.sharing_room(f"@kim:{REMOTE}")))
        handler.server_name_for_room.assert_not_called()
        handler.server_name_for_user.assert_not_called()

    def test_enclosing_origin_wins(self) -> None:
        """An origin set by an enclosing `federation_origin()` is kept by the
        room- and shared-room-scoped decorators."""
        obj, handler = self._fake({PRIMARY, SECOND, "third.test"})
        self.assertEqual(self._call(obj.in_room("!r:test"), SECOND), SECOND)
        self.assertEqual(self._call(obj.sharing_room(f"@kim:{REMOTE}"), SECOND), SECOND)
        handler.server_name_for_room.assert_not_called()
        handler.server_name_for_user.assert_not_called()

        # Without one, the handler decides
        self.assertEqual(self._call(obj.in_room("!r:test")), "third.test")
        self.assertEqual(self._call(obj.sharing_room(f"@kim:{REMOTE}")), "third.test")


class MultiDomainHandlerTestCase(unittest.HomeserverTestCase):
    """Which name the handler picks for a room or remote user, and the
    self-check's key comparison."""

    def default_config(self) -> JsonDict:
        config = super().default_config()
        key_path = self.mktemp()
        _write_key(key_path, "b_1")
        config["additional_server_names"] = [
            {"server_name": SECOND, "signing_key_path": key_path}
        ]
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.handler = hs.get_multi_domain_handler()
        self.store = hs.get_datastores().main

    def test_room_where_every_joined_name_is_denied(self) -> None:
        """A room whose ACL denies the only joined name keeps the default
        origin; one that allows it gets that name."""
        joined = {SECOND}
        self.store.is_host_joined = AsyncMock(
            side_effect=lambda room_id, name: name in joined
        )
        acl = Mock()
        state = self.hs.get_storage_controllers().state
        state.get_server_acl_for_room = AsyncMock(return_value=acl)

        acl.server_matches_acl_event = lambda host: True
        self.assertEqual(
            self.get_success(self.handler.server_name_for_room("!r:test")), SECOND
        )
        acl.server_matches_acl_event = lambda host: host != SECOND
        self.assertIsNone(
            self.get_success(self.handler.server_name_for_room("!r:test"))
        )

    def test_user_sharing_room_with_primary(self) -> None:
        """For a user sharing a room with the primary the default origin is
        kept, even if another name shares a room too; otherwise that name."""
        self.store.get_rooms_for_user = AsyncMock(return_value=frozenset({"!r:test"}))
        joined = {PRIMARY, SECOND}
        self.store.is_host_joined = AsyncMock(
            side_effect=lambda room_id, name: name in joined
        )
        self.assertIsNone(
            self.get_success(self.handler.server_name_for_user(f"@kim:{REMOTE}"))
        )
        joined.discard(PRIMARY)
        self.assertEqual(
            self.get_success(self.handler.server_name_for_user(f"@kim:{REMOTE}")),
            SECOND,
        )

    def test_check_reports_different_keys(self) -> None:
        """The self-check fails a name that answers as itself but with keys
        other than ours."""
        local_key = LocalKey(self.hs)

        async def get_json(destination: str, path: str, **kwargs: object) -> JsonDict:
            body = dict(local_key.response_bodies[destination])
            body["verify_keys"] = {"ed25519:other": {"key": "AAAA"}}
            return body

        self.hs.get_federation_http_client().get_json = get_json  # type: ignore[method-assign,assignment]
        with self.assertLogs("synapse.handlers.multi_domain", level="ERROR"):
            status = self.get_success(self.handler.check(SECOND))
        self.assertFalse(status.ok)
        self.assertEqual(
            status.error, "it served different keys than this server has for it"
        )


class SingleDomainHandlerTestCase(unittest.HomeserverTestCase):
    """With one name the handler never picks another origin."""

    def default_config(self) -> JsonDict:
        # One name, also when the suite runs with SYNAXIS_TEST_ADDITIONAL_NAME
        config = super().default_config()
        config.pop("additional_server_names", None)
        return config

    def test_no_lookups_with_one_name(self) -> None:
        """Without additional names the handler does not query the store."""
        handler = self.hs.get_multi_domain_handler()
        store = self.hs.get_datastores().main
        store.is_host_joined = AsyncMock(return_value=True)
        store.get_rooms_for_user = AsyncMock(return_value=frozenset())
        self.assertIsNone(self.get_success(handler.server_name_for_room("!r:test")))
        self.assertIsNone(
            self.get_success(handler.server_name_for_user(f"@kim:{REMOTE}"))
        )
        store.is_host_joined.assert_not_called()
        store.get_rooms_for_user.assert_not_called()
