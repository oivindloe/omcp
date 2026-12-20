# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Interactive PKCE OAuth login for omcp-next catalog instances."""

import pathlib
import secrets
import threading
import time
import webbrowser
from collections.abc import Callable
from urllib.parse import urlencode

import httpx

from omcp.auth.callback import wait_for_callback
from omcp.auth.discovery import HostedEndpoints, discover_hosted_endpoints
from omcp.auth.errors import AuthError
from omcp.auth.formats import (
    AppClient,
    DropboxGrant,
    GoogleGrant,
    HostedToken,
    dump_dropbox_grant,
    dump_google_grant,
    dump_hosted_token,
    read_app_client,
    read_dropbox_grant,
    read_google_grant,
    read_hosted_token,
)
from omcp.auth.kinds import AuthBinding, AuthKind
from omcp.auth.paths import CALLBACK_PORT, default_app_client_path
from omcp.auth.pkce import generate_pkce
from omcp.auth.store import delete_secret_file, write_secret_file

_TOKEN_TIMEOUT_SECONDS = 15.0
_REGISTRATION_TIMEOUT_SECONDS = 15.0
_CALLBACK_JOIN_SECONDS = 310.0

_GOOGLE_AUTHORIZE = 'https://accounts.google.com/o/oauth2/v2/auth'  # nosec B105 - OAuth endpoint URL, not a secret.
_GOOGLE_TOKEN_ENDPOINT = 'https://oauth2.googleapis.com/token'  # nosec B105 - OAuth endpoint URL, not a secret.

_DROPBOX_AUTHORIZE = 'https://www.dropbox.com/oauth2/authorize'  # nosec B105 - OAuth endpoint URL, not a secret.
_DROPBOX_TOKEN_ENDPOINT = 'https://api.dropboxapi.com/oauth2/token'  # nosec B105 - OAuth endpoint URL, not a secret.

_GOOGLE_REQUIRED_SCOPES: dict[str, tuple[str, ...]] = {
    'gmail': ('https://www.googleapis.com/auth/gmail.modify',),
    'googledrive': (
        'https://www.googleapis.com/auth/drive',
        'https://www.googleapis.com/auth/spreadsheets.readonly',
    ),
}

_GOOGLE_SCOPE_SUBSTITUTES: dict[str, frozenset[str]] = {
    'https://www.googleapis.com/auth/gmail.modify': frozenset({'https://mail.google.com/'}),
    'https://www.googleapis.com/auth/spreadsheets.readonly': frozenset(
        {'https://www.googleapis.com/auth/spreadsheets'},
    ),
}

_DROPBOX_REQUIRED_SCOPES = (
    'files.metadata.read',
    'files.metadata.write',
    'files.content.read',
    'files.content.write',
)

_ATLASSIAN_SCOPES = (
    'read:jira:agent-interface',
    'search:jira:agent-interface',
    'read:confluence:agent-interface',
    'search:confluence:agent-interface',
    'offline_access',
)

_DATADOG_SCOPES = ('mcp_all',)


def refresh_instance(binding: AuthBinding, *, config_home: pathlib.Path, home: pathlib.Path) -> None:
    """Refresh one login grant using the instance token endpoint."""
    del config_home, home  # Binding carries resolved paths; reserved for API parity.
    if not binding.login:
        _reject_refresh_or_logout(binding, 'refresh')
    if binding.kind == AuthKind.HOSTED_OAUTH:
        _refresh_hosted(binding)
        return
    if binding.kind == AuthKind.USER_OAUTH:
        if binding.type_name in ('gmail', 'googledrive'):
            _refresh_google(binding)
            return
        if binding.type_name == 'dropbox':
            _refresh_dropbox(binding)
            return
    raise AuthError(f'refresh not supported for {binding.instance}')


def logout_instance(binding: AuthBinding) -> None:
    """Delete one login grant file when the instance supports interactive login."""
    if not binding.login:
        _reject_refresh_or_logout(binding, 'logout')
    path = binding.credential_path
    if path is None:
        return
    delete_secret_file(path)


def login_instance(binding: AuthBinding, *, config_home: pathlib.Path, home: pathlib.Path) -> None:
    """Run one interactive login and write that instance's grant."""
    del home  # Path expansion is resolved on the binding; reserved for API parity.
    if not binding.login:
        _reject_refresh_or_logout(binding, 'login')
    if binding.kind == AuthKind.USER_OAUTH:
        if binding.type_name in ('gmail', 'googledrive'):
            _login_google(binding)
            return
        if binding.type_name == 'dropbox':
            _login_dropbox(binding)
            return
    if binding.kind == AuthKind.HOSTED_OAUTH:
        _login_hosted(binding, config_home=config_home)
        return
    raise AuthError(f'login not supported for {binding.instance}')


