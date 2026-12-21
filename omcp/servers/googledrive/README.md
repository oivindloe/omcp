# Google Drive MCP server

FastMCP server for Google Drive (including csvquery helpers) at `/mcp`.

## Catalog

Use `identity: service_account` or `identity: user` in `<config_home>/servers.yml`.

- **Service account** — place JSON at the resolved `credentials` path (default `<config_home>/credentials/<instance>`).
- **User OAuth** — run `omcp-next auth login <instance>`; the grant is written under your config home.

The container mounts credentials read-only at `/credentials/service-account.json` for service accounts.

## Environment highlights

- `GOOGLE_SERVICE_ACCOUNT_FILE=/credentials/service-account.json`
- `GOOGLE_DRIVE_IDENTITY` — `service_account` or `user`
- Per-instance timeout and byte limits are set by compose from catalog ports

## Client URL

`http://localhost:<catalog-port>/mcp`
