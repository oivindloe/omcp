# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Run an authenticated nested mcp-proxy using static headers or refreshed OAuth."""

import http.client
import json
import os
import signal
import subprocess  # nosec B404 - command is an internal fixed mcp-proxy executable.
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

_EXPIRY_SKEW_SECONDS = 30
_HTTP_TIMEOUT_SECONDS = 15
_RESTART_BACKOFF_SECONDS = 1
_TOKEN_CACHE_SECONDS = 60
# Stay under compose stop_grace_period (5s) so Docker does not SIGKILL the supervisor.
_CHILD_TERMINATE_TIMEOUT_SECONDS = 3
_CHILD_KILL_TIMEOUT_SECONDS = 2
_MCP_PROXY = '/app/.venv/bin/mcp-proxy'
# Attio's token endpoint sits behind a WAF that rejects urllib's default
# `Python-urllib/3.x` agent with HTTP 403 (Cloudflare error 1010).
_USER_AGENT = 'omcp-auth-proxy/1.0'
_INITIALIZE_BODY = json.dumps(
    {
        'jsonrpc': '2.0',
        'id': 0,
        'method': 'initialize',
        'params': {
            'protocolVersion': '2025-06-18',
            'capabilities': {},
            'clientInfo': {'name': 'omcp-auth-proxy', 'version': '1.0'},
        },
    }
).encode('utf-8')


class UpstreamUnavailableError(Exception):
    """Raised when the upstream MCP endpoint cannot answer an initialize request."""


