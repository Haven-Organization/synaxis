#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: receipts sent while a room was partial-state reach eager syncs."""

from twisted.internet.testing import MemoryReactor

from synapse.api.constants import ReceiptTypes
from synapse.rest import admin
from synapse.rest.client import login, receipts, room, sync
from synapse.server import HomeServer
from synapse.types import JsonDict
from synapse.util.clock import Clock

from tests import unittest


class SyncPartialStateReceiptsTestCase(unittest.HomeserverTestCase):
    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        receipts.register_servlets,
        sync.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.alice = self.register_user("alice", "pass")
        self.alice_tok = self.login("alice", "pass")
        self.bob = self.register_user("bob", "pass")
        self.bob_tok = self.login("bob", "pass")

    def _sync(self, since: str | None) -> JsonDict:
        path = "/sync" if since is None else f"/sync?since={since}"
        channel = self.make_request("GET", path, access_token=self.bob_tok)
        self.assertEqual(channel.code, 200, channel.json_body)
        return channel.json_body

    def _receipt_event_ids(self, body: JsonDict, room_id: str) -> set[str]:
        room_body = body.get("rooms", {}).get("join", {}).get(room_id, {})
        return {
            event_id
            for event in room_body.get("ephemeral", {}).get("events", [])
            if event["type"] == "m.receipt"
            for event_id in event["content"]
        }

    def test_receipt_during_partial_state_is_synced_afterwards(self) -> None:
        room_id = self.helper.create_room_as(self.alice, tok=self.alice_tok)
        self.helper.join(room_id, self.bob, tok=self.bob_tok)
        event_id = self.helper.send(room_id, "hello", tok=self.alice_tok)["event_id"]

        self.get_success(
            self.store.store_partial_state_room(room_id, {"other"}, 0, "other")
        )
        since = self._sync(None)["next_batch"]

        # The receipt arrives while the room is partial-state, so the eager
        # sync below leaves the room out but moves past the receipt.
        channel = self.make_request(
            "POST",
            f"/rooms/{room_id}/receipt/{ReceiptTypes.READ}/{event_id}",
            {},
            access_token=self.alice_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        body = self._sync(since)
        self.assertNotIn(room_id, body.get("rooms", {}).get("join", {}))

        self.get_success(self.store.clear_partial_state_room(room_id))
        body = self._sync(body["next_batch"])
        self.assertIn(room_id, body["rooms"]["join"])
        self.assertEqual(self._receipt_event_ids(body, room_id), {event_id})
