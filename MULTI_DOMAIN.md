# Multi-domain Synaxis (design)

Status: released in Synaxis 0.1.0 (Synapse v1.166.0). All phases are
implemented; the full test suite also passes with test users on an additional
name. It has been tested live with two server names in large federated rooms,
and runs in production with two names. A summary for users is in
[README.md](README.md).

## Goal

One Synaxis deployment (one database, one media store, the usual workers) is
the homeserver for several Matrix server names at once, for example
`example.org` and `example.com`:

- Each name is a full Matrix homeserver to clients and to federation: its own
  users, its own signing key, its own `/.well-known`, joins and leaves rooms on
  its own.
- Nothing is stored twice. A room that users of several of our names are in
  exists once: one copy of each event, one copy of each media file, one row per
  user.
- The names never federate with each other. They share the database, so a
  message sent by `@a:example.org` is visible to `@b:example.com` the
  moment it is persisted.

## Constraints

1. **Stay close to stock Synapse.** Same code structure, narrow edits, and no
   changes to existing tables, with one exception: the unique constraint on
   `user_threepids` (see Storage). Upstream merges must stay manageable.
2. **Migration in and out stays possible.** A stock Synapse database works
   unchanged as a multi-domain database. The primary name keeps behaving
   exactly like stock `server_name`.
3. **Mistakes must be loud.** A forgotten spot must not silently act as the
   wrong domain.

## Core model

### Names

- `server_name` stays as it is and is the **primary** name.
- A new option lists the **additional** names, each with its own signing key
  and its own public base URL:

  ```yaml
  server_name: example.org
  signing_key_path: /etc/synapse/example.org.signing.key
  additional_server_names:
    - server_name: example.com
      signing_key_path: /etc/synapse/example.com.signing.key
      public_baseurl: https://matrix.example.com/
      # Optional: further HTTP hosts that address this name
      hosts: [matrix.example.com]
  ```

  `signing_key_path` defaults to `<config dir>/<name>.signing.key`, and a
  missing key file is generated with `--generate-keys`, like the primary's.
  `old_signing_keys` can be set per name too.

- **Every name needs HTTP hosts of its own.** Some requests carry nothing but
  the host they were sent to. The most important is
  `GET /_matrix/key/v2/server`, which has no parameter saying whose keys are
  wanted. With `.well-known` delegation, other servers send it to the
  delegated host, so two names delegated to the same host could not be told
  apart. Each name is addressed by its server name, the host of its
  `public_baseurl`, and any `hosts` listed; a host may belong to one name
  only (a config error otherwise). Requests to unknown hosts address the
  primary, as in stock Synapse. The reverse proxy must pass the `Host`
  header through.

- **A misconfigured proxy must not fail silently.** If the `Host` header is
  not passed through, every name looks like the primary, and nothing on our
  side would notice: other servers would just get the primary's keys for the
  additional names and reject them. So, when additional names are configured:
  - **Self-check.** Shortly after startup and every 6 hours, the server
    fetches `/_matrix/key/v2/server` of every name through the public route
    (DNS, `.well-known` delegation, reverse proxy), the way other servers do,
    and expects that name's own keys back. A name that answers as another one,
    serves other keys, or cannot be reached is logged as an error that names
    the likely causes.
  - **Unknown hosts.** A request whose host addresses none of our names is
    still handled as the primary (stock behaviour), but logged as a warning,
    at most once per host every 10 minutes, with a request count.
  - **Admin API.** `GET /_synapse/admin/v1/multi_domain` shows the last check
    per name and the unknown hosts seen; `?check=true` runs the check now.
  - **From phase 1, fail closed.** Operations that pick a name from the host
    alone (registration, login with a bare username, username availability)
    refuse requests to unknown hosts instead of assuming the primary, so a
    broken proxy cannot create accounts on the wrong name.

- The primary is a storage and compatibility detail, not a default identity.
  It is used only for:
  - the stock `server_name` meaning: startup checks, the replication
    deployment name, metrics labels, macaroon location;
  - a short, documented list of operations that have no domain context
    (remote media fetched for an unauthenticated request, a request with an
    unknown Host header). URL previews are built and cached once with the
    primary's name in their image URI, which is rewritten to the requesting
    user's name on the way out. As a notary key server, Synaxis
    signs as the name whose host the query was sent to, unless
    `key_server_signing_keys_path` gives the notary keys of its own.

  Everything that acts for a user, a room or an addressed name derives the name
  from that context and never reads `hs.hostname`.

