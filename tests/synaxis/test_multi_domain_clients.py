#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: multi-domain behaviour of the client API, accounts, sync, media,
mail and storage (MULTI_DOMAIN.md). Each name looks like a server of its own to
its users, unless an `additional_server_names_shared_*` switch mixes them."""

import email
import json
import os
import urllib.parse
from typing import Any, BinaryIO
from unittest.mock import AsyncMock, Mock

import yaml

from twisted.internet.testing import MemoryReactor
from twisted.web.resource import Resource

from synapse.api.errors import HttpResponseException, SynapseError
from synapse.api.filtering import FilterCollection
from synapse.appservice import ApplicationService
from synapse.config._base import ConfigError
from synapse.http.matrixfederationclient import current_federation_origin
from synapse.media.url_previewer import UrlPreviewer
from synapse.rest import admin
from synapse.rest.client import (
    account,
    account_validity,
    directory,
    knock,
    login,
    matrixrtc,
    media,
    profile,
    register,
    room,
    sync,
    thirdparty,
    user_directory,
)
from synapse.rest.well_known import WellKnownBuilder
from synapse.server import HomeServer
from synapse.types import JsonDict, RoomAlias, UserID, create_requester
from synapse.util.clock import Clock

from tests import unittest
from tests.handlers.test_sync import generate_request_key, generate_sync_config
from tests.server import FakeChannel
from tests.synaxis.test_multi_domain import PRIMARY, SECOND

# A fixed signing key for the second name, so no key file is needed
SECOND_KEY = "ed25519 a_2nd BgNTXUAhiq7q+qaTrWBIA1zHPj16/ED58/KCzdph4U4"

SLIDING_SYNC = "/_matrix/client/unstable/org.matrix.simplified_msc3575/sync"


def _second_name(**extra: Any) -> list[JsonDict]:
    """The `additional_server_names` option for one additional name."""
    return [{"server_name": SECOND, "signing_key": SECOND_KEY, **extra}]


class _MultiDomainCase(unittest.HomeserverTestCase):
    """A homeserver serving PRIMARY and SECOND."""

    second_name_options: JsonDict = {}

    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["additional_server_names"] = _second_name(**self.second_name_options)
        config["additional_server_names_self_check"] = False
        self.configure(config)
        # Options of `override_config` win over those set by `configure`
        config.update(self._extra_config or {})
        return config

    def configure(self, config: JsonDict) -> None:
        """Set the options of a test case."""

    def _user(
        self, localpart: str, name: str, password: str | None = None
    ) -> tuple[str, str]:
        """Register a user on the given name; returns its ID and a token."""
        password_hash = None
        if password is not None:
            password_hash = self.get_success(self.hs.get_auth_handler().hash(password))
        user_id = self.get_success(
            self.hs.get_registration_handler().register_user(
                localpart=localpart, server_name=name, password_hash=password_hash
            )
        )
        self.get_success(
            self.hs.get_device_handler().check_device_registered(user_id, "DEV")
        )
        tok = self.get_success(
            self.hs.get_auth_handler().create_access_token_for_user_id(
                user_id, device_id="DEV", valid_until_ms=None
            )
        )
        return user_id, tok


class ProfileUpdatesTestCase(_MultiDomainCase):
    """Profile updates in /sync and sliding sync, and the MSC4426 profile
    fields, are kept to the user's own name: users of another of our names count
    as remote, unless `additional_server_names_shared_profiles` is set."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        profile.register_servlets,
        sync.register_servlets,
        knock.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.alice, self.alice_tok = self._user("alice", PRIMARY)
        self.carol, self.carol_tok = self._user("carol", PRIMARY)
        self.bob, self.bob_tok = self._user("bob", SECOND)
        self.room_id = self.helper.create_room_as(self.alice, tok=self.alice_tok)
        self.helper.join(self.room_id, self.carol, tok=self.carol_tok)
        self.helper.join(self.room_id, self.bob, tok=self.bob_tok)

    def _set_status(self, user_id: str, text: str) -> None:
        self.get_success(
            self.hs.get_profile_handler().set_field(
                target_user=UserID.from_string(user_id),
                requester=create_requester(user_id),
                field_name="m.status",
                new_value={"text": text},
            )
        )

    def _sync(self, user_id: str, lazy: bool = False, since: Any = None) -> Any:
        filter_json: JsonDict = {
            "org.matrix.msc4429.profile_fields": {"ids": ["m.status"]}
        }
        if lazy:
            filter_json["room"] = {"state": {"lazy_load_members": True}}
        return self.get_success(
            self.hs.get_sync_handler().wait_for_sync_for_user(
                create_requester(user_id),
                sync_config=generate_sync_config(
                    user_id=user_id,
                    filter_collection=FilterCollection(
                        hs=self.hs, filter_json=filter_json
                    ),
                ),
                request_key=generate_request_key(),
                since_token=since,
            )
        )

    def _incremental_updates(self) -> set[str]:
        """Users with profile updates in carol's incremental sync after alice and
        bob change their status."""
        first = self._sync(self.carol)
        self._set_status(self.alice, "here")
        self._set_status(self.bob, "there")
        result = self._sync(self.carol, since=first.next_batch)
        return set(result.profile_updates)

    @unittest.override_config({"include_profile_updates_in_sync": True})
    def test_incremental_sync_own_name_only(self) -> None:
        """An incremental /sync carries profile updates of the user's own name
        only."""
        updates = self._incremental_updates()
        self.assertIn(self.alice, updates)
        self.assertNotIn(self.bob, updates)

    @unittest.override_config(
        {
            "include_profile_updates_in_sync": True,
            "additional_server_names_shared_profiles": True,
        }
    )
    def test_incremental_sync_shared_profiles(self) -> None:
        """With shared profiles, updates of every one of our names come down."""
        updates = self._incremental_updates()
        self.assertIn(self.alice, updates)
        self.assertIn(self.bob, updates)

    @unittest.override_config({"include_profile_updates_in_sync": True})
    def test_lazy_loaded_members_own_name_only(self) -> None:
        """With lazy-loaded members, senders and inviters of another of our names
        are not given profiles, as remote users are not."""
        self._set_status(self.alice, "here")
        self._set_status(self.bob, "there")
        self.helper.send(self.room_id, "from alice", tok=self.alice_tok)
        self.helper.send(self.room_id, "from bob", tok=self.bob_tok)
        # An invite from a user of the second name
        invite_room = self.helper.create_room_as(self.bob, tok=self.bob_tok)
        self.helper.invite(invite_room, self.bob, self.carol, tok=self.bob_tok)
        left_room = self.helper.create_room_as(self.bob, tok=self.bob_tok)
        self.helper.invite(left_room, self.bob, self.carol, tok=self.bob_tok)
        self.helper.join(left_room, self.carol, tok=self.carol_tok)
        knock_room = self.helper.create_room_as(self.bob, tok=self.bob_tok)
        self.helper.send_state(
            knock_room, "m.room.join_rules", {"join_rule": "knock"}, tok=self.bob_tok
        )

        first = self._sync(self.carol, lazy=True)
        self.assertIn(self.alice, first.profile_updates)
        self.assertNotIn(self.bob, first.profile_updates)

        self.helper.send(self.room_id, "again from alice", tok=self.alice_tok)
        self.helper.send(self.room_id, "again from bob", tok=self.bob_tok)
        # A room left (archived, with bob's message) and a room knocked on
        self.helper.send(left_room, "bye", tok=self.bob_tok)
        self.helper.leave(left_room, self.carol, tok=self.carol_tok)
        channel = self.make_request(
            "POST",
            f"/_matrix/client/v3/knock/{knock_room}",
            {},
            access_token=self.carol_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self._set_status(self.alice, "still here")
        self._set_status(self.bob, "still there")
        result = self._sync(self.carol, lazy=True, since=first.next_batch)
        self.assertIn(self.alice, result.profile_updates)
        self.assertNotIn(self.bob, result.profile_updates)

    def _sliding_sync(self, since: str | None = None) -> tuple[set[str], str]:
        path = SLIDING_SYNC + (f"?pos={since}" if since else "")
        channel = self.make_request(
            "POST",
            path,
            {
                "lists": {},
                "room_subscriptions": {
                    self.room_id: {"required_state": [], "timeline_limit": 10}
                },
                "extensions": {
                    "org.matrix.msc4262.profiles": {
                        "enabled": True,
                        "fields": ["m.status"],
                    }
                },
            },
            access_token=self.carol_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        users = channel.json_body["extensions"]["org.matrix.msc4262.profiles"].get(
            "users", {}
        )
        return set(users), channel.json_body["pos"]

    @unittest.override_config({"include_profile_updates_in_sync": True})
    def test_sliding_sync_extension_own_name_only(self) -> None:
        """The sliding sync profiles extension leaves out users of another of
        our names, in initial and incremental syncs."""
        self._set_status(self.alice, "here")
        self._set_status(self.bob, "there")
        users, pos = self._sliding_sync()
        self.assertIn(self.alice, users)
        self.assertNotIn(self.bob, users)

        self._set_status(self.alice, "still here")
        self._set_status(self.bob, "still there")
        users, _ = self._sliding_sync(since=pos)
        self.assertIn(self.alice, users)
        self.assertNotIn(self.bob, users)

    @unittest.override_config(
        {
            "include_profile_updates_in_sync": True,
            "additional_server_names_shared_profiles": True,
        }
    )
    def test_sliding_sync_extension_shared_profiles(self) -> None:
        """With shared profiles, the extension includes every one of our names."""
        self._set_status(self.bob, "there")
        users, _ = self._sliding_sync()
        self.assertIn(self.bob, users)

    def _profile(self, tok: str, field: str = "") -> tuple[int, JsonDict]:
        path = f"/_matrix/client/v3/profile/{self.alice}"
        if field:
            path += f"/{field}"
        channel = self.make_request("GET", path, access_token=tok)
        return channel.code, channel.json_body

    def test_msc4426_fields_hidden_from_other_names(self, shared: bool = False) -> None:
        """Users of another of our names do not get the MSC4426 fields (status,
        call) of a profile, as a remote server's users do not."""
        self._set_status(self.alice, "here")
        self.get_success(
            self.hs.get_profile_handler().set_displayname(
                target_user=UserID.from_string(self.alice),
                requester=create_requester(self.alice),
                new_displayname="Alice",
            )
        )
        code, body = self._profile(self.carol_tok)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["m.status"], {"text": "here"})
        code, body = self._profile(self.carol_tok, "m.status")
        self.assertEqual(code, 200, body)

        code, body = self._profile(self.bob_tok)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["displayname"], "Alice")
        code_field, _ = self._profile(self.bob_tok, "m.status")
        if shared:
            self.assertEqual(body["m.status"], {"text": "here"})
            self.assertEqual(code_field, 200)
        else:
            self.assertNotIn("m.status", body)
            self.assertEqual(code_field, 404)

    @unittest.override_config({"additional_server_names_shared_profiles": True})
    def test_msc4426_fields_shared_profiles(self) -> None:
        """With shared profiles, the MSC4426 fields are given to every name."""
        self.test_msc4426_fields_hidden_from_other_names(shared=True)


