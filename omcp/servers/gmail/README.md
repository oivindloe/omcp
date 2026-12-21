# Gmail MCP server

FastMCP Gmail tools over Streamable HTTP at `/mcp`.

## Catalog

Add a `gmail` instance with `identity: user` or `identity: service_account`.

- **User** — run `omcp-next auth login <instance>` after placing OAuth app credentials under `<config_home>/credentials/apps/google` (or your catalog `oauth_app` pointer).
- **Service account** — use a domain-wide delegated key or a mailbox-enabled SA JSON at the resolved credentials path.

## Client URL

`http://localhost:<catalog-port>/mcp`