### "Ours" versus "which of ours"

The audit (see "Audit") sorts every single-name assumption into three kinds:

- **Ours?** `is_mine`, `is_mine_id`, `is_mine_server_name` (`synapse/server.py`)
  become set lookups. About 250 call sites are fixed by that alone. About 35
  places compare with `hs.hostname` directly or exclude "ourselves" from a
  host list; they change to the same set test.
- **Which of ours?** About 60 places pick an identity: signing, transaction
  and EDU origin, user-ID construction, mxc URIs, room IDs and aliases. The
  rule for each:

  | Context | Name used |
  | --- | --- |
  | An event | the sender's domain |
  | An EDU (typing, receipts, presence, device lists, to-device) | the domain of the user it is about |
  | A client request | the authenticated user's domain; before login, the Host header |
  | An inbound federation request | the `destination` it was signed for |
  | An outbound request about a room (backfill, state, missing events) | a name of ours that is joined to the room |
  | No context (documented list only) | the primary |

- **Structural.** About 15 items need real redesign; they are covered below.

A helper, `hs.get_server_name_for(user_id | room_id | request)`, centralises
these rules so the call sites stay one-line changes.

## Design by area

### Keys and signing

- Signing keys become a map from name to keys (`hs.signing_keys[name]`).
  `hs.signing_key` stays as the primary's key for untouched code.
- `EventBuilder` signs with the sender's domain and key. Event IDs for room
  versions 1 and 2, and pre-MSC4291 room IDs, embed the creator's or sender's
  domain.
- `MatrixFederationHttpClient` takes an `origin` for each request, which picks
  the X-Matrix origin and the key. The transport client methods pass it
  through.
- Countersignatures sign as the right name:
  - restricted-join authorisation as the authorising user's domain;
  - inbound invites as the invitee's domain;
  - third-party invite exchange as the inviter's domain.
- `/_matrix/key/v2/server` answers for the name in the Host header.
- **Security fix, first item of phase 0:** `Keyring._local_verify_keys` is
  keyed by key ID only. Once our names are a set, a signature by any local key
  would verify as any local name. Key it by `(server_name, key_id)`.
- Notary duties (`/_matrix/key/v2/query`) stay on the primary identity.

### Inbound federation

- The request verifier rebuilds the signed JSON with
  `destination = hs.hostname` (`federation/transport/server/_base.py:86`), so
  every request addressed to an additional name fails verification today. It
  must use the header's `destination` (falling back to the Host header for old
  senders), and pass the addressed name on to the servlets.
- When both of our names are in a room, every remote sends everything twice,
  once to each name. This cannot be prevented, but it must be handled:
  - `_active_transactions` is keyed by origin. The second concurrent
    transaction gets a 429 and the remote backs off that name. Key it by
    `(origin, destination)`.
  - Transaction dedup (`received_transactions`, the response cache) is keyed by
    `(origin, txn_id)`. Senders that number transactions per destination would
    have the second copy silently dropped. Key the cache by
    `(origin, destination, txn_id)`. In the table, store the transaction ID
    prefixed with the destination for additional names only, so the schema and
    the primary's rows stay stock.
  - Duplicate PDUs collapse by event ID. Duplicate EDUs are idempotent
    (typing, receipts, presence) or deduplicated by stream ID (device lists).

### Outbound federation

- Never send to ourselves. Every "hosts in the room minus us" drops all of our
  names (`federation/sender/__init__.py:827`, `handlers/device.py:1184,1319`,
  and the rest of the self-exclusion sites).
- **Remote servers reject an EDU unless its origin is the domain of the user
  it concerns**, so a transaction cannot mix EDUs of two of our names.
  - Keep one `PerDestinationQueue` per remote server. Sharding, the single
    transaction in flight, backoff and PDU catch-up stay per destination, as
    they are today.
  - Inside the queue, bucket pending EDUs by origin. Each iteration sends one
    transaction per origin that has data, one after another.
  - PDUs ride in the transaction whose origin is the sender's domain.
  - Device-list and to-device outboxes keep their per-destination cursor. A
    batch is read by destination, split by the user's domain, and the cursor
    advances only after every per-origin transaction in the batch succeeded.
    No outbox table changes.