def _reject_refresh_or_logout(binding: AuthBinding, verb: str) -> None:
    """Raise when login, refresh, or logout targets a non-login kind."""
    if binding.kind == AuthKind.UNKNOWN:
        raise AuthError(f'{verb} not supported for {binding.instance}')
    path = binding.credential_path
    if path is not None and binding.kind in (AuthKind.TOKEN_FILE, AuthKind.SERVICE_ACCOUNT):
        raise AuthError(str(path))
    raise AuthError(f'{verb} not supported for {binding.instance}')


def _refresh_hosted(binding: AuthBinding) -> None:
    """POST a refresh grant and rewrite the hosted OAuth JSON file."""
    path = binding.credential_path
    if path is None:
        raise AuthError(f'refresh failed for {binding.instance}')
    token = read_hosted_token(path)
    if token is None or not token.refresh_token or not token.token_endpoint or not token.client_id:
        raise AuthError(str(path))
    payload: dict[str, str] = {
        'grant_type': 'refresh_token',
        'refresh_token': token.refresh_token,
        'client_id': token.client_id,
    }
    if token.client_secret:
        payload['client_secret'] = token.client_secret
    token_data = _post_form(token.token_endpoint, payload)
    access = token_data.get('access_token')
    if not isinstance(access, str) or not access.strip():
        raise AuthError(str(path))
    refresh_raw = token_data.get('refresh_token')
    refresh = refresh_raw.strip() if isinstance(refresh_raw, str) and refresh_raw.strip() else token.refresh_token
    updated = HostedToken(
        access_token=access.strip(),
        refresh_token=refresh,
        expires_at=_expires_at_from_token_response(token_data, token.expires_at),
        token_endpoint=token.token_endpoint,
        client_id=token.client_id,
        client_secret=token.client_secret,
        scope=token.scope,
    )
    write_secret_file(path, dump_hosted_token(updated))


def _refresh_google(binding: AuthBinding) -> None:
    """Refresh a Google user grant when the token endpoint rotates the refresh token."""
    path = binding.credential_path
    if path is None:
        raise AuthError(f'refresh failed for {binding.instance}')
    grant = read_google_grant(path)
    if grant is None or not grant.refresh_token.strip():
        raise AuthError(str(path))
    payload = {
        'grant_type': 'refresh_token',
        'refresh_token': grant.refresh_token,
        'client_id': grant.client_id,
        'client_secret': grant.client_secret,
    }
    token_data = _post_form(grant.token_uri, payload)
    new_refresh = token_data.get('refresh_token')
    if not isinstance(new_refresh, str) or not new_refresh.strip():
        return
    if new_refresh.strip() == grant.refresh_token:
        return
    rotated = GoogleGrant(
        client_id=grant.client_id,
        client_secret=grant.client_secret,
        refresh_token=new_refresh.strip(),
        token_uri=grant.token_uri,
        scopes=grant.scopes,
    )
    write_secret_file(path, dump_google_grant(rotated))


def _refresh_dropbox(binding: AuthBinding) -> None:
    """Refresh a Dropbox user grant when the token endpoint rotates the refresh token."""
    path = binding.credential_path
    if path is None:
        raise AuthError(f'refresh failed for {binding.instance}')
    grant = read_dropbox_grant(path)
    if grant is None or not grant.refresh_token.strip():
        raise AuthError(str(path))
    payload = {
        'grant_type': 'refresh_token',
        'refresh_token': grant.refresh_token,
        'client_id': grant.app_key,
        'client_secret': grant.app_secret,
    }
    token_data = _post_form(_DROPBOX_TOKEN_ENDPOINT, payload)
    new_refresh = token_data.get('refresh_token')
    if not isinstance(new_refresh, str) or not new_refresh.strip():
        return
    if new_refresh.strip() == grant.refresh_token:
        return
    rotated = DropboxGrant(
        app_key=grant.app_key,
        app_secret=grant.app_secret,
        refresh_token=new_refresh.strip(),
    )
    write_secret_file(path, dump_dropbox_grant(rotated))


def _expires_at_from_token_response(token_data: dict[str, object], previous: int | None) -> int | None:
    """Compute ``expires_at`` from ``expires_in`` or keep the previous timestamp."""
    expires_in = token_data.get('expires_in')
    if isinstance(expires_in, (int, float, str)) and not isinstance(expires_in, bool):
        try:
            return int(time.time()) + int(expires_in)
        except TypeError:
            return previous
        except ValueError:
            return previous
    return previous


