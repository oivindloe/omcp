# omcp

Public CLI for **omcp** — a small standalone tool you can install without cloning this repository.

## Install (Linux and macOS)

```bash
curl -fsSL https://raw.githubusercontent.com/oivindloe/omcp/main/install.sh | bash
```

The installer accepts **Linux** and **macOS**. It downloads the published source archive, installs `omcp` with [uv](https://docs.astral.sh/uv/), removes a leftover `omcp-next` binary from `$HOME/.local/bin` when present, and does **not** install Docker or write omcp configuration on disk. Ensure `$HOME/.local/bin` is on your `PATH` (the script warns if it is not).

The script uses the archive for `main` by default. To install a specific commit, pass its 40-character SHA as the first argument. Automation can download the script and the archive from the same commit.

After install, confirm the tool:

```bash
omcp --help
omcp --version
omcp identity
```

### Config and state homes

`identity` prints the product name, command name, and the absolute paths to your **config home** and **state home**. It does not create those directories.

| Platform | Default config home | Default state home |
| --- | --- | --- |
| Linux | `$HOME/.config/omcp` | `$HOME/.local/state/omcp` |
| macOS | `$HOME/Library/Application Support/omcp` | `$HOME/Library/Caches/omcp` |

When **`XDG_CONFIG_HOME`** or **`XDG_STATE_HOME`** is set to a non-empty **absolute** path, that value replaces the platform default base (the leaf directory is still `omcp`). Empty XDG values count as unset. **`XDG_CACHE_HOME` is ignored** for state-home resolution.

On macOS, the system may purge files under `Library/Caches`; treat the state home as regenerable (Compose plans and generated fragments can be recreated with runtime commands). **Apple Silicon and Intel** Macs both use the same layout: omcp talks to whatever Docker **daemon** you run (for example **Docker Desktop** or **Colima**), not to a Linux-vs-Darwin distinction inside the tool.

## Catalog commands

The user catalog lives at `<config_home>/servers.yml`. The first time you run any of the commands below, omcp creates the config home (if needed) and writes a generic starter catalog with a single `probe` instance on port `9298` and a `default` profile. An existing `servers.yml` is never overwritten.

```bash
omcp init
omcp list-servers
omcp list-profiles
```

- **`init`** — ensure the catalog file exists and print its absolute path.
- **`list-servers`** — print each server (name, type, port, and profiles) in catalog file order.
- **`list-profiles`** — print each profile and its members in catalog file order.

`list-servers` and `list-profiles` do not start MCP servers or create runtime state under the state home. They also do not create `<config_home>/credentials` or `<config_home>/oauth`.

## Credentials

omcp reads secrets from files under your **config home** (the same directory as `servers.yml`). Auth commands expand catalog path pointers; `list-servers` and `list-profiles` still print catalog strings as written.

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

MCP server **ports** in the catalog must be integers. Port **`9199`** is reserved for the OAuth callback listener during `auth login` and cannot be used for a server.

The generic starter catalog uses **`9298`** for `probe`, in the documented **scratch MCP port range `9270–9298`**. You may assign any other free port; port **`9299`** is no longer reserved. While an older MCP stack is still running on the same host, avoid **`9190–9217`** so two Compose projects do not bind the same localhost ports.

### App client formats

Place a Google or Dropbox app client at the resolved app path using any of these shapes: `client_id` / `client_secret` as KEY=value lines, `key: value` lines, a JSON object, or a directory containing `client_id` and `client_secret` files. Dropbox files may use `app_key` and `app_secret` instead.

For Google or Dropbox user login, register this redirect URI on your OAuth app (replace `<instance>` with the catalog server name):

```text
http://127.0.0.1:9199/auth/callback/<instance>
```

## Auth commands

```bash
omcp auth login <instance>
omcp auth status
omcp auth status <instance>
omcp auth refresh
omcp auth refresh <instance>
omcp auth logout <instance>
```

- **`auth login`** — run PKCE OAuth in the system browser, bind `127.0.0.1:9199`, and write the grant for one login-capable instance. User OAuth writes to the resolved credentials path; hosted MCP writes to `<config_home>/oauth/<instance>.json`. Token-file and service-account instances are not login targets — place those files yourself.
- **`auth status`** — print one line per catalog instance (or one instance when named): kind, whether the credential is present, missing, or invalid, and for user OAuth whether the app client is present. Missing or invalid files do not make status fail. Google rows need `identity: service_account` or `user` (user only on `gmail` and `googledrive`). Type `oauth` needs an `http://` or `https://` `url`.
- **`auth refresh`** — refresh login grants. With no instance argument, refresh every login-capable instance that already has a grant and skip logged-out ones.
- **`auth logout`** — delete a login-written grant file. Does not remove token files or service-account JSON you placed manually.

`auth` with no subcommand prints help and exits successfully. Auth commands do not start Docker, create the state home, or print secret values.

## Docker runtime

**Docker** and **Docker Compose** must be installed separately. Any engine that provides a normal `docker` CLI, the Compose plugin, and a reachable daemon works (for example **Docker Desktop** or **Colima** on macOS, or the distro packages on Linux). `install.sh` installs **omcp** only.

Runtime commands call **`require_docker()`**: the `docker` binary must be on `PATH`, `docker compose version` must succeed, and `docker info` must reach the daemon. If any probe fails, runtime commands exit before starting Compose.

Runtime state lives under the **state home** (`identity` prints the path). When you run a runtime command, omcp creates that directory if needed, writes generated Compose fragments under `<state_home>/generated/`, and may write a private `<state_home>/.env` for secrets (mode `0600`). Docker Compose project name is **`omcp`**. Secrets are passed with Compose `--env-file`; service YAML references env key names, not secret values.

### Doctor

Before your first `up` on a new machine, run a host check with the same selection options as runtime commands:

```bash
omcp doctor
omcp --profile default doctor
omcp --only probe doctor
```

`doctor` ensures the catalog exists (writing the generic starter catalog when `servers.yml` is missing). It validates required catalog keys and reports each selected instance's local prerequisites, including why a missing credential, vault, or kubeconfig would cause it to be skipped. Skips are informational. The command uses current credentials without refreshing OAuth grants.

Doctor also verifies the Docker CLI, Compose, daemon reachability, that the config home can be bind-mounted into a container, and that **callback port `9199`** and **each selected catalog port** are free on `127.0.0.1`. It does not start Compose project `omcp` or create the state home.

Doctor reads `$HOME/.kube/config` when present and prints **informational or caution lines** on stderr (for example when a cluster `server` URL uses loopback `127.0.0.1`, `localhost`, or `::1`). That does not change the file or fail doctor. Runtime Kubernetes behavior still dials kubeconfig servers as written.

### Selection

Group options apply before the subcommand:

- **`--profile`** — profile name (default `default`).
- **`--only`** — comma-separated instance or type tokens (type names expand to every instance of that type).
- **`--exclude`** — comma-separated tokens removed after the base set is chosen (cannot be combined with `--only`).
- **`MCP_SERVERS`** — same token rules as `--only` when `--only` is omitted.

`list-servers` and `list-profiles` ignore selection and always print the full catalog.

### Runtime commands

```bash
omcp up              # start enabled instances (attached; Compose --watch)
omcp up -d           # detached start (no --watch)
omcp down            # stop project omcp
omcp ps              # docker compose ps
omcp logs            # docker compose logs (extra args pass through)
omcp config          # docker compose config
omcp restart <query> # restart one service (unique shorthand required)
omcp rebuild <query> # detached up --build --force-recreate
```

- **`up`** and **`rebuild`** refresh near-expiry hosted OAuth tokens before starting containers.
- **`down`** stops the whole Compose project `omcp`, including services that were skipped on the last `up`.
- Extra arguments after the subcommand are forwarded to Docker Compose (for example `omcp logs -f probe`).

If a selected instance is missing a required catalog key (for example Grafana without `url`), the command exits before Docker runs. If credentials, vault, or kubeconfig prerequisites are missing for one instance, omcp **skips that instance**, prints a short warning on stderr, and still starts the rest. If every selected instance is skipped, Compose receives only the base project file.

Every selection uses Compose project `omcp`. When `up` starts a different selection, Compose removes previously running services omitted from the new plan, including services skipped for missing prerequisites.

`omcp` with no arguments prints help and exits successfully (it does not start servers).

### Client wiring printers

To print MCP client JSON for the **current selection** without starting Docker or writing client config files:

```bash
omcp --show-cursor
omcp --show-claude
```

Both flags may be used together (Cursor output first). URLs use `http://localhost:<catalog port>/mcp`. These commands do not create the state home.

## PagerDuty

The [PagerDuty integration](omcp/servers/pagerduty/README.md) provides the default MCP actions and a preview-and-approval workflow for rebuilding External Status Page history.

## Contributor setup

To work on this repository (tests, license headers, cleanliness checks, and managed CI):

```bash
git submodule update --init olib
./olib/scripts/init.sh
```

Run checks from the repository root with `./olib/scripts/orunr` (for example `py test-all`, `license check`, and `cleanliness check`).

Run the optional Docker smoke test with a reachable Docker daemon and registry access. It installs a wheel, starts the probe in a separate Compose project, sends an MCP initialize request, and removes the test project.

```bash
OMCP_TEST_DOCKER=1 ./olib/scripts/orunr py test tests.test_install
```
