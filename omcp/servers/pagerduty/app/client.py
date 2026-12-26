# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Regional PagerDuty REST transport and complete-page traversal for internal callers."""

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from threading import Lock
from typing import Any
from urllib.parse import quote

import httpx
from tool_guard import ToolFailure

_BASE_URLS = {'us': 'https://api.pagerduty.com', 'eu': 'https://api.eu.pagerduty.com'}
_API_ACCEPT = 'application/vnd.pagerduty+json;version=2'
# Overrides are reserved for endpoints that document a different media type or a feature header.
_TRUSTED_HEADERS = frozenset({'accept', 'x-early-access'})
_SEGMENT = re.compile(r'[A-Za-z0-9._~-]{1,128}')
_FAILURES = {
    'invalid': 'Check the action inputs and supplied resource IDs.',
    'unauthorized': 'Check the PagerDuty user API token and region.',
    'forbidden': 'Check the user permissions and account feature access.',
    'missing': 'Check that the requested resource exists in this account.',
    'throttled': 'PagerDuty rate limit reached. Wait before trying again.',
    'malformed': 'PagerDuty returned an unexpected response.',
    'transport': 'Could not complete the request to PagerDuty.',
    'service': 'PagerDuty failed to complete the request.',
    'uncertain_mutation': 'PagerDuty may have applied the change. Check the current resource before trying again.',
    'incomplete_pagination': 'PagerDuty did not return a complete, advancing result set.',
}


def valid_id(value: object) -> bool:
    """Check that an ID is a single safe URL segment."""
    return isinstance(value, str) and value not in {'.', '..'} and _SEGMENT.fullmatch(value) is not None


def _failure(
    kind: str,
    action: str,
    ids: Mapping[str, str],
    *,
    response: httpx.Response | None = None,
) -> ToolFailure:
    """Return structured details without reflecting arbitrary provider text or headers."""
    details: dict[str, Any] = {
        'kind': kind,
        'message': _FAILURES[kind],
        'action': action,
        'ids': {name: value for name, value in ids.items() if valid_id(value)},
    }
    if response is not None:
        details['http_status'] = response.status_code
        try:
            envelope = response.json()
        except ValueError:
            envelope = None
        service = envelope.get('error') if isinstance(envelope, dict) else None
        code = service.get('code') if isinstance(service, dict) else None
        if type(code) is int:
            details['service_code'] = code
        if response.status_code == 429:
            for name in ('retry-after', 'ratelimit-reset'):
                value = response.headers.get(name, '')
                if re.fullmatch(r'[0-9]{1,9}', value):
                    details['retry_after_seconds'] = int(value)
                    break
    return ToolFailure({'error': details})


def _http_failure_kind(status: int, *, write: bool) -> str:
    """Classify a failed REST response and retain uncertainty for potentially applied writes."""
    if write and (status >= 500 or status == 408 or 300 <= status < 400):
        return 'uncertain_mutation'
    return {401: 'unauthorized', 403: 'forbidden', 404: 'missing', 429: 'throttled'}.get(
        status, 'invalid' if 400 <= status < 500 else 'service'
    )


