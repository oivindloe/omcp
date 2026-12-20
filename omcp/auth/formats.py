# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
# ~

"""Read credential files, OAuth app clients, and serialize login-written grants."""

import enum
import json
import pathlib
import re
from dataclasses import dataclass

from omcp.auth.errors import AuthError

_DEFAULT_GOOGLE_TOKEN_URI = (
    'https://oauth2.googleapis.com/token'  # nosec B105 - OAuth token endpoint URL, not a secret.
)

_COLON_LINE = re.compile(r'^([^:]+):\s*(.*)$')


class Presence(enum.StrEnum):
    """Credential presence tokens printed by status."""

    NONE = 'none'
    PRESENT = 'present'
    MISSING = 'missing'
    INVALID = 'invalid'


@dataclass(frozen=True, slots=True)
class AppClient:
    """OAuth app client id and secret loaded from disk."""

    client_id: str
    client_secret: str


@dataclass(frozen=True, slots=True)
class GoogleGrant:
    """Google authorized_user grant."""

    client_id: str
    client_secret: str
    refresh_token: str
    token_uri: str
    scopes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DropboxGrant:
    """Dropbox KEY=value user grant."""

    app_key: str
    app_secret: str
    refresh_token: str


@dataclass(frozen=True, slots=True)
class HostedToken:
    """Hosted MCP OAuth token file."""

    access_token: str
    refresh_token: str | None = None
    expires_at: int | None = None
    token_endpoint: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    scope: str | None = None


def _resolved_path_label(path: pathlib.Path) -> str:
    """Return a stable absolute path string for AuthError messages."""
    return str(path.resolve())


def _invalid_at(path: pathlib.Path) -> AuthError:
    """Build an AuthError that names only the resolved path."""
    return AuthError(_resolved_path_label(path))


def _path_existence(
    path: pathlib.Path,
) -> str:
    """Return ``missing``, ``present``, or ``inaccessible`` after ``path.exists()``."""
    try:
        return 'present' if path.exists() else 'missing'
    except OSError:
        return 'inaccessible'


def _presence_after_existence_check(path: pathlib.Path) -> Presence | None:
    """Return a terminal presence token when absent or inaccessible; else None."""
    state = _path_existence(path)
    if state == 'inaccessible':
        return Presence.INVALID
    if state == 'missing':
        return Presence.MISSING
    return None


def _require_path_readable(path: pathlib.Path) -> bool:
    """Return False when absent; raise AuthError when the path cannot be checked."""
    state = _path_existence(path)
    if state == 'inaccessible':
        raise _invalid_at(path)
    return state == 'present'


def _read_utf8_text(path: pathlib.Path) -> str | None:
    """Read UTF-8 text when the path exists; return None when absent."""
    if not _require_path_readable(path):
        return None
    try:
        return path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise _invalid_at(path) from exc


def _non_empty_lines(text: str) -> list[str]:
    """Return stripped lines that are not blank."""
    return [line.strip() for line in text.splitlines() if line.strip()]


def _parse_line_properties(text: str) -> dict[str, str]:
    """Parse KEY=value or ``key: value`` lines into a flat string map."""
    props: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if '=' in line:
            key, value = line.split('=', 1)
            props[key.strip()] = value.strip()
            continue
        match = _COLON_LINE.match(line)
        if match:
            props[match.group(1).strip()] = match.group(2).strip()
    return props


def _client_pair_from_props(props: dict[str, str]) -> tuple[str, str] | None:
    """Extract client id and secret from canonical or Dropbox-style keys."""
    client_id = props.get('client_id') or props.get('app_key') or ''
    client_secret = props.get('client_secret') or props.get('app_secret') or ''
    if client_id and client_secret:
        return client_id, client_secret
    return None


def token_file_presence(path: pathlib.Path) -> Presence:
    """Return present, missing, or invalid for a token file."""
    early = _presence_after_existence_check(path)
    if early is not None:
        return early
    try:
        is_file = path.is_file()
    except OSError:
        return Presence.INVALID
    if not is_file:
        return Presence.INVALID
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return Presence.INVALID
    except UnicodeDecodeError:
        return Presence.INVALID
    return Presence.PRESENT if _non_empty_lines(text) else Presence.MISSING


