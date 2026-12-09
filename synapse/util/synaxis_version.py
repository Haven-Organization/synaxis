#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: the fork's own version (see "Versioning" in SYNAXIS.md).

The full version is `<SYNAXIS_VERSION>+synapse.<upstream Synapse version>`, for
example `0.1.0+synapse.1.166.0`. It is what the federation version endpoint
reports. Everything else (the Server header, the User-Agent of outgoing
requests, the admin API's server_version) keeps the Synapse version, so tools
that read it to decide what the server supports keep working.
"""

import importlib.metadata

SYNAXIS_VERSION = "0.2.0"
"""Bumped for every release: minor for a new feature, patch for fixes or an
upstream merge on its own. The package build checks it matches `pkgver`."""


def _upstream_version() -> str:
    """The Synapse release this build is based on, without git details."""
    try:
        return importlib.metadata.version("matrix-synapse")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


SYNAXIS_FULL_VERSION = f"{SYNAXIS_VERSION}+synapse.{_upstream_version()}"