class _NoRedirects(HTTPRedirectHandler):
    """Surface 3xx as HTTPError instead of letting urllib rewrite or refuse the POST."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        """Decline every redirect so check_upstream sees the original status."""
        return None


_PROBE_OPENER = build_opener(_NoRedirects())


def _probe_open(request: Request) -> http.client.HTTPResponse:
    """Open an upstream probe request without following redirects."""
    response: http.client.HTTPResponse = _PROBE_OPENER.open(  # nosec B310 - operator-configured URL.
        request, timeout=_HTTP_TIMEOUT_SECONDS
    )
    return response


@dataclass(frozen=True)
class ProxyConfig:
    """Hold environment-derived configuration for one authenticated MCP proxy."""

    instance: str
    token_file: Path
    listen_port: str
    upstream_url: str
    access_token_env: str | None
    header_name: str
    header_value_template: str
    allow_patterns_json: str
    deny_patterns_json: str
    static_auth: bool = False
    header_name_env: str | None = None
    header_value_env: str | None = None
    extra_headers_env: str | None = None

    @classmethod
    def from_environment(cls) -> ProxyConfig:
        """Build proxy configuration from the Compose-provided environment."""
        allow_patterns_json = _policy_json_from_environment('MCP_TOOL_ALLOW_PATTERNS')
        deny_patterns_json = _policy_json_from_environment('MCP_TOOL_DENY_PATTERNS')
        if os.environ.get('MCP_STATIC_AUTH', '').strip() == '1':
            # Static keys never refresh, so there is no OAuth token file to mount.
            return cls(
                instance=os.environ.get('OAUTH_INSTANCE', 'static').strip() or 'static',
                token_file=Path('/unused'),
                listen_port=_required_environment('MCP_LISTEN_PORT'),
                upstream_url=_required_environment('MCP_UPSTREAM_URL'),
                access_token_env=None,
                header_name='Authorization',
                header_value_template='{token}',
                allow_patterns_json=allow_patterns_json,
                deny_patterns_json=deny_patterns_json,
                static_auth=True,
                header_name_env=_required_environment('MCP_AUTH_HEADER_NAME_ENV'),
                header_value_env=_required_environment('MCP_AUTH_HEADER_VALUE_ENV'),
                extra_headers_env=os.environ.get('MCP_EXTRA_HEADERS_ENV', '').strip() or None,
            )
        return cls(
            instance=_required_environment('OAUTH_INSTANCE'),
            token_file=Path(_required_environment('OAUTH_TOKEN_FILE')),
            listen_port=_required_environment('MCP_LISTEN_PORT'),
            upstream_url=_required_environment('MCP_UPSTREAM_URL'),
            access_token_env=os.environ.get('MCP_ACCESS_TOKEN_ENV'),
            header_name=os.environ.get('MCP_AUTH_HEADER_NAME', 'Authorization').strip() or 'Authorization',
            header_value_template=(
                os.environ.get('MCP_AUTH_HEADER_VALUE_TEMPLATE', 'Bearer {token}').strip() or 'Bearer {token}'
            ),
            allow_patterns_json=allow_patterns_json,
            deny_patterns_json=deny_patterns_json,
        )


def run_proxy_once(config: ProxyConfig) -> None:
    """Run the nested proxy until its token changes or needs refreshing."""
    token = _load_token(config)
    if _is_near_expiry(token):
        print(f'refreshing OAuth token for {config.instance}', flush=True)
        token = refresh_token(token)
        _write_token(config.token_file, token)

    access_token = _required_text(token, 'access_token')
    check_upstream(
        config.upstream_url,
        {config.header_name: config.header_value_template.format(token=access_token)},
    )
    with subprocess.Popen(  # nosec B603 - arguments use no shell and a fixed executable.
        _proxy_command(config),
        env=_proxy_environment(config, access_token),
    ) as child:
        try:
            while True:
                refresh_delay = _seconds_until_refresh(token)
                delay = _TOKEN_CACHE_SECONDS if refresh_delay is None else min(_TOKEN_CACHE_SECONDS, refresh_delay)
                try:
                    child.wait(timeout=delay)
                    break
                except subprocess.TimeoutExpired:
                    latest_token = _load_token(config)
                    if latest_token != token or _is_near_expiry(latest_token):
                        break
        finally:
            _terminate_child(child)


def run_forever(config: ProxyConfig) -> None:
    """Keep the nested proxy running, refreshing OAuth or restarting a static key."""
    if config.static_auth:
        while True:
            run_static_once(config)
            time.sleep(_RESTART_BACKOFF_SECONDS)
        return
    while True:
        run_proxy_once(config)
        # Bound crash restart rate so a failing child cannot tight-loop the supervisor.
        time.sleep(_RESTART_BACKOFF_SECONDS)


def run_static_once(config: ProxyConfig) -> None:
    """Run the nested proxy with headers taken from the runtime env, not an OAuth file."""
    if not config.header_name_env or not config.header_value_env:
        raise ValueError('static auth requires header name and value env names')
    header_name = _required_environment(config.header_name_env)
    header_value = _required_environment(config.header_value_env)
    extra_json = _static_extra_headers(config)
    check_upstream(config.upstream_url, {header_name: header_value, **json.loads(extra_json)})
    with subprocess.Popen(  # nosec B603 - arguments use no shell and a fixed executable.
        _proxy_command(config),
        env=_child_environment(config, header_name, header_value, extra_json),
    ) as child:
        try:
            child.wait()
        finally:
            _terminate_child(child)


def _static_extra_headers(config: ProxyConfig) -> str:
    """Return the extra-header JSON, defaulting a missing value to an empty object."""
    if not config.extra_headers_env:
        return '{}'
    raw = os.environ.get(config.extra_headers_env, '').strip() or '{}'
    parsed = json.loads(raw)
    if not isinstance(parsed, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in parsed.items()
    ):
        raise ValueError(f'{config.extra_headers_env} must be a JSON object of strings')
    return raw


def check_upstream(url: str, headers: dict[str, str]) -> None:
    """Send one MCP initialize so a dead upstream fails here, not inside mcp-proxy.

    Without this, the nested proxy starts anyway and reports a missing endpoint
    as nested `Session terminated` / `Connection closed` exception groups on every
    restart.
    """
    request = Request(
        url,
        data=_INITIALIZE_BODY,
        headers={
            **headers,
            'Content-Type': 'application/json',
            'Accept': 'application/json, text/event-stream',
            'User-Agent': _USER_AGENT,
        },
        method='POST',
    )
    # Query strings may carry vendor keys, so messages name only scheme, host, and path.
    shown = urlsplit(url)._replace(query='', fragment='').geturl()
    try:
        with _probe_open(request) as response:
            session_id = response.headers.get('Mcp-Session-Id')
    except HTTPError as exc:
        # The bridge's HTTP client follows redirects; leave 3xx targets to it.
        if 300 <= exc.code < 400:
            return
        raise UpstreamUnavailableError(_describe_upstream_status(shown, exc.code)) from exc
    except (URLError, OSError, http.client.HTTPException) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        raise UpstreamUnavailableError(f'{shown} is unreachable: {reason}') from exc
    if session_id:
        _end_probe_session(url, headers, session_id)


def _describe_upstream_status(url: str, code: int) -> str:
    """Explain an initialize HTTP failure in terms of what the operator should check."""
    if code == 404:
        return f'{url} returned HTTP 404: no MCP endpoint there; check that MCP is enabled on the server'
    if code in (401, 403):
        return f'{url} rejected the credentials (HTTP {code}); check the configured key or token'
    return f'{url} returned HTTP {code} to initialize'


def _end_probe_session(url: str, headers: dict[str, str], session_id: str) -> None:
    """Best-effort DELETE of the probe's session so stateful servers do not keep it."""
    request = Request(
        url,
        headers={**headers, 'Mcp-Session-Id': session_id, 'User-Agent': _USER_AGENT},
        method='DELETE',
    )
    try:
        with _probe_open(request):
            pass
    except OSError:
        # Servers may answer DELETE with 405; the session then expires on its own.
        pass

    except http.client.HTTPException:
        # Servers may answer DELETE with 405; the session then expires on its own.
        pass