- Outbound requests that only know a room (backfill, `/state_ids`,
  `/get_missing_events`, `/event`) sign as a name of ours that is joined to the
  room, because remotes answer only servers in the room and filter history by
  the requesting server.
- Gotcha: backoff is per destination, so a remote that rejects only one of our
  names (an ACL, for instance) also slows the other. Accepted for now.

### Rooms and membership

- New helper: "is any of our names joined to this room", answered from
  `local_current_membership`. Two callers that today ask with the single
  hostname would corrupt state if left alone:
  - `handlers/federation.py:685`: decides whether `clean_room_for_join` wipes
    the room's forward extremities;
  - `handlers/federation_event.py:257`: drops every inbound PDU of a room once
    the primary has left, even while another of our names is joined.
- **A second name joining a room we already have is a local join.** Synapse
  already chooses a local join when it is in the room. The join event is built
  on our current extremities and signed by the joiner's domain, so it is valid
  for every other server. It is sent out in a transaction whose origin is the
  joining name. After that, remotes see the new name as a member and start
  sending to it too. No `send_join` round trip and no second copy of the
  state. The remote-join path stays for partial-state rooms and for restricted
  rooms that none of our joined names can authorise.
- Restricted rooms: the authorising user may be on any of our names; the join
  is co-signed as that user's domain.
- Leaving: the last user of one name leaving is an ordinary local event. The
  room is dropped only when no name of ours is left in it.
- **Server ACLs.** An ACL can ban one of our names but not the other. Remotes
  enforce ACLs only on the transaction origin, and our single copy of the room
  would diverge from theirs. So events whose sender's domain is denied by the
  room's ACL are refused locally, before they are created.
- Visibility (`filter_events_for_server`) takes the set of our names where it
  filters for "us".

### Accounts and clients

- Registration, availability checks, login with a bare username, guest
  accounts and shared-secret registration use the Host header's name.
- Each name may override `enable_registration`,
  `registration_requires_token` and `enable_registration_without_verification`
  with a `registration` mapping in its `additional_server_names` entry; the
  primary uses the top-level options. `/register`, `/register/available`, the
  token validity check and email `requestToken` follow the request's name, and
  the registration flows are computed per name. Registration tokens stay one
  table: a token works on every name that asks for one. The startup check
  against open registration without verification runs for each name.
- Links and mail for consent, account renewal and phone verification use
  the user's (or the request's) name: consent URIs of additional names'
  users carry the full user ID and that name's public base URL (primary
  users keep the stock localpart URIs); the `m.login.terms` policy URL, the
  terms fallback page and the MSISDN `submit_url` use the request's name;
  renewal mail goes through the user's name's mail account and app name.
- User-initiated lookups of remote servers go out as the user's name (or,
  for requests without a login, the Host's): remote media
  (`MediaRepository._origin_for`), remote room directories, alias lookups
  (`DirectoryHandler.get_association(server_name=)`, also for joins and
  knocks by alias and auto-join), room summaries and hierarchies. This is
  set around those calls only, not for whole client requests, because
  background work started during a request inherits the origin.
- Client-facing settings: an `additional_server_names` entry may override
  `turn_uris`, `turn_shared_secret(_path)`, `turn_username`,
  `turn_password`, `matrix_rtc.transports`, `extra_well_known_client_content`,
  `default_identity_server`, `admin_contact` and some `server_notices` options (`CLIENT_OPTIONS`,
  `MultiDomainConfig.client_option`). TURN and MatrixRTC follow the user's
  name, the well-known the Host's, the admin contact (resource-limit errors
  and notices) the user's.
- Mail: an `email` mapping in an `additional_server_names` entry overrides
  the SMTP account, `notif_from` and `app_name` of the top-level `email`
  section for that name (`smtp_pass_path` reads the password from a file).
  `SendEmailHandler.send_email` takes the sending name; `Mailer` passes the
  name it already uses for links, and email pushers take the app name of the
  user's own name unless the client set a brand. Without overrides, mail is
  sent exactly as in stock Synapse.
  `register_user` gains a `server_name` argument. That also fixes an admin-API
  trap: `PUT /_synapse/admin/v2/users/@x:example.com` would otherwise
  create `@x:example.org`.
- `GET /rooms/{roomId}/aliases` lists only the aliases on the requester's
  name (filtered in `DirectoryHandler.get_aliases_for_room`), so a room's
  local addresses do not show that names share a deployment.
  `additional_server_names_list_all_local_aliases: true` lists every name's
  aliases, as stock Synapse lists all local ones. With no additional names
  nothing is filtered.
