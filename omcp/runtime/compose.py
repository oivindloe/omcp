# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Render omcp Compose YAML fragments for enabled catalog instances."""

from pathlib import Path

from omcp.auth.paths import expand_catalog_path, resolve_credential_path
from omcp.catalog import ServerInstance, service_name
from omcp.runtime.envfile import instance_env_prefix
from omcp.runtime.errors import RuntimePlanError
from omcp.runtime.package import auth_proxy_root, servers_root
from omcp.runtime.static_auth import static_auth_env_names

COMPOSE_PROJECT = 'omcp'

PINNED_KUBERNETES_IMAGE = 'ghcr.io/containers/kubernetes-mcp-server:v0.0.66'
PINNED_GRAFANA_IMAGE = 'grafana/mcp-grafana:0.15.2'
PINNED_MCP_PROXY_IMAGE = 'ghcr.io/sparfenyuk/mcp-proxy:v0.12.0'

DEFAULT_POSTHOG_MCP_URL = 'https://mcp.posthog.com/mcp?mode=cli'

_GOOGLE_CONTAINER_PORT = 9191
_HELM_CONTAINER_PORT = 9188

_DATADOG_METRIC_TOOLS = (
    'search_datadog_metrics',
    'get_datadog_metric',
    'get_datadog_metric_context',
)

_DATADOG_OMIT_TOOLS = (
    'search_datadog_events',
    'get_datadog_incident',
    'search_datadog_monitors',
    'get_datadog_trace',
    'search_datadog_dashboards',
    'get_datadog_notebook',
    'search_datadog_notebooks',
    'search_datadog_hosts',
    'search_datadog_incidents',
    'search_datadog_entities',
    'search_datadog_spans',
    'aggregate_spans',
    'analyze_datadog_logs',
    'search_datadog_logs',
    'search_datadog_rum_events',
    'aggregate_rum_events',
    'create_datadog_notebook',
    'edit_datadog_notebook',
)

_HOSTED_UPSTREAM_DEFAULTS: dict[str, str] = {
    'attio': 'https://mcp.attio.com/mcp',
    'atlassian': 'https://mcp.atlassian.com/v2/mcp',
    'datadog': 'https://mcp.datadoghq.com/v1/mcp',
}

_SHEETS_ENV = """\
      GOOGLE_SERVICE_ACCOUNT_FILE: /credentials/service-account.json
      GOOGLE_SHEETS_TIMEOUT_SEC: "${MCP_GOOGLE_SHEETS_TIMEOUT_SEC:-300}"
      GOOGLE_SHEETS_WRITE_TIMEOUT_SEC: "${MCP_GOOGLE_SHEETS_WRITE_TIMEOUT_SEC:-200}"
      GOOGLE_SHEETS_LONG_ATTEMPT_SEC: "${MCP_GOOGLE_SHEETS_LONG_ATTEMPT_SEC:-150}"
      GOOGLE_SHEETS_CALC_READ_ATTEMPTS: "${MCP_GOOGLE_SHEETS_CALC_READ_ATTEMPTS:-3}"
      GOOGLE_SHEETS_CALC_READ_QUIET_SEC: "${MCP_GOOGLE_SHEETS_CALC_READ_QUIET_SEC:-90}"
      GOOGLE_SHEETS_SOFT_TIMEOUT_SEC: "${MCP_GOOGLE_SHEETS_SOFT_TIMEOUT_SEC:-45}"
      GOOGLE_SHEETS_RETRY_ATTEMPTS: "${MCP_GOOGLE_SHEETS_RETRY_ATTEMPTS:-5}"
      GOOGLE_SHEETS_RETRY_MAX_WAIT_SEC: "${MCP_GOOGLE_SHEETS_RETRY_MAX_WAIT_SEC:-60}"
      GOOGLE_SHEETS_JOB_DEADLINE_SEC: "${MCP_GOOGLE_SHEETS_JOB_DEADLINE_SEC:-600}"
      GOOGLE_SHEETS_READ_GATE_BUDGET_SEC: "${MCP_GOOGLE_SHEETS_READ_GATE_BUDGET_SEC:-15}"
      GOOGLE_SHEETS_READ_GATE_WAIT_SEC: "${MCP_GOOGLE_SHEETS_READ_GATE_WAIT_SEC:-60}"
      GOOGLE_SHEETS_SLOW_API_LOG_SEC: "${MCP_GOOGLE_SHEETS_SLOW_API_LOG_SEC:-5}"
      GOOGLE_SHEETS_BUSY_5XX_STREAK: "${MCP_GOOGLE_SHEETS_BUSY_5XX_STREAK:-2}"
      GOOGLE_SHEETS_BUSY_5XX_WINDOW_SEC: "${MCP_GOOGLE_SHEETS_BUSY_5XX_WINDOW_SEC:-120}"
      GOOGLE_SHEETS_BUSY_SLOW_SEC: "${MCP_GOOGLE_SHEETS_BUSY_SLOW_SEC:-30}"
      GOOGLE_SHEETS_SETTLE_FAST_SEC: "${MCP_GOOGLE_SHEETS_SETTLE_FAST_SEC:-5}"
      GOOGLE_SHEETS_BUSY_CALM_SEC: "${MCP_GOOGLE_SHEETS_BUSY_CALM_SEC:-15}"
      GOOGLE_SHEETS_EXPORT_MAX_BYTES: "${MCP_GOOGLE_SHEETS_EXPORT_MAX_BYTES:-52428800}"
      FASTMCP_SHOW_SERVER_BANNER: "false"
"""

