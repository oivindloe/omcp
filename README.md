# omcp

Public CLI for **omcp-next** — a small standalone tool you can install without cloning this repository.

## Install (Linux)

```bash
curl -fsSL https://raw.githubusercontent.com/oivindloe/omcp/main/install.sh | bash
```

This release targets **Linux only**. macOS support is planned later.

The installer downloads the published source archive, installs `omcp-next` with [uv](https://docs.astral.sh/uv/), and does not write configuration on disk. Ensure `$HOME/.local/bin` is on your `PATH` (the script warns if it is not).

After install, confirm the tool:

```bash
omcp-next --help
omcp-next --version
omcp-next identity
```

`identity` prints the product name, command name, and the absolute paths to your **config home** and **state home** (`~/.config/omcp-next` and `~/.local/state/omcp-next` by default, or under `XDG_CONFIG_HOME` / `XDG_STATE_HOME` when those are set). It does not create those directories.

## Catalog commands

The user catalog lives at `<config_home>/servers.yml`. The first time you run any of the commands below, omcp-next creates the config home (if needed) and writes a generic starter catalog with a single `probe` instance on port `9298` and a `default` profile. An existing `servers.yml` is never overwritten.

```bash
omcp-next init
omcp-next list-servers
omcp-next list-profiles
```

- **`init`** — ensure the catalog file exists and print its absolute path.
- **`list-servers`** — print each server (name, type, port, and profiles) in catalog file order.
- **`list-profiles`** — print each profile and its members in catalog file order.

Catalog commands do not start MCP servers or create runtime state under the state home. They also do not create `<config_home>/credentials` or `<config_home>/oauth`.

## Credentials

omcp-next reads secrets from files under your **config home** (the same directory as `servers.yml`). Auth commands expand catalog path pointers; `list-servers` and `list-profiles` still print catalog strings as written.

### Four credential kinds

| Kind | What it is | Typical use |
| --- | --- | --- |
| **Token file** | Plain text with at least one non-empty line | Static API tokens (Grafana, ClickUp, and similar) |
| **Service-account JSON** | A readable JSON file you place on disk | Google Sheets, Docs, Slides, or Gmail/Drive with `identity: service_account` |
| **User OAuth grant** | A login-written grant at the credentials path | Gmail or Google Drive with `identity: user`, or Dropbox |
| **OAuth app client** | Your Google or Dropbox app credentials | Required before `auth login` for user OAuth instances |

**Hosted MCP OAuth** tokens are another login-written form: after `auth login` for hosted MCP types (Atlassian, Datadog, Attio, custom `oauth` URLs, and similar), the token file lives under `<config_home>/oauth/`, not under `credentials/`.

### Default paths

When `servers.yml` omits a path pointer or leaves it blank, auth resolution uses:

| Purpose | Default path |
| --- | --- |
| Token file, service-account JSON, or user OAuth grant | `<config_home>/credentials/<instance>` |
| OAuth app client | `<config_home>/credentials/apps/<app>` |
| Hosted MCP OAuth token | `<config_home>/oauth/<instance>.json` |

`<instance>` is the server name in the catalog. For app clients, `<app>` is usually `google` or `dropbox`, or a short name from the catalog `oauth_app` field.

Login and refresh create parent directories with mode `0700` and write grant files with mode `0600`. `auth status` and catalog commands do not create those directories.

### Catalog path overrides

In `servers.yml` you can point at files outside the defaults:

- **`token_file`** — token-file kinds (and Atlassian or Datadog when you use a static token instead of hosted login).
- **`credentials`** — service-account JSON or user OAuth grant path for that instance.
- **`oauth_app`** — either a short app name (resolved to `<config_home>/credentials/apps/<name>`) or a path. Paths may be absolute, `~/...` (expanded against `$HOME`), or relative to the config home.

Hosted OAuth token paths are always `<config_home>/oauth/<instance>.json`; the catalog cannot redirect them.

MCP server **ports** in the catalog must not be `9299` — that port is reserved for the OAuth callback listener during login.

### App client formats

Place a Google or Dropbox app client at the resolved app path using any of these shapes: `client_id` / `client_secret` as KEY=value lines, `key: value` lines, a JSON object, or a directory containing `client_id` and `client_secret` files. Dropbox files may use `app_key` and `app_secret` instead.

For Google or Dropbox user login, register this redirect URI on your OAuth app (replace `<instance>` with the catalog server name):

```text
http://127.0.0.1:9299/auth/callback/<instance>
```

## Auth commands

```bash
omcp-next auth login <instance>
omcp-next auth status
omcp-next auth status <instance>
omcp-next auth refresh
omcp-next auth refresh <instance>
omcp-next auth logout <instance>
```

- **`auth login`** — run PKCE OAuth in the system browser, bind `127.0.0.1:9299`, and write the grant for one login-capable instance. User OAuth writes to the resolved credentials path; hosted MCP writes to `<config_home>/oauth/<instance>.json`. Token-file and service-account instances are not login targets — place those files yourself.
- **`auth status`** — print one line per catalog instance (or one instance when named): kind, whether the credential is present, missing, or invalid, and for user OAuth whether the app client is present. Missing or invalid files do not make status fail. Google rows need `identity: service_account` or `user` (user only on `gmail` and `googledrive`). Type `oauth` needs an `http://` or `https://` `url`.
- **`auth refresh`** — refresh login grants. With no instance argument, refresh every login-capable instance that already has a grant and skip logged-out ones.
- **`auth logout`** — delete a login-written grant file. Does not remove token files or service-account JSON you placed manually.

`auth` with no subcommand prints help and exits successfully. Auth commands do not start Docker, create the state home, or print secret values.

## Contributor setup

To work on this repository (tests, license headers, cleanliness checks, and managed CI):

```bash
git submodule update --init olib
./olib/scripts/init.sh
```

Run checks from the repository root with `./olib/scripts/orunr` (for example `py test-all`, `license check`, and `cleanliness check`).

## Roadmap

The MCP server runtime and richer catalog workflows will ship in later releases. Authentication and credential reporting are available in `0.3.0` on Linux.