- Creating or deleting an alias on another of our names than the user's is
  refused as "Room alias must be local", as a separate server would; server
  admins are exempt, and appservices keep their namespaces.
- `/publicRooms` (client and federation) lists the directory of one name:
  on the client API the `server` asked for if it is one of ours, else the
  requester's name, else the Host's name; over federation the request's
  destination. A room belongs to the name of its canonical alias if that is
  ours, else of `rooms.creator` if ours, else the primary. Derived, not
  stored, so there is no schema change and stock Synapse reads the same
  data (`RoomWorkerStore._directory_name_clause`). The room list response
  cache is keyed by name. `additional_server_names_shared_room_directory:
  true` keeps one directory for all names.
- `home_server` in register and login responses, OpenID `matrix_server_name`,
  and `/.well-known/matrix/{client,server}` follow the user's or Host's name.
- Media uploaded by a user gets an mxc URI with that user's domain.
  `local_media_repository` has no origin column; `get_local_media_info`
  serves a file only under its uploader's name (from `user_id`), for client
  and federation downloads and thumbnails alike. Media without an uploader
  and URL preview media (`url_cache`) are served under any name.
  `additional_server_names_shared_media: true` serves every file under
  every name.
- Unsupported on additional names at first, refused with a clear error: SSO,
  OIDC, SAML and CAS logins (their callback URLs are tied to one public base
  URL).
- Application services are supported on every name. A registration file may
  name the server name its `sender_localpart` and its users belong to (a new,
  optional Synaxis key); without it, the primary is used, as in stock Synapse.
- MAS delegated auth stays primary-only: its API identifies users by localpart
  alone, so serving two names needs changes on the MAS side. Our deployment does
  not use MAS.
- The user directory is separate per name: each name treats only its own users
  as local, and finds the other names' users the way it finds remote users
  (through shared rooms).
- Profiles and devices across names follow the federation rules: a profile
  lookup from another name obeys `allow_profile_lookup_over_federation` and
  drops MSC4426 fields; profile updates in sync and in the sliding sync
  profiles extension cover only the syncing user's name; `/keys/query`
  includes device names of another name's users only with
  `allow_device_name_lookup_over_federation`.

### Storage

There are no new tables. The only change to an existing one is the unique
constraint of `user_threepids` (below). The following need code changes:

- **The same username may exist on each of our names** (decision 2,
  revised). Three stock tables still key some data by localpart alone:
  `profiles.user_id`, `user_filters.user_id` and
  `delayed_events.user_localpart`. Users of the primary keep their
  localpart there, exactly as in stock Synapse; users of an additional name
  are stored under their full user ID (`synapse.types.localpart_key`), so
  the two accounts never share a row. No schema changes: these are plain
  text columns, and their unique constraints hold. Going back to stock
  Synapse retires the additional names first, which deletes those rows.
- **The same email address or phone number may be used on each name.**
  This is the one change to a stock table's schema: `user_threepids` was
  unique on (medium, address) (`medium_address`); delta
  `95/52_synaxis_user_threepids_per_name` makes it unique on (medium,
  address, user_id) instead, and `user_add_threepid` keeps an address to
  one account per name (moving it from the name's other account, as stock
  does), or to one in all with `additional_server_names_shared_threepids`.
  `get_user_id_by_threepid` takes the name to look on
  (`server_name`, `fallback_to_other_names`); registration and adding an
  address check the account's name, login and password reset the host's
  (falling back to the only account with the address unless strict hosts
  are on), email pushers the user's, reserved MAU addresses every name's.
- **Login with a bare username** means the account on the server name of
  the host the client logs in through, if there is one; otherwise the only
  one of our names that has that username; otherwise the host's name. A
  full user ID always works. (User-interactive re-authentication has no host
  to go by; clients send the full user ID there.)
  `additional_server_names_strict_hosts: true` (off by default) ties
  accounts to their name's hosts instead: through a host of one of our
  names, logins (full user ID, bare username or email), password resets and
  access tokens work only for that name's accounts, and fail as unknown for
  the others. Requests to unknown hosts and appservice requests are not
  refused.
- `user_is_local_like_pattern` (`@%:hostname`) matches only the primary.
  Its callers must match any of our names. **One of them is a data-loss bug**:
  a purge with `delete_local_events=false` (`purge_events.py:217-222`) would
  delete the events of users on additional names.
