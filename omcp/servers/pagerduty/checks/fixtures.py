# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Synthetic PagerDuty incidents and status page responses used by history tests."""

from typing import Any

import httpx

PAGE = 'PUBLIC'
INCIDENT = 'INCIDENT'
T0 = '2025-01-01T08:00:00-04:00'
T1 = '2025-01-01T12:20:00Z'
T2 = '2025-01-01T12:45:00Z'
T3 = '2025-01-01T13:00:00Z'
PRIVATE_TEXT = 'Internal outage details and responder identity'
PUBLIC_TITLE = 'Service incident'


def entry(
    timestamp: str = T0,
    *,
    status: str = 'DETECTED',
    severity: str = 'MAJOR',
    impact: str = 'PARTIAL',
    message: str = 'An incident was detected.',
    frequency: int | None = None,
) -> dict[str, Any]:
    """Build an independent fixture for validated public history input."""
    return {
        'message': message,
        'reported_at': timestamp,
        'status_id': status,
        'severity_id': severity,
        'impacted_services': [{'service_id': service, 'impact_id': impact} for service in ('PAGE-A', 'PAGE-B')],
        'update_frequency_ms': frequency,
    }


def resolved_entry(timestamp: str = T2) -> dict[str, Any]:
    """Create a neutral closure update for an otherwise resolved fixture."""
    return entry(
        timestamp, status='RESOLVED', severity='GOOD', impact='OPERATIONAL', message='The incident was resolved.'
    )


def wire_update(public: dict[str, Any], identifier: str, reviewed: str) -> dict[str, Any]:
    """Represent a PagerDuty update with ID-only resource references."""
    return {
        'id': identifier,
        'reviewed_status': reviewed,
        'message': public['message'],
        'reported_at': public['reported_at'],
        'severity': {'id': public['severity_id']},
        'status': {'id': public['status_id']},
        'impacted_services': [
            {'service': {'id': item['service_id']}, 'impact': {'id': item['impact_id']}}
            for item in public['impacted_services']
        ],
        'update_frequency_ms': public['update_frequency_ms'],
        'notify_subscribers': False,
    }


