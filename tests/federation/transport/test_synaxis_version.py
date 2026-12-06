#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: the federation version endpoint reports the fork's name and version."""

import re

from synapse.util import SYNAPSE_VERSION
from synapse.util.synaxis_version import SYNAXIS_FULL_VERSION, SYNAXIS_VERSION

from tests import unittest


class SynaxisVersionTests(unittest.FederatingHomeserverTestCase):
    def test_federation_version(self) -> None:
        channel = self.make_request("GET", "/_matrix/federation/v1/version")
        self.assertEqual(200, channel.code, channel.json_body)
        self.assertEqual(
            {"name": "Synaxis", "version": SYNAXIS_FULL_VERSION},
            channel.json_body["server"],
        )

    @unittest.override_config({"additional_server_names_report_as_synapse": True})
    def test_federation_version_as_synapse(self) -> None:
        channel = self.make_request("GET", "/_matrix/federation/v1/version")
        self.assertEqual(200, channel.code, channel.json_body)
        self.assertEqual(
            {"name": "Synapse", "version": SYNAPSE_VERSION},
            channel.json_body["server"],
        )

    def test_full_version_format(self) -> None:
        # <ours>+synapse.<upstream release>, with no git details.
        self.assertRegex(
            SYNAXIS_FULL_VERSION, r"^\d+\.\d+\.\d+\+synapse\.\d+\.\d+\.\d+$"
        )
        self.assertTrue(SYNAXIS_FULL_VERSION.startswith(SYNAXIS_VERSION + "+"))
        upstream = SYNAXIS_FULL_VERSION.split("+synapse.", 1)[1]
        self.assertTrue(re.match(re.escape(upstream) + r"\b", SYNAPSE_VERSION))
