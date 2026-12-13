#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: federation, rooms and visibility when one deployment serves several
server names (MULTI_DOMAIN.md). Each test guards a Synaxis change that makes
"are we in this room" or "who are we" mean any of our names, not the primary
alone."""

import urllib.parse
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import signedjson.key
import signedjson.sign
from signedjson.key import (
    encode_signing_key_base64,
    encode_verify_key_base64,
    get_verify_key,
)

from twisted.internet.testing import MemoryReactor
from twisted.web.resource import Resource

from synapse.api.constants import EventTypes, RoomTypes
from synapse.api.errors import SynapseError
from synapse.api.presence import UserPresenceState
from synapse.api.room_versions import KNOWN_ROOM_VERSIONS
from synapse.crypto.keyring import ServerKeyFetcher, VerifyJsonRequest
from synapse.events import EventBase, make_event_from_dict
from synapse.federation.sender.per_destination_queue import PerDestinationQueue
from synapse.federation.sender.transaction_manager import TransactionManager
from synapse.federation.units import Edu
from synapse.http.matrixfederationclient import current_federation_origin
from synapse.rest import admin
from synapse.rest.client import knock, login, room, room_upgrade_rest_servlet
from synapse.rest.key.v2 import KeyResource
from synapse.rest.key.v2.local_key_resource import LocalKey
from synapse.server import HomeServer
from synapse.storage.keys import FetchKeyResult
from synapse.types import JsonDict, ReadReceipt, create_requester
from synapse.util.clock import Clock
from synapse.visibility import filter_events_for_server

from tests import unittest
from tests.server import FakeChannel
from tests.synaxis.test_multi_domain import PRIMARY, SECOND
from tests.unittest import _auth_header_for_request

REMOTE = "remote.example"
ROOM_VERSION = KNOWN_ROOM_VERSIONS["10"]


def _add_second_name(
    config: JsonDict, old_key: signedjson.key.SigningKey | None = None
) -> signedjson.key.SigningKey:
    """Configure SECOND with an inline signing key; return the key."""
    key = signedjson.key.generate_signing_key("b_1")
    entry: JsonDict = {
        "server_name": SECOND,
        "signing_key": f"ed25519 {key.version} {encode_signing_key_base64(key)}",
    }
    if old_key is not None:
        entry["old_signing_keys"] = {
            f"ed25519:{old_key.version}": {
                "key": encode_verify_key_base64(get_verify_key(old_key)),
                "expired_ts": 10**13,
            }
        }
    config["additional_server_names"] = [entry]
    config["additional_server_names_self_check"] = False
    return key


class _SecondUserMixin:
    hs: HomeServer

    def _register(self, localpart: str, server_name: str) -> tuple[str, str]:
        test: Any = self
        user_id = test.get_success(
            self.hs.get_registration_handler().register_user(
                localpart=localpart, server_name=server_name
            )
        )
        tok = test.get_success(
            self.hs.get_auth_handler().create_access_token_for_user_id(
                user_id, device_id=None, valid_until_ms=None
            )
        )
        return user_id, tok


class MultiDomainInboundFederationTestCase(
    _SecondUserMixin, unittest.FederatingHomeserverTestCase
):
    """Remote servers dealing with a room that only the second name is in."""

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
        self.old_second_key = signedjson.key.generate_signing_key("old_1")
        self.second_key = _add_second_name(config, old_key=self.old_second_key)
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)
        self.store = hs.get_datastores().main
        # Registers the receipt EDU handler
        hs.get_receipts_handler()
        self.bob, self.bob_tok = self._register("bob", SECOND)
        self.room_id = self.helper.create_room_as(
            self.bob, is_public=True, room_version="10", tok=self.bob_tok
        )
        self.remote_user = f"@carol:{self.OTHER_SERVER_NAME}"

    def _fed(
        self, method: str, path: str, content: JsonDict | None = None
    ) -> FakeChannel:
        """A signed federation request from the remote, addressed to SECOND."""
        header = _auth_header_for_request(
            origin=self.OTHER_SERVER_NAME,
            destination=SECOND,
            signing_key=self.OTHER_SERVER_SIGNATURE_KEY,
            method=method,
            path=path,
            content=content,
        )
        return self.make_request(
            method,
            path,
            content if content is not None else b"",
            shorthand=False,
            custom_headers=[
                ("Authorization", f"{header},destination={SECOND}"),
                ("Host", SECOND),
            ],
        )

    def _make_join(self, room_id: str) -> JsonDict:
        channel = self._fed(
            "GET",
            f"/_matrix/federation/v1/make_join/{room_id}/{self.remote_user}?ver=10",
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        event = channel.json_body["event"]
        self.add_hashes_and_signatures_from_other_server(event, ROOM_VERSION)
        return event

    def _send_join(self, room_id: str, event: JsonDict) -> FakeChannel:
        return self._fed("PUT", f"/_matrix/federation/v2/send_join/{room_id}/x", event)

    def test_remote_joins_room_only_second_name_is_in(self) -> None:
        """make_join and send_join succeed for a room the second name is in
        and the primary never was (stock: "Not an active room on this server")."""
        channel = self._send_join(self.room_id, self._make_join(self.room_id))
        self.assertEqual(channel.code, 200, channel.json_body)
        member = self.get_success(
            self.hs.get_storage_controllers().state.get_current_state_event(
                self.room_id, EventTypes.Member, self.remote_user
            )
        )
        assert member is not None
        self.assertEqual(member.membership, "join")

    def test_remote_pdus_and_edus_accepted_while_second_name_is_in(self) -> None:
        """PDUs, receipts and typing for a room only the second name is in are
        processed, not dropped as for a room "we" have left."""
        self.assertEqual(
            self._send_join(self.room_id, self._make_join(self.room_id)).code, 200
        )
        state = self.get_success(
            self.hs.get_storage_controllers().state.get_current_state_ids(self.room_id)
        )
        join_id = state[(EventTypes.Member, self.remote_user)]
        join = self.get_success(self.store.get_event(join_id))
        pdu = self.add_hashes_and_signatures_from_other_server(
            {
                "room_id": self.room_id,
                "type": EventTypes.Message,
                "sender": self.remote_user,
                "content": {"msgtype": "m.text", "body": "hello"},
                "depth": join.depth + 1,
                "prev_events": [join_id],
                "auth_events": [
                    state[(EventTypes.Create, "")],
                    state[(EventTypes.PowerLevels, "")],
                    join_id,
                ],
                "origin_server_ts": self.clock.time_msec(),
            },
            ROOM_VERSION,
        )
        event_id = make_event_from_dict(pdu, ROOM_VERSION).event_id
        channel = self._fed(
            "PUT",
            "/_matrix/federation/v1/send/t1",
            {
                "origin": self.OTHER_SERVER_NAME,
                "origin_server_ts": self.clock.time_msec(),
                "pdus": [pdu],
            },
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        event = self.get_success(self.store.get_event(event_id, allow_none=True))
        assert event is not None
        self.assertEqual(event.content["body"], "hello")

        channel = self._fed(
            "PUT",
            "/_matrix/federation/v1/send/t2",
            {
                "origin": self.OTHER_SERVER_NAME,
                "origin_server_ts": self.clock.time_msec(),
                "pdus": [],
                "edus": [
                    {
                        "edu_type": "m.receipt",
                        "content": {
                            self.room_id: {
                                "m.read": {
                                    self.remote_user: {
                                        "event_ids": [event_id],
                                        "data": {"ts": 1},
                                    }
                                }
                            }
                        },
                    },
                    {
                        "edu_type": "m.typing",
                        "content": {
                            "room_id": self.room_id,
                            "user_id": self.remote_user,
                            "typing": True,
                        },
                    },
                ],
            },
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        receipts = self.get_success(
            self.store.get_receipts_for_user(self.remote_user, ["m.read"])
        )
        self.assertEqual(receipts, {self.room_id: event_id})
        typing = self.hs.get_typing_handler()
        self.assertIn(self.remote_user, typing._room_typing.get(self.room_id, set()))
        # ... while for a room none of our names is in, we are not in the room
        self.assertFalse(
            self.get_success(
                self.hs.get_event_auth_handler().is_local_host_in_room(
                    f"!unknown:{SECOND}"
                )
            )
        )

    def test_restricted_join_checks_spaces_any_name_is_in(self) -> None:
        """A remote user's restricted join is checked against an allowed space
        that only the second name is in: refused as not a member (403), not
        as uncheckable (stock: 400 M_UNABLE_TO_AUTHORISE_JOIN)."""
        space_id = self.helper.create_room_as(
            self.bob, is_public=True, room_version="10", tok=self.bob_tok
        )
        room_id = self.helper.create_room_as(
            self.bob,
            room_version="10",
            tok=self.bob_tok,
            extra_content={
                "initial_state": [
                    {
                        "type": EventTypes.JoinRules,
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
        channel = self._fed(
            "GET",
            f"/_matrix/federation/v1/make_join/{room_id}/{self.remote_user}?ver=10",
        )
        self.assertEqual(channel.code, 403, channel.json_body)
        self.assertEqual(channel.json_body["errcode"], "M_FORBIDDEN")

    def test_federation_hierarchy_lists_children_second_name_is_in(self) -> None:
        """A space's hierarchy asked of the second name includes the child
        rooms that name is in."""
        space_id = self.helper.create_room_as(
            self.bob,
            is_public=True,
            room_version="10",
            tok=self.bob_tok,
            extra_content={"creation_content": {"type": RoomTypes.SPACE}},
        )
        self.helper.send_state(
            space_id,
            EventTypes.SpaceChild,
            {"via": [SECOND]},
            tok=self.bob_tok,
            state_key=self.room_id,
        )
        channel = self._fed("GET", f"/_matrix/federation/v1/hierarchy/{space_id}")
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(
            [c["room_id"] for c in channel.json_body["children"]], [self.room_id]
        )

    def test_old_signing_key_of_second_name_verifies(self) -> None:
        """The keyring knows the second name's old_signing_keys locally."""
        json_object = signedjson.sign.sign_json(
            {"foo": "bar"}, SECOND, self.old_second_key
        )
        self.get_success(
            self.hs.get_keyring().process_request(
                VerifyJsonRequest.from_json_object(
                    SECOND, json_object, self.clock.time_msec()
                )
            )
        )

    def test_key_query_post_and_cache_miss_signed_as_name_asked(self) -> None:
        """POST key queries, including those that first fetch a missing key,
        are signed as the name whose host was asked."""
        remote_key = signedjson.key.generate_signing_key("r1")
        key_id = f"ed25519:{remote_key.version}"
        fetched: list[str] = []

        async def get_keys(
            fetcher: ServerKeyFetcher,
            server_name: str,
            key_ids: list[str],
            minimum_valid_until_ts: int,
        ) -> dict[str, FetchKeyResult]:
            fetched.append(server_name)
            valid_until = self.clock.time_msec() + 3_600_000
            response = signedjson.sign.sign_json(
                {
                    "server_name": REMOTE,
                    "valid_until_ts": valid_until,
                    "verify_keys": {
                        key_id: {
                            "key": encode_verify_key_base64(get_verify_key(remote_key))
                        }
                    },
                    "old_verify_keys": {},
                },
                REMOTE,
                remote_key,
            )
            result = FetchKeyResult(
                verify_key=get_verify_key(remote_key), valid_until_ts=valid_until
            )
            await self.hs.get_datastores().main.store_server_keys_response(
                REMOTE, REMOTE, self.clock.time_msec(), {key_id: result}, response
            )
            return {key_id: result}

        with patch.object(ServerKeyFetcher, "get_keys", get_keys):
            channel = self.make_request(
                "POST",
                "/_matrix/key/v2/query",
                {"server_keys": {REMOTE: {key_id: {}}}},
                shorthand=False,
                custom_headers=[("Host", SECOND)],
            )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(fetched, [REMOTE])
        (keys,) = channel.json_body["server_keys"]
        self.assertEqual(sorted(keys["signatures"]), sorted([REMOTE, SECOND]))
        signedjson.sign.verify_signed_json(
            keys, SECOND, get_verify_key(self.second_key)
        )

    def test_local_key_defaults_to_primary(self) -> None:
        """The stock `response_body` and argument-less `response_json_object`
        of the local key resource still describe the primary name."""
        resource = LocalKey(self.hs)
        self.assertEqual(resource.response_body["server_name"], PRIMARY)
        self.assertEqual(resource.response_json_object()["server_name"], PRIMARY)
        self.assertEqual(resource.response_json_object(SECOND)["server_name"], SECOND)
        self.assertIn(
            f"ed25519:{self.old_second_key.version}",
            resource.response_json_object(SECOND)["old_verify_keys"],
        )