def _redirect_uri(instance: str) -> str:
    """Return the loopback redirect URI for one catalog instance."""
    return f'http://127.0.0.1:{CALLBACK_PORT}/auth/callback/{instance}'


def _login_google(binding: AuthBinding) -> None:
    """Complete Google user OAuth and write an authorized_user grant."""
    app = _require_app_client(binding)
    required = _GOOGLE_REQUIRED_SCOPES.get(binding.type_name, ())
    scopes = ' '.join(required)
    verifier, challenge, method = generate_pkce()
    state = secrets.token_urlsafe(32)
    query = {
        'response_type': 'code',
        'client_id': app.client_id,
        'redirect_uri': _redirect_uri(binding.instance),
        'code_challenge': challenge,
        'code_challenge_method': method,
        'state': state,
        'scope': scopes,
        'access_type': 'offline',
        'prompt': 'consent',
        'include_granted_scopes': 'true',
    }
    authorization_url = f'{_GOOGLE_AUTHORIZE}?{urlencode(query)}'

    def exchange(code: str, code_verifier: str) -> None:
        """Exchange the authorization code for a Google grant and write credentials."""
        payload = {
            'grant_type': 'authorization_code',
            'code': code,
            'redirect_uri': _redirect_uri(binding.instance),
            'client_id': app.client_id,
            'client_secret': app.client_secret,
            'code_verifier': code_verifier,
        }
        token_data = _post_form(_GOOGLE_TOKEN_ENDPOINT, payload)
        grant = _google_grant_from_token(binding, app, token_data)
        cred_path = binding.credential_path
        if cred_path is None:
            raise AuthError(f'login not supported for {binding.instance}')
        write_secret_file(cred_path, dump_google_grant(grant))

    _run_pkce_login_with_state(binding.instance, authorization_url, state, exchange, verifier)


def _login_dropbox(binding: AuthBinding) -> None:
    """Complete Dropbox user OAuth and write a KEY=value grant."""
    app = _require_app_client(binding)
    verifier, challenge, method = generate_pkce()
    state = secrets.token_urlsafe(32)
    query = {
        'response_type': 'code',
        'client_id': app.client_id,
        'redirect_uri': _redirect_uri(binding.instance),
        'code_challenge': challenge,
        'code_challenge_method': method,
        'state': state,
        'scope': ' '.join(_DROPBOX_REQUIRED_SCOPES),
        'token_access_type': 'offline',  # nosec B105 - Dropbox OAuth parameter, not a secret.
        'force_reapprove': 'true',
    }
    authorization_url = f'{_DROPBOX_AUTHORIZE}?{urlencode(query)}'

    def exchange(code: str, code_verifier: str) -> None:
        """Exchange the authorization code for a Dropbox grant and write credentials."""
        payload = {
            'grant_type': 'authorization_code',
            'code': code,
            'redirect_uri': _redirect_uri(binding.instance),
            'client_id': app.client_id,
            'client_secret': app.client_secret,
            'code_verifier': code_verifier,
        }
        token_data = _post_form(_DROPBOX_TOKEN_ENDPOINT, payload)
        grant = _dropbox_grant_from_token(binding, app, token_data)
        cred_path = binding.credential_path
        if cred_path is None:
            raise AuthError(f'login not supported for {binding.instance}')
        write_secret_file(cred_path, dump_dropbox_grant(grant))

    _run_pkce_login_with_state(binding.instance, authorization_url, state, exchange, verifier)