_DROPBOX_ENV_TEMPLATE = """\
      DROPBOX_CREDENTIALS_FILE: /credentials/dropbox
      DROPBOX_PUBLIC_PORT: "{public_port}"
      DROPBOX_TIMEOUT_SEC: "${{MCP_DROPBOX_TIMEOUT_SEC:-120}}"
      DROPBOX_RETRY_ATTEMPTS: "${{MCP_DROPBOX_RETRY_ATTEMPTS:-5}}"
      DROPBOX_RETRY_MAX_WAIT_SEC: "${{MCP_DROPBOX_RETRY_MAX_WAIT_SEC:-60}}"
      DROPBOX_UPLOAD_MAX_BYTES: "${{MCP_DROPBOX_UPLOAD_MAX_BYTES:-157286400}}"
      DROPBOX_DOWNLOAD_MAX_BYTES: "${{MCP_DROPBOX_DOWNLOAD_MAX_BYTES:-268435456}}"
      FASTMCP_SHOW_SERVER_BANNER: "false"
"""

_DOCS_ENV = """\
      GOOGLE_SERVICE_ACCOUNT_FILE: /credentials/service-account.json
      GOOGLE_DOCS_TIMEOUT_SEC: "${MCP_GOOGLE_DOCS_TIMEOUT_SEC:-300}"
      GOOGLE_DOCS_SOFT_TIMEOUT_SEC: "${MCP_GOOGLE_DOCS_SOFT_TIMEOUT_SEC:-45}"
      GOOGLE_DOCS_EXPORT_MAX_BYTES: "${MCP_GOOGLE_DOCS_EXPORT_MAX_BYTES:-52428800}"
      GOOGLE_DOCS_RETRY_ATTEMPTS: "${MCP_GOOGLE_DOCS_RETRY_ATTEMPTS:-5}"
      GOOGLE_DOCS_RETRY_MAX_WAIT_SEC: "${MCP_GOOGLE_DOCS_RETRY_MAX_WAIT_SEC:-60}"
      FASTMCP_SHOW_SERVER_BANNER: "false"
"""

_SLIDES_ENV = """\
      GOOGLE_SERVICE_ACCOUNT_FILE: /credentials/service-account.json
      GOOGLE_SLIDES_TIMEOUT_SEC: "${MCP_GOOGLE_SLIDES_TIMEOUT_SEC:-300}"
      GOOGLE_SLIDES_EXPORT_MAX_BYTES: "${MCP_GOOGLE_SLIDES_EXPORT_MAX_BYTES:-52428800}"
      FASTMCP_SHOW_SERVER_BANNER: "false"
"""

_GMAIL_ENV = """\
      GOOGLE_SERVICE_ACCOUNT_FILE: /credentials/service-account.json
      GOOGLE_GMAIL_TIMEOUT_SEC: "${MCP_GOOGLE_GMAIL_TIMEOUT_SEC:-120}"
      GOOGLE_GMAIL_RETRY_ATTEMPTS: "${MCP_GOOGLE_GMAIL_RETRY_ATTEMPTS:-5}"
      GOOGLE_GMAIL_RETRY_MAX_WAIT_SEC: "${MCP_GOOGLE_GMAIL_RETRY_MAX_WAIT_SEC:-60}"
      FASTMCP_SHOW_SERVER_BANNER: "false"
"""

