FROM ghcr.io/sparfenyuk/mcp-proxy:v0.12.0

# The upstream image exposes mcp-proxy at /app/.venv/bin/mcp-proxy, matching
# the existing Sentry compose service; tests mock process creation.
COPY entrypoint.py /oauth_entrypoint.py
COPY tool_filter.py /tool_filter.py
ENTRYPOINT ["python", "/oauth_entrypoint.py"]