def refresh_token(token: dict[str, Any]) -> dict[str, Any]:
    """Exchange a refresh token and retain metadata required for the next refresh."""
    endpoint = _required_text(token, 'token_endpoint')
    refresh = _required_text(token, 'refresh_token')
    client_id = _required_text(token, 'client_id')
    form = {
        'grant_type': 'refresh_token',
        'refresh_token': refresh,
        'client_id': client_id,
    }
    client_secret = _optional_text(token, 'client_secret')
    if client_secret is not None:
        form['client_secret'] = client_secret

    request = Request(
        endpoint,
        data=urlencode(form).encode('utf-8'),
        headers={
            'Content-Type': 'application/x-www-form-urlencoded',
            'Accept': 'application/json',
            'User-Agent': _USER_AGENT,
        },
        method='POST',
    )
    try:
        with urlopen(
            request, timeout=_HTTP_TIMEOUT_SECONDS
        ) as response:  # nosec B310 - token endpoint is user OAuth configuration.
            payload = json.loads(response.read().decode('utf-8'))
    except HTTPError as exc:
        raise ValueError(f'OAuth refresh to {endpoint} failed: HTTP {exc.code} {_error_detail(exc)}') from exc
    if not isinstance(payload, dict):
        raise ValueError('OAuth refresh response must be a JSON object')

    access_token = _required_text(payload, 'access_token')
    updated = dict(token)
    updated['access_token'] = access_token
    if (new_refresh := _optional_text(payload, 'refresh_token')) is not None:
        updated['refresh_token'] = new_refresh
    if (scope := _optional_text(payload, 'scope')) is not None:
        updated['scope'] = scope
    if 'expires_in' in payload:
        updated['expires_at'] = int(time.time()) + _expiry_seconds(payload['expires_in'])
    return updated


def _error_detail(exc: HTTPError) -> str:
    """Summarize a token endpoint error body so refresh failures are diagnosable."""
    try:
        body = exc.read().decode('utf-8', errors='replace').strip()
    except OSError:
        return exc.reason or ''
    return ' '.join(body.split())[:200] or (exc.reason or '')


def _load_token(config: ProxyConfig) -> dict[str, Any]:
    """Read the mounted token file, falling back to the injected runtime token."""
    if config.token_file.is_file():
        payload = json.loads(config.token_file.read_text(encoding='utf-8'))
        if not isinstance(payload, dict):
            raise ValueError(f'OAuth token file must contain a JSON object: {config.token_file}')
        return payload

    environment_token = os.environ.get(config.access_token_env, '').strip() if config.access_token_env else ''
    if environment_token:
        return {'access_token': environment_token}
    raise FileNotFoundError(f'OAuth token file not found: {config.token_file}')