class BridgesAndRtcTestCase(_MultiDomainCase):
    """The third-party (bridge) endpoints ask only the bridges of the user's
    own name, and the unstable MatrixRTC transports endpoint gives the
    transports of the user's own name."""

    servlets = [
        login.register_servlets,
        thirdparty.register_servlets,
        matrixrtc.register_servlets,
    ]

    second_name_options = {
        "matrix_rtc": {
            "transports": [
                {"type": "livekit", "livekit_service_url": "https://rtc.second"}
            ]
        }
    }

    def configure(self, config: JsonDict) -> None:
        config["experimental_features"] = {"msc4143_enabled": True}
        config["matrix_rtc"] = {
            "transports": [
                {"type": "livekit", "livekit_service_url": "https://rtc.primary"}
            ]
        }

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.toks = {
            PRIMARY: self._user("alice", PRIMARY)[1],
            SECOND: self._user("bob", SECOND)[1],
        }
        services = []
        for name in (PRIMARY, SECOND):
            services.append(
                ApplicationService(
                    f"token-{name}",
                    id=f"bridge-{name}",
                    sender=UserID("bridge", name),
                    url=f"http://bridge.{name}",
                    protocols=["net"],
                )
            )
        hs.get_datastores().main.services_cache = services
        api = hs.get_application_service_handler().appservice_api
        self.asked: list[str] = []

        async def get_3pe_protocol(
            service: ApplicationService, protocol: str
        ) -> JsonDict:
            self.asked.append(service.sender.domain)
            return {"instances": [{"desc": service.sender.domain}]}

        async def query_3pe(
            service: ApplicationService, kind: str, protocol: str, fields: Any
        ) -> list[JsonDict]:
            self.asked.append(service.sender.domain)
            return [{"protocol": protocol, "from": service.sender.domain}]

        api.get_3pe_protocol = get_3pe_protocol  # type: ignore[method-assign]
        api.query_3pe = query_3pe  # type: ignore[method-assign]

    def _get(self, path: str, name: str) -> Any:
        self.asked.clear()
        channel = self.make_request(
            "GET", f"/_matrix/client/v3{path}", access_token=self.toks[name]
        )
        self.assertEqual(channel.code, 200, channel.text_body)
        self.assertEqual(self.asked, [name], path)
        return json.loads(channel.text_body)

    def test_thirdparty_per_name(self) -> None:
        """Every third-party endpoint asks the bridges of the user's name only."""
        for name in (PRIMARY, SECOND):
            body = self._get("/thirdparty/protocols", name)
            self.assertEqual(body["net"]["instances"][0]["desc"], name)
            body = self._get("/thirdparty/protocol/net", name)
            self.assertEqual(body["instances"][0]["desc"], name)
            for kind in ("user", "location"):
                body = self._get(f"/thirdparty/{kind}/net?q=x", name)
                self.assertEqual(body, [{"protocol": "net", "from": name}])

    def test_unstable_rtc_transports_per_name(self) -> None:
        """The unstable MSC4143 endpoint gives the transports of the user's name."""
        for name, suffix in ((PRIMARY, "primary"), (SECOND, "second")):
            channel = self.make_request(
                "GET",
                "/_matrix/client/unstable/org.matrix.msc4143/rtc/transports",
                access_token=self.toks[name],
            )
            self.assertEqual(channel.code, 200, channel.json_body)
            self.assertEqual(
                channel.json_body["rtc_transports"][0]["livekit_service_url"],
                f"https://rtc.{suffix}",
            )


