# Synaxis

Synaxis is a fork of [Synapse](https://github.com/element-hq/synapse), the
Matrix homeserver, with a small set of meaningful, opinionated changes.

It tracks upstream Synapse releases. The current release is **Synaxis 0.1.0**,
based on **Synapse v1.166.0** (full version `0.1.0+synapse.1.166.0`; see
"Versioning" in [SYNAXIS.md](SYNAXIS.md)). Everything not listed below behaves exactly like stock
Synapse, so the [upstream documentation](https://element-hq.github.io/synapse/latest/)
applies as is. The original Synapse README is kept in
[README.rst](README.rst).

## Changes from stock Synapse

### 1. HTTP Range requests for media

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

### 2. Remote media on the legacy endpoints is fetched over federation

When a client asks for remote media through the old unauthenticated endpoints
(`/_matrix/media/v3/download` and `/_matrix/media/v3/thumbnail`, also `r0`),
stock Synapse fetches it from the origin server with the deprecated
unauthenticated media protocol. Many servers, including matrix.org, no longer
serve that protocol, so those requests fail with a 404.

Synaxis fetches over the authenticated federation media endpoint first and
falls back to the old protocol only if the origin does not support the new
one. What the client receives is unchanged. This matters mostly for servers
that set `enable_authenticated_media: false` to keep older clients working.

### 3. Optional fallback for remote media through another homeserver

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

### 4. Per-user upload size limits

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

### 5. Per-user download size limits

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

### 6. Several server names from one deployment

One Synaxis deployment can be the homeserver for more than one server name,
sharing one database, one media store and one set of workers, without storing
anything twice. With a single server name, nothing changes. See
[MULTI_DOMAIN.md](MULTI_DOMAIN.md) for the design, configuration and limits.

### 7. Reported name and version

The federation version endpoint (`/_matrix/federation/v1/version`), which
federation testers, server lists and client developer tools display, reports
`{"name": "Synaxis", "version": "0.1.0+synapse.1.166.0"}`. The `Server` header,
the User-Agent of outgoing requests and the admin API's `server_version` keep
the Synapse version, so tools that read it to decide what the server supports
keep working.

## Installing

Build and install Synaxis the same way as Synapse from source; see the
[upstream installation guide](https://element-hq.github.io/synapse/latest/setup/installation.html).
The Python package name (`matrix-synapse`), module name (`synapse`) and
configuration format are unchanged, so Synaxis is a drop-in replacement for the
Synapse release it is based on.

## Maintaining the fork

How the changes are tracked and how upstream releases are merged is described
in [SYNAXIS.md](SYNAXIS.md).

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