_DRIVE_ENV = """\
      GOOGLE_SERVICE_ACCOUNT_FILE: /credentials/service-account.json
      GOOGLE_DRIVE_TIMEOUT_SEC: "${MCP_GOOGLE_DRIVE_TIMEOUT_SEC:-300}"
      GOOGLE_DRIVE_RETRY_ATTEMPTS: "${MCP_GOOGLE_DRIVE_RETRY_ATTEMPTS:-5}"
      GOOGLE_DRIVE_RETRY_MAX_WAIT_SEC: "${MCP_GOOGLE_DRIVE_RETRY_MAX_WAIT_SEC:-60}"
      GOOGLE_DRIVE_DOWNLOAD_MAX_BYTES: "${MCP_GOOGLE_DRIVE_DOWNLOAD_MAX_BYTES:-52428800}"
      GOOGLE_DRIVE_CSVQUERY_CACHE_DIR: /var/lib/mcp-googledrive/csvquery
      GOOGLE_DRIVE_CSVQUERY_TIMEOUT_SEC: "${MCP_GOOGLE_DRIVE_CSVQUERY_TIMEOUT_SEC:-300}"
      FASTMCP_SHOW_SERVER_BANNER: "false"
"""


def render_base() -> str:
    """Return ``name: omcp``."""
    return f'name: {COMPOSE_PROJECT}\n'


def render_instance(
    server: ServerInstance,
    *,
    config_home: Path,
    state_home: Path,
    home: Path,
) -> str:
    """Render one enabled instance fragment."""
    renderer = _RENDERERS.get(server.type_name)
    if renderer is None:
        raise RuntimePlanError(f"unknown server type '{server.type_name}'")
    return renderer(server, config_home=config_home, state_home=state_home, home=home)


def oauth_access_token_env(instance_name: str) -> str:
    """Return the runtime env key that carries one oauth instance's access token."""
    return f'{instance_name.upper().replace("-", "_")}_ACCESS_TOKEN'


def uses_api_key(config: dict[str, object]) -> bool:
    """Return whether catalog config names a non-empty token_file pointer."""
    raw = config.get('token_file')
    return isinstance(raw, str) and bool(raw.strip())


def _datadog_upstream_url() -> str:
    """Return the US1 MCP URL limited to core tools minus the omit list."""
    omitted = ','.join(_DATADOG_OMIT_TOOLS)
    return f'https://mcp.datadoghq.com/v1/mcp?toolsets=core&omit_tools={omitted}'


def _upstream_url(instance: ServerInstance) -> str:
    """Resolve the MCP upstream URL for hosted and catalog-oauth instances."""
    type_name = instance.type_name
    url_raw = instance.config.get('url')
    if url_raw is None:
        default = _HOSTED_UPSTREAM_DEFAULTS.get(type_name)
        if default is None:
            raise RuntimePlanError(f'{instance.name} missing url')
        return default
    if not isinstance(url_raw, str):
        raise RuntimePlanError(f'{instance.name} url must be a string')
    url = url_raw.strip()
    if type_name == 'oauth' and not url:
        raise RuntimePlanError(f'{instance.name} requires url')
    if not url:
        default = _HOSTED_UPSTREAM_DEFAULTS.get(type_name)
        if default is None:
            raise RuntimePlanError(f'{instance.name} missing url')
        return default
    if not url.startswith(('http://', 'https://')):
        raise RuntimePlanError(f'{instance.name} url must be http or https')
    return url


def _quote(value: str) -> str:
    """Quote a YAML scalar that contains colons or spaces."""
    escaped = value.replace('\\', '\\\\').replace('"', '\\"')
    return f'"{escaped}"'


def _watch_servers(*relative_dirs: str) -> str:
    """Render rebuild watches as absolute directories under the servers tree."""
    root = servers_root()
    lines = ['    develop:', '      watch:']
    for relative in relative_dirs:
        lines.append('        - action: rebuild')
        lines.append(f'          path: {_quote(str(root / relative))}')
    return '\n'.join(lines) + '\n'


