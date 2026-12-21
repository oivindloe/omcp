# Google Docs MCP server

FastMCP server for Google Docs over Streamable HTTP at `/mcp`.

## Catalog

Add a `googledocs` instance with `identity: service_account` in `<config_home>/servers.yml`. Optional `credentials` overrides the default `<config_home>/credentials/<instance>` path.

Compose mounts the service-account JSON at `/credentials/service-account.json`.

## Credentials

Provision a GCP service account key and share documents with that account. Confirm presence with `omcp-next auth status`.

## Client URL

`http://localhost:<catalog-port>/mcp`
