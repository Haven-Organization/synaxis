#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: state groups of a set of events, one of which has none."""

from twisted.internet.testing import MemoryReactor

from synapse.api.constants import EventTypes, Membership
from synapse.events import EventBase
from synapse.events.snapshot import EventContext
from synapse.rest import admin
from synapse.rest.client import login, room
from synapse.server import HomeServer
from synapse.util.clock import Clock

from tests import unittest
from tests.test_utils.event_injection import create_event


class StateGroupLookupTestCase(unittest.HomeserverTestCase):
    """A local join to a room the server is in, after an invite over federation
    that has not been sent to us in a transaction yet, has the out-of-band
    invite (an outlier, without a state group) among its prev_events
    (`EventBuilder`). The hosts at those prev_events are where the federation
    sender sends the join."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.storage = hs.get_storage_controllers()
        self.alice = self.register_user("alice", "pass")
        tok = self.login("alice", "pass")
        self.room_id = self.helper.create_room_as(self.alice, tok=tok)
        self.latest = self.get_success(
            self.store.get_prev_events_for_room(self.room_id)
        )

    def _out_of_band_invite(self) -> EventBase:
        event, _ = self.get_success(
            create_event(
                self.hs,
                room_id=self.room_id,
                type=EventTypes.Member,
                sender="@inviter:remote.example",
                state_key="@bob:test",
                content={"membership": Membership.INVITE},
                prev_event_ids=self.latest,
                auth_event_ids=[],
            )
        )
        event.internal_metadata.outlier = True
        event.internal_metadata.out_of_band_membership = True
        self.get_success(
            self.storage.persistence.persist_event(  # type: ignore[union-attr]
                event, EventContext.for_outlier(self.storage)
            )
        )
        return event

    def test_event_without_state_group_leaves_out_only_itself(self) -> None:
        invite = self._out_of_band_invite()
        prevs = [*self.latest, invite.event_id]
        # Nothing cached, as on a federation sender seeing the join first.
        self.store._get_state_group_for_event.invalidate_all()

        groups = self.get_success(self.storage.state.get_state_group_for_events(prevs))
        self.assertEqual(set(groups), set(self.latest))

        hosts = self.get_success(
            self.hs.get_state_handler().get_hosts_in_room_at_events(self.room_id, prevs)
        )
        self.assertEqual(hosts, frozenset({"test"}))
