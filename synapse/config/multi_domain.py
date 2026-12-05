#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""Synaxis: serving several server names from one deployment.

`server_name` stays the primary name and behaves exactly as in stock Synapse.
`additional_server_names` lists the other names this deployment is the
homeserver for, each with its own signing key and public base URL. See
`MULTI_DOMAIN.md`.
"""

import os
import urllib.parse
from typing import TYPE_CHECKING, Any, Iterable

import attr
from signedjson.key import generate_signing_key, read_signing_keys, write_signing_keys
from signedjson.types import SigningKey

from synapse.types import JsonDict
from synapse.util.stringutils import parse_and_validate_server_name, random_string

from ._base import Config, ConfigError

if TYPE_CHECKING:
    from .key import VerifyKeyWithExpiry


@attr.s(frozen=True, slots=True, auto_attribs=True)
class AdditionalServerName:
    server_name: str
    public_baseurl: str
    signing_keys: list[SigningKey]
    old_signing_keys: dict[str, "VerifyKeyWithExpiry"]
    hosts: frozenset[str]


@attr.s(frozen=True, slots=True, auto_attribs=True)
class RegistrationSettings:
    """The registration options that can differ between server names."""

    enable_registration: bool
    registration_requires_token: bool
    enable_registration_without_verification: bool


# The keys an entry's `registration` mapping may set. Any it leaves out keep the
# value of the top-level option of the same name.
REGISTRATION_OPTIONS = tuple(attr.fields_dict(RegistrationSettings))


def _host_of_url(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def _default_hosts(server_name: str, public_baseurl: str) -> set[str]:
    """The HTTP hosts that address `server_name` unless configured otherwise."""
    # A server name may carry a port; a Host header compares without one.
    host = urllib.parse.urlsplit("//" + server_name).hostname or server_name
    return {host.lower(), _host_of_url(public_baseurl)}


def _default_signing_key_path(config_dir_path: str, server_name: str) -> str:
    return os.path.join(config_dir_path, server_name + ".signing.key")


class MultiDomainConfig(Config):
    section = "multi_domain"

    def read_config(
        self, config: JsonDict, config_dir_path: str, **kwargs: Any
    ) -> None:
        primary = self.root.server.server_name

        entries = config.get("additional_server_names") or []
        if not isinstance(entries, list):
            raise ConfigError("Must be a list", ("additional_server_names",))

        self.additional_server_names: dict[str, AdditionalServerName] = {}
        registrations: dict[str, RegistrationSettings] = {}
        for i, entry in enumerate(entries):
            path = ("additional_server_names", str(i))
            if not isinstance(entry, dict):
                raise ConfigError("Must be a mapping", path)

            server_name = entry.get("server_name")
            if not isinstance(server_name, str):
                raise ConfigError("Must be a string", path + ("server_name",))
            try:
                parse_and_validate_server_name(server_name)
            except ValueError as e:
                raise ConfigError(str(e), path + ("server_name",))
            if server_name == primary or server_name in self.additional_server_names:
                raise ConfigError(
                    f"{server_name} is configured more than once",
                    path + ("server_name",),
                )

            public_baseurl = entry.get("public_baseurl", f"https://{server_name}/")
            if not isinstance(public_baseurl, str):
                raise ConfigError("Must be a string", path + ("public_baseurl",))
            if not public_baseurl.endswith("/"):
                public_baseurl += "/"

            if "signing_key" in entry:
                # Inline, like the primary's `signing_key`
                try:
                    signing_keys = read_signing_keys([entry["signing_key"]])
                except Exception as e:
                    raise ConfigError(
                        f"Invalid signing key: {e}", path + ("signing_key",)
                    )
            else:
                signing_key_path = entry.get("signing_key_path")
                if signing_key_path is None:
                    assert config_dir_path is not None
                    signing_key_path = _default_signing_key_path(
                        config_dir_path, server_name
                    )
                signing_keys = self.root.key.read_signing_keys(
                    signing_key_path, ".".join(path + ("signing_key_path",))
                )
            old_signing_keys = self.root.key.read_old_signing_keys(
                entry.get("old_signing_keys")
            )

            hosts = _default_hosts(server_name, public_baseurl)
            extra_hosts = entry.get("hosts", [])
            if not isinstance(extra_hosts, list) or not all(
                isinstance(h, str) for h in extra_hosts
            ):
                raise ConfigError("Must be a list of strings", path + ("hosts",))
            hosts.update(h.lower() for h in extra_hosts)

            registration = entry.get("registration", {})
            if not isinstance(registration, dict):
                raise ConfigError("Must be a mapping", path + ("registration",))
            for key, value in registration.items():
                if key not in REGISTRATION_OPTIONS:
                    raise ConfigError(
                        "Unknown option; known are " + ", ".join(REGISTRATION_OPTIONS),
                        path + ("registration", key),
                    )
                if not isinstance(value, bool):
                    raise ConfigError(
                        "Must be true or false", path + ("registration", key)
                    )
            registrations[server_name] = RegistrationSettings(
                **{
                    key: registration.get(key, getattr(self.root.registration, key))
                    for key in REGISTRATION_OPTIONS
                }
            )

            self.additional_server_names[server_name] = AdditionalServerName(
                server_name=server_name,
                public_baseurl=public_baseurl,
                signing_keys=signing_keys,
                old_signing_keys=old_signing_keys,
                hosts=frozenset(hosts),
            )

        # Whether to check, at startup and periodically, that every name answers
        # as itself through the public route (synapse/handlers/multi_domain.py).
        self_check = config.get("additional_server_names_self_check", True)
        if not isinstance(self_check, bool):
            raise ConfigError(
                "Must be true or false", ("additional_server_names_self_check",)
            )
        self.self_check: bool = self_check

        # Every name we are the homeserver for, the primary included.
        self.server_names: frozenset[str] = frozenset(
            [primary, *self.additional_server_names]
        )

        # Per-name views that include the primary, so callers need no special case.
        self.signing_keys: dict[str, list[SigningKey]] = {
            primary: self.root.key.signing_key,
            **{n: a.signing_keys for n, a in self.additional_server_names.items()},
        }
        self.old_signing_keys: dict[str, dict[str, "VerifyKeyWithExpiry"]] = {
            primary: self.root.key.old_signing_keys,
            **{n: a.old_signing_keys for n, a in self.additional_server_names.items()},
        }
        # Registration options of each name: an additional name may override the
        # top-level ones, so that, say, one name takes sign-ups with a token while
        # another takes none.
        self.registration: dict[str, RegistrationSettings] = {
            primary: RegistrationSettings(
                **{
                    key: getattr(self.root.registration, key)
                    for key in REGISTRATION_OPTIONS
                }
            ),
            **registrations,
        }
        self.public_baseurls: dict[str, str] = {
            primary: self.root.server.public_baseurl,
            **{n: a.public_baseurl for n, a in self.additional_server_names.items()},
        }

        # Which of our names an HTTP request addresses, by the host it was sent
        # to (the Host header, without port). This is how requests that carry no
        # other context are told apart, most importantly
        # `/_matrix/key/v2/server`: with `.well-known` delegation the host is
        # the delegated one, so every name needs a host of its own.
        # Unknown hosts address the primary, as in stock Synapse.
        self.server_name_by_host: dict[str, str] = {}
        self._add_hosts(
            primary,
            _default_hosts(primary, self.root.server.public_baseurl),
            ("server_name",),
        )
        for i, (name, additional) in enumerate(self.additional_server_names.items()):
            self._add_hosts(
                name, additional.hosts, ("additional_server_names", str(i), "hosts")
            )

    def _add_hosts(
        self, server_name: str, hosts: Iterable[str], path: tuple[str, ...]
    ) -> None:
        for host in hosts:
            other = self.server_name_by_host.setdefault(host, server_name)
            if other != server_name:
                raise ConfigError(
                    f"Host {host!r} would address both {other} and {server_name}; "
                    "every server name needs hosts of its own",
                    path,
                )

    def generate_files(self, config: dict[str, Any], config_dir_path: str) -> None:
        """Create a signing key for each additional name that has none yet."""
        for entry in config.get("additional_server_names") or []:
            if not isinstance(entry, dict) or not isinstance(
                entry.get("server_name"), str
            ):
                continue  # read_config reports the error
            if "signing_key" in entry:
                continue  # inline key, nothing to generate
            signing_key_path = entry.get(
                "signing_key_path",
                _default_signing_key_path(config_dir_path, entry["server_name"]),
            )
            if not self.path_exists(signing_key_path):
                print("Generating signing key file %s" % (signing_key_path,))
                with open(
                    signing_key_path, "w", opener=lambda p, f: os.open(p, f, mode=0o640)
                ) as signing_key_file:
                    key_id = "a_" + random_string(4)
                    write_signing_keys(
                        signing_key_file, (generate_signing_key(key_id),)
                    )