- Media retention keeps avatars by the prefix `mxc://<hostname>/` and would
  delete additional names' avatars (`storage/databases/main/media_repository.py:420`).
- The startup check (`storage/databases/main/__init__.py:400-424`) must accept
  any configured name.
- Background updates that use the single hostname (profiles and filters
  `full_user_id`, local membership, the re-sign job) have finished long ago on
  any existing database. They keep the primary.

### Workers and replication

- The replication handshake, the Redis channel prefix and every metrics label
  keep the primary name as the deployment name.
- Federation sender sharding stays by destination.

## Migration

- **In:** a stock Synapse database becomes the primary name. Add
  `additional_server_names` and restart.
- **Out, keeping only the primary:** retire every additional name with
  `POST /_synapse/admin/v1/multi_domain/retire` (below), remove
  `additional_server_names`, restore stock Synapse's unique constraint on
  addresses, and install stock Synapse. On PostgreSQL:
  `ALTER TABLE user_threepids ADD CONSTRAINT medium_address UNIQUE (medium, address);`
  then `DROP INDEX user_threepids_medium_address_user_id;` (it fails if an
  address is still on several accounts; retiring removes the additional
  names' addresses).

  1. `{"server_name": "<name>"}` is a dry run: the name's users, the rooms
     they are still in, and those still being removed from rooms.
  2. `{"server_name": "<name>", "dry_run": false}` deactivates them all
     (`"erase": true` to GDPR-erase too), which logs them out and removes
     them from their rooms in the background. Other servers see them leave.
  3. Once a dry run shows no rooms and no one still leaving,
     `{"server_name": "<name>", "dry_run": false, "delete_accounts": true}`
     deletes their account rows (user, profile, devices, tokens, keys,
     account data, push rules, directory entries and the like). History
     stays: their events, receipts and uploaded media remain, as for any
     departed user. Without this step stock Synapse could refuse to start,
     since it checks that the first user in the database is its own.
- **Out, splitting a name to its own stock server:** export its users to a new
  server. Rooms it shares with the other names are then stored twice. That is
  unavoidable, and is what this design exists to prevent.

## Phases

| Phase | What | Done when |
| --- | --- | --- |
| 0 (done) | Config and keys: `additional_server_names`, the name-to-key map, set-based `is_mine*`, the keyring fix, per-Host key endpoint and well-knowns, inbound verification with the addressed name, self-exclusion everywhere, the "any of our names in the room" helper | With one name, the full test suite passes unchanged. With two names, each serves its own keys |
| 1 (done) | Accounts on additional names: registration, login, media URIs, user directory, localpart uniqueness | Users of both names chat in rooms that have no other server |
| 2 (done, untested against a real server) | Outbound identity: per-sender event signing, `origin` through the federation client, per-origin transactions and EDUs, membership handshakes and countersignatures | An additional-name user joins and talks in a room on a separate stock Synapse |
| 3 (done) | Shared rooms: local join of a second name, inbound dedup and concurrency keys, ACL enforcement, visibility | Both names in one federated room, every event stored once, no 429s or drops |
| 4 | Hardening: LIKE patterns, purge, media retention, run the main test suites with users on an additional name, the purge tool for migrating out | Ready for the live test |

Testing:

- unit tests per phase;
- a local federation lab: this branch plus a stock Synapse, in containers on
  one host, with test certificates;
- then the live test on new subdomains.

## Decisions

Decided 2026-11-29:

1. A primary name plus explicit context everywhere else (this document), not
   fully equal names.
2. ~~Usernames are unique across all of our names.~~ Revised 2026-11-29: the
   same username may exist on each name (`@q:example.org` and
   `@q:example.com` are separate accounts); see "Storage".
3. Unsupported on additional names at first: SSO, OIDC, SAML and CAS.
   Application services are supported on every name. MAS stays primary-only
   because of its localpart-only API.
4. The user directory is separate per name.
6. (2026-11-29) Users of a server name a room's ACL denies: stock behaviour.
   They keep receiving the room's events, cannot send, and their leave is
   dropped by servers that enforce the ACL; no relaying through an allowed
   name.

5. Server notices: one notices user per name
   (`ServerNoticesConfig.mxid_for`), each name's reserved
   (`is_notices_user`), with optional per-name display name, avatar and room
   settings; `additional_server_names_shared_server_notices` sends all
   from the primary's. Auto-join rooms are per name.


## Audit

The inventory this design is based on (four read-only audits, with file and
line references at `a35b7236a8`) is kept outside the repository in
`../multi-domain-notes/`.

## Implementation notes

### Phase 0

- `synapse/config/multi_domain.py` (new): `additional_server_names`, the
  per-name signing keys, old keys, public base URLs and the host-to-name map.
  Registered after `KeyConfig` in `synapse/config/homeserver.py`.
- `HomeServer` (`synapse/server.py`): `hostnames` (all names), set-based
  `is_mine`, `is_mine_id`, `is_mine_server_name`; `get_signing_key(name)`;
  `get_server_name_for_request(request)`.
- `Keyring._local_verify_keys` is keyed by `(server_name, key_id)`.
- `/_matrix/key/v2/server` and `/.well-known/matrix/{client,server}` answer
  for the requested host's name. The login response's `well_known` describes
  the user's own name.
- Inbound federation requests are verified for the X-Matrix `destination`
  (or the host), and `SynapseRequest.federation_destination` records it for
  later phases.
- "Ourselves" is all of our names when excluding hosts from a room's server
  list, picking servers for remote joins and knocks, checking mxc hosts, and
  filtering events for servers (`filter_events_for_server` accepts a set).
- `RoomMemberWorkerStore.is_any_host_joined` and
  `EventAuthHandler.is_local_host_in_room` answer "is any of our names in
  this room", used by every caller that asked with the primary name only
  (including the two that could corrupt a room).
- An ACL event may not deny its own sender's server name (stock: the primary).
- Pulled forward from phase 2 because it was a two-line change:
  `EventBuilderFactory` signs a local event with its sender's name and key.
- `synapse/handlers/multi_domain.py` (new): the startup and periodic self-check,
  the unknown-host warning, and the log line listing every name and its hosts.
  `synapse/rest/admin/multi_domain.py` (new): the status admin API.
- Tests: `tests/test_multi_domain.py`.

### Phase 1

- Registration (`RegistrationHandler.register_user` and `check_username` take
  a `server_name`): the client API and username availability use the
  request's host and **refuse unknown hosts** when additional names are
  configured; guests are upgraded on the name they have; the admin API
  `PUT /_synapse/admin/v2/users/<user_id>` creates the user on the name in
  the user ID; shared-secret registration uses the request's host, with
  unknown hosts (a localhost URL) meaning the primary as in stock.
- (Originally a localpart was unique across all of our names; that was
  dropped later, see decision 2.)
- Login with a bare username finds the name that has the account (it is
  unique), so the host does not matter; `home_server` and `well_known` in
  register and login responses describe the user's own name.
- Application services: the optional registration key `synaxis_server_name`
  puts the sender and its users on another of our names; a name that is not
  ours is a startup error. A sender on a foreign domain keeps stock behaviour
  (users on the primary).
- Uploads get `mxc://<uploader's name>/<id>`; the file resolves under every
  one of our names.
- The user directory is separate per name: `search_all_users` and
  `exclude_remote_users` treat users of our other names like remote users,
  found through public or shared rooms; `prefer_local_users` ranks the
  searcher's own name first.
- Delayed events (stored by localpart) are sent as the user on its own name.
- SSO, CAS and JWT logins are not advertised for additional names, and the
  SSO redirect is refused there.
- Not yet: the module API's `get_qualified_user_id` and password-provider
  modules still qualify bare usernames with the primary.

### Phase 3, inbound: copies of the same event

While several of our names are in a room, every remote sends each event and
EDU of the room to each of those names: through separate queues, in
different transactions with different IDs, usually within milliseconds of
each other, sometimes much later (one queue backed off), and sometimes at the
same instant. This is the normal case, so it must cost almost nothing and
produce no errors.

- **No 429s.** Synapse handles one transaction per origin at a time and
  answers a concurrent one with 429, which makes the remote back off. The
  guard is keyed by (origin, destination), so the copies sent to each of our
  names are accepted in parallel. A second concurrent transaction to the same
  name is still refused, as in stock.
- **No transaction mistaken for a retry.** Already-answered transactions are
  recognised by (origin, destination, txn ID). The response cache uses that
  key; `received_transactions` (unique on txn ID and origin) records
  transactions to an additional name as `<name>|<txn id>`, those to the
  primary unchanged, so the table keeps its stock schema and contents.
- **Each event handled once.** An event received in a `/send` transaction is
  handled (signature check, staging, processing) only for the first copy.
  Later copies, including one that arrives while the first is still being
  handled, are acknowledged without work and logged at debug level. The
  record of handled event IDs lasts 30 minutes (50,000 entries). Events
  learned some other way (backfill, fetched as auth events) are not in it, so
  a later `/send` of one is processed as in stock Synapse.
- **Each EDU handled once.** Identical EDUs (same origin, type and content)
  within 20 seconds are handled once. The window is short on purpose:
  identical EDUs are also sent legitimately (typing keep-alives every 40
  seconds), and every EDU type tolerates a late copy being handled again.
  Copies sent to two names can also differ (each lists only the rooms that
  name is in); those are simply both handled. To-device messages are never
  deduplicated: a remote addresses each to the recipient's own name.
- With only one server name configured, none of the deduplication runs.
- Tests: `MultiDomainInboundCopiesTestCase` in `tests/test_multi_domain.py`.

### Inbound requests answer as the name addressed

A request addressed to one of our names gets what a server of that name alone
would answer (`synapse/federation/transport/server/_base.py`):

- **Room-scoped endpoints** (`/state`, `/state_ids`, `/backfill`,
  `/timestamp_to_event`, `/event_auth`, `/get_missing_events`, MSC4370
  `/extremities`, room complexity) are refused with the stock "not in room"
  error unless the addressed name has a membership in the room
  (`has_host_membership`, any membership in the current state, so a name
  that left still answers). `/event` answers 404 for rooms the name never
  was in; `/hierarchy` summarises only rooms the name is joined to.
- **User- and alias-scoped endpoints** (`/query/profile`, `/query/directory`,
  `/user/devices`, `/user/keys/query`, `/user/keys/claim`, MSC3720
  `/query/account_status`) refuse users and aliases of our other names as
  "not hosted on this homeserver". OpenID `/openid/userinfo` accepts only
  tokens of users of the host's name.
- Without a signed destination (unauthenticated requests), the addressed
  name is the Host's.

### Phase 2: outbound identity

- **Which name a request is made as.** `MatrixFederationHttpClient` signs
  each request as the origin captured when the request is created, from a
  context variable set with `federation_origin(name)`
  (`synapse/http/matrixfederationclient.py`); unset means the primary. A
  name that is not ours raises instead of signing. A context variable rather
  than a parameter keeps the change to the dozens of request methods and
  their callers at zero: the call sites that know the name set it once.
- **Transactions.** `TransactionManager.send_new_transaction` sends a batch
  as one transaction per origin, one after another (a single transaction,
  exactly as stock, when everything has one origin). PDUs keep their order:
  the batch is cut wherever the origin changes. A PDU's origin is its
  sender's name, or for a relayed event of a remote sender, the name recorded
  in `send_on_behalf_of`. If any transaction fails, the whole batch is
  retried; the remote recognises what it already has.
- **EDUs.** Every EDU carries the name of the user it concerns: typing (via
  `build_and_send_edu(origin=...)`), receipts and presence (split per name
  when a pending batch mixes users), device list and signing key updates
  (their `user_id`), to-device messages (their `sender`). The device-list and
  to-device outbox cursors are unchanged: a batch is read per destination and
  the cursor advances only after all its transactions succeeded.
- **Membership.** `make_membership_event` (make_join/leave/knock) is
  requested as, and the returned event signed by, the joining user's name;
  `send_join`, `send_leave`, `send_knock` and `send_invite` are sent as the
  event sender's name (decorator `as_server_name_of`).
- **Room-scoped requests** (backfill, `/state`, `/state_ids`, `/event_auth`,
  `/get_missing_events`, timestamp-to-event, hierarchy, complexity, and
  everything done while processing an incoming event or backfilling) are made
  as a name of ours joined to the room: the primary if it is, else another
  (decorator `as_local_name_in_room`). An origin set further out wins.
- **Countersignatures**: restricted-join authorisation as the authorising
  user's name; incoming invites as the invitee's name; third-party invite
  exchanges sent on behalf of the invitee's name.
- **IDs**: new room IDs (room versions with a domain in the ID) and aliases
  created with a room carry the creator's name.
- Still the primary: profile, directory and key queries over federation, and
  `get_pdu` outside a room context.

### Phase 3, rest: shared rooms, and what still assumed the primary

- **Server ACLs.** A local event is refused (403) when the room's server ACL
  denies its sender's server name; leaving is still allowed
  (`EventCreationHandler._check_sender_server_acl`). Only with several names.
  ACLs are matched against the host without port, as federation does.
  - Room requests over federation (backfill, state, missing events, ...)
    are made as a joined name the ACL allows, since remote servers refuse
    them from a denied one. So when the ACL denies the primary, the room
    keeps working through the other names.
  - Users of a denied name keep receiving the room's events (remote servers
    keep sending to denied servers, and the other names are in the room
    anyway), cannot send, and can leave locally. Their leave is dropped by
    servers that enforce the ACL, exactly as a banned stock server's is, so
    those servers keep showing them as joined (decision 6).