def _login_hosted(binding: AuthBinding, *, config_home: pathlib.Path) -> None:
    """Complete hosted MCP OAuth and write config-home oauth JSON."""
    upstream = binding.upstream_url
    if upstream is None:
        raise AuthError(f'login not supported for {binding.instance}')
    endpoints = discover_hosted_endpoints(
        upstream,
        type_name=binding.type_name,
        instance=binding.instance,
    )
    redirect = _redirect_uri(binding.instance)
    client_id, client_secret = _hosted_client_credentials(binding, endpoints, config_home, redirect)

    scopes = _hosted_scopes(binding.type_name)
    verifier, challenge, method = generate_pkce()
    state = secrets.token_urlsafe(32)
    query: dict[str, str] = {
        'response_type': 'code',
        'client_id': client_id,
        'redirect_uri': redirect,
        'code_challenge': challenge,
        'code_challenge_method': method,
        'state': state,
    }
    if scopes:
        query['scope'] = ' '.join(scopes)
    authorization_url = f'{endpoints.authorization_endpoint}?{urlencode(query)}'

    def exchange(code: str, code_verifier: str) -> None:
        """Exchange the authorization code for a hosted token and write oauth JSON."""
        payload = {
            'grant_type': 'authorization_code',
            'code': code,
            'redirect_uri': redirect,
            'client_id': client_id,
            'code_verifier': code_verifier,
        }
        if client_secret:
            payload['client_secret'] = client_secret
        token_data = _post_form(endpoints.token_endpoint, payload)
        token = _hosted_token_from_response(
            token_data,
            token_endpoint=endpoints.token_endpoint,
            client_id=client_id,
            client_secret=client_secret,
        )
        cred_path = binding.credential_path
        if cred_path is None:
            raise AuthError(f'login not supported for {binding.instance}')
        write_secret_file(cred_path, dump_hosted_token(token))

    _run_pkce_login_with_state(binding.instance, authorization_url, state, exchange, verifier)


def _run_pkce_login_with_state(
    instance: str,
    authorization_url: str,
    state: str,
    token_exchange: Callable[[str, str], None],
    verifier: str,
) -> None:
    """Run callback + browser flow with a pre-built authorization URL and state."""
    listening = threading.Event()
    cancel_listener = threading.Event()
    shutdown_hook: dict[str, Callable[[], None]] = {}
    outcome: dict[str, object] = {'state': state}

    def _stop_listener() -> None:
        """Signal the loopback callback thread to release port 9299."""
        cancel_listener.set()

    def _await_code() -> None:
        """Run the loopback callback waiter and stash code or AuthError on outcome."""
        try:
            outcome['code'] = wait_for_callback(
                instance,
                state,
                on_listening=listening.set,
                cancel_event=cancel_listener,
                shutdown_hook=shutdown_hook,
            )
        except AuthError as exc:
            outcome['failure'] = exc
            listening.set()

    waiter = threading.Thread(target=_await_code, name=f'oauth-callback-{instance}', daemon=True)
    waiter.start()
    try:
        if not listening.wait(timeout=5):
            raise AuthError(f'could not start OAuth callback listener for {instance}')
        if (failure := outcome.get('failure')) is not None:
            raise failure if isinstance(failure, AuthError) else AuthError(str(failure))

        if not webbrowser.open(authorization_url):
            raise AuthError(f'could not open browser for {instance}')

        waiter.join(timeout=_CALLBACK_JOIN_SECONDS)
        if waiter.is_alive():
            raise AuthError(f'timed out waiting for OAuth callback for {instance}')
        if (failure := outcome.get('failure')) is not None:
            raise failure if isinstance(failure, AuthError) else AuthError(str(failure))
        code = outcome.get('code')
        if not isinstance(code, str) or not code:
            raise AuthError(f'OAuth callback for {instance} did not return a code')
        token_exchange(code, verifier)
    finally:
        _stop_listener()
        waiter.join(timeout=5)


def _require_app_client(binding: AuthBinding) -> AppClient:
    """Load the resolved app client or raise naming its path."""
    path = binding.app_client_path
    if path is None:
        raise AuthError(f'login not supported for {binding.instance}')
    client = read_app_client(path)
    if client is None:
        raise AuthError(str(path))
    return client


def _hosted_client_credentials(
    binding: AuthBinding,
    endpoints: HostedEndpoints,
    config_home: pathlib.Path,
    redirect_uri: str,
) -> tuple[str, str | None]:
    """Select catalog, Attio default, or dynamically registered client credentials."""
    if binding.app_client_path is not None:
        client = read_app_client(binding.app_client_path)
        if client is None:
            raise AuthError(str(binding.app_client_path))
        return client.client_id, client.client_secret

    if binding.type_name == 'attio':
        attio_path = default_app_client_path(config_home, 'attio')
        client = read_app_client(attio_path)
        if client is not None:
            return client.client_id, client.client_secret

    if endpoints.registration_endpoint:
        return _register_public_client(binding.instance, endpoints.registration_endpoint, redirect_uri)

    raise AuthError(f'login not supported for {binding.instance}')


