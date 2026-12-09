#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: no startup state resync for rooms with no local users."""

from unittest.mock import AsyncMock, Mock, patch

from twisted.internet.defer import ensureDeferred

from synapse.storage.databases.main.room import PartialStateResyncInfo

from tests import unittest


class PartialStateResyncTestCase(unittest.FederatingHomeserverTestCase):
    def test_resume_skips_rooms_without_local_users(self) -> None:
        """
        Synaxis: on startup, the state resync is not resumed for a partial-state
        room that no local user is still in, since remote servers would refuse
        it. Rooms with a local user are resumed as before.
        """
        fed_handler = self.hs.get_federation_handler()
        store = self.hs.get_datastores().main

        resync_info = {
            "!left:example.com": PartialStateResyncInfo(
                joined_via="example.com", servers_in_room={"example.com"}
            ),
            "!joined:example.com": PartialStateResyncInfo(
                joined_via="example.com", servers_in_room={"example.com"}
            ),
        }
        local_users = {"!left:example.com": [], "!joined:example.com": ["@alice:test"]}

        async def get_local_users_in_room(room_id: str) -> list[str]:
            return local_users[room_id]

        mock_start = Mock()
        with (
            patch.object(
                store,
                "get_partial_state_room_resync_info",
                AsyncMock(return_value=resync_info),
            ),
            patch.object(
                store,
                "get_local_users_in_room",
                Mock(side_effect=get_local_users_in_room),
            ),
            patch.object(fed_handler, "_start_partial_state_room_sync", mock_start),
        ):
            d = ensureDeferred(fed_handler._resume_partial_state_room_sync())
            # it sleeps briefly after starting each resync
            self.reactor.advance(0.1)
            self.get_success(d)

        mock_start.assert_called_once_with(
            initial_destination="example.com",
            other_destinations={"example.com"},
            room_id="!joined:example.com",
        )
