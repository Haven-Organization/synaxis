# Synaxis

**One Matrix homeserver, several server names.**

Synaxis is a fork of [Synapse](https://github.com/element-hq/synapse), the
Matrix homeserver. Its defining feature is **multi-domain support**: a single
deployment can be the homeserver for `example.org` and `example.com` (and more)
at the same time, with one database, one media store and one set of workers,
and without storing anything twice.

The current release is **Synaxis 0.2.0**, based on **Synapse v1.167.0** (full
version `0.2.0+synapse.1.167.0`). Synaxis tracks upstream Synapse releases.
Everything not described here behaves exactly like stock Synapse, so the
[upstream documentation](https://element-hq.github.io/synapse/latest/) applies
as is. The original Synapse README is kept in [README.rst](README.rst).

- [Multi-domain support](#multi-domain-support)
- [Other changes from stock Synapse](#other-changes-from-stock-synapse)
- [Installing](#installing)
- [Versioning and maintenance](#versioning-and-maintenance)
- [License](#license)

## Multi-domain support

### Why

With stock Synapse, every server name needs its own homeserver: its own
database, media store, workers and upgrades. When users of two of your names
share rooms, which is the usual case for a community or an organisation with
more than one domain, each server stores its own full copy of those rooms and
the two servers federate with each other for every message, typing
notification and read receipt.

With Synaxis, those names are one server:

- **Nothing is stored twice.** A room your names share exists once: one copy of
  each event, one copy of each media file.
- **No federation between your own names.** A message from `@alice:example.org`
  is visible to `@bob:example.com` the moment it is stored.
- **One deployment to run.** One database, one media store, one set of workers,
  one upgrade.

### What each name looks like from outside

To clients and to the rest of the federation, every name is a complete,
independent homeserver:

- its own users, its own signing key, its own `/.well-known` files and its own
  client and federation endpoints;
- events, requests and EDUs are signed by the name they belong to: an event by
  its sender's name, typing and receipts by their user's name, requests about a
  room by a name of yours that is in the room;
- each name joins, leaves and is banned from rooms on its own, and server ACLs
  apply to each name separately;
- the same username can exist on every name: `@alice:example.org` and
  `@alice:example.com` are separate accounts. Logging in with a bare username
  picks the account on the name you log in through.

When several of your names are in a room, other servers deliver everything to
each of them, often at the same moment. Synaxis accepts those copies in
parallel without slowing the senders down, and handles each event and EDU once.

### Setting it up

`server_name` stays as it is and becomes the **primary** name. Additional names
are listed in `homeserver.yaml`, each with its own signing key:

```yaml
server_name: example.org
signing_key_path: /etc/synapse/example.org.signing.key

additional_server_names:
  - server_name: example.com
    signing_key_path: /etc/synapse/example.com.signing.key
    public_baseurl: https://matrix.example.com/
    # Optional: further HTTP hosts that address this name
    hosts: [matrix.example.com]
    # Optional: registration options of this name. Any left out keep the
    # top-level value.
    registration:
      enable_registration: true
      registration_requires_token: true
      enable_registration_without_verification: false
    # Optional: send this name's mail through an account of its own. Any
    # option left out keeps the value of the top-level `email` section.
    email:
      smtp_host: smtp.example.com
      smtp_user: noreply@example.com
      smtp_pass_path: /etc/synapse/example.com.smtp_pass
      notif_from: "%(app)s <noreply@example.com>"
      app_name: Example
    # Optional: what this name's users are told, if it differs from the
    # top level (which is used for any left out).
    turn_uris: ["turn:turn.example.com:3478?transport=udp"]
    turn_shared_secret_path: /etc/synapse/example.com.turn_secret
    matrix_rtc:
      transports:
        - type: livekit
          livekit_service_url: https://call.example.com/livekit/jwt
    extra_well_known_client_content: {}
    default_identity_server: https://id.example.com
    admin_contact: mailto:admin@example.com
    server_notices:
      system_mxid_display_name: Example notices
```

A missing signing key is generated with `--generate-keys`, as for the primary.

Then, for every additional name:

1. **Give it HTTP hosts of its own.** Some requests, such as other servers
   fetching `/_matrix/key/v2/server`, say nothing about which name they are
   for except the host they were sent to. A name is addressed by its server
   name, the host of its `public_baseurl` and any `hosts` listed, and a host
   can belong to one name only.
2. **Pass the `Host` header through** your reverse proxy, on the client and
   the federation listeners.
3. **Publish its delegation** (`/.well-known/matrix/server` and `client`, or
   SRV records) as for any homeserver. Synaxis serves the right well-known for
   each host itself if requests reach it.

A misconfigured proxy is caught early instead of failing silently:

- **Self-check.** Shortly after startup and every 6 hours, Synaxis fetches each
  name's keys through the public route, the way other servers do, and logs an
  error naming the likely cause if a name answers as another one or cannot be
  reached.
- **Fail closed.** Registration, login with a bare username and username
  availability refuse requests whose host addresses none of your names, so a
  broken proxy cannot create accounts on the wrong name.
- **Admin API.** `GET /_synapse/admin/v1/multi_domain` shows the last check of
  every name and any unknown hosts seen; add `?check=true` to run the check
  now.

### Separation between names

By default each name looks like a server of its own, to its users and to
other servers. Where mixing the names is useful, a top-level switch (all off
by default) lets their users see each other's things again:

| Setting | When on |
| --- | --- |
| `additional_server_names_list_all_local_aliases` | A room's local addresses list every name's aliases |
| `additional_server_names_shared_room_directory` | One public room directory for all names |
| `additional_server_names_aliases_on_any_name` | Users create and delete aliases on any name |
| `additional_server_names_shared_profiles` | Profiles, profile updates and device names of other names' users are shown as for one's own |
| `additional_server_names_shared_media` | Every file is served under every name |
| `additional_server_names_shared_room_previews` | Users preview and report rooms only other names are in |
| `additional_server_names_shared_server_notices` | Every name's notices come from the primary's notices user |
| `additional_server_names_shared_bridges` | Every bridge's protocols are listed and queried for every name's users |
| `additional_server_names_shared_threepids` | An email address or phone number belongs to one account across all names |

Two more switches, also off by default, separate the names further:

| Setting | When on |
| --- | --- |
| `additional_server_names_strict_hosts` | Logins, password resets and tokens work only through the account's own name's hosts |
| `additional_server_names_report_as_synapse` | The federation version endpoint reports stock Synapse |

What other servers see (transaction IDs, device-list stream IDs, key server
signatures, answers to requests about rooms, users and aliases) is always
kept per name: mixing it would only show that the names share a deployment.
Likewise, what a user looks up on other servers (remote media, room
directories, aliases, room summaries and space hierarchies) is asked as the
user's own name.

### Requirements and limits

- **One worker for all incoming `/send` requests.** Duplicate deliveries are
  recognised inside the process that receives them, so every federation
  `/send` request, for every name, must reach the same process (the main
  process or a single federation worker).
- **SSO, OIDC, SAML and CAS logins** work on the primary name only; their
  callback URLs are tied to one public base URL. Password login works on
  every name.
- **Matrix Authentication Service** (delegated auth) is supported on the
  primary name only, because its API identifies users by localpart alone.
- **Application services** work on every name. A registration file may set
  `synaxis_server_name` to the name its users belong to; without it, the
  primary is used, as in stock Synapse.
- **The user directory is separate per name.** Each name lists its own users
  and finds the other names' users the way it finds remote users, through
  shared rooms.
- **Other names' users are treated as remote** for profiles and devices: a
  profile lookup across names follows `allow_profile_lookup_over_federation`,
  profile updates in sync (`include_profile_updates_in_sync`) cover only the
  user's own name, and device names across names follow
  `allow_device_name_lookup_over_federation`. Set
  `additional_server_names_shared_profiles: true` to treat them as local
  again.
- **Server notices** are sent by each name's own notices user
  (`@<system_mxid_localpart>:<the user's name>`); the notices user of every
  name is reserved. A name's `server_notices` mapping may set its own
  `system_mxid_display_name`, `system_mxid_avatar_url`, `room_name`,
  `room_avatar_url` and `room_topic`. Set
  `additional_server_names_shared_server_notices: true` to send every
  name's notices from the primary's notices user.
- **Bridges per name.** Users see and query only the bridges (application
  service protocols, `/thirdparty/...`) whose sender is on their own name.
  Set `additional_server_names_shared_bridges: true` to show every bridge
  to everyone.
- **Finding users by server name.** In the admin users list
  (`GET /_synapse/admin/v2/users`, used by synapse-admin's search box), a
  `name` search containing `@` or `:` matches the whole user ID:
  `:example.com` lists that name's users, `@bob:example.com` finds one.
  Other searches match the localpart or display name, as in stock Synapse.
- **Mail per name.** The top-level `email` section works as in stock Synapse
  and is what the primary uses. An additional name may override `smtp_host`,
  `smtp_port`, `smtp_user`, `smtp_pass` (or `smtp_pass_path`, a file holding
  it), `require_transport_security`, `enable_tls`, `force_tls`, `tlsname`,
  `notif_from` and `app_name`. Registration, password reset and
  notification mails for its users are then sent through that account under
  that name. Templates and client links (`client_base_url`,
  `invite_client_location`) are shared.
- **Local addresses per name.** A room's local addresses
  (`GET /rooms/{roomId}/aliases`, the "Local Addresses" list in Element)
  show each user only the aliases on their own name, so the list does not
  reveal which names share a deployment. Set
  `additional_server_names_list_all_local_aliases: true` to list the
  aliases on every name instead. Published addresses (the room's canonical
  alias and alternative aliases) are room state and visible to everyone, as
  in stock Synapse. Users create and delete aliases on their own name only;
  server admins manage every name's aliases. Set
  `additional_server_names_aliases_on_any_name: true` to let users use any
  name.
- **Email addresses and phone numbers per name.** Each name's accounts may
  use the same address, as on separate servers: registering or adding an
  address checks only the name the account is on, and adding it to another
  account of the same name moves it there, as in stock Synapse. Logging in
  or resetting a password by address finds the account of the host's name,
  or, without `additional_server_names_strict_hosts`, the only account
  that has it. The admin API's lookup by address
  (`/_synapse/admin/v1/threepid/<medium>/users/<address>`) takes
  `?server_name=` to pick a name's account (the primary's by default). Set
  `additional_server_names_shared_threepids: true` to keep each address to
  one account across all names, as before.
- **Accounts tied to their name's hosts (optional).** By default an account
  works through any of your names' hosts, and a bare username on one name's
  host logs into the only account of that username on another. Set
  `additional_server_names_strict_hosts: true` so that logins, password
  resets and access tokens work only through the account's own name's
  hosts, as on a separate server.
- **Reporting as Synapse (optional).** The federation version endpoint
  reports `Synaxis` and its version. As the fork exists to serve several
  names, two names reporting it hint that they share a deployment; set
  `additional_server_names_report_as_synapse: true` to report stock Synapse
  and the upstream version instead.
- **Media per name.** Media is served only under the name of the user who
  uploaded it (`mxc://<that name>/...`), to clients and to other servers,
  as on a separate server. URL preview images, shared by all names, are
  served under any. Set `additional_server_names_shared_media: true` to
  serve every file under every name.
- **Room previews per name.** A user can preview (read without joining) a
  world-readable room, or report a room, only if a user of their own name
  has been in it, as on a separate server, which has no way to peek into
  rooms it is not in. Server announcement rooms are readable from every
  name. Set `additional_server_names_shared_room_previews: true` to let
  every name's users preview and report any local room.
- **A public room directory per name.** Each name lists its own rooms, to
  its users, to visitors of its host and to other servers, so comparing two
  names' directories does not reveal that they share a deployment. A room
  belongs to the name of its main address (canonical alias) if that is one
  of yours, otherwise to the name of whoever created it, otherwise to the
  primary. Set `additional_server_names_shared_room_directory: true` for one
  directory listing every name's rooms, as in stock Synapse.
- **Client settings per name.** An additional name may set its own
  `turn_uris`, `turn_shared_secret` (or `turn_shared_secret_path`),
  `turn_username`, `turn_password`, `matrix_rtc` transports,
  `extra_well_known_client_content`, `default_identity_server` and
  `admin_contact`, so its users are not told another name's hostnames.
  Anything left out keeps the top-level value.
- **Registration options per name** are `enable_registration`,
  `registration_requires_token` and
  `enable_registration_without_verification`. Everything else about
  registration (captcha, email or phone, guest access) is set once for all
  names. Registration tokens are shared: a token is accepted on every name
  that asks for one.

### Compatibility and migration

- **With a single server name, nothing changes.** None of the multi-domain
  code paths run, and Synaxis behaves like the Synapse release it is based on.
- **One schema change.** Multi-domain support adds no tables. It changes one:
  an email address or phone number is unique per account instead of across
  the deployment, so each name's accounts can use the same one. An existing
  Synapse database becomes the primary name as it is: add
  `additional_server_names` and restart.
- **Going back to stock Synapse** keeps the primary name.
  `POST /_synapse/admin/v1/multi_domain/retire` deactivates an additional
  name's users and, once they have left their rooms, deletes their accounts;
  then remove `additional_server_names` and install stock Synapse. History
  stays, as for any departed user. Before starting stock Synapse, restore
  its unique constraint on addresses (see MULTI_DOMAIN.md, "Migration").

The design, every decision and the implementation notes are in
[MULTI_DOMAIN.md](MULTI_DOMAIN.md).

## Other changes from stock Synapse

### HTTP Range requests for media

Stock Synapse always sends the whole file, so seeking in audio and video does
not work in Chromium-based clients such as Element Desktop. Synaxis answers
`Range` requests on media downloads with `206 Partial Content`
(`416 Range Not Satisfiable` for an out-of-bounds range) and advertises
`Accept-Ranges: bytes`.

- Applies to media read from local disk: the primary media store or a
  `FileStorageProviderBackend` copy. Other storage providers (S3 and similar)
  still serve the full file.
- A single byte range is supported, which is what browsers send when seeking.
  Anything else is ignored and gets the full file.

### Remote media on the legacy endpoints is fetched over federation

When a client asks for remote media through the old unauthenticated endpoints
(`/_matrix/media/v3/download` and `/_matrix/media/v3/thumbnail`, also `r0`),
stock Synapse fetches it from the origin server with the deprecated
unauthenticated media protocol. Many servers, including matrix.org, no longer
serve that protocol, so those requests fail with a 404.

Synaxis fetches over the authenticated federation media endpoint first and
falls back to the old protocol only if the origin does not support the new
one. What the client receives is unchanged. This matters mostly for servers
that set `enable_authenticated_media: false` to keep older clients working.

### Optional fallback for remote media through another homeserver

Some origin servers refuse media requests from particular homeservers, for
example behind a WAF that blocks their address range. Synaxis can retry a
failed remote media fetch through the client-server API of another homeserver
where you have an account. It is off unless configured:

```yaml
remote_media_fetch_fallback:
  enabled: true
  homeserver_url: "https://matrix.example.org"
  access_token: "<access token of your account on that homeserver>"
```

The fallback is only tried after the normal fetch has failed. The access token
is a credential for that account, so keep your `homeserver.yaml` private.

### Per-user upload size limits

Server admins can give individual users a different maximum upload size than
`max_upload_size`, larger or smaller, through an admin API that works like
the [rate limit override API](https://element-hq.github.io/synapse/latest/admin_api/user_admin_api.html#override-ratelimiting-for-users).
Overrides are stored in the database and take effect immediately.

```sh
# Set (size in bytes)
curl -X POST -H "Authorization: Bearer <admin token>" \
  -d '{"max_upload_size": 2147483648}' \
  https://example.com/_synapse/admin/v1/users/@alice:example.com/override_upload_size

# Show (`{}` when the user has no override)
curl -H "Authorization: Bearer <admin token>" \
  https://example.com/_synapse/admin/v1/users/@alice:example.com/override_upload_size

# Remove, returning the user to `max_upload_size`
curl -X DELETE -H "Authorization: Bearer <admin token>" \
  https://example.com/_synapse/admin/v1/users/@alice:example.com/override_upload_size
```

The largest value the API accepts is set in the config, and defaults to
`max_upload_size`, so overrides can only lower the limit until this is
raised:

```yaml
max_upload_size: 50M
max_upload_size_override_limit: 4G
```

Synapse checks each request's size against a cap fixed at startup, so this
config value is what lets the large uploads through; it also raises that cap
for all requests on the listener. A reverse proxy in front of Synapse has its
own limit (nginx `client_max_body_size`), which must also allow the size.

- Only local users can have an override.
- Applies to `/upload` and to the asynchronous `/create` + `PUT /upload`.
- `/_matrix/client/v1/media/config` (and the legacy `/_matrix/media/v3/config`)
  reports each user's own limit. A `get_media_config_for_user` module callback,
  if configured, still takes precedence.

### Per-user download size limits

Synapse refuses to fetch remote media larger than `max_upload_size` from other
servers. Synaxis lets admins give individual users a different limit, larger or
smaller, with an admin API that works the same way as the upload one:

```sh
# Set (size in bytes)
curl -X POST -H "Authorization: Bearer <admin token>" \
  -d '{"max_download_size": 2147483648}' \
  https://example.com/_synapse/admin/v1/users/@alice:example.com/override_download_size

# Show (`{}` when the user has no override)
curl -H "Authorization: Bearer <admin token>" \
  https://example.com/_synapse/admin/v1/users/@alice:example.com/override_download_size

# Remove, returning the user to `max_upload_size`
curl -X DELETE -H "Authorization: Bearer <admin token>" \
  https://example.com/_synapse/admin/v1/users/@alice:example.com/override_download_size
```

The largest value the API accepts defaults to `max_upload_size`, and is raised
in the config:

```yaml
max_download_size_override_limit: 4G
```

- The limit decides how large a file Synapse fetches from the remote server
  when that user is the first to ask for it. Once fetched, the file is cached
  and served to everyone, as usual.
- Applies to remote downloads and thumbnails. The authenticated
  `/_matrix/client/v1/media` endpoints always know the user. The legacy
  `/_matrix/media` endpoints use the user's limit only when the request carries
  a valid access token, and the default otherwise.
- Only local users can have an override.

### Media deduplication

Off by default. When it is on, a background job finds local uploads whose
contents are the same as an earlier upload's, and replaces each one's file with
a hard link to the earlier file. Uploads are stored and answered as usual, so
it adds nothing to the time an upload takes.

```yaml
media_deduplication:
  enabled: true
  # How often the job looks at new uploads (default 1h)
  interval: 1h
```

An admin can also run the job once over all media, with the background job
enabled or not:

```sh
# Start
curl -X POST -H "Authorization: Bearer <admin token>" \
  -d '{"hash_unhashed": true, "rate": 20000000}' \
  https://example.com/_synapse/admin/v1/media/deduplicate

# Progress: {"running": true, "linked": 85, "freed_bytes": 912000000, "hashed": 1200, "missing": 3}
curl -H "Authorization: Bearer <admin token>" \
  https://example.com/_synapse/admin/v1/media/deduplicate
```

- It first links every upload that has a hash to the earliest upload with the
  same contents.
- With `"hash_unhashed": true`, it then also hashes the uploads without a hash
  (Synapse stores one for each upload only since 1.128), and links them as it
  goes. `rate` limits how fast files are read for that, in bytes a second
  (default 20000000). `missing` counts uploads whose file is not on disk or not
  of the stored length; they stay without a hash.
- It runs in the process that answers the request and does not resume after a
  restart: start it again, and it carries on with what is left. Starting it
  while it runs returns 409.

For both:

- Every media ID keeps its own database row and file path, so downloads,
  deletion, quarantine and media retention work as before. Deleting one media
  ID removes one link, and the data goes with the last one. Rolling back to
  stock Synapse is safe: it sees ordinary files.
- Uploads match when their SHA-256 hash (which Synapse stores for each upload
  since 1.128) and their length are the same. Quarantined media, URL preview
  media and thumbnails are left alone.
- Files in encrypted rooms are encrypted with a new key each time they are
  sent, so they never match: only media from unencrypted rooms is shared.
- It needs local media storage, and all of `media_store_path` on one
  filesystem. The background job runs on the instance named by
  `media_instance_running_background_jobs`, or on the main process if that is
  not set. If the main process does not serve media, set it to a media worker.
- After a restart, the background job's first pass looks at all media again. Files already
  linked are skipped after a quick check, so this is cheap.
- Backups have to keep hard links (`rsync -H`, for example), or the copies
  come back as separate files.

### Reported name and version

The federation version endpoint (`/_matrix/federation/v1/version`), which
federation testers, server lists and client developer tools display, reports
`{"name": "Synaxis", "version": "0.2.0+synapse.1.167.0"}`. The `Server` header,
the User-Agent of outgoing requests and the admin API's `server_version` keep
the Synapse version, so tools that read it to decide what the server supports
keep working.

### No endless state resync for rooms that were left

Synapse joins large rooms with part of their state first and fetches the rest
in the background. If every local user leaves before that finishes, other
servers refuse to send the state, and stock Synapse tries again, and fails, on
every start. Synaxis skips the resync at startup for rooms no local user is in;
a new join starts it again.

### Joins after an invite over federation reach the other servers

When a user of a server already in a room is invited from another server, and
joins before that server has sent the invite in a transaction, Synapse builds
the join on top of the invite, which has no room state yet. Looking up the state
at the join's parents then came back empty, unless the other parent happened to
be cached, so a federation sender worker could send the join to no server at
all. Synaxis looks up the state of the other parents on their own.

### Read receipts are not lost while a room's state is fetched

Clients that do not lazy-load members do not see a room joined with part of its
state until the rest has been fetched, but stock Synapse moves their sync past
read receipts sent in it meanwhile, so those never reach them. Synaxis sends all
of a room's read receipts with the sync in which the room first appears.

## Installing

### Arch Linux

Each [release](https://github.com/Haven-Organization/synaxis/releases) has an
Arch Linux package, `synaxis-<version>-x86_64.pkg.tar.zst`. It uses the same
paths, systemd units (`synapse.service`, `synapse-worker@.service`), `synapse`
user and Python module as Arch's `matrix-synapse` package, and takes its place.
It is also on the AUR in three forms:

- [`synaxis`](https://aur.archlinux.org/packages/synaxis) builds the latest
  release from source;
- [`synaxis-bin`](https://aur.archlinux.org/packages/synaxis-bin) installs the
  release's prebuilt package;
- [`synaxis-git`](https://aur.archlinux.org/packages/synaxis-git) builds the
  latest commit on `develop`.

**Switching from Arch's `matrix-synapse`:**

1. Download the package and check it against `SHA256SUMS`.
2. Install it, or the AUR package, and answer yes when asked to remove
   `matrix-synapse`:

   ```sh
   pacman -U synaxis-0.2.0+synapse.1.167.0-1-x86_64.pkg.tar.zst
   ```

3. If you edited `/etc/synapse/log_config.yaml`, pacman has saved your copy as
   `log_config.yaml.pacsave` while removing `matrix-synapse`. Put it back:

   ```sh
   mv /etc/synapse/log_config.yaml.pacsave /etc/synapse/log_config.yaml
   ```

4. Restart: `systemctl restart synapse.service`, and your workers if you run
   any.

That is all: `homeserver.yaml`, the database (whatever it is called), media,
signing keys and workers stay as they are. On first start Synaxis adds two
tables for the per-user size limits, which stock Synapse ignores.

- Switch to a Synaxis release based on the same Synapse version as your
  `matrix-synapse` (shown after `+synapse.` in the version), or a newer one.
  Going to a newer Synapse version runs its database migrations, as any Synapse
  upgrade does.
- `pacman -Syu` does not replace Synaxis with `matrix-synapse` again. Install
  new Synaxis releases the same way.
- **Going back** is the same in reverse: `pacman -U` Arch's `matrix-synapse`
  package of the same Synapse version (it is in `/var/cache/pacman/pkg/`), answer
  yes to removing `synaxis`, move `log_config.yaml.pacsave` back if you
  edited that file, and restart. If you added
  `additional_server_names`, retire those names first (see
  [Compatibility and migration](#compatibility-and-migration)).

To build the package yourself, see `packaging/arch/`.

### From source

Build and install Synaxis the same way as Synapse from source; see the
[upstream installation guide](https://element-hq.github.io/synapse/latest/setup/installation.html).
The Python package name (`matrix-synapse`), module name (`synapse`) and
configuration format are unchanged, so Synaxis is a drop-in replacement for the
Synapse release it is based on: an existing deployment keeps its database,
media and configuration, and multi-domain support is switched on later by
adding `additional_server_names`.

## Versioning and maintenance

A Synaxis version is our own number followed by the Synapse release it is
based on: `0.1.0+synapse.1.166.0` is Synaxis 0.1.0 on Synapse 1.166.0. Releases
are tagged `synaxis-v<version>`.

How the changes are tracked, how versions are bumped and how upstream releases
are merged is described in [SYNAXIS.md](SYNAXIS.md).

## License

Synaxis is licensed only under the
[GNU Affero General Public License v3.0 or later](LICENSE-AGPL-3.0).

Upstream Synapse is also offered by Element under a separate commercial
license. That option does not exist for Synaxis: the commercial license file and
the license metadata that referred to it have been removed, and the dual
licensing described in [README.rst](README.rst) applies to Element's Synapse,
not to this fork.

Synapse is developed by Element and the Matrix.org Foundation. Synaxis is not
affiliated with or endorsed by either.