- **Restricted rooms.** For a local join, the authorising user is preferably
  one of the joiner's own name. If it is a user of another of our names, the
  event builder adds that name's co-signature, which remote servers require.
- **Federation queries** (profile and directory queries, key queries and
  claims, device list resyncs) are made as a name of ours that shares a room
  with the user they are about: the primary if it does, else another
  (decorator `as_local_name_sharing_room_with`). Covers background queries
  too, which have no requester.
- **"Local user" in SQL.** `user_is_local_like_pattern` matched the primary
  only. Its callers now use `user_is_local_sql`, which covers every name
  (and is the stock clause with one name):
  - purging history with `delete_local_events=false` no longer deletes the
    events of users on additional names (data loss before);
  - push-notification receipts, sticky events, and the daily message metrics.
- **Media.** Retention keeps media used as an avatar under any of our names
  (it deleted additional names' avatars before); deleting local media clears
  stale remote-cache rows under every name.
- **Startup** accepts a database whose first user is on any configured name.
- **OpenID** tokens name the user's own server.
- **Email.** Validation mails (registration, password reset, adding an
  email, "already in use") and notification mails use the server name and
  public base URL of the account (or of the host the request was sent to).
- **Auto-join** treats aliases on any of our names as local.
- **Still the primary, on purpose:**
  - the internal "the server itself is acting" requester marker
    (`authenticated_entity`), compared consistently against the primary;
  - SSO, OIDC, SAML, CAS, JWT logins and MAS (decided);
  - the module API's `get_qualified_user_id`, which password-provider modules
    use to qualify a bare username: it is synchronous and cannot look up
    which name has the account, so such modules only work for the primary;
  - metrics labels, cache names, the replication deployment name;
  - the admin API's listing of a room's local media writes `mxc://<primary>/`
    (the URIs resolve under any name).
- Not covered by tests yet: a second name joining a room that is still
  partial-stated (it takes Synapse's existing remote-join path).

### Phase 4: the test suite with users on an additional name

`SYNAXIS_TEST_ADDITIONAL_NAME=1` makes every test homeserver also serve
`second.test` (inline signing key, self-check off), and the test helper
`register_user` creates users on it. The whole suite then runs with its users
on a non-primary name:

```sh
SYNAXIS_TEST_ADDITIONAL_NAME=1 python -m twisted.trial -j16 tests
```

First run (2026-11-29): 439 of 5,836 tests failed. Triaged:

- **Expected, not bugs:**
  - tests that hardcode user IDs, aliases or mxc URIs on `test`, or derive
    expectations from the primary's name (most failures);
  - tests that register through `/register` without a Host header, which is
    refused when additional names exist (fail-closed by design);
  - tests that sign fake remote events with the primary's key for a
    `second.test` user (rejected correctly);
  - server announcement tests that set senders on `second.test` directly on
    the config object; a real config refuses senders on another name than
    the primary, since announcement rooms are not federated.
- **Found and fixed:**
  - the startup self-check made real DNS lookups in tests that advance the
    clock; it can now be turned off with
    `additional_server_names_self_check: false`;
  - `excluded_user_ids` of server announcements refused users of additional
    names (readers on every name get the announcements); the sender error
    now says senders must be on the primary;
  - the module API's `get_profile_for_user(localpart)` only looked on the
    primary.
- **Known limitations, documented:** password-provider modules
  (`get_qualified_user_id`, synchronous) and the admin-triggered event
  re-signing job (key rotation) cover the primary only.
- Additional names may also be configured with an inline `signing_key`.
