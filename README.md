# omcp

Public CLI for **omcp-next** — a small standalone tool you can install without any private infrastructure checkout.

## Install (Linux)

```bash
curl -fsSL https://raw.githubusercontent.com/oivindloe/omcp/main/install.sh | bash
```

This release targets **Linux only**. macOS support is planned later.

After install, confirm the tool:

```bash
omcp-next --help
omcp-next --version
omcp-next identity
```

`identity` prints the product name, command name, and the absolute path to `~/.config/omcp-next` (the directory is not created yet).

## Roadmap

Catalog configuration, authentication, and MCP server runtime will ship in later releases. This repository stays a thin public installer and CLI.
