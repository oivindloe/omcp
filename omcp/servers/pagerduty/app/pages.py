# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""External Status Page discovery, timeline reads and live write safeguards."""

from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import Field, model_validator

from .client import PagerDutyClient, iter_records, valid_id
from .operations import (
    Group,
    Operation,
    Payload,
    ResourceId,
    Text,
    Timestamp,
    get,
    instant,
    invalid,
    malformed,
)

_PAGES = '/status_pages'
_PAGE = _PAGES + '/{page_id}'
_POSTS = _PAGE + '/posts'
_POST = _POSTS + '/{post_id}'
_UPDATES = _POST + '/post_updates'
_UPDATE = _UPDATES + '/{update_id}'
_TYPES = ('incident', 'maintenance')
_REVIEWED = ('approved', 'not_reviewed')
_LIMIT = (0, 100)
MAX_POST_UPDATES = 50
PostType = Literal['incident', 'maintenance']


class ServiceImpact(Payload):
    """Apply a status page impact to a service linked to the same page."""

    service_id: ResourceId
    impact_id: ResourceId


class LiveUpdate(Payload):
    """Supply the writable content of one status page update."""

    message: Annotated[Text, Field(max_length=7500)]
    status_id: ResourceId
    severity_id: ResourceId
    impacted_services: list[ServiceImpact] = Field(default_factory=list)
    update_frequency_ms: Annotated[int, Field(ge=0)] | None = None
    notify_subscribers: bool = False
    reported_at: Timestamp | None = None


class LivePost(Payload):
    """Publish an incident or maintenance post with an initial update."""

    title: Annotated[Text, Field(max_length=128)]
    post_type: PostType
    starts_at: Timestamp | None = None
    ends_at: Timestamp | None = None
    updates: Annotated[list[LiveUpdate], Field(min_length=1, max_length=MAX_POST_UPDATES)]

    @model_validator(mode='after')
    def validate_timestamps(self) -> Self:
        """Only allow schedule or caller-chosen timestamps for maintenance."""
        if self.post_type == 'incident':
            if (
                self.starts_at is not None
                or self.ends_at is not None
                or any('reported_at' in item.model_fields_set for item in self.updates)
            ):
                raise ValueError('Historical incident timestamps require a preview')
        if self.starts_at is None or self.ends_at is None:
            if self.starts_at is not None or self.ends_at is not None:
                raise ValueError('Provide both ends of the maintenance window')
        elif instant(self.starts_at) > instant(self.ends_at):
            raise ValueError('Maintenance cannot end before it starts')
        return self


def _reference(resource: str, identifier: str) -> dict[str, str]:
    """Build the typed reference accepted on a status page write."""
    return {'id': identifier, 'type': resource}


def update_body(
    entry: dict[str, Any],
    *,
    post_id: str | None = None,
    notify_subscribers: bool = False,
) -> dict[str, Any]:
    """Build the writable update fields from a validated live or historical entry."""
    body = {
        'type': 'status_page_post_update',
        'message': entry['message'],
        'status': _reference('status_page_status', entry['status_id']),
        'severity': _reference('status_page_severity', entry['severity_id']),
        'impacted_services': [
            {
                'service': _reference('status_page_service', affected['service_id']),
                'impact': _reference('status_page_impact', affected['impact_id']),
            }
            for affected in entry.get('impacted_services', [])
        ],
        'update_frequency_ms': entry.get('update_frequency_ms'),
        'notify_subscribers': notify_subscribers,
    }
    if 'reported_at' in entry:
        body['reported_at'] = entry['reported_at']
    if post_id is not None:
        body['post'] = _reference('status_page_post', post_id)
    return body


