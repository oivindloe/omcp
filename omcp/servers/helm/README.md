# Helm MCP server

Read-only Helm MCP server over Streamable HTTP at `/mcp`.

## Tools

- `helm_list_releases`
- `helm_status_release`
- `helm_get_release_values`
- `helm_template_chart`

Write operations (`install`, `upgrade`, `uninstall`, `rollback`) are intentionally absent.

## Environment

- `HELM_MCP_KUBECONFIG` (default `/kubeconfig`)
- `HELM_MCP_ALLOWED_CONTEXTS` — comma-separated kubeconfig contexts; empty means all contexts
- `HELM_MCP_DEFAULT_TIMEOUT_SEC` (default `20`)
- `HELM_MCP_MAX_OUTPUT_BYTES` (default `2000000`)

`omcp-next` mounts your kubeconfig and sets these variables when you enable a `helm` row in `<config_home>/servers.yml`.