def _write_token(path: Path, token: dict[str, Any]) -> None:
    """Rewrite the mounted OAuth token JSON after a successful refresh."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(token, indent=2, sort_keys=True) + '\n'
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.stem}-', suffix='.json', dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(payload)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _is_near_expiry(token: dict[str, Any]) -> bool:
    """Return whether an expiry timestamp is within the refresh safety window."""
    expires_at = token.get('expires_at')
    return isinstance(expires_at, int | float) and time.time() >= expires_at - _EXPIRY_SKEW_SECONDS


def _seconds_until_refresh(token: dict[str, Any]) -> float | None:
    """Return the time until the token refresh window, if its expiry is known."""
    expires_at = token.get('expires_at')
    if not isinstance(expires_at, int | float):
        return None
    return max(0, expires_at - _EXPIRY_SKEW_SECONDS - time.time())


def _proxy_environment(config: ProxyConfig, access_token: str) -> dict[str, str]:
    """Build the child environment without exposing the bearer in argv."""
    return _child_environment(
        config,
        config.header_name,
        config.header_value_template.format(token=access_token),
        None,
    )


def _child_environment(
    config: ProxyConfig,
    header_name: str,
    header_value: str,
    extra_headers_json: str | None,
) -> dict[str, str]:
    """Build the child environment for one upstream header set."""
    environment = dict(os.environ)
    environment['MCP_UPSTREAM_URL'] = config.upstream_url
    environment['MCP_AUTH_HEADER_NAME'] = header_name
    environment['MCP_AUTH_HEADER_VALUE'] = header_value
    environment['MCP_TOOL_ALLOW_PATTERNS'] = config.allow_patterns_json
    environment['MCP_TOOL_DENY_PATTERNS'] = config.deny_patterns_json
    if extra_headers_json is not None:
        environment['MCP_EXTRA_HEADERS_JSON'] = extra_headers_json
    return environment


def _proxy_command(config: ProxyConfig) -> list[str]:
    """Expose the policy-filtered stdio bridge over local Streamable HTTP.

    Serve clients statelessly: sessions live only in this child's memory, and the
    supervisor respawns it on every token refresh or credential change. A stateful
    hop would answer each post-restart request with 400 (unknown session id) until
    the client re-handshakes, which Cursor does not do on its own. Upstream session
    continuity is unaffected — the bridge keeps one authenticated Attio session.

    WARNING log level drops per-request INFO noise from uvicorn access lines and
    MCP SDK ``Terminating session: None`` teardown under ``--stateless``.
    """
    return [
        _MCP_PROXY,
        '--host=0.0.0.0',
        f'--port={config.listen_port}',
        '--stateless',
        '--log-level=WARNING',
        '--pass-environment',
        '--',
        '/app/.venv/bin/python',
        '/tool_filter.py',
    ]


def _policy_json_from_environment(name: str) -> str:
    """Return a policy JSON string, defaulting blank or missing values to []."""
    # Intentionally duplicated with tool_filter._environment_json: entrypoint and
    # bridge stay independently runnable image scripts without a shared module.
    value = os.environ.get(name, '').strip()
    return value if value else '[]'


def _terminate_child(child: subprocess.Popen[bytes]) -> None:
    """Stop a child proxy after its token window ends or the entrypoint is interrupted."""
    try:
        child.terminate()
        try:
            child.wait(timeout=_CHILD_TERMINATE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=_CHILD_KILL_TIMEOUT_SECONDS)
    except ProcessLookupError:
        pass


def _install_shutdown_signals() -> None:
    """Map compose SIGTERM/SIGINT to SystemExit so Popen finally terminates the child."""

    def _handler(signum: int, _frame: Any) -> None:
        """Exit with a conventional 128+signum status so supervisors see the signal."""
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)


def _required_environment(name: str) -> str:
    """Read a non-empty required environment variable."""
    value = os.environ.get(name, '').strip()
    if not value:
        raise ValueError(f'{name} must be set')
    return value


def _required_text(payload: dict[str, Any], name: str) -> str:
    """Read a non-empty string field from OAuth data."""
    value = _optional_text(payload, name)
    if value is None:
        raise ValueError(f'OAuth token data requires {name}')
    return value


def _optional_text(payload: dict[str, Any], name: str) -> str | None:
    """Read an optional non-empty string field from OAuth data."""
    value = payload.get(name)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _expiry_seconds(value: Any) -> int:
    """Validate and normalize OAuth's relative expiry duration."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise ValueError('OAuth refresh response has invalid expires_in')
    return int(value)


def main() -> None:
    """Start the long-running static-key or OAuth proxy supervisor.

    An unusable upstream exits 1 with one line; compose `restart: unless-stopped`
    then retries with Docker's growing backoff and shows the container as restarting.
    """
    _install_shutdown_signals()
    config = ProxyConfig.from_environment()
    try:
        run_forever(config)
    except UpstreamUnavailableError as exc:
        print(f'omcp: upstream MCP is unusable, not starting proxy: {exc}', flush=True)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
