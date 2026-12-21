# Dropbox MCP server

Personal Dropbox folder tools over Streamable HTTP at `/mcp`.

## Catalog

Add a `dropbox` row in `<config_home>/servers.yml`. Credentials default to `<config_home>/credentials/<instance>` unless `credentials` overrides the path.

## Login

1. Place Dropbox app key and secret under `<config_home>/credentials/apps/dropbox` (or your catalog `oauth_app` path).
2. Run `omcp-next auth login <instance>` to write the refresh-token grant at the credentials path.

Compose mounts the grant read-only at `/credentials/dropbox` and sets `DROPBOX_CREDENTIALS_FILE=/credentials/dropbox`.

If credentials are missing, `omcp-next up` skips that instance and continues with the rest of your selection.

## Client URL

`http://localhost:<catalog-port>/mcp`
