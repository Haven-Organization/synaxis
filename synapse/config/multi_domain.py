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

import email.utils
import hashlib
import os
import urllib.parse
from typing import TYPE_CHECKING, Any, Iterable

import attr
from signedjson.key import generate_signing_key, read_signing_keys, write_signing_keys
from signedjson.types import SigningKey

from synapse.types import JsonDict
from synapse.util.stringutils import parse_and_validate_server_name, random_string

from ._base import Config, ConfigError, read_file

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

# The `email` options an additional name may set to send its mail through an
# account of its own, with their types. Any it leaves out keep the value of
# the top-level `email` section. `smtp_pass_path` reads the password from a file.
EMAIL_OPTIONS: dict[str, type] = {
    "smtp_host": str,
    "smtp_port": int,
    "smtp_user": str,
    "smtp_pass": str,
    "smtp_pass_path": str,
    "require_transport_security": bool,
    "enable_tls": bool,
    "force_tls": bool,
    "tlsname": str,
    "notif_from": str,
    "app_name": str,
}


def _host_of_url(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def _default_hosts(server_name: str, public_baseurl: str) -> set[str]:
    """The HTTP hosts that address `server_name` unless configured otherwise."""
    # A server name may carry a port; a Host header compares without one.
    host = urllib.parse.urlsplit("//" + server_name).hostname or server_name
    return {host.lower(), _host_of_url(public_baseurl)}


def _default_signing_key_path(config_dir_path: str, server_name: str) -> str:
    return os.path.join(config_dir_path, server_name + ".signing.key")


# Synaxis: the client-facing options an `additional_server_names` entry may
# override, and their types. Options left out keep the top-level value.
CLIENT_OPTIONS = {
    "turn_uris": "str_list",
    "turn_shared_secret": "str",
    "turn_shared_secret_path": "str",
    "turn_username": "str",
    "turn_password": "str",
    "matrix_rtc": "dict",
    "extra_well_known_client_content": "dict",
    "default_identity_server": "str",
    "admin_contact": "str",
    "server_notices": "dict",
}

# Synaxis: the `server_notices` options an additional name may override
SERVER_NOTICES_OPTIONS = (
    "system_mxid_display_name",
    "system_mxid_avatar_url",
    "room_name",
    "room_avatar_url",
    "room_topic",
)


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
        email_overrides: dict[str, dict[str, Any]] = {}
        client_overrides: dict[str, dict[str, Any]] = {}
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
            email_overrides[server_name] = self._read_email_options(
                entry.get("email", {}), path + ("email",)
            )
            client_overrides[server_name] = self._read_client_options(entry, path)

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

        # Whether a room's "local addresses" (`GET /rooms/{roomId}/aliases`)
        # list aliases on all of our names. Off by default: each user sees
        # only the aliases on their own name, so that a room's addresses do
        # not reveal which names share this deployment.
        list_all = config.get("additional_server_names_list_all_local_aliases", False)
        if not isinstance(list_all, bool):
            raise ConfigError(
                "Must be true or false",
                ("additional_server_names_list_all_local_aliases",),
            )
        self.list_all_local_aliases: bool = list_all

        # Whether all of our names share one public room directory. Off by
        # default: each name lists its own rooms (`RoomListHandler`), so that
        # comparing two names' directories does not reveal that they share
        # this deployment.
        shared = config.get("additional_server_names_shared_room_directory", False)
        if not isinstance(shared, bool):
            raise ConfigError(
                "Must be true or false",
                ("additional_server_names_shared_room_directory",),
            )
        self.shared_room_directory: bool = shared

        # Whether accounts work only through their own name's hosts: access
        # tokens, logins (with a full user ID, a bare username or an email
        # address) and password resets addressed to another name's host are
        # refused as unknown, as a server of its own would. Off by default:
        # an account works through any of the names' hosts, and a bare
        # username on one name's host may log into the only account of that
        # username on another. Requests to unknown hosts are never refused.
        strict = config.get("additional_server_names_strict_hosts", False)
        if not isinstance(strict, bool):
            raise ConfigError(
                "Must be true or false", ("additional_server_names_strict_hosts",)
            )
        self.strict_hosts: bool = strict

        # Whether the federation version endpoint reports stock Synapse and its
        # version instead of Synaxis. Off by default. Synaxis is a rare fork
        # made to serve several names, so two names reporting it hint that
        # they share a deployment; reporting Synapse avoids that.
        as_synapse = config.get("additional_server_names_report_as_synapse", False)
        if not isinstance(as_synapse, bool):
            raise ConfigError(
                "Must be true or false",
                ("additional_server_names_report_as_synapse",),
            )
        self.report_as_synapse: bool = as_synapse

        # Settings that let users of different names see each other's things
        # again, each off by default (README.md "Separation between names").
        def flag(key: str) -> bool:
            value = config.get(key, False)
            if not isinstance(value, bool):
                raise ConfigError("Must be true or false", (key,))
            return value

        # Serve media under any of our names, whoever uploaded it.
        self.shared_media = flag("additional_server_names_shared_media")
        # Profiles, profile updates in sync and device names of other names'
        # users, as for users of one's own name.
        self.shared_profiles = flag("additional_server_names_shared_profiles")
        # Let users create and delete aliases on any of our names.
        self.aliases_on_any_name = flag("additional_server_names_aliases_on_any_name")
        # Previews (peeking) and reports of rooms only other names are in.
        self.shared_room_previews = flag("additional_server_names_shared_room_previews")
        self.shared_server_notices = flag(
            "additional_server_names_shared_server_notices"
        )
        self.shared_bridges = flag("additional_server_names_shared_bridges")
        self.shared_threepids = flag("additional_server_names_shared_threepids")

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
        # The `email` options each additional name overrides (MULTI_DOMAIN.md);
        # the email section is read after this one, so they are merged where
        # they are used (`SendEmailHandler`, `Mailer`).
        self.email_overrides: dict[str, dict[str, Any]] = email_overrides
        # The client-facing options each additional name overrides
        # (CLIENT_OPTIONS); see `client_option`.
        self.client_overrides: dict[str, dict[str, Any]] = client_overrides
        # Added to the device-list stream IDs sent over federation for each
        # name's users (`m.device_list_update` EDUs and `/user/devices`). The
        # stream is shared by all names; without an offset, a server watching
        # two of our names would see one sequence interleaved between them.
        # The primary keeps its IDs as in stock Synapse; the offsets of the
        # others are fixed by their names, so they survive restarts.
        self.device_list_stream_offsets: dict[str, int] = {
            primary: 0,
            **{
                n: 1_000_000_000
                + int.from_bytes(hashlib.sha256(n.encode()).digest()[:4], "big") * 1000
                for n in self.additional_server_names
            },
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

    def client_option(self, server_name: str | None, key: str, default: Any) -> Any:
        """Synaxis: the value of a client-facing option (CLIENT_OPTIONS) for
        one of our names: its own if its `additional_server_names` entry sets
        one, else `default` (the top-level value)."""
        if server_name is None:
            return default
        return self.client_overrides.get(server_name, {}).get(key, default)

    def _read_client_options(
        self, entry: dict[str, Any], path: tuple[str, ...]
    ) -> dict[str, Any]:
        """Synaxis: read the client-facing options an additional name may
        override, so that what its users are told (TURN and MatrixRTC
        servers, well-known content, the admin contact) need not name
        another of our names."""
        options: dict[str, Any] = {}
        for key, kind in CLIENT_OPTIONS.items():
            if key not in entry:
                continue
            value = entry[key]
            if kind == "str_list":
                if not isinstance(value, list) or not all(
                    isinstance(v, str) for v in value
                ):
                    raise ConfigError("Must be a list of strings", path + (key,))
            elif kind == "str":
                if not isinstance(value, str):
                    raise ConfigError("Must be a string", path + (key,))
            elif kind == "dict":
                if not isinstance(value, dict):
                    raise ConfigError("Must be a mapping", path + (key,))
            options[key] = value
        if "turn_shared_secret_path" in options:
            if "turn_shared_secret" in options:
                raise ConfigError(
                    "Give turn_shared_secret or turn_shared_secret_path, not both",
                    path,
                )
            options["turn_shared_secret"] = read_file(
                options.pop("turn_shared_secret_path"),
                path + ("turn_shared_secret_path",),
            ).strip()
        for key in options.get("server_notices", {}):
            if key not in SERVER_NOTICES_OPTIONS:
                raise ConfigError(
                    "Unknown option; known are " + ", ".join(SERVER_NOTICES_OPTIONS),
                    path + ("server_notices", key),
                )
        if "matrix_rtc" in options:
            transports = options.pop("matrix_rtc").get("transports", [])
            if not isinstance(transports, list) or not all(
                isinstance(t, dict) for t in transports
            ):
                raise ConfigError(
                    "Must be a list of mappings", path + ("matrix_rtc", "transports")
                )
            options["matrix_rtc_transports"] = transports
        return options

    def _read_email_options(
        self, options: object, path: tuple[str, ...]
    ) -> dict[str, Any]:
        if not isinstance(options, dict):
            raise ConfigError("Must be a mapping", path)
        result: dict[str, Any] = {}
        for key, value in options.items():
            expected = EMAIL_OPTIONS.get(key)
            if expected is None:
                raise ConfigError(
                    "Unknown option; known are " + ", ".join(EMAIL_OPTIONS),
                    path + (key,),
                )
            # bool is a subclass of int; a port of `true` is a mistake
            if not isinstance(value, expected) or (
                expected is int and isinstance(value, bool)
            ):
                raise ConfigError(f"Must be of type {expected.__name__}", path + (key,))
            result[key] = value
        if "smtp_pass" in result and "smtp_pass_path" in result:
            raise ConfigError(
                "Set smtp_pass or smtp_pass_path, not both", path + ("smtp_pass",)
            )
        if "smtp_pass_path" in result:
            result["smtp_pass"] = read_file(
                result.pop("smtp_pass_path"), path + ("smtp_pass_path",)
            ).strip()
        if "notif_from" in result:
            if "@" not in email.utils.parseaddr(result["notif_from"])[1]:
                raise ConfigError("Invalid notif_from address", path + ("notif_from",))
        return result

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