def _watch_auth_proxy() -> str:
    """Render Compose Watch on the packaged auth-proxy tree."""
    root = auth_proxy_root()
    return '    develop:\n' '      watch:\n' '        - action: rebuild\n' f'          path: {_quote(str(root))}\n'


def _credential_path(instance: ServerInstance, key: str, *, config_home: Path, home: Path) -> Path:
    """Expand one credentials or vault pointer from the catalog."""
    raw = instance.config.get(key)
    if key in ('credentials', 'token_file'):
        return resolve_credential_path(raw, config_home=config_home, home=home, instance=instance.name)
    if not isinstance(raw, str) or not raw.strip():
        raise RuntimePlanError(f'{instance.name} missing {key}')
    return expand_catalog_path(raw.strip(), config_home=config_home, home=home)


def _local_build(
    instance: ServerInstance,
    *,
    dockerfile: str,
    container_port: int,
    environment: str,
    volumes: list[str],
    watch_dirs: tuple[str, ...],
    named_volume: str | None = None,
) -> str:
    """Render a locally built server with shared restart and watch shape."""
    name = service_name(instance)
    volume_lines = '\n'.join(f'      - {_quote(item)}' for item in volumes)
    text = (
        f'services:\n'
        f'  {name}:\n'
        f'    build:\n'
        f'      context: {_quote(str(servers_root()))}\n'
        f'      dockerfile: {dockerfile}\n'
        f'    ports:\n'
        f'      - {_quote(f"127.0.0.1:{instance.port}:{container_port}")}\n'
        f'    environment:\n'
        f'{environment}'
        f'    volumes:\n'
        f'{volume_lines}\n'
        f'    restart: unless-stopped\n'
        f'{_watch_servers(*watch_dirs)}'
    )
    if named_volume is not None:
        text += f'volumes:\n  {named_volume}:\n'
    return text


def _render_google(
    instance: ServerInstance,
    *,
    config_home: Path,
    home: Path,
    environment: str,
    extra_volumes: list[str] | None = None,
    named_volume: str | None = None,
) -> str:
    """Mount the resolved credential path into a Google API image."""
    credentials = _credential_path(instance, 'credentials', config_home=config_home, home=home)
    volumes = [f'{credentials}:/credentials/service-account.json:ro', *(extra_volumes or [])]
    return _local_build(
        instance,
        dockerfile=f'{instance.type_name}/Dockerfile',
        container_port=_GOOGLE_CONTAINER_PORT,
        environment=environment,
        volumes=volumes,
        watch_dirs=(instance.type_name, '_shared'),
        named_volume=named_volume,
    )


def _helm_allowed_line(instance: ServerInstance) -> str:
    """Render ``HELM_MCP_ALLOWED_CONTEXTS`` from the catalog or an empty default."""
    raw = instance.config.get('allowed_contexts')
    if raw is None:
        return '      HELM_MCP_ALLOWED_CONTEXTS: ""\n'
    if isinstance(raw, str):
        return f'      HELM_MCP_ALLOWED_CONTEXTS: {_quote(raw)}\n'
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise RuntimePlanError(f'server {instance.name} allowed_contexts must be non-empty strings')
            parts.append(item.strip())
        return f'      HELM_MCP_ALLOWED_CONTEXTS: {_quote(",".join(parts))}\n'
    raise RuntimePlanError(f'server {instance.name} allowed_contexts must be a string or list')