def _register_public_client(instance: str, registration_endpoint: str, redirect_uri: str) -> tuple[str, None]:
    """Register a public OAuth client at the hosted registration endpoint."""
    try:
        response = httpx.post(
            registration_endpoint,
            json={
                'client_name': f'omcp {instance}',
                'redirect_uris': [redirect_uri],
                'grant_types': ['authorization_code', 'refresh_token'],
                'response_types': ['code'],
                'token_endpoint_auth_method': 'none',  # nosec B105 - OAuth public-client mode label.
            },
            timeout=_REGISTRATION_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise AuthError(f'could not register OAuth client for {instance}') from exc
    if not isinstance(payload, dict):
        raise AuthError(f'could not register OAuth client for {instance}')
    client_id = payload.get('client_id')
    if not isinstance(client_id, str) or not client_id.strip():
        raise AuthError(f'could not register OAuth client for {instance}')
    return client_id.strip(), None


def _post_form(url: str, payload: dict[str, str]) -> dict[str, object]:
    """POST ``application/x-www-form-urlencoded`` and return a JSON object."""
    try:
        response = httpx.post(url, data=payload, timeout=_TOKEN_TIMEOUT_SECONDS)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise AuthError(f'token request failed for {url}') from exc
    if not isinstance(data, dict):
        raise AuthError(f'token request failed for {url}')
    return data


def _google_grant_from_token(binding: AuthBinding, app: AppClient, token_data: dict[str, object]) -> GoogleGrant:
    """Build a Google authorized_user grant from a token response."""
    refresh = token_data.get('refresh_token')
    if not isinstance(refresh, str) or not refresh.strip():
        raise AuthError(f'login failed for {binding.instance}')
    scope_raw = token_data.get('scope', '')
    granted = set(scope_raw.split()) if isinstance(scope_raw, str) else set()
    for required in _GOOGLE_REQUIRED_SCOPES.get(binding.type_name, ()):
        if not _scope_satisfied(granted, required):
            raise AuthError(f'login failed for {binding.instance}')
    return GoogleGrant(
        client_id=app.client_id,
        client_secret=app.client_secret,
        refresh_token=refresh.strip(),
        token_uri=_GOOGLE_TOKEN_ENDPOINT,
        scopes=tuple(_GOOGLE_REQUIRED_SCOPES.get(binding.type_name, ())),
    )


def _dropbox_grant_from_token(binding: AuthBinding, app: AppClient, token_data: dict[str, object]) -> DropboxGrant:
    """Build a Dropbox KEY=value grant from a token response."""
    refresh = token_data.get('refresh_token')
    if not isinstance(refresh, str) or not refresh.strip():
        raise AuthError(f'login failed for {binding.instance}')
    scope_raw = token_data.get('scope')
    if isinstance(scope_raw, str) and scope_raw.strip():
        granted = set(scope_raw.split())
        for required in _DROPBOX_REQUIRED_SCOPES:
            if required not in granted:
                raise AuthError(f'login failed for {binding.instance}')
    return DropboxGrant(
        app_key=app.client_id,
        app_secret=app.client_secret,
        refresh_token=refresh.strip(),
    )


def _hosted_token_from_response(
    token_data: dict[str, object],
    *,
    token_endpoint: str,
    client_id: str,
    client_secret: str | None,
) -> HostedToken:
    """Build a hosted token file payload from a token response."""
    access = token_data.get('access_token')
    if not isinstance(access, str) or not access.strip():
        raise AuthError('token response missing access_token')
    refresh_raw = token_data.get('refresh_token')
    refresh = refresh_raw.strip() if isinstance(refresh_raw, str) and refresh_raw.strip() else None
    expires_at: int | None = None
    expires_in = token_data.get('expires_in')
    if isinstance(expires_in, (int, float, str)) and not isinstance(expires_in, bool):
        try:
            expires_at = int(time.time()) + int(expires_in)
        except TypeError:
            expires_at = None
        except ValueError:
            expires_at = None
    scope_raw = token_data.get('scope')
    scope = scope_raw if isinstance(scope_raw, str) and scope_raw.strip() else None
    return HostedToken(
        access_token=access.strip(),
        refresh_token=refresh,
        expires_at=expires_at,
        token_endpoint=token_endpoint,
        client_id=client_id,
        client_secret=client_secret,
        scope=scope,
    )


def _hosted_scopes(type_name: str) -> tuple[str, ...]:
    """Return extra OAuth scopes for hosted MCP types."""
    if type_name == 'atlassian':
        return _ATLASSIAN_SCOPES
    if type_name == 'datadog':
        return _DATADOG_SCOPES
    return ()


def _scope_satisfied(granted: set[str], required: str) -> bool:
    """Return whether a granted scope set satisfies one required scope."""
    if required in granted:
        return True
    return bool(_GOOGLE_SCOPE_SUBSTITUTES.get(required, frozenset()) & granted)