def service_account_presence(path: pathlib.Path) -> Presence:
    """Return present, missing, or invalid for a service-account file path."""
    early = _presence_after_existence_check(path)
    if early is not None:
        return early
    try:
        is_file = path.is_file()
    except OSError:
        return Presence.INVALID
    if not is_file:
        return Presence.INVALID
    try:
        with path.open(encoding='utf-8') as handle:
            handle.read(1)
    except OSError:
        return Presence.INVALID
    except UnicodeDecodeError:
        return Presence.INVALID
    return Presence.PRESENT


def _google_grant_from_object(data: object, path: pathlib.Path) -> GoogleGrant:
    """Validate one JSON object as a Google authorized_user grant."""
    if not isinstance(data, dict):
        raise _invalid_at(path)
    if data.get('type') != 'authorized_user':
        raise _invalid_at(path)
    for field in ('client_id', 'client_secret', 'refresh_token'):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            raise _invalid_at(path)
    scopes_raw = data.get('scopes')
    if not isinstance(scopes_raw, list) or not scopes_raw:
        raise _invalid_at(path)
    scopes: list[str] = []
    for item in scopes_raw:
        if not isinstance(item, str) or not item.strip():
            raise _invalid_at(path)
        scopes.append(item)
    token_uri = data.get('token_uri')
    if token_uri is None:
        token_uri_str = _DEFAULT_GOOGLE_TOKEN_URI
    elif isinstance(token_uri, str) and token_uri.strip():
        token_uri_str = token_uri
    else:
        raise _invalid_at(path)
    return GoogleGrant(
        client_id=data['client_id'],
        client_secret=data['client_secret'],
        refresh_token=data['refresh_token'],
        token_uri=token_uri_str,
        scopes=tuple(scopes),
    )


def read_google_grant(path: pathlib.Path) -> GoogleGrant | None:
    """Load a Google grant, return None when absent, raise AuthError when invalid."""
    text = _read_utf8_text(path)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _invalid_at(path) from exc
    return _google_grant_from_object(data, path)


def google_grant_presence(path: pathlib.Path) -> Presence:
    """Return present, missing, or invalid for a Google grant."""
    early = _presence_after_existence_check(path)
    if early is not None:
        return early
    try:
        grant = read_google_grant(path)
    except AuthError:
        return Presence.INVALID
    return Presence.PRESENT if grant is not None else Presence.MISSING


def _dropbox_grant_from_props(props: dict[str, str], path: pathlib.Path) -> DropboxGrant:
    """Validate KEY=value properties as a Dropbox user grant."""
    app_key = props.get('app_key', '')
    app_secret = props.get('app_secret', '')
    refresh_token = props.get('refresh_token', '')
    if not app_key or not app_secret or not refresh_token:
        raise _invalid_at(path)
    return DropboxGrant(app_key=app_key, app_secret=app_secret, refresh_token=refresh_token)


def read_dropbox_grant(path: pathlib.Path) -> DropboxGrant | None:
    """Load a Dropbox grant, return None when absent, raise AuthError when invalid."""
    text = _read_utf8_text(path)
    if text is None:
        return None
    return _dropbox_grant_from_props(_parse_line_properties(text), path)


def dropbox_grant_presence(path: pathlib.Path) -> Presence:
    """Return present, missing, or invalid for a Dropbox grant."""
    early = _presence_after_existence_check(path)
    if early is not None:
        return early
    try:
        grant = read_dropbox_grant(path)
    except AuthError:
        return Presence.INVALID
    return Presence.PRESENT if grant is not None else Presence.MISSING


