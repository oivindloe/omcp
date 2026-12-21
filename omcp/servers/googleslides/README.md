# Google Slides MCP server

FastMCP server for Google Slides over Streamable HTTP at `/mcp`.

## Catalog

Add a `googleslides` instance to `<config_home>/servers.yml` with `identity: service_account` and an optional `credentials` pointer. Default credentials live at `<config_home>/credentials/<instance>`.

The container mounts the JSON key read-only at `/credentials/service-account.json`.

## Credentials

Use a Google Cloud service account JSON key with access to the presentations you edit. Share each deck with the service account email.

## Client URL

Use `http://localhost:<catalog-port>/mcp` in your MCP client configuration.
