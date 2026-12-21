# Google Sheets MCP server

FastMCP server for Google Sheets over Streamable HTTP at `/mcp`.

## Catalog

Add a `googlesheets` instance to `<config_home>/servers.yml` with:

- `identity: service_account` (user OAuth is not supported for Sheets in this server)
- optional `credentials` path; when omitted, omcp resolves `<config_home>/credentials/<instance>`

Mount the service-account JSON read-only at `/credentials/service-account.json` inside the container.

## Credentials

1. Create a Google Cloud service account and download its JSON key.
2. Place the file at the resolved credentials path (mode `0600`).
3. Share each spreadsheet with the service account email.

Run `omcp-next auth status` to confirm the file is present before `omcp-next up`.

## Client URL

Point your MCP client at `http://localhost:<catalog-port>/mcp` for that instance.