def _render_sheets(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del state_home
    return _render_google(instance, config_home=config_home, home=home, environment=_SHEETS_ENV)


def _render_docs(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del state_home
    return _render_google(instance, config_home=config_home, home=home, environment=_DOCS_ENV)


def _render_slides(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del state_home
    return _render_google(instance, config_home=config_home, home=home, environment=_SLIDES_ENV)


def _render_gmail(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del state_home
    return _render_google(instance, config_home=config_home, home=home, environment=_GMAIL_ENV)


def _render_dropbox(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del state_home
    credentials = _credential_path(instance, 'credentials', config_home=config_home, home=home)
    environment = _DROPBOX_ENV_TEMPLATE.format(public_port=instance.port)
    volumes = [f'{credentials}:/credentials/dropbox:ro']
    return _local_build(
        instance,
        dockerfile='dropbox/Dockerfile',
        container_port=_GOOGLE_CONTAINER_PORT,
        environment=environment,
        volumes=volumes,
        watch_dirs=('dropbox', '_shared'),
    )


def _drive_environment(instance: ServerInstance) -> str:
    """Return shared Drive env lines plus catalog identity and upload port wiring."""
    identity = instance.config.get('identity')
    if identity not in ('user', 'service_account'):
        raise RuntimePlanError(f'{instance.name} requires identity service_account or user')
    return (
        f'{_DRIVE_ENV}'
        f'      GOOGLE_DRIVE_IDENTITY: "{identity}"\n'
        f'      GOOGLE_DRIVE_PUBLIC_PORT: "{instance.port}"\n'
        f'      GOOGLE_DRIVE_UPLOAD_MAX_BYTES: "${{MCP_GOOGLE_DRIVE_UPLOAD_MAX_BYTES:-268435456}}"\n'
    )


def _render_drive(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del state_home
    volume = f'{instance.name}-csvquery'
    return _render_google(
        instance,
        config_home=config_home,
        home=home,
        environment=_drive_environment(instance),
        extra_volumes=[f'{volume}:/var/lib/mcp-googledrive/csvquery'],
        named_volume=volume,
    )


def _render_probe(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del config_home, state_home, home
    name = service_name(instance)
    return (
        f'services:\n'
        f'  {name}:\n'
        f'    build:\n'
        f'      context: {_quote(str(servers_root()))}\n'
        f'      dockerfile: probe/Dockerfile\n'
        f'    ports:\n'
        f'      - {_quote(f"127.0.0.1:{instance.port}:{instance.port}")}\n'
        f'    environment:\n'
        f'      MCP_HTTP_PORT: "{instance.port}"\n'
        f'      FASTMCP_SHOW_SERVER_BANNER: "false"\n'
        f'    restart: unless-stopped\n'
        f'{_watch_servers("probe", "_shared")}'
    )


def _render_helm(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del config_home, home
    name = service_name(instance)
    kube_mount = f'{state_home / "kubeconfig"}:/kubeconfig:ro'
    allowed = _helm_allowed_line(instance)
    return (
        f'services:\n'
        f'  {name}:\n'
        f'    build:\n'
        f'      context: {_quote(str(servers_root()))}\n'
        f'      dockerfile: helm/Dockerfile\n'
        f'    ports:\n'
        f'      - {_quote(f"127.0.0.1:{instance.port}:{_HELM_CONTAINER_PORT}")}\n'
        f'    environment:\n'
        f'      HELM_MCP_KUBECONFIG: /kubeconfig\n'
        f'{allowed}'
        f'      HELM_MCP_DEFAULT_TIMEOUT_SEC: "${{MCP_HELM_TIMEOUT_SEC:-20}}"\n'
        f'      HELM_MCP_MAX_OUTPUT_BYTES: "${{MCP_HELM_MAX_OUTPUT_BYTES:-2000000}}"\n'
        f'      FASTMCP_SHOW_SERVER_BANNER: "false"\n'
        f'    volumes:\n'
        f'      - {_quote(kube_mount)}\n'
        f'    stop_grace_period: 5s\n'
        f'    restart: unless-stopped\n'
        f'{_watch_servers("helm", "_shared")}'
    )


def _render_clickup(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del config_home, state_home, home
    prefix = instance_env_prefix(instance.name)
    name = service_name(instance)
    return (
        f'services:\n'
        f'  {name}:\n'
        f'    build:\n'
        f'      context: {_quote(str(servers_root()))}\n'
        f'      dockerfile: clickup/Dockerfile\n'
        f'    ports:\n'
        f'      - {_quote(f"127.0.0.1:{instance.port}:{instance.port}")}\n'
        f'    environment:\n'
        f'      MCP_HTTP_PORT: "{instance.port}"\n'
        f'      CLICKUP_ACCESS_TOKEN: ${{{prefix}_ACCESS_TOKEN}}\n'
        f'      CLICKUP_WORKSPACE_ID: ${{{prefix}_WORKSPACE_ID}}\n'
        f'      FASTMCP_SHOW_SERVER_BANNER: "false"\n'
        f'    stop_grace_period: 5s\n'
        f'    restart: unless-stopped\n'
        f'{_watch_servers("clickup", "_shared")}'
    )


def _render_pagerduty(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    """Render a loopback-only PagerDuty service using per-instance credentials."""
    del config_home, state_home, home
    prefix = instance_env_prefix(instance.name)
    name = service_name(instance)
    return (
        f'services:\n'
        f'  {name}:\n'
        f'    build:\n'
        f'      context: {_quote(str(servers_root()))}\n'
        f'      dockerfile: pagerduty/Dockerfile\n'
        f'    ports:\n'
        f'      - {_quote(f"127.0.0.1:{instance.port}:{instance.port}")}\n'
        f'    environment:\n'
        f'      MCP_HTTP_PORT: "{instance.port}"\n'
        f'      PAGERDUTY_USER_API_KEY: ${{{prefix}_USER_API_KEY}}\n'
        f'      PAGERDUTY_REGION: ${{{prefix}_REGION}}\n'
        f'      FASTMCP_SHOW_SERVER_BANNER: "false"\n'
        f'    stop_grace_period: 5s\n'
        f'    restart: unless-stopped\n'
        f'{_watch_servers("pagerduty", "_shared")}'
    )


def _render_obsidian(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del state_home
    vault = _credential_path(instance, 'vault', config_home=config_home, home=home)
    name = service_name(instance)
    return (
        f'services:\n'
        f'  {name}:\n'
        f'    build:\n'
        f'      context: {_quote(str(servers_root()))}\n'
        f'      dockerfile: obsidian/Dockerfile\n'
        f'    ports:\n'
        f'      - {_quote(f"127.0.0.1:{instance.port}:{instance.port}")}\n'
        f'    environment:\n'
        f'      MCP_HTTP_PORT: "{instance.port}"\n'
        f'      OBSIDIAN_VAULT: /vault\n'
        f'      FASTMCP_SHOW_SERVER_BANNER: "false"\n'
        f'    volumes:\n'
        f'      - {_quote(f"{vault}:/vault:rw")}\n'
        f'    restart: unless-stopped\n'
        f'{_watch_servers("obsidian", "_shared")}'
    )


def _render_kubernetes(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del config_home, home
    name = service_name(instance)
    kube_mount = f'{state_home / "kubeconfig"}:/kubeconfig:ro'
    return (
        f'services:\n'
        f'  {name}:\n'
        f'    image: {PINNED_KUBERNETES_IMAGE}\n'
        f'    ports:\n'
        f'      - {_quote(f"127.0.0.1:{instance.port}:{instance.port}")}\n'
        f'    command:\n'
        f'      - --port={instance.port}\n'
        f'      - --kubeconfig=/kubeconfig\n'
        f'      - --read-only\n'
        f'      - --stateless\n'
        f'    volumes:\n'
        f'      - {_quote(kube_mount)}\n'
        f'    stop_grace_period: 5s\n'
        f'    restart: unless-stopped\n'
    )


def _render_grafana(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del config_home, state_home, home
    prefix = instance_env_prefix(instance.name)
    name = service_name(instance)
    return (
        f'services:\n'
        f'  {name}:\n'
        f'    image: {PINNED_GRAFANA_IMAGE}\n'
        f'    ports:\n'
        f'      - {_quote(f"127.0.0.1:{instance.port}:{instance.port}")}\n'
        f'    environment:\n'
        f'      GRAFANA_URL: ${{{prefix}_URL}}\n'
        f'      GRAFANA_SERVICE_ACCOUNT_TOKEN: ${{{prefix}_SERVICE_ACCOUNT_TOKEN}}\n'
        f'      GRAFANA_ORG_ID: ${{{prefix}_ORG_ID}}\n'
        f'    command:\n'
        f'      - -t\n'
        f'      - streamable-http\n'
        f'      - --address\n'
        f'      - 0.0.0.0:{instance.port}\n'
        f'      - --disable-write\n'
        f'    stop_grace_period: 5s\n'
        f'    restart: unless-stopped\n'
    )


def _render_posthog(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del config_home, state_home, home
    prefix = instance_env_prefix(instance.name)
    url_default = DEFAULT_POSTHOG_MCP_URL
    url_raw = instance.config.get('url')
    if isinstance(url_raw, str) and url_raw.strip():
        url_default = url_raw.strip()
    name = service_name(instance)
    return (
        f'services:\n'
        f'  {name}:\n'
        f'    image: {PINNED_MCP_PROXY_IMAGE}\n'
        f'    ports:\n'
        f'      - {_quote(f"127.0.0.1:{instance.port}:{instance.port}")}\n'
        f'    entrypoint:\n'
        f'      - /bin/sh\n'
        f'      - -lc\n'
        f'    command:\n'
        f'      - >\n'
        f'        exec /app/.venv/bin/mcp-proxy --host=0.0.0.0 --port={instance.port} -- '
        f'/app/.venv/bin/mcp-proxy --transport=streamablehttp --headers Authorization '
        f'"Bearer $${{{prefix}_API_KEY}}" "$${{{prefix}_MCP_URL:-{url_default}}}"\n'
        f'    stop_grace_period: 5s\n'
        f'    restart: unless-stopped\n'
    )


def _render_sentry(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del config_home, state_home, home
    prefix = instance_env_prefix(instance.name)
    name = service_name(instance)
    return (
        f'services:\n'
        f'  {name}:\n'
        f'    image: {PINNED_MCP_PROXY_IMAGE}\n'
        f'    ports:\n'
        f'      - {_quote(f"127.0.0.1:{instance.port}:{instance.port}")}\n'
        f'    entrypoint:\n'
        f'      - /bin/sh\n'
        f'      - -lc\n'
        f'    command:\n'
        f'      - >\n'
        f'        exec /app/.venv/bin/mcp-proxy --host=0.0.0.0 --port={instance.port} -- '
        f'/app/.venv/bin/mcp-proxy --transport=streamablehttp --headers Authorization '
        f'"Sentry-Bearer $${{{prefix}_ACCESS_TOKEN}}" https://mcp.sentry.dev/mcp\n'
        f'    stop_grace_period: 5s\n'
        f'    restart: unless-stopped\n'
    )


def _render_oauth_proxy(
    instance: ServerInstance,
    *,
    config_home: Path,
    upstream_url: str,
    bearer_env: str,
    allow_patterns: str,
    deny_patterns: str,
) -> str:
    """Render one hosted OAuth auth_proxy service."""
    name = service_name(instance)
    oauth_mount = f'{config_home / "oauth"}:/oauth:rw'
    return (
        f'services:\n'
        f'  {name}:\n'
        f'    build:\n'
        f'      context: {_quote(str(auth_proxy_root()))}\n'
        f'    ports:\n'
        f'      - {_quote(f"127.0.0.1:{instance.port}:{instance.port}")}\n'
        f'    environment:\n'
        f'      OAUTH_INSTANCE: {instance.name}\n'
        f'      OAUTH_TOKEN_FILE: /oauth/{instance.name}.json\n'
        f'      MCP_LISTEN_PORT: "{instance.port}"\n'
        f'      MCP_UPSTREAM_URL: {_quote(upstream_url)}\n'
        f'      MCP_ACCESS_TOKEN_ENV: {bearer_env}\n'
        f'      MCP_AUTH_HEADER_NAME: Authorization\n'
        f'      MCP_AUTH_HEADER_VALUE_TEMPLATE: "Bearer {{token}}"\n'
        f'      MCP_TOOL_ALLOW_PATTERNS: \'{allow_patterns}\'\n'
        f'      MCP_TOOL_DENY_PATTERNS: \'{deny_patterns}\'\n'
        f'    user: "${{OMCP_HOST_UID:-0}}:${{OMCP_HOST_GID:-0}}"\n'
        f'    volumes:\n'
        f'      - {_quote(oauth_mount)}\n'
        f'    stop_grace_period: 5s\n'
        f'    restart: unless-stopped\n'
        f'{_watch_auth_proxy()}'
    )


def _render_attio(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del state_home, home
    allow = '["^get-.*$","^list-.*$","^run-basic-report$","^search-.*$","^semantic-search-.*$","^whoami$"]'
    return _render_oauth_proxy(
        instance,
        config_home=config_home,
        upstream_url=_upstream_url(instance),
        bearer_env=oauth_access_token_env(instance.name),
        allow_patterns=allow,
        deny_patterns='[]',
    )


def _render_atlassian(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del state_home, home
    if uses_api_key(instance.config):
        return _render_static_proxy(
            instance,
            upstream_url='https://mcp.atlassian.com/v2/mcp',
            allow_patterns='[]',
            deny_patterns='[]',
        )
    return _render_oauth_proxy(
        instance,
        config_home=config_home,
        upstream_url=_upstream_url(instance),
        bearer_env=oauth_access_token_env(instance.name),
        allow_patterns='[]',
        deny_patterns='[]',
    )


def _render_datadog(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del state_home, home
    allow = '[' + ','.join(f'"^{name}$"' for name in _DATADOG_METRIC_TOOLS) + ']'
    upstream_url = _datadog_upstream_url()
    if uses_api_key(instance.config):
        return _render_static_proxy(
            instance,
            upstream_url=upstream_url,
            allow_patterns=allow,
            deny_patterns='[]',
        )
    return _render_oauth_proxy(
        instance,
        config_home=config_home,
        upstream_url=upstream_url,
        bearer_env=oauth_access_token_env(instance.name),
        allow_patterns=allow,
        deny_patterns='[]',
    )


def _render_catalog_oauth(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del state_home, home
    return _render_oauth_proxy(
        instance,
        config_home=config_home,
        upstream_url=_upstream_url(instance),
        bearer_env=oauth_access_token_env(instance.name),
        allow_patterns='[]',
        deny_patterns='[]',
    )


def _render_catalog_static_proxy(instance: ServerInstance, *, config_home: Path, state_home: Path, home: Path) -> str:
    del config_home, state_home, home
    url = instance.config.get('url')
    if not isinstance(url, str) or not url.strip():
        raise RuntimePlanError(f'{instance.name} missing url')
    return _render_static_proxy(
        instance,
        upstream_url=url.strip(),
        allow_patterns='[]',
        deny_patterns='[]',
    )


def _render_static_proxy(
    instance: ServerInstance,
    *,
    upstream_url: str,
    allow_patterns: str,
    deny_patterns: str,
) -> str:
    """Render a static-header proxy whose secrets are supplied by runtime ``.env``."""
    name = service_name(instance)
    header_name_env, header_value_env, extra_env = static_auth_env_names(instance.name)
    return (
        f'services:\n'
        f'  {name}:\n'
        f'    build:\n'
        f'      context: {_quote(str(auth_proxy_root()))}\n'
        f'    ports:\n'
        f'      - {_quote(f"127.0.0.1:{instance.port}:{instance.port}")}\n'
        f'    environment:\n'
        f'      MCP_STATIC_AUTH: "1"\n'
        f'      MCP_LISTEN_PORT: "{instance.port}"\n'
        f'      MCP_UPSTREAM_URL: {_quote(upstream_url)}\n'
        f'      MCP_AUTH_HEADER_NAME_ENV: {header_name_env}\n'
        f'      MCP_AUTH_HEADER_VALUE_ENV: {header_value_env}\n'
        f'      MCP_EXTRA_HEADERS_ENV: {extra_env}\n'
        f'      {header_name_env}: ${{{header_name_env}}}\n'
        f'      {header_value_env}: ${{{header_value_env}}}\n'
        f'      {extra_env}: ${{{extra_env}}}\n'
        f'      MCP_TOOL_ALLOW_PATTERNS: \'{allow_patterns}\'\n'
        f'      MCP_TOOL_DENY_PATTERNS: \'{deny_patterns}\'\n'
        f'    stop_grace_period: 5s\n'
        f'    restart: unless-stopped\n'
        f'{_watch_auth_proxy()}'
    )


_RENDERERS = {
    'googlesheets': _render_sheets,
    'googledocs': _render_docs,
    'googleslides': _render_slides,
    'googledrive': _render_drive,
    'gmail': _render_gmail,
    'dropbox': _render_dropbox,
    'probe': _render_probe,
    'helm': _render_helm,
    'clickup': _render_clickup,
    'pagerduty': _render_pagerduty,
    'obsidian': _render_obsidian,
    'kubernetes': _render_kubernetes,
    'grafana': _render_grafana,
    'posthog': _render_posthog,
    'sentry': _render_sentry,
    'attio': _render_attio,
    'atlassian': _render_atlassian,
    'datadog': _render_datadog,
    'glitchtip': _render_catalog_static_proxy,
    'umami': _render_catalog_static_proxy,
    'oauth': _render_catalog_oauth,
}