def _int_timestamp(value: object, path: pathlib.Path) -> int:
    """Accept only true integers for hosted ``expires_at`` (not bool)."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise _invalid_at(path)
    return value


def _hosted_token_from_object(data: object, path: pathlib.Path) -> HostedToken:
    """Validate one JSON object as a hosted OAuth token."""
    if not isinstance(data, dict):
        raise _invalid_at(path)
    access_token = data.get('access_token')
    if not isinstance(access_token, str) or not access_token.strip():
        raise _invalid_at(path)

    expires_at: int | None = None
    if 'expires_at' in data and data['expires_at'] is not None:
        expires_at = _int_timestamp(data['expires_at'], path)

    def _optional_str(key: str) -> str | None:
        """Return a non-empty string field or None when the key is absent."""
        value = data.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise _invalid_at(path)
        return value

    return HostedToken(
        access_token=access_token,
        refresh_token=_optional_str('refresh_token'),
        expires_at=expires_at,
        token_endpoint=_optional_str('token_endpoint'),
        client_id=_optional_str('client_id'),
        client_secret=_optional_str('client_secret'),
        scope=_optional_str('scope'),
    )


def read_hosted_token(path: pathlib.Path) -> HostedToken | None:
    """Load a hosted token, return None when absent, raise AuthError when invalid."""
    text = _read_utf8_text(path)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _invalid_at(path) from exc
    return _hosted_token_from_object(data, path)


def hosted_token_presence(path: pathlib.Path) -> Presence:
    """Return present, missing, or invalid for a hosted token."""
    early = _presence_after_existence_check(path)
    if early is not None:
        return early
    try:
        token = read_hosted_token(path)
    except AuthError:
        return Presence.INVALID
    return Presence.PRESENT if token is not None else Presence.MISSING


def _app_client_from_props(props: dict[str, str], path: pathlib.Path) -> AppClient:
    """Validate a property map as an app client."""
    pair = _client_pair_from_props(props)
    if pair is None:
        raise _invalid_at(path)
    return AppClient(client_id=pair[0], client_secret=pair[1])


def _read_app_client_directory(path: pathlib.Path) -> AppClient | None:
    """Load client_id and client_secret files from an app-client directory."""
    try:
        is_dir = path.is_dir()
    except OSError as exc:
        raise _invalid_at(path) from exc
    if not is_dir:
        return None
    id_path = path / 'client_id'
    secret_path = path / 'client_secret'
    try:
        id_is_file = id_path.is_file()
        secret_is_file = secret_path.is_file()
    except OSError as exc:
        raise _invalid_at(path) from exc
    if not id_is_file or not secret_is_file:
        raise _invalid_at(path)
    try:
        client_id = id_path.read_text(encoding='utf-8').strip()
        client_secret = secret_path.read_text(encoding='utf-8').strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise _invalid_at(path) from exc
    if not client_id or not client_secret:
        raise _invalid_at(path)
    return AppClient(client_id=client_id, client_secret=client_secret)


def read_app_client(path: pathlib.Path) -> AppClient | None:
    """Load an app client, return None when absent, raise AuthError when invalid."""
    if not _require_path_readable(path):
        return None
    try:
        is_dir = path.is_dir()
    except OSError as exc:
        raise _invalid_at(path) from exc
    if is_dir:
        return _read_app_client_directory(path)
    text = _read_utf8_text(path)
    if text is None:
        return None
    stripped = text.strip()
    if stripped.startswith('{'):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise _invalid_at(path) from exc
        if not isinstance(data, dict):
            raise _invalid_at(path)
        props = {str(key): str(value) for key, value in data.items() if isinstance(value, str)}
        return _app_client_from_props(props, path)
    return _app_client_from_props(_parse_line_properties(text), path)


def app_client_presence(path: pathlib.Path) -> Presence:
    """Return present, missing, or invalid for an app client."""
    early = _presence_after_existence_check(path)
    if early is not None:
        return early
    try:
        client = read_app_client(path)
    except AuthError:
        return Presence.INVALID
    return Presence.PRESENT if client is not None else Presence.MISSING


def dump_google_grant(grant: GoogleGrant) -> str:
    """Serialize a Google authorized_user JSON grant."""
    payload = {
        'type': 'authorized_user',
        'client_id': grant.client_id,
        'client_secret': grant.client_secret,
        'refresh_token': grant.refresh_token,
        'token_uri': grant.token_uri,
        'scopes': list(grant.scopes),
    }
    return json.dumps(payload, indent=2) + '\n'


def dump_dropbox_grant(grant: DropboxGrant) -> str:
    """Serialize a Dropbox KEY=value grant."""
    return f'app_key={grant.app_key}\n' f'app_secret={grant.app_secret}\n' f'refresh_token={grant.refresh_token}\n'


def dump_hosted_token(token: HostedToken) -> str:
    """Serialize a hosted OAuth JSON object."""
    payload: dict[str, object] = {'access_token': token.access_token}
    # Optional fields omitted when None.
    if token.refresh_token is not None:
        payload['refresh_token'] = token.refresh_token
    if token.expires_at is not None:
        payload['expires_at'] = token.expires_at
    if token.token_endpoint is not None:
        payload['token_endpoint'] = token.token_endpoint
    if token.client_id is not None:
        payload['client_id'] = token.client_id
    if token.client_secret is not None:
        payload['client_secret'] = token.client_secret
    if token.scope is not None:
        payload['scope'] = token.scope
    return json.dumps(payload, indent=2, sort_keys=True) + '\n'