class PagerDutyClient:
    """Reuse one synchronous HTTP client and actor lookup for the configured account."""

    def __init__(self, token: str, region: str = 'us', *, transport: httpx.BaseTransport | None = None) -> None:
        """Configure a fixed regional origin; the supplied credential must be a user API key."""
        if region not in _BASE_URLS:
            raise ValueError('PagerDuty region must be us or eu')
        if not token or not re.fullmatch(r'[!-~]+', token):
            raise ValueError('A valid PagerDuty user API key is required')
        self._http = httpx.Client(
            base_url=_BASE_URLS[region],
            headers={
                'Authorization': f'Token token={token}',
                'Accept': _API_ACCEPT,
                'Content-Type': 'application/json',
            },
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(30.0, connect=5.0),
        )
        self._email: str | None = None
        self._actor_lock = Lock()

    def close(self) -> None:
        """Close pooled HTTP connections at server shutdown."""
        self._http.close()

    def _actor_email(self) -> str:
        """Resolve and cache the authenticated user's email for endpoints requiring From."""
        with self._actor_lock:
            if self._email is None:
                result = self.request('GET', '/users/me', action='get_current_user', ids={})
                user = result.get('user')
                email = user.get('email') if isinstance(user, dict) else None
                if not isinstance(email, str) or not re.fullmatch(r'[!-~]+@[!-~]+', email):
                    raise _failure('malformed', 'get_current_user', {})
                self._email = email
            return self._email

    def request(
        self,
        method: str,
        path: str,
        *,
        action: str,
        ids: Mapping[str, str],
        params: httpx.QueryParams | Mapping[str, Any] | Sequence[tuple[str, Any]] | None = None,
        body: dict[str, Any] | None = None,
        actor: bool = False,
        headers: Mapping[str, str] | None = None,
        status_only: bool = False,
    ) -> dict[str, Any]:
        """Call a trusted endpoint template with validated IDs, once per invocation.

        Use status_only for endpoints with an empty success body when the caller
        needs the actual HTTP status even if PagerDuty returns a body.
        """
        if not all(valid_id(value) for value in ids.values()):
            raise _failure('invalid', action, ids)
        segments = {name: quote(value, safe='') for name, value in ids.items()}
        target = path.format_map(segments)
        if not target.startswith('/') or not all(valid_id(part) for part in target[1:].split('/')):
            raise _failure('invalid', action, ids)
        request_headers = dict(headers or {})
        if not all(name.lower() in _TRUSTED_HEADERS for name in request_headers):
            raise _failure('invalid', action, ids)
        if actor:
            request_headers['From'] = self._actor_email()

        write = method.upper() not in {'GET', 'HEAD'}
        try:
            response = self._http.request(method, target, params=params, json=body, headers=request_headers)
        except httpx.RequestError:
            raise _failure('uncertain_mutation' if write else 'transport', action, ids) from None
        if not response.is_success:
            raise _failure(_http_failure_kind(response.status_code, write=write), action, ids, response=response)
        if status_only or response.status_code == 204:
            return {'status': response.status_code}
        try:
            decoded = response.json()
        except ValueError:
            decoded = None
        if isinstance(decoded, dict):
            return decoded
        if isinstance(decoded, list):
            return {'results': decoded}
        raise _failure('uncertain_mutation' if write else 'malformed', action, ids, response=response)


def _next_page(page: dict[str, Any], count: int, current: dict[str, Any]) -> dict[str, Any] | None:
    """Validate continuation metadata before calculating the next cursor or offset."""
    if 'next_cursor' in page:
        cursor = page['next_cursor']
        if cursor is None:
            if page.get('more', False) is False:
                return None
        elif isinstance(cursor, str) and cursor.strip() and count and page.get('more', True) is True:
            return {'cursor': cursor}
    elif 'cursor' not in current and type(page.get('more')) is bool:
        offset = page.get('offset', 0)
        limit = page.get('limit')
        if type(offset) is int and offset == current.get('offset', 0):
            if page['more'] is False:
                return None
            elif type(limit) is int and count == limit and limit > 0:
                return {'offset': offset + limit}
    raise _failure('incomplete_pagination', 'paginate', {})


def iter_records(
    fetch: Callable[[dict[str, Any]], dict[str, Any]],
    key: str,
) -> Iterator[dict[str, Any]]:
    """Traverse a paginated resource without trusting response URLs or repeated continuations.

    Exhaust the iterator before taking any action that depends on a complete list.
    """
    current: dict[str, Any] = {}
    seen: set[tuple[str, Any]] = set()
    expected_total: int | None = None
    count = 0
    while True:
        page = fetch(current)
        records = page.get(key) if isinstance(page, dict) else None
        if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
            raise _failure('incomplete_pagination', 'paginate', {})
        continuation = _next_page(page, len(records), current)
        count += len(records)
        total = page.get('total')
        # Some endpoints omit total from subsequent pages. Keep the earlier
        # value so a truncated read cannot look like a complete snapshot.
        if total is not None:
            if type(total) is not int or total < 0 or (expected_total is not None and total != expected_total):
                raise _failure('incomplete_pagination', 'paginate', {})
            expected_total = total
        if expected_total is not None:
            complete = continuation is None and count == expected_total
            advancing = continuation is not None and count < expected_total
            if not (complete or advancing):
                raise _failure('incomplete_pagination', 'paginate', {})
        if continuation is not None:
            marker = next(iter(continuation.items()))
            if marker in seen:
                raise _failure('incomplete_pagination', 'paginate', {})
            seen.add(marker)
        yield from records
        if continuation is None:
            return
        current = continuation