class EmailAndThreepidsTestCase(_MultiDomainCase):
    """Threepid requests, password resets and mail are handled for the name
    the request was sent to, or the user's own name, with that name's mail
    settings and public base URL."""

    servlets = [
        account.register_servlets,
        account_validity.register_servlets,
        register.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    second_name_options = {
        "public_baseurl": "https://matrix.second.example/",
        "email": {
            "smtp_host": "smtp.second.example",
            "notif_from": "%(app)s <noreply@second.example>",
            "app_name": "Second",
        },
    }

    def configure(self, config: JsonDict) -> None:
        config["public_baseurl"] = "https://test/"
        config["email"] = {
            "enable_notifs": True,
            "smtp_host": "smtp.primary.example",
            "smtp_port": 25,
            "require_transport_security": False,
            "notif_from": "%(app)s <noreply@primary.example>",
            "app_name": "Primary",
            "riot_base_url": None,
        }
        config["account_validity"] = {
            "enabled": True,
            "period": 604800000,
            "renew_at": 172800000,
            "renew_by_email_enabled": True,
        }
        config["account_threepid_delegates"] = {"msisdn": "https://id.example"}
        config["request_token_inhibit_3pid_errors"] = False

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.sendmail = AsyncMock()
        hs.get_send_email_handler()._sendmail = self.sendmail
        self.alice, self.alice_tok = self._user("alice", PRIMARY, "alice-pass")
        self.bob, self.bob_tok = self._user("bob", SECOND, "bob-pass")

    def _add(self, user_id: str, address: str, medium: str = "email") -> None:
        self.get_success(self.store.user_add_threepid(user_id, medium, address, 1, 1))

    def _mail(self) -> tuple[str, str]:
        """The SMTP host, and the headers and text of the one mail sent since
        last asked."""
        self.assertEqual(self.sendmail.call_count, 1)
        args, _ = self.sendmail.call_args
        self.sendmail.reset_mock()
        message = email.message_from_bytes(args[5])
        text = "".join(f"{key}: {value}\n" for key, value in message.items())
        for part in message.walk():
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                assert isinstance(payload, bytes)
                text += "\n" + payload.decode()
        return args[1], text

    def _post(self, path: str, body: JsonDict, host: str) -> FakeChannel:
        channel = self.make_request(
            "POST",
            f"/_matrix/client/v3{path}",
            body,
            shorthand=False,
            custom_headers=[("Host", host)],
            await_result=False,
        )
        # Some answers are delayed on purpose, to hide whether an address is known
        channel.await_result(timeout_ms=2000)
        return channel

    def _reset_request(self, address: str, host: str) -> FakeChannel:
        return self._post(
            "/account/password/email/requestToken",
            {"client_secret": "secret", "email": address, "send_attempt": 1},
            host,
        )

    def test_password_reset_mail_per_name(self) -> None:
        """A password reset is for the account of the Host's name, falling back
        to the only account with the address, and mailed from that name."""
        self._add(self.alice, "same@example.org")
        self._add(self.bob, "same@example.org")
        channel = self._reset_request("same@example.org", SECOND)
        self.assertEqual(channel.code, 200, channel.json_body)
        host, message = self._mail()
        self.assertEqual(host, "smtp.second.example")
        self.assertIn("https://matrix.second.example/_synapse/client/", message)

        self._add(self.alice, "alice@example.org")
        channel = self._reset_request("alice@example.org", SECOND)
        self.assertEqual(channel.code, 200, channel.json_body)

    @unittest.override_config({"additional_server_names_strict_hosts": True})
    def test_password_reset_strict_hosts(self) -> None:
        """With strict hosts, an address of another name's account is unknown."""
        self._add(self.alice, "alice@example.org")
        channel = self._reset_request("alice@example.org", SECOND)
        self.assertEqual(channel.code, 400, channel.json_body)
        self.assertEqual(channel.json_body["errcode"], "M_THREEPID_NOT_FOUND")
        channel = self._reset_request("alice@example.org", PRIMARY)
        self.assertEqual(channel.code, 200, channel.json_body)

    def _login(self, user_id: str, password: str) -> int:
        channel = self.make_request(
            "POST",
            "/_matrix/client/v3/login",
            {
                "type": "m.login.password",
                "identifier": {"type": "m.id.user", "user": user_id},
                "password": password,
            },
        )
        return channel.code

    def test_password_change_by_email_per_name(self) -> None:
        """Changing a password with a validated email changes that of the
        account of the Host's name, when every name has an account with it."""
        self._add(self.alice, "same@example.org")
        self._add(self.bob, "same@example.org")
        self.get_success(
            self.store.start_or_continue_validation_session(
                "email", "same@example.org", "sid", "secret", 1, None, "tok", 2**40
            )
        )
        self.get_success(
            self.store.validate_threepid_session(
                "sid", "secret", "tok", self.clock.time_msec()
            )
        )
        channel = self._post(
            "/account/password",
            {
                "new_password": "new-pass",
                "logout_devices": False,
                "auth": {
                    "type": "m.login.email.identity",
                    "threepid_creds": {"sid": "sid", "client_secret": "secret"},
                },
            },
            SECOND,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(self._login(self.bob, "new-pass"), 200)
        self.assertEqual(self._login(self.alice, "alice-pass"), 200)

    def test_add_threepids_in_use_per_name(self) -> None:
        """An address or phone number is in use only for the name an account
        with it is on; adding a phone number on another name goes to the
        identity server with the submit URL of that name."""
        self._add(self.alice, "alice@example.org")
        body = {
            "client_secret": "secret",
            "email": "alice@example.org",
            "send_attempt": 1,
        }
        channel = self._post("/account/3pid/email/requestToken", body, PRIMARY)
        self.assertEqual(channel.code, 400, channel.json_body)
        self.assertEqual(channel.json_body["errcode"], "M_THREEPID_IN_USE")
        channel = self._post("/account/3pid/email/requestToken", body, SECOND)
        self.assertEqual(channel.code, 200, channel.json_body)

        self._add(self.alice, "447700900000", medium="msisdn")
        identity = self.hs.get_identity_handler()
        identity.http_client.post_json_get_json = AsyncMock(  # type: ignore[method-assign]
            return_value={"sid": "1"}
        )
        body = {
            "client_secret": "secret",
            "country": "GB",
            "phone_number": "07700900000",
            "send_attempt": 1,
        }
        channel = self._post("/account/3pid/msisdn/requestToken", body, PRIMARY)
        self.assertEqual(channel.code, 400, channel.json_body)
        self.assertEqual(channel.json_body["errcode"], "M_THREEPID_IN_USE")
        channel = self._post("/account/3pid/msisdn/requestToken", body, SECOND)
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(
            channel.json_body["submit_url"],
            "https://matrix.second.example/_matrix/client/unstable/add_threepid/"
            "msisdn/submit_token",
        )

    @unittest.override_config({"request_token_inhibit_3pid_errors": True})
    def test_already_in_use_mail_from_owners_name(self) -> None:
        """Registering with an address in use mails the owner's name's warning,
        from that name."""
        self._add(self.bob, "bob@example.org")
        channel = self._post(
            "/register/email/requestToken",
            {"client_secret": "secret", "email": "bob@example.org", "send_attempt": 1},
            SECOND,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        host, message = self._mail()
        self.assertIn("Subject: [second.example]", message)
        self.assertIn("From: Second <noreply@second.example>", message)
        self.assertEqual(host, "smtp.second.example")

    def test_renewal_mail_per_name(self) -> None:
        """Account validity renewal mail has the link, mail account and app name
        of the user's own name."""
        self._add(self.bob, "bob@example.org")
        self.get_success(
            self.hs.get_account_validity_handler().send_renewal_email_to_user(self.bob)
        )
        host, message = self._mail()
        self.assertEqual(host, "smtp.second.example")
        self.assertIn("From: Second <noreply@second.example>", message)
        self.assertIn(
            "https://matrix.second.example/_matrix/client/unstable/account_validity/"
            "renew?token=",
            message,
        )

    def _notification_mail(self, data: JsonDict) -> tuple[str, str]:
        self._add(self.bob, "bob@example.org")
        self.get_success(
            self.hs.get_pusherpool().add_or_update_pusher(
                user_id=self.bob,
                device_id="DEV",
                kind="email",
                app_id="m.email",
                app_display_name="Email Notifications",
                device_display_name="bob@example.org",
                pushkey="bob@example.org",
                lang=None,
                data=data,
            )
        )
        room_id = self.helper.create_room_as(self.alice, tok=self.alice_tok)
        self.helper.invite(room_id, self.alice, self.bob, tok=self.alice_tok)
        self.helper.join(room_id, self.bob, tok=self.bob_tok)
        self.helper.send(room_id, "hello", tok=self.alice_tok)
        self.pump(600)
        return self._mail()

    def test_notification_mail_from_recipients_name(self) -> None:
        """Notification mail comes from the recipient's name, with its app name."""
        host, message = self._notification_mail({})
        self.assertEqual(host, "smtp.second.example")
        self.assertIn("From: Second <noreply@second.example>", message)

    def test_notification_mail_keeps_clients_brand(self) -> None:
        """A brand the client asked for is kept over the name's app name."""
        host, message = self._notification_mail({"brand": "Brand"})
        self.assertEqual(host, "smtp.second.example")
        self.assertIn("From: Brand <noreply@second.example>", message)


class AccountsTestCase(_MultiDomainCase):
    """Accounts, guests, bridges and lookups on each of our names."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        register.register_servlets,
        directory.register_servlets,
    ]

    second_name_options = {"default_identity_server": "https://id.second.example"}

    def configure(self, config: JsonDict) -> None:
        config["allow_guest_access"] = True
        config["public_baseurl"] = "https://test/"
        config["serve_client_wellknown"] = True
        config["default_identity_server"] = "https://id.primary.example"
        as_path = self.mktemp()
        with open(as_path, "w") as f:
            yaml.safe_dump(
                {
                    "id": "second-bridge",
                    "url": None,
                    "as_token": "as_token_second",
                    "hs_token": "hs_token_second",
                    "sender_localpart": "bridgebot",
                    "synaxis_server_name": SECOND,
                    "namespaces": {
                        "users": [{"regex": "@bridge_.*", "exclusive": True}]
                    },
                },
                f,
            )
        config["app_service_config_files"] = [as_path]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.handler = hs.get_registration_handler()
        self.admin = self.get_success(
            self.handler.register_user(localpart="admin", admin=True)
        )
        self.admin_tok = self.get_success(
            hs.get_auth_handler().create_access_token_for_user_id(
                self.admin, device_id=None, valid_until_ms=None
            )
        )

    def test_register_user_server_name(self) -> None:
        """Registering defaults to the primary, and refuses a name not ours."""
        self.assertEqual(
            self.get_success(self.handler.register_user(localpart="kim")),
            f"@kim:{PRIMARY}",
        )
        failure = self.get_failure(
            self.handler.register_user(localpart="kim", server_name="remote.example"),
            SynapseError,
        )
        self.assertEqual(failure.value.code, 400)

    def _register(self, body: JsonDict, host: str, kind: str = "user") -> FakeChannel:
        return self.make_request(
            "POST",
            f"/_matrix/client/v3/register?kind={kind}",
            body,
            shorthand=False,
            custom_headers=[("Host", host)],
        )

    def test_guest_on_requested_name_and_upgraded_there(self) -> None:
        """A guest is registered on the Host's name, and upgraded on that name
        whatever host the upgrade is sent through."""
        channel = self._register({}, SECOND, kind="guest")
        self.assertEqual(channel.code, 200, channel.json_body)
        guest = channel.json_body["user_id"]
        self.assertTrue(guest.endswith(f":{SECOND}"), guest)
        self.assertEqual(channel.json_body["home_server"], SECOND)

        # Upgrading keeps the guest's localpart
        channel = self._register(
            {
                "username": UserID.from_string(guest).localpart,
                "password": "pass-123-xyz",
                "guest_access_token": channel.json_body["access_token"],
                "auth": {"type": "m.login.dummy"},
            },
            PRIMARY,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["user_id"], guest)

    def test_appservice_login_on_its_senders_name(self) -> None:
        """A bridge logs its users in on its sender's name."""
        (service,) = self.store.get_app_services()
        self.assertEqual(service.sender.to_string(), f"@bridgebot:{SECOND}")
        self.get_success(
            self.handler.appservice_register("bridge_kermit", "as_token_second")
        )
        channel = self.make_request(
            "POST",
            "/_matrix/client/v3/login",
            {
                "type": "m.login.application_service",
                "identifier": {"type": "m.id.user", "user": "bridge_kermit"},
            },
            access_token="as_token_second",
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["user_id"], f"@bridge_kermit:{SECOND}")

    def test_appservice_on_unknown_name_refused(self) -> None:
        """A bridge whose sender is on a name not ours stops startup."""
        config = self.default_config()
        as_path = config["app_service_config_files"][0]
        with open(as_path) as f:
            registration = yaml.safe_load(f)
        registration["synaxis_server_name"] = "remote.example"
        with open(as_path, "w") as f:
            yaml.safe_dump(registration, f)
        # A name of its own: the homeserver that fails to start and this test's
        # homeserver would otherwise both remove the same metric labels at
        # cleanup, which older prometheus_client versions refuse.
        config["server_name"] = "refused.test"
        with self.assertRaises(ConfigError):
            self.setup_test_homeserver(config=config)

    def test_module_api_profile_of_any_name(self) -> None:
        """The module API finds a profile by localpart on any of our names,
        preferring the primary's account."""
        bob = self._user("bob", SECOND)[0]
        profile_handler = self.hs.get_profile_handler()
        self.get_success(
            profile_handler.set_displayname(
                target_user=UserID.from_string(bob),
                requester=create_requester(bob),
                new_displayname="Bob of second",
            )
        )
        module_api = self.hs.get_module_api()
        info = self.get_success(module_api.get_profile_for_user("bob"))
        self.assertEqual(info.display_name, "Bob of second")

        primary_bob = self._user("bob", PRIMARY)[0]
        self.get_success(
            profile_handler.set_displayname(
                target_user=UserID.from_string(primary_bob),
                requester=create_requester(primary_bob),
                new_displayname="Bob of primary",
            )
        )
        info = self.get_success(module_api.get_profile_for_user("bob"))
        self.assertEqual(info.display_name, "Bob of primary")

    def test_reactivated_account_keeps_its_own_profile(self) -> None:
        """Reactivating an erased account of another name recreates its profile
        under its full user ID, apart from the primary's same localpart."""
        self._user("bob", PRIMARY)
        bob = self._user("bob", SECOND)[0]
        deactivate = self.hs.get_deactivate_account_handler()
        self.get_success(
            deactivate.deactivate_account(
                bob, erase_data=True, requester=create_requester(bob)
            )
        )
        self.get_success(deactivate.activate_account(bob))
        key = self.get_success(
            self.store.db_pool.simple_select_one_onecol(
                "profiles", {"full_user_id": bob}, "user_id"
            )
        )
        self.assertEqual(key, bob)

    def _by_threepid(self, query: str = "") -> str:
        channel = self.make_request(
            "GET",
            f"/_synapse/admin/v1/threepid/email/users/same%40example.org{query}",
            access_token=self.admin_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        return channel.json_body["user_id"]

    def test_admin_user_by_threepid(self) -> None:
        """The admin lookup by address prefers the primary's account, and
        `server_name` picks that of another name."""
        bob = self._user("bob", SECOND)[0]
        alice = self._user("alice", PRIMARY)[0]
        for user_id in (bob, alice):
            self.get_success(
                self.store.user_add_threepid(user_id, "email", "same@example.org", 1, 1)
            )
        self.assertEqual(self._by_threepid(), alice)
        self.assertEqual(self._by_threepid(f"?server_name={SECOND}"), bob)
        self.assertEqual(self._by_threepid(f"?server_name={PRIMARY}"), alice)

    def test_retire_checks_its_body(self) -> None:
        """Retiring a name refuses a body of the wrong types."""
        for body in (
            {"server_name": 1},
            {"server_name": SECOND, "dry_run": "yes"},
            {"server_name": SECOND, "erase": 1},
        ):
            channel = self.make_request(
                "POST",
                "/_synapse/admin/v1/multi_domain/retire",
                body,
                access_token=self.admin_tok,
            )
            self.assertEqual(channel.code, 400, body)
            self.assertEqual(channel.json_body["errcode"], "M_BAD_JSON")

    def test_alias_lookup_with_bad_token_asks_as_host(self) -> None:
        """An alias lookup with a token that does not work (the endpoint needs
        none) is answered, and asked of remote servers as the Host's name."""
        origins: list[str | None] = []

        async def make_query(*args: object, **kwargs: object) -> JsonDict:
            origins.append(current_federation_origin())
            return {"room_id": "!r:remote.example", "servers": ["remote.example"]}

        self.hs.get_federation_client().make_query = make_query  # type: ignore[method-assign]
        channel = self.make_request(
            "GET",
            "/_matrix/client/v3/directory/room/%23x:remote.example",
            access_token="not-a-token",
            shorthand=False,
            custom_headers=[("Host", SECOND)],
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(origins, [SECOND])

    def test_well_known_per_name(self) -> None:
        """The client well-known defaults to the primary, and gives each name's
        own identity server."""
        builder = WellKnownBuilder(self.hs)
        well_known = self.get_success(builder.get_well_known())
        assert well_known is not None
        self.assertEqual(well_known["m.homeserver"]["base_url"], "https://test/")
        self.assertEqual(
            well_known["m.identity_server"]["base_url"], "https://id.primary.example"
        )
        well_known = self.get_success(builder.get_well_known(SECOND))
        assert well_known is not None
        self.assertEqual(
            well_known["m.identity_server"]["base_url"], "https://id.second.example"
        )


class AutoJoinTestCase(_MultiDomainCase):
    """Auto-join rooms may have an alias on another of our names."""

    def configure(self, config: JsonDict) -> None:
        config["auto_join_rooms"] = [f"#lobby:{SECOND}"]

    def test_auto_join_room_on_second_name(self) -> None:
        """The first user creates the room with its alias on another of our
        names, as a local alias, and later users join it."""
        bob = self._user("bob", SECOND)[0]
        mapping = self.get_success(
            self.hs.get_directory_handler().get_association(
                RoomAlias.from_string(f"#lobby:{SECOND}")
            )
        )
        room_id = mapping["room_id"]
        dave = self._user("dave", SECOND)[0]
        store = self.hs.get_datastores().main
        for user_id in (bob, dave):
            self.assertIn(room_id, self.get_success(store.get_rooms_for_user(user_id)))


class ConsentAndNoticesTestCase(_MultiDomainCase):
    """Consent links, consent notices and server notice rooms of a user are
    those of the user's own name."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        register.register_servlets,
        room.register_servlets,
    ]

    second_name_options = {
        "public_baseurl": "https://matrix.second.example/",
        "server_notices": {"room_topic": "Second topic"},
    }

    def configure(self, config: JsonDict) -> None:
        template_dir = self.mktemp()
        os.mkdir(template_dir)
        config["public_baseurl"] = "https://test/"
        config["form_secret"] = "secret"
        config["user_consent"] = {
            "version": "1",
            "template_dir": template_dir,
            "block_events_error": "Consent at %(consent_uri)s",
            "require_at_registration": True,
            "policy_name": "Privacy",
            "server_notice_content": {
                "msgtype": "m.text",
                "body": "consent %(consent_uri)s",
            },
        }
        config["server_notices"] = {
            "system_mxid_localpart": "notices",
            "room_name": "Notices",
            "room_topic": "Primary topic",
        }

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.alice, self.alice_tok = self._user("alice", PRIMARY)
        self.bob, self.bob_tok = self._user("bob", SECOND)

    def _assert_bobs_consent_uri(self, uri: str) -> None:
        self.assertTrue(
            uri.startswith("https://matrix.second.example/_matrix/consent?"), uri
        )
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(uri).query)
        self.assertEqual(query["u"], [self.bob])

    def test_events_blocked_with_consent_link_of_users_name(self) -> None:
        """An event refused for want of consent links to the consent page of
        the sender's name, for the sender's full user ID."""
        channel = self.make_request(
            "POST", "/_matrix/client/v3/createRoom", {}, access_token=self.bob_tok
        )
        self.assertEqual(channel.code, 403, channel.json_body)
        self.assertEqual(channel.json_body["errcode"], "M_CONSENT_NOT_GIVEN")
        self._assert_bobs_consent_uri(channel.json_body["consent_uri"])

    def test_consent_notice_from_users_name(self) -> None:
        """The consent server notice is sent by the notices user of the user's
        name, which needs no consent itself, with the link of that name."""
        self.get_success(self.hs.get_server_notices_sender().on_user_syncing(self.bob))
        room_id = self.get_success(
            self.hs.get_server_notices_manager().maybe_get_notice_room_for_user(
                self.bob
            )
        )
        assert room_id is not None
        (event_id,) = self.get_success(self.store.get_latest_event_ids_in_room(room_id))
        event = self.get_success(self.store.get_event(event_id))
        self.assertEqual(event.sender, f"@notices:{SECOND}")
        body = event.content["body"]
        self.assertTrue(body.startswith("consent "), body)
        self._assert_bobs_consent_uri(body[len("consent ") :])

    def test_terms_link_on_requested_name(self) -> None:
        """The terms stage of registration links to the policy on the public
        base URL of the name registered on."""
        for host, base in (
            (PRIMARY, "https://test/"),
            (SECOND, "https://matrix.second.example/"),
        ):
            channel = self.make_request(
                "POST",
                "/_matrix/client/v3/register",
                {"username": "kim", "password": "pass-123-xyz"},
                shorthand=False,
                custom_headers=[("Host", host)],
            )
            self.assertEqual(channel.code, 401, channel.json_body)
            policy = channel.json_body["params"]["m.login.terms"]["policies"]
            self.assertEqual(
                policy["privacy_policy"]["en"]["url"], f"{base}_matrix/consent?v=1"
            )

    def _notice_room(self, user_id: str) -> tuple[str, str]:
        """Send a server notice; returns the room and its topic."""
        event = self.get_success(
            self.hs.get_server_notices_manager().send_notice(
                user_id, {"msgtype": "m.text", "body": "hi"}
            )
        )
        topic = self.get_success(
            self.hs.get_storage_controllers().state.get_current_state_event(
                event.room_id, "m.room.topic", ""
            )
        )
        assert topic is not None
        return event.room_id, topic.content["topic"]

    def test_notice_room_settings_per_name(self) -> None:
        """A user's server notice room has the topic of the user's name, and
        when its settings change later notices update the profile of that
        name's notices user in it."""
        room_id, topic = self._notice_room(self.bob)
        self.assertEqual(topic, "Second topic")
        self.assertEqual(self._notice_room(self.alice)[1], "Primary topic")

        # As after a restart with a new display name for the second name
        config = self.hs.config.servernotices.root.multi_domain
        config.client_overrides[SECOND]["server_notices"] = {
            "room_topic": "Second topic",
            "system_mxid_display_name": "Second notices",
        }
        manager = self.hs.get_server_notices_manager()
        manager.get_or_create_notice_room_for_user.invalidate((self.bob,))
        self.assertEqual(self._notice_room(self.bob), (room_id, "Second topic"))
        member = self.get_success(
            self.hs.get_storage_controllers().state.get_current_state_event(
                room_id, "m.room.member", f"@notices:{SECOND}"
            )
        )
        assert member is not None
        self.assertEqual(member.membership, "join")
        self.assertEqual(member.content.get("displayname"), "Second notices")


class StatsAndDirectoryTestCase(_MultiDomainCase):
    """Statistics count the users of every one of our names as local, while
    the user directory treats users of another of our names as remote."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        user_directory.register_servlets,
    ]

    def configure(self, config: JsonDict) -> None:
        config["user_directory"] = {"enabled": True, "search_all_users": True}
        # Re-enable user directory updates (off in the test default config)
        config["update_user_directory_from_worker"] = None
        config["mau_limit_reserved_threepids"] = [
            {"medium": "email", "address": "same@example.org"}
        ]
        config["limit_usage_by_mau"] = True
        config["max_mau_value"] = 50

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.alice, self.alice_tok = self._user("alice", PRIMARY)
        self.bob, self.bob_tok = self._user("bob", SECOND)

    def test_daily_sent_messages_count_every_name(self) -> None:
        """Daily sent (and encrypted) message counts include senders of every
        one of our names."""
        room_id = self.helper.create_room_as(self.alice, tok=self.alice_tok)
        self.helper.join(room_id, self.bob, tok=self.bob_tok)
        self.store.stream_ordering_day_ago = self.store.get_room_max_stream_ordering()
        for tok in (self.alice_tok, self.bob_tok):
            self.helper.send(room_id, "hi", tok=tok)
            self.helper.send_event(
                room_id, "m.room.encrypted", {"ciphertext": "x"}, tok=tok
            )
        self.assertEqual(self.get_success(self.store.count_daily_sent_messages()), 2)
        self.assertEqual(
            self.get_success(self.store.count_daily_sent_e2ee_messages()), 2
        )

    def test_reserved_threepids_of_every_name(self) -> None:
        """A reserved address reserves the accounts of every name with it."""
        for user_id in (self.alice, self.bob):
            self.get_success(
                self.store.user_add_threepid(user_id, "email", "same@example.org", 1, 1)
            )
        self.assertCountEqual(
            self.get_success(self.store.get_registered_reserved_users()),
            [self.alice, self.bob],
        )
        active_before = self.get_success(
            self.store.db_pool.simple_select_onecol(
                "monthly_active_users", None, "user_id"
            )
        )
        self.assertEqual(active_before, [])
        self.get_success(
            self.store.db_pool.runInteraction(
                "initialise",
                self.store._initialise_reserved_users,
                self.hs.config.server.mau_limits_reserved_threepids,
            )
        )
        active = self.get_success(
            self.store.db_pool.simple_select_onecol(
                "monthly_active_users", None, "user_id"
            )
        )
        self.assertCountEqual(active, [self.alice, self.bob])

    def _sams(self) -> tuple[str, str]:
        """Two users named Sam, of each name, in a public room."""
        sams = []
        for localpart, name in (("sam1", PRIMARY), ("sam2", SECOND)):
            user_id, tok = self._user(localpart, name)
            self.get_success(
                self.hs.get_profile_handler().set_displayname(
                    target_user=UserID.from_string(user_id),
                    requester=create_requester(user_id),
                    new_displayname=f"Sam {name}",
                )
            )
            sams.append((user_id, tok))
        room_id = self.helper.create_room_as(sams[0][0], is_public=True, tok=sams[0][1])
        self.helper.join(room_id, sams[1][0], tok=sams[1][1])
        return sams[0][0], sams[1][0]

    def _search(self, tok: str) -> list[str]:
        channel = self.make_request(
            "POST",
            "/_matrix/client/v3/user_directory/search",
            {"search_term": "sam"},
            access_token=tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        return [r["user_id"] for r in channel.json_body["results"]]

    @unittest.override_config(
        {
            "user_directory": {
                "enabled": True,
                "search_all_users": True,
                "exclude_remote_users": True,
            }
        }
    )
    def test_exclude_remote_users_excludes_other_names(self) -> None:
        """Excluding remote users from the directory excludes users of another
        of our names too."""
        sam1, sam2 = self._sams()
        self.assertEqual(self._search(self.alice_tok), [sam1])
        self.assertEqual(self._search(self.bob_tok), [sam2])

    @unittest.override_config(
        {
            "user_directory": {
                "enabled": True,
                "search_all_users": True,
                "prefer_local_users": True,
            }
        }
    )
    def test_prefer_local_users_of_searchers_name(self) -> None:
        """Preferring local users ranks users of the searcher's own name first."""
        sam1, sam2 = self._sams()
        self.assertEqual(self._search(self.alice_tok), [sam1, sam2])
        self.assertEqual(self._search(self.bob_tok), [sam2, sam1])

    def test_rebuild_includes_rooms_of_other_names(self) -> None:
        """Rebuilding the directory processes rooms that only users of another
        of our names are in."""
        room_id = self.helper.create_room_as(self.bob, is_public=True, tok=self.bob_tok)
        self.get_success(self.store.update_user_directory_stream_pos(None))
        self.get_success(self.store.delete_all_from_user_dir())
        self.store.db_pool.updates._all_done = False
        previous = None
        for update in (
            "populate_user_directory_createtables",
            "populate_user_directory_process_rooms",
            "populate_user_directory_process_users",
            "populate_user_directory_cleanup",
        ):
            self.get_success(
                self.store.db_pool.simple_insert(
                    "background_updates",
                    {
                        "update_name": update,
                        "progress_json": "{}",
                        "depends_on": previous,
                    },
                )
            )
            previous = update
        self.wait_for_background_updates()
        rows = self.get_success(
            self.store.db_pool.simple_select_list(
                "users_in_public_rooms", None, ("user_id", "room_id")
            )
        )
        self.assertIn((self.bob, room_id), rows)

    def test_purge_forgets_membership_of_other_names(self) -> None:
        """Purging a room forgets cached memberships of every one of our names."""
        room_id = self.helper.create_room_as(self.bob, tok=self.bob_tok)
        self.assertTrue(
            self.get_success(self.store.has_host_membership(room_id, SECOND))
        )
        self.get_success(
            self.hs.get_pagination_handler().purge_room(room_id, force=True)
        )
        self.assertFalse(
            self.get_success(self.store.has_host_membership(room_id, SECOND))
        )


class MediaTestCase(_MultiDomainCase):
    """Remote media is fetched as the name of the user (or Host) asking, local
    media is deleted under every one of our names, and URL previews give each
    user mxc URIs on their own name."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        media.register_servlets,
    ]

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        self.origins: list[str | None] = []

        # What remote servers answer; a test may change it
        self.fetch_code = 404

        async def fetch(*args: object, **kwargs: object) -> None:
            self.origins.append(current_federation_origin())
            raise HttpResponseException(self.fetch_code, "Error", b"{}")

        client = Mock()
        client.federation_get_file = fetch
        client.get_file = fetch
        return self.setup_test_homeserver(
            config=self.default_config(), federation_http_client=client
        )

    def configure(self, config: JsonDict) -> None:
        config["enable_authenticated_media"] = False

    def create_resource_dict(self) -> dict[str, Resource]:
        resources = super().create_resource_dict()
        resources["/_matrix/media"] = self.hs.get_media_repository_resource()
        return resources

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.bob, self.bob_tok = self._user("bob", SECOND)

    def test_remote_media_fetched_as_askers_name(self) -> None:
        """Remote media is fetched as the requesting user's name, or without a
        user as the name of the Host asked."""
        channel = self.make_request(
            "GET",
            "/_matrix/client/v1/media/download/remote.example/one",
            access_token=self.bob_tok,
            shorthand=False,
        )
        self.assertEqual(channel.code, 404, channel.result)
        self.assertEqual(set(self.origins), {SECOND})

        self.origins.clear()
        channel = self.make_request(
            "GET",
            "/_matrix/media/v3/download/remote.example/two",
            shorthand=False,
            custom_headers=[("Host", SECOND)],
        )
        self.assertEqual(channel.code, 404, channel.result)
        self.assertEqual(set(self.origins), {SECOND})

        # Without a user or request, the primary (no origin set) fetches
        self.origins.clear()
        self.get_failure(
            self.hs.get_media_repository().get_remote_media_info(
                "remote.example", "three", 0, "127.0.0.1", True, True
            ),
            SynapseError,
        )
        self.assertEqual(set(self.origins), {None})

    def test_delete_local_media_under_every_name(self) -> None:
        """Deleting local media through another of our names is allowed, and
        removes copies cached under any of our names."""
        admin_id = self.get_success(
            self.hs.get_registration_handler().register_user(
                localpart="admin", admin=True
            )
        )
        admin_tok = self.get_success(
            self.hs.get_auth_handler().create_access_token_for_user_id(
                admin_id, device_id=None, valid_until_ms=None
            )
        )
        self.get_success(
            self.store.store_local_media(
                media_id="media1",
                media_type="text/plain",
                time_now_ms=self.clock.time_msec(),
                upload_name=None,
                media_length=1,
                user_id=UserID.from_string(self.bob),
            )
        )
        for name in (PRIMARY, SECOND):
            self.get_success(
                self.store.store_cached_remote_media(
                    origin=name,
                    media_id="media1",
                    media_type="text/plain",
                    media_length=1,
                    time_now_ms=self.clock.time_msec(),
                    upload_name=None,
                    filesystem_id=f"fs-{name}",
                    sha256=None,
                )
            )
        # Any time after the media was stored (the test clock starts in 1970)
        channel = self.make_request(
            "POST",
            f"/_synapse/admin/v1/media/{SECOND}/delete?before_ts=31000000000",
            access_token=admin_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["deleted_media"], ["media1"])
        for name in (PRIMARY, SECOND):
            self.assertIsNone(
                self.get_success(self.store.get_cached_remote_media(name, "media1"))
            )

    @unittest.override_config(
        {
            "enable_authenticated_media": True,
            "remote_media_fetch_fallback": {
                "enabled": True,
                "homeserver_url": "https://fallback.example",
                "access_token": "fallback-token",
            },
        }
    )
    def test_fallback_media_without_type_is_authenticated(self) -> None:
        """Synaxis fallback fetch: media fetched through the fallback homeserver
        without a Content-Type is stored as octet-stream, and marked as
        authenticated when authenticated media is on."""
        self.fetch_code = 502
        content = b"fallback content"

        async def get_file(url: str, output_stream: BinaryIO, **kwargs: Any) -> Any:
            output_stream.write(content)
            return len(content), {}, url, 200

        media_repo = self.hs.get_media_repository()
        media_repo.fallback_http_client.get_file = get_file  # type: ignore[method-assign,assignment]
        channel = self.make_request(
            "GET",
            "/_matrix/client/v1/media/download/remote.example/four",
            access_token=self.bob_tok,
            shorthand=False,
        )
        self.assertEqual(channel.code, 200, channel.result)
        self.assertEqual(channel.result["body"], content)
        cached = self.get_success(
            self.store.get_cached_remote_media("remote.example", "four")
        )
        assert cached is not None
        self.assertEqual(cached.media_type, "application/octet-stream")
        self.assertTrue(cached.authenticated)

    def test_url_preview_on_users_name(self) -> None:
        """A cached preview gives each user its image on the user's own name."""
        previews = {
            "https://page.example/": {
                "og:title": "t",
                "og:image": f"mxc://{PRIMARY}/abc",
            },
            "https://plain.example/": {"og:title": "t"},
        }

        async def do_preview(url: str, user: UserID, ts: int) -> bytes:
            return json.dumps(previews[url]).encode()

        # A real previewer (building one needs none of the optional preview
        # dependencies), with only the fetching of pages replaced.
        media = self.hs.config.media
        media.url_preview_ip_range_allowlist = None  # type: ignore[assignment]
        media.url_preview_ip_range_blocklist = None  # type: ignore[assignment]
        media.url_preview_url_blocklist = []
        media.url_preview_accept_language = ["en"]
        media_repo = self.hs.get_media_repository()
        previewer = UrlPreviewer(self.hs, media_repo, media_repo.media_storage)
        previewer._do_preview = AsyncMock(side_effect=do_preview)  # type: ignore[method-assign]
        for url, user, image in (
            ("https://page.example/", UserID("bob", SECOND), f"mxc://{SECOND}/abc"),
            ("https://page.example/", UserID("alice", PRIMARY), f"mxc://{PRIMARY}/abc"),
            ("https://plain.example/", UserID("bob", SECOND), None),
        ):
            result = self.get_success(previewer.preview(url, user, 0))
            self.assertEqual(json.loads(result).get("og:image"), image)
        # Each built once, for everyone
        self.assertEqual(previewer._do_preview.call_count, 2)
