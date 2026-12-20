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

Catalog commands do not start MCP servers or create runtime state under the state home.

## Contributor setup

To work on this repository (tests, license headers, cleanliness checks, and managed CI):

```bash
git submodule update --init olib
./olib/scripts/init.sh
```

Run checks from the repository root with `./olib/scripts/orunr` (for example `py test-all`, `license check`, and `cleanliness check`).

## Roadmap

Authentication, MCP server runtime, and richer catalog workflows will ship in later releases. This repository stays a thin public installer and CLI until those pieces land.
