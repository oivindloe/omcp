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

`list-servers` and `list-profiles` do not start MCP servers or create runtime state under the state home. They also do not create `<config_home>/credentials` or `<config_home>/oauth`.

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

### Catalog ports

MCP server **ports** in the catalog must be integers. Port **`9299`** is reserved for the OAuth callback listener during `auth login` and cannot be used for a server.

The generic starter catalog uses **`9298`** for `probe`, in the documented **scratch MCP port range `9270–9298`**. You may assign any other free port except `9299`. While an older MCP stack is still running on the same host, avoid **`9190–9217`** so two Compose projects do not bind the same localhost ports.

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

## Docker runtime

**Docker** and **Docker Compose** are required for runtime commands such as `up`. The Linux `install.sh` script installs **omcp-next** only; it does **not** install Docker or start containers.

Runtime state lives under the **state home** (`identity` prints the path). When you run a runtime command, omcp-next creates that directory if needed, writes generated Compose fragments under `<state_home>/generated/`, and may write a private `<state_home>/.env` for secrets (mode `0600`). Docker Compose project name is **`omcp-next`**. Secrets are passed with Compose `--env-file`; service YAML references env key names, not secret values.

### Selection

Group options apply before the subcommand:

- **`--profile`** — profile name (default `default`).
- **`--only`** — comma-separated instance or type tokens (type names expand to every instance of that type).
- **`--exclude`** — comma-separated tokens removed after the base set is chosen (cannot be combined with `--only`).
- **`MCP_SERVERS`** — same token rules as `--only` when `--only` is omitted.

`list-servers` and `list-profiles` ignore selection and always print the full catalog.

### Runtime commands

```bash
omcp-next up              # start enabled instances (attached; Compose --watch)
omcp-next up -d           # detached start (no --watch)
omcp-next down            # stop project omcp-next
omcp-next ps              # docker compose ps
omcp-next logs            # docker compose logs (extra args pass through)
omcp-next config          # docker compose config
omcp-next restart <query> # restart one service (unique shorthand required)
omcp-next rebuild <query> # detached up --build --force-recreate
```

- **`up`** and **`rebuild`** refresh near-expiry hosted OAuth tokens before starting containers.
- **`down`** stops the whole Compose project `omcp-next`, including services that were skipped on the last `up`.
- Extra arguments after the subcommand are forwarded to Docker Compose (for example `omcp-next logs -f probe`).

If a selected instance is missing a required catalog key (for example Grafana without `url`), the command exits before Docker runs. If credentials, vault, or kubeconfig prerequisites are missing for one instance, omcp-next **skips that instance**, prints a short warning on stderr, and still starts the rest. If every selected instance is skipped, Compose still runs with the base project file only.

`omcp-next` with no arguments prints help and exits successfully (it does not start servers).

### Client wiring printers

To print MCP client JSON for the **current selection** without starting Docker or writing client config files:

```bash
omcp-next --show-cursor
omcp-next --show-claude
```

Both flags may be used together (Cursor output first). URLs use `http://localhost:<catalog port>/mcp`. These commands do not create the state home.

## Contributor setup

To work on this repository (tests, license headers, cleanliness checks, and managed CI):

```bash
git submodule update --init olib
./olib/scripts/init.sh
```

Run checks from the repository root with `./olib/scripts/orunr` (for example `py test-all`, `license check`, and `cleanliness check`).