class HistoryFixture:
    """Serve two status pages, private incidents, and paged incident and post evidence."""

    def __init__(self) -> None:
        """Set up independent REST-shaped evidence and capture received requests."""
        self.requests: list[httpx.Request] = []
        self.incidents: dict[str, dict[str, Any]] = {
            INCIDENT: {
                'id': INCIDENT,
                'status': 'resolved',
                'created_at': T0,
                'resolved_at': T2,
                'title': PRIVATE_TEXT,
                'html_url': 'https://private.example.test/INCIDENT',
                'service': {'id': 'TECHNICAL-SERVICE'},
            },
        }
        self.logs: dict[str, list[dict[str, Any]]] = {
            INCIDENT: [
                {'id': 'ACK2', 'type': 'acknowledge_log_entry', 'created_at': '2025-01-01T12:30:00Z'},
                {'id': 'RESOLVE', 'type': 'resolve_log_entry', 'created_at': T2},
                {
                    'id': 'ACK1',
                    'type': 'acknowledge_log_entry',
                    'created_at': T1,
                    'agent': {'name': PRIVATE_TEXT},
                    'event_details': {'description': PRIVATE_TEXT},
                },
                {'id': 'NOTE', 'type': 'annotate_log_entry', 'created_at': T1, 'summary': PRIVATE_TEXT},
            ],
        }
        self.impacts: dict[str, list[dict[str, Any]]] = {
            INCIDENT: [
                {'id': 'BUSINESS-A', 'type': 'business_service', 'status': 'impacted'},
                {'id': 'BUSINESS-B', 'type': 'business_service', 'status': 'impacted'},
            ],
        }
        self.refs = {
            'services': [
                {'id': 'PAGE-A', 'name': 'Page service A', 'business_service': {'id': 'BUSINESS-A'}},
                {'id': 'PAGE-B', 'name': 'Page service B', 'business_service': {'id': 'BUSINESS-B'}},
            ],
            'statuses': [
                {'id': 'DETECTED', 'description': 'detected'},
                {'id': 'INVESTIGATING', 'description': 'investigating'},
                {'id': 'RESOLVED', 'description': 'resolved'},
            ],
            'severities': [{'id': 'MAJOR', 'description': 'major'}, {'id': 'GOOD', 'description': 'all good'}],
            'impacts': [
                {'id': 'PARTIAL', 'description': 'partial outage'},
                {'id': 'OPERATIONAL', 'description': 'operational'},
            ],
        }
        self.posts: dict[str, dict[str, tuple[dict[str, Any], list[dict[str, Any]], str]]] = {
            PAGE: {},
            'OTHER': {},
        }
        self.incomplete_posts = False
        self.incomplete_incident_query = False
        self.incomplete_impacts = False
        self.links_in_post_details_only = False

    def add_post(
        self,
        identifier: str,
        entries: list[dict[str, Any]],
        *,
        title: str = PUBLIC_TITLE,
        source_id: str | None = None,
        review: str = 'approved',
        page: str = PAGE,
    ) -> None:
        """Add a reference-only API post with separately paginated updates."""
        updates = [wire_update(item, f'{identifier}-{i + 1}', review) for i, item in enumerate(entries)]
        post = {
            'id': identifier,
            'post_type': 'incident',
            'title': title,
            'starts_at': None,
            'ends_at': None,
            'status_page': {'id': page},
            'updates': [{'id': item['id']} for item in updates],
        }
        if source_id:
            post['linked_resource'] = {'id': source_id, 'type': 'incident'}
        self.posts[page][identifier] = (post, updates, review)

    def client(self) -> httpx.MockTransport:
        """Return a transport backed by these fixture records."""
        return httpx.MockTransport(self.handle)

    @staticmethod
    def offset_page(key: str, items: list[Any], request: httpx.Request, *, limit: int = 1) -> httpx.Response:
        """Serve small pages to exercise full traversal rather than first-page matching."""
        offset = int(request.url.params.get('offset', '0'))
        return httpx.Response(
            200,
            json={
                key: items[offset : offset + limit],
                'limit': limit,
                'offset': offset,
                'more': offset + limit < len(items),
                'total': len(items),
            },
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Route synthetic REST reads and record even unexpected mutations."""
        self.requests.append(request)
        if request.method != 'GET':
            return httpx.Response(400, json={'error': {'code': 1, 'message': 'Unexpected fixture write'}})
        parts = request.url.path.strip('/').split('/')
        if parts[0] == 'incidents':
            return self._incident(parts, request)
        if parts[0] == 'status_pages':
            return self._page(parts, request)
        return httpx.Response(404)

    def _incident(self, parts: list[str], request: httpx.Request) -> httpx.Response:
        """Provide source incidents and independent pagination for logs and business impacts."""
        if len(parts) == 1:
            if self.incomplete_incident_query:
                return httpx.Response(200, json={'incidents': [], 'offset': 0, 'limit': 1, 'more': False, 'total': 1})
            items = [{'id': incident['id']} for incident in self.incidents.values() if incident['status'] == 'resolved']
            return self.offset_page('incidents', items, request, limit=int(request.url.params['limit']))
        key = parts[1]
        if key not in self.incidents:
            return httpx.Response(404)
        if len(parts) == 2:
            return httpx.Response(200, json={'incident': self.incidents[key]})
        if parts[2] == 'log_entries':
            return self.offset_page('log_entries', self.logs.get(key, []), request)
        if parts[2:] == ['business_services', 'impacts']:
            position = int(request.url.params.get('cursor', '0'))
            if self.incomplete_impacts and position > 0:
                return httpx.Response(403)
            items = self.impacts.get(key, [])
            return httpx.Response(
                200,
                json={
                    'services': items[position : position + 1],
                    'next_cursor': str(position + 1) if position + 1 < len(items) else None,
                },
            )
        return httpx.Response(404)

    def _page(self, parts: list[str], request: httpx.Request) -> httpx.Response:
        """Serve page-scoped metadata, incident posts and updates filtered by review status."""
        _, page_id, collection, *rest = parts
        if page_id not in self.posts:
            return httpx.Response(404)
        if collection in self.refs:
            items = self.refs[collection]
            if collection != 'services':
                items = [{'post_type': 'incident', **item} for item in items]
            return self.offset_page(collection, items, request)
        if collection != 'posts':
            return httpx.Response(404)
        review = request.url.params.get('reviewed_status')
        posts = self.posts[page_id]
        if not rest:
            if self.incomplete_posts and review == 'not_reviewed':
                return httpx.Response(200, json={'posts': [], 'offset': 0, 'limit': 1, 'more': True})
            values = [post.copy() for post, _, state in posts.values() if review is None or review == state]
            if self.links_in_post_details_only:
                for value in values:
                    value.pop('linked_resource', None)
            return self.offset_page('posts', values, request)
        if rest[0] not in posts:
            return httpx.Response(404)
        post, updates, _ = posts[rest[0]]
        if len(rest) == 1:
            return httpx.Response(200, json={'post': post})
        if len(rest) == 2:
            values = [update for update in updates if review is None or update['reviewed_status'] == review]
            return self.offset_page('post_updates', values, request)
        update = next((item for item in updates if item['id'] == rest[2]), None)
        return httpx.Response(200, json={'post_update': update}) if update else httpx.Response(404)