def post_body(
    page_id: str,
    title: str,
    post_type: PostType,
    *,
    starts_at: str | None = None,
    ends_at: str | None = None,
    updates: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a writable post, optionally including already-encoded updates for creation."""
    body = {
        'type': 'status_page_post',
        'title': title,
        'post_type': post_type,
        'starts_at': starts_at,
        'ends_at': ends_at,
        'status_page': _reference('status_page', page_id),
    }
    if updates is not None:
        body['updates'] = updates
    return body


def _create_post(
    client: PagerDutyClient, *, action: str, ids: dict[str, str], params: Any, body: dict[str, Any]
) -> dict[str, Any]:
    """Create a live post with typed references and independently opted-in notifications."""
    del params
    updates = [
        update_body(entry, notify_subscribers=entry.get('notify_subscribers', False)) for entry in body['updates']
    ]
    payload = post_body(
        ids['page_id'],
        body['title'],
        body['post_type'],
        starts_at=body.get('starts_at'),
        ends_at=body.get('ends_at'),
        updates=updates,
    )
    return client.request('POST', _POSTS, action=action, ids=ids, body={'post': payload})


def _read_post(client: PagerDutyClient, ids: dict[str, str], *, expand: bool, action: str) -> dict[str, Any]:
    """Read and verify the identity and type of a page post."""
    params = [('include[]', 'status_page_post_update')] if expand else None
    result = client.request('GET', _POST, action=action, ids=ids, params=params)
    post = result.get('post')
    if not isinstance(post, dict) or post.get('id') != ids['post_id'] or post.get('post_type') not in _TYPES:
        raise malformed(action, 'PagerDuty did not return the requested post and post type.', ids)
    if 'status_page' in post and _reference_id(post['status_page']) != ids['page_id']:
        raise malformed(action, 'The post belongs to a different status page.', ids)
    return post


def _create_post_update(
    client: PagerDutyClient, *, action: str, ids: dict[str, str], params: Any, body: dict[str, Any]
) -> dict[str, Any]:
    """Verify the actual post type before a live standalone update with a supplied timestamp."""
    del params
    if 'reported_at' in body:
        post = _read_post(client, ids, expand=False, action=action)
        if post['post_type'] != 'maintenance':
            raise invalid(action, 'Historical incident timestamps require the history preview tool.', ids)
    update = update_body(body, post_id=ids['post_id'], notify_subscribers=body.get('notify_subscribers', False))
    return client.request('POST', _UPDATES, action=action, ids=ids, body={'post_update': update})


def _reference_id(reference: Any) -> str | None:
    """Read a safe ID from an expanded resource or ID-only reference."""
    value = reference.get('id') if isinstance(reference, dict) else None
    return value if valid_id(value) else None


def _has_update_fields(record: dict[str, Any]) -> bool:
    """Check for the data necessary to interpret an update as a complete timeline entry."""
    return {
        'id',
        'reported_at',
        'reviewed_status',
        'message',
        'status',
        'severity',
        'impacted_services',
    } <= record.keys()


def _verify_update(record: dict[str, Any], ids: dict[str, str]) -> datetime:
    """Require actionable timeline fields and check its target and timestamp."""
    services = record.get('impacted_services')
    interval = record.get('update_frequency_ms')
    if 'notify_subscribers' in record and type(record['notify_subscribers']) is not bool:
        raise malformed('read_timeline', 'PagerDuty returned a non-boolean update notification flag.', ids)
    if (
        not _has_update_fields(record)
        or record['id'] != ids['update_id']
        or ('post' in record and _reference_id(record['post']) != ids['post_id'])
        or record.get('reviewed_status') not in (*_REVIEWED, 'rejected')
        or not isinstance(record.get('message'), str)
        or _reference_id(record.get('status')) is None
        or _reference_id(record.get('severity')) is None
        or (interval is not None and (type(interval) is not int or interval < 0))
        or not isinstance(services, list)
        or not all(
            isinstance(entry, dict) and _reference_id(entry.get('service')) and _reference_id(entry.get('impact'))
            for entry in services
        )
    ):
        raise malformed('read_timeline', 'A page update is incomplete or belongs to a different post.', ids)
    try:
        return instant(record['reported_at'], exact=True)
    except ValueError:
        raise malformed(
            'read_timeline', 'A page update timestamp is missing or cannot be compared exactly.', ids
        ) from None


def read_timeline(client: PagerDutyClient, page_id: str, post_id: str) -> dict[str, Any]:
    """Load an ordered timeline including approved and pending updates and any referenced entries."""
    ids = {'page_id': page_id, 'post_id': post_id}
    post = _read_post(client, ids, expand=True, action='read_timeline')
    if not isinstance(post.get('title'), str):
        raise malformed('read_timeline', 'The requested post has no title.', ids)
    references = post.get('updates', [])
    if not isinstance(references, list):
        raise malformed('read_timeline', 'PagerDuty returned invalid post update references.', ids)

    records: dict[str, dict[str, Any]] = {}
    for reviewed in _REVIEWED:

        def fetch(continuation: dict[str, Any]) -> dict[str, Any]:
            """Fetch one page for the current review state."""
            return client.request(
                'GET', _UPDATES, action='read_timeline', ids=ids, params={'reviewed_status': reviewed, **continuation}
            )

        for record in iter_records(fetch, 'post_updates'):
            identifier = _reference_id(record)
            if identifier is None or identifier in records:
                raise malformed('read_timeline', 'PagerDuty returned a missing or duplicate update ID.', ids)
            if record.get('reviewed_status', reviewed) != reviewed:
                raise malformed('read_timeline', 'A page update changed review status during the read.', ids)
            records[identifier] = record
    for reference in references:
        identifier = _reference_id(reference)
        if identifier is None:
            raise malformed('read_timeline', 'PagerDuty returned a post update without an ID.', ids)
        if identifier not in records:
            records[identifier] = reference

    ordered = []
    for identifier, record in records.items():
        update_ids = {**ids, 'update_id': identifier}
        if not _has_update_fields(record):
            result = client.request('GET', _UPDATE, action='read_timeline', ids=update_ids)
            record = result.get('post_update')
        if not isinstance(record, dict):
            raise malformed('read_timeline', 'PagerDuty did not return the referenced update.', update_ids)
        # A missing interval is equivalent to a null interval in the REST response.
        normalized = {'update_frequency_ms': None, **record}
        ordered.append((_verify_update(normalized, update_ids), normalized))
    if not ordered:
        raise malformed('read_timeline', 'The post did not return any updates.', ids)
    ordered.sort(key=lambda item: item[0])
    return {'post': post, 'updates': [record for _, record in ordered]}


GROUPS: dict[str, Group] = {
    'browse_status_pages': {
        'list': get(
            _PAGES,
            'status_page_type',
            paged=True,
            limit=_LIMIT,
            status_page_type=('public', 'private', 'audience_specific'),
        ),
        'list_severities': get(_PAGE + '/severities', 'post_type', paged=True, limit=_LIMIT, post_type=_TYPES),
        'list_impacts': get(_PAGE + '/impacts', 'post_type', paged=True, limit=_LIMIT, post_type=_TYPES),
        'list_statuses': get(_PAGE + '/statuses', 'post_type', paged=True, limit=_LIMIT, post_type=_TYPES),
        'list_services': get(_PAGE + '/services', paged=True, limit=_LIMIT),
        'list_posts': get(
            _POSTS,
            'post_type reviewed_status status[]',
            paged=True,
            limit=_LIMIT,
            post_type=_TYPES,
            reviewed_status=_REVIEWED,
        ),
        'get_post': get(_POST, 'include[]', include=('status_page_post_update',)),
        'list_post_updates': get(_UPDATES, 'reviewed_status', paged=True, limit=_LIMIT, reviewed_status=_REVIEWED),
        'get_post_update': get(_UPDATE),
    },
    'manage_status_pages': {
        'create_post': Operation('POST', _POSTS, body=LivePost, handler=_create_post),
        'create_post_update': Operation('POST', _UPDATES, body=LiveUpdate, handler=_create_post_update),
    },
}


def write_once(client: PagerDutyClient, proposal: dict[str, Any]) -> dict[str, Any]:
    """Issue the single status page mutation named by an already revalidated proposal."""
    action = proposal['action']
    ids = {'page_id': proposal['page_id']}
    if proposal['post_id'] is not None:
        ids['post_id'] = proposal['post_id']
    if proposal['update_id'] is not None:
        ids['update_id'] = proposal['update_id']
    if action == 'delete_post':
        return client.request('DELETE', _POST, action=action, ids=ids, status_only=True)
    if action == 'delete_update':
        return client.request('DELETE', _UPDATE, action=action, ids=ids, status_only=True)
    after = proposal['after']
    if action == 'create':
        post = post_body(
            ids['page_id'], after['title'], 'incident', updates=[update_body(entry) for entry in after['entries']]
        )
        return client.request('POST', _POSTS, action=action, ids=ids, body={'post': post})
    if action == 'edit_title':
        post = post_body(
            ids['page_id'], after['title'], after['post_type'], starts_at=after['starts_at'], ends_at=after['ends_at']
        )
        return client.request('PUT', _POST, action=action, ids=ids, body={'post': post})
    if action in ('add_update', 'edit_update'):
        update = update_body(after['entries'][proposal['position']], post_id=ids['post_id'])
        method, path = ('POST', _UPDATES) if action == 'add_update' else ('PUT', _UPDATE)
        return client.request(method, path, action=action, ids=ids, body={'post_update': update})
    raise invalid(action, 'This status page history operation is unsupported.', ids)