class MultiDomainRoomsTestCase(_SecondUserMixin, unittest.HomeserverTestCase):
    """Rooms of the second name, handled by code that used to ask whether the
    primary alone was in the room."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        room_upgrade_rest_servlet.register_servlets,
        knock.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        _add_second_name(config)
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.alice, self.alice_tok = self._register("alice", PRIMARY)
        self.bob, self.bob_tok = self._register("bob", SECOND)

    def _bob_room(self, **extra: Any) -> str:
        return self.helper.create_room_as(
            self.bob, room_version="10", tok=self.bob_tok, **extra
        )

    def test_room_upgrade_on_upgraders_name(self) -> None:
        """An upgraded room's new ID carries the upgrading user's name."""
        room_id = self._bob_room()
        channel = self.make_request(
            "POST",
            f"/_matrix/client/v3/rooms/{room_id}/upgrade",
            {"new_version": "10"},
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertTrue(
            channel.json_body["replacement_room"].endswith(f":{SECOND}"),
            channel.json_body,
        )
        # A name that is not ours falls back to the primary
        handler = self.hs.get_room_creation_handler()
        self.assertTrue(handler._generate_room_id(REMOTE).endswith(f":{PRIMARY}"))

    def test_purge_refused_while_second_name_is_joined(self) -> None:
        """A room purge without force is refused while the second name's
        users are joined, as for the primary's."""
        room_id = self._bob_room()
        failure = self.get_failure(
            self.hs.get_pagination_handler().purge_room(room_id, force=False),
            SynapseError,
        )
        self.assertEqual(failure.value.code, 400)
        self.assertIsNotNone(
            self.get_success(self.store.get_room(room_id)), "room was purged"
        )

    def test_policy_server_naming_second_name_is_ourselves(self) -> None:
        """A room policy server naming the second name is us, which cannot be
        a policy server, so the room has none."""
        room_id = self._bob_room()
        self.helper.send_state(
            room_id,
            EventTypes.RoomPolicy,
            {"via": SECOND, "public_keys": {"ed25519": "abc"}},
            tok=self.bob_tok,
        )
        self.assertIsNone(
            self.get_success(
                self.hs.get_room_policy_handler()._get_policy_server(room_id)
            )
        )

    def test_media_of_second_name_in_room_is_local(self) -> None:
        """Media on the second name counts as local media of a room (e.g. for
        quarantine), not as remote media."""
        room_id = self._bob_room()
        for url in (f"mxc://{SECOND}/abc", f"mxc://{REMOTE}/xyz"):
            self.helper.send_event(
                room_id,
                EventTypes.Message,
                {"msgtype": "m.image", "body": "img", "url": url},
                tok=self.bob_tok,
            )
        local, remote = self.get_success(
            self.store.db_pool.runInteraction(
                "media", self.store._get_media_mxcs_in_room_txn, room_id
            )
        )
        self.assertEqual(local, ["abc"])
        self.assertEqual(remote, [(REMOTE, "xyz")])

        # The admin listing gives the URI under the name it is served under.
        local_mxcs, remote_mxcs = self.get_success(
            self.store.get_media_mxcs_in_room(room_id)
        )
        self.assertEqual(local_mxcs, [f"mxc://{SECOND}/abc"])
        self.assertEqual(remote_mxcs, [f"mxc://{REMOTE}/xyz"])

    @unittest.override_config({"update_user_directory_from_worker": None})
    def test_user_directory_keeps_room_while_another_name_is_in(self) -> None:
        """When the primary's last user leaves a public room the second name
        is still in, the second name's users stay listed for it."""
        self.hs.get_user_directory_handler()
        room_id = self.helper.create_room_as(
            self.alice, is_public=True, tok=self.alice_tok
        )
        self.helper.join(room_id, self.bob, tok=self.bob_tok)

        def listed() -> set[str]:
            return set(
                self.get_success(
                    self.store.db_pool.simple_select_onecol(
                        "users_in_public_rooms", {"room_id": room_id}, "user_id"
                    )
                )
            )

        self.assertEqual(listed(), {self.alice, self.bob})
        self.helper.leave(room_id, self.alice, tok=self.alice_tok)
        self.assertEqual(listed(), {self.bob})

    def _restricted_room(self, creator: str, tok: str, allow: list[JsonDict]) -> str:
        return self.helper.create_room_as(
            creator,
            room_version="10",
            tok=tok,
            extra_content={
                "initial_state": [
                    {
                        "type": EventTypes.JoinRules,
                        "state_key": "",
                        "content": {"join_rule": "restricted", "allow": allow},
                    }
                ]
            },
        )

    def test_restricted_join_authorised_by_users_own_name(self) -> None:
        """A local restricted join picks an authorising user of the joiner's
        own name when there is one, so only that name signs the join."""
        space_id = self.helper.create_room_as(
            self.alice, is_public=True, tok=self.alice_tok
        )
        room_id = self._restricted_room(
            self.alice,
            self.alice_tok,
            [{"type": "m.room_membership", "room_id": space_id}],
        )
        # Several users of each name can invite
        for localpart, name in (("ann", PRIMARY), ("amy", PRIMARY), ("ben", SECOND)):
            user_id, tok = self._register(localpart, name)
            self.helper.invite(room_id, self.alice, user_id, tok=self.alice_tok)
            self.helper.join(room_id, user_id, tok=tok)
        self.helper.invite(room_id, self.alice, self.bob, tok=self.alice_tok)
        self.helper.join(room_id, self.bob, tok=self.bob_tok)
        admins = [self.alice, self.bob, f"@ann:{PRIMARY}", f"@amy:{PRIMARY}"]
        self.helper.send_state(
            room_id,
            EventTypes.PowerLevels,
            {"users": dict.fromkeys(admins, 100), "invite": 50},
            tok=self.alice_tok,
        )
        carol, carol_tok = self._register("carol", SECOND)
        self.helper.join(space_id, carol, tok=carol_tok)
        self.helper.join(room_id, carol, tok=carol_tok)
        member = self.get_success(
            self.hs.get_storage_controllers().state.get_current_state_event(
                room_id, EventTypes.Member, carol
            )
        )
        assert member is not None
        self.assertEqual(member.content["join_authorised_via_users_server"], self.bob)
        self.assertIn(SECOND, member.signatures)
        self.assertNotIn(PRIMARY, member.signatures)

    def test_restricted_join_never_tried_remotely_via_own_names(self) -> None:
        """A restricted join that no local user can authorise is not tried
        over federation via another of our own names."""
        room_id = self._restricted_room(
            self.bob, self.bob_tok, [{"type": "org.example.unknown"}]
        )
        state_ids = self.get_success(
            self.hs.get_storage_controllers().state.get_current_state_ids(room_id)
        )
        self.assertEqual(
            self.get_success(
                self.hs.get_room_member_handler()._should_perform_remote_join(
                    self.alice,
                    room_id,
                    [],
                    {},
                    is_partial_state_room=False,
                    is_host_in_room=True,
                    partial_state_before_join=state_ids,
                )
            ),
            (True, []),
        )
        fed_client = self.hs.get_federation_client()
        destinations: list[str] = []

        async def make_membership_event(
            candidates: list[str], *args: object, **kwargs: object
        ) -> object:
            destinations.extend(candidates)
            raise SynapseError(400, "stop here")

        fed_client.make_membership_event = make_membership_event  # type: ignore[method-assign,assignment]
        channel = self.make_request(
            "POST",
            f"/_matrix/client/v3/join/{room_id}",
            {},
            access_token=self.alice_tok,
        )
        self.assertEqual(channel.code, 404, channel.json_body)
        self.assertEqual(destinations, [])

    def test_remote_join_into_room_another_name_is_in(self) -> None:
        """A remote join into a room the second name is in is a full join
        that keeps the room's forward extremities (stock: wiped, and a partial
        state join requested)."""
        room_id = self._bob_room()
        extremities = self.get_success(self.store.get_latest_event_ids_in_room(room_id))
        self.assertTrue(extremities)
        join = make_event_from_dict(
            {
                "room_id": room_id,
                "type": EventTypes.Member,
                "sender": self.alice,
                "state_key": self.alice,
                "content": {"membership": "join"},
                "origin_server_ts": self.clock.time_msec(),
                "depth": 10,
                "prev_events": list(extremities),
                "auth_events": [],
                "hashes": {"sha256": "x"},
                "signatures": {},
            },
            ROOM_VERSION,
        )
        fed_client = self.hs.get_federation_client()
        fed_client.make_membership_event = AsyncMock(  # type: ignore[method-assign]
            return_value=(REMOTE, join, ROOM_VERSION)
        )
        send_join_kwargs: list[JsonDict] = []

        async def send_join(*args: object, **kwargs: object) -> object:
            send_join_kwargs.append(kwargs)
            raise SynapseError(400, "stop here")

        fed_client.send_join = send_join  # type: ignore[method-assign,assignment]
        self.get_failure(
            self.hs.get_federation_handler().do_invite_join(
                [REMOTE], room_id, self.alice, {"membership": "join"}
            ),
            SynapseError,
        )
        self.assertEqual(len(send_join_kwargs), 1)
        self.assertFalse(send_join_kwargs[0]["partial_state"])
        self.assertEqual(
            self.get_success(self.store.get_latest_event_ids_in_room(room_id)),
            extremities,
        )

    def test_summary_and_hierarchy_of_room_second_name_is_in(self) -> None:
        """The client room summary and hierarchy of rooms only the second name
        is in are answered locally."""
        space_id = self._bob_room(
            is_public=True,
            extra_content={"creation_content": {"type": RoomTypes.SPACE}},
        )
        child_id = self._bob_room(is_public=True)
        self.helper.send_state(
            space_id,
            EventTypes.SpaceChild,
            {"via": [SECOND]},
            tok=self.bob_tok,
            state_key=child_id,
        )
        channel = self.make_request(
            "GET",
            f"/_matrix/client/v1/rooms/{space_id}/hierarchy",
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(
            {r["room_id"] for r in channel.json_body["rooms"]}, {space_id, child_id}
        )
        channel = self.make_request(
            "GET",
            f"/_matrix/client/v1/room_summary/{child_id}",
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["room_id"], child_id)

    def test_remote_room_lookups_as_users_name(self) -> None:
        """Hierarchy, summary and knock lookups of remote rooms, and MatrixRTC
        token requests, are made as the requesting user's own name."""
        fed_client = self.hs.get_federation_client()
        seen: list[tuple[str, str | None]] = []

        async def make_query(*args: object, **kwargs: object) -> JsonDict:
            seen.append(("query", current_federation_origin()))
            return {"room_id": f"!r:{REMOTE}", "servers": [REMOTE]}

        async def get_room_hierarchy(*args: object, **kwargs: object) -> object:
            seen.append(("hierarchy", current_federation_origin()))
            raise SynapseError(400, "stop here")

        async def make_membership_event(*args: object, **kwargs: object) -> object:
            # Sets its origin itself (tested in test_multi_domain)
            raise SynapseError(400, "stop here")

        fed_client.make_query = make_query  # type: ignore[method-assign]
        fed_client.get_room_hierarchy = get_room_hierarchy
        fed_client.make_membership_event = make_membership_event  # type: ignore[method-assign,assignment]

        alias = urllib.parse.quote(f"#x:{REMOTE}")
        for method, path in (
            ("GET", f"/_matrix/client/v1/rooms/!h:{REMOTE}/hierarchy?via={REMOTE}"),
            ("GET", f"/_matrix/client/v1/room_summary/{alias}"),
            ("POST", f"/_matrix/client/v3/knock/{alias}"),
        ):
            self.make_request(
                method, path, {} if method == "POST" else b"", access_token=self.bob_tok
            )
        self.assertEqual(
            seen,
            [
                ("hierarchy", SECOND),
                ("query", SECOND),
                ("hierarchy", SECOND),
                ("query", SECOND),
            ],
        )

        livekit = self.hs.get_matrixrtc_livekit_handler()
        origins: list[str | None] = []

        async def send_direct_request(*args: object, **kwargs: object) -> JsonDict:
            origins.append(current_federation_origin())
            return {"jwt": "token"}

        livekit._federation_client.send_direct_request = send_direct_request  # type: ignore[method-assign]
        with (
            patch.object(
                livekit._store,
                "check_local_user_in_room",
                AsyncMock(return_value=True),
            ),
            patch.object(
                livekit._store, "is_host_joined", AsyncMock(return_value=True)
            ),
        ):
            jwt = self.get_success(
                livekit.get_token(
                    create_requester(self.bob),
                    REMOTE,
                    "wss://sfu.remote.example",
                    f"!r:{REMOTE}",
                    "m.call#room",
                    "member",
                )
            )
        self.assertEqual(jwt, "token")
        self.assertEqual(origins, [SECOND])

    def test_missing_events_fetched_as_name_in_room(self) -> None:
        """Events fetched one by one for a room (e.g. the missing prev_event
        while resyncing the state of a partial-state room after a join, which
        runs in the background with no origin set) are asked for as a name in
        the room. Other servers refuse /event to a server not in the room."""
        room_id = self._bob_room()
        fed_client = self.hs.get_federation_client()
        origins: list[str | None] = []

        async def get_pdu(*args: object, **kwargs: object) -> None:
            origins.append(current_federation_origin())
            return None

        fed_client.get_pdu = get_pdu  # type: ignore[method-assign]
        self.get_success(
            self.hs.get_federation_event_handler()._get_events_and_persist(
                destination=REMOTE, room_id=room_id, event_ids=["$missing"]
            )
        )
        self.assertEqual(origins, [SECOND])

    def test_partial_state_resync_as_name_in_room(self) -> None:
        """The background resync of a partial-state room (started after a
        join, or on startup) runs as a name in the room, not the primary."""
        room_id = self._bob_room()
        handler = self.hs.get_federation_handler()
        origins: list[str | None] = []

        async def update_current_state(*args: object, **kwargs: object) -> None:
            origins.append(current_federation_origin())

        with (
            patch.object(
                handler.store,
                "get_partial_state_events_batch",
                AsyncMock(return_value=[]),
            ),
            patch.object(
                handler.store, "clear_partial_state_room", AsyncMock(return_value=1)
            ),
            patch.object(
                handler.state_handler, "update_current_state", update_current_state
            ),
            patch.object(
                handler._device_handler, "handle_room_un_partial_stated", AsyncMock()
            ),
            patch.object(handler._notifier, "on_un_partial_stated_room", AsyncMock()),
        ):
            self.get_success(
                handler._sync_partial_state_room(REMOTE, frozenset(), room_id)
            )
        self.assertEqual(origins, [SECOND])

    def test_filter_events_for_all_our_names(self) -> None:
        """Filtering events for the set of all our names shows what any one of
        them may see; each name is judged by its own users' memberships."""
        room_id = self._bob_room(
            extra_content={
                "initial_state": [
                    {
                        "type": EventTypes.RoomHistoryVisibility,
                        "state_key": "",
                        "content": {"history_visibility": "joined"},
                    }
                ]
            }
        )
        # The primary has been in the room, but is not at the event
        self.helper.invite(room_id, self.bob, self.alice, tok=self.bob_tok)
        self.helper.join(room_id, self.alice, tok=self.alice_tok)
        self.helper.leave(room_id, self.alice, tok=self.alice_tok)
        event_id = self.helper.send(room_id, "hi", tok=self.bob_tok)["event_id"]
        event = self.get_success(self.store.get_event(event_id))

        def visible_to(target: str | frozenset[str]) -> list[EventBase]:
            return self.get_success(
                filter_events_for_server(
                    self.hs.get_storage_controllers(),
                    target,
                    self.hs.hostnames,
                    [event],
                    redact=False,
                    filter_out_erased_senders=False,
                    filter_out_remote_partial_state_events=True,
                )
            )

        self.assertEqual(
            [e.event_id for e in visible_to(frozenset(self.hs.hostnames))], [event_id]
        )
        self.assertEqual(visible_to(frozenset({PRIMARY, REMOTE})), [])
        self.assertEqual(visible_to(PRIMARY), [])


class MultiDomainFederationSenderTestCase(
    _SecondUserMixin, unittest.HomeserverTestCase
):
    """The outgoing federation queue with several local names."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        self.sent_to: list[str] = []

        async def send_transaction(transaction: Any, *args: object) -> JsonDict:
            self.sent_to.append(transaction.destination)
            return {}

        transport = Mock(spec=["send_transaction"])
        transport.send_transaction.side_effect = send_transaction
        return self.setup_test_homeserver(federation_transport_client=transport)

    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["federation_sender_instances"] = None
        _add_second_name(config)
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.alice, self.alice_tok = self._register("alice", PRIMARY)
        self.bob, self.bob_tok = self._register("bob", SECOND)

    def test_events_never_sent_to_our_own_names(self) -> None:
        """Events in a room shared by our names are not sent over federation
        to any of them."""
        room_id = self.helper.create_room_as(self.alice, tok=self.alice_tok)
        self.helper.invite(room_id, self.alice, self.bob, tok=self.alice_tok)
        self.helper.join(room_id, self.bob, tok=self.bob_tok)
        self.helper.send(room_id, "hi", tok=self.alice_tok)
        self.reactor.advance(10)
        self.assertEqual(self.sent_to, [])
        destinations = self.get_success(
            self.store.db_pool.simple_select_onecol(
                "destination_rooms", {"room_id": room_id}, "destination"
            )
        )
        self.assertEqual(destinations, [])

    def test_device_updates_after_partial_join_skip_our_names(self) -> None:
        """Device list updates replayed when a room becomes fully stated go to
        remote servers only, not to another of our names."""
        handler: Any = self.hs.get_device_handler()
        store = handler.store
        pokes = AsyncMock()
        with (
            patch.object(
                handler.device_list_updater,
                "handle_room_un_partial_stated",
                AsyncMock(),
            ),
            patch.object(
                store,
                "get_join_event_id_and_device_lists_stream_id_for_partial_state",
                AsyncMock(return_value=("$join", 0)),
            ),
            patch.object(
                store,
                "get_device_list_changes_in_room",
                AsyncMock(return_value={(self.alice, "DEV")}),
            ),
            patch.object(
                handler._state_storage,
                "get_state_ids_for_event",
                AsyncMock(return_value={}),
            ),
            patch.object(
                store, "get_partial_current_state_ids", AsyncMock(return_value={})
            ),
            patch.object(
                store,
                "get_current_hosts_in_room",
                AsyncMock(return_value=frozenset({PRIMARY, SECOND, REMOTE})),
            ),
            patch.object(
                store,
                "get_partial_state_servers_at_join",
                AsyncMock(return_value=frozenset()),
            ),
            patch.object(store, "add_device_list_outbound_pokes", pokes),
        ):
            self.get_success(handler.handle_room_un_partial_stated("!r:test"))
        pokes.assert_called_once()
        self.assertEqual(pokes.call_args.kwargs["hosts"], {REMOTE})

    def test_queue_splits_presence_and_receipts_by_origin(self) -> None:
        """Presence and receipt EDUs queued for a remote go as one EDU per
        user's name, each with that name as origin."""
        queue = PerDestinationQueue(self.hs, TransactionManager(self.hs), REMOTE)
        queue.send_presence(
            [
                UserPresenceState.default(self.alice),
                UserPresenceState.default(self.bob),
            ],
            start_loop=False,
        )
        for user_id in (self.alice, self.bob):
            queue.queue_read_receipt(
                ReadReceipt(
                    room_id="!r:test",
                    receipt_type="m.read",
                    user_id=user_id,
                    event_ids=["$e"],
                    thread_id=None,
                    data={"ts": 1},
                )
            )
        prepared = self.get_success(queue._prepare_main_queue_transaction())
        assert prepared is not None
        edus = {(edu.edu_type, edu.origin): edu.content for edu in prepared.edus}
        self.assertEqual(
            set(edus),
            {
                ("m.presence", PRIMARY),
                ("m.presence", SECOND),
                ("m.receipt", PRIMARY),
                ("m.receipt", SECOND),
            },
        )
        self.assertEqual(
            [p["user_id"] for p in edus[("m.presence", SECOND)]["push"]], [self.bob]
        )
        self.assertEqual(
            list(edus[("m.receipt", SECOND)]["!r:test"]["m.read"]), [self.bob]
        )

    def test_edus_without_pdus_get_a_transaction_per_origin(self) -> None:
        """EDUs of an origin with no PDUs in the batch still go, in a
        transaction of their own origin."""
        edus = [
            Edu(origin=origin, destination=REMOTE, edu_type="x", content={})
            for origin in (SECOND, PRIMARY)
        ]
        batches = TransactionManager(self.hs)._split_by_origin([], edus)
        self.assertEqual(batches, [(SECOND, [], [edus[0]]), (PRIMARY, [], [edus[1]])])


class SingleDomainTransactionsAreStockTestCase(unittest.HomeserverTestCase):
    def test_one_transaction_with_a_single_name(self) -> None:
        """Without additional names a batch is one transaction, as in stock
        Synapse, whatever its senders and EDU origins."""
        pdu = make_event_from_dict(
            {
                "room_id": "!r:test",
                "type": "m.room.message",
                "sender": f"@c:{REMOTE}",
                "content": {},
                "origin_server_ts": 1,
                "depth": 1,
                "prev_events": [],
                "auth_events": [],
                "hashes": {"sha256": "x"},
                "signatures": {},
            },
            ROOM_VERSION,
        )
        edu = Edu(origin=PRIMARY, destination=REMOTE, edu_type="x", content={})
        self.assertEqual(
            TransactionManager(self.hs)._split_by_origin([pdu], [edu]),
            [(PRIMARY, [pdu], [edu])],
        )
