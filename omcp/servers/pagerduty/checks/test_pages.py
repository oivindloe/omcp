# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Check status page discovery, complete timeline reads and live write constraints."""

import json
from typing import Any

import httpx
from tool_guard import ToolFailure

from olib.py.django.test.cases import OTestCase
from tests.django_setup import configure_django

configure_django()

from app.client import PagerDutyClient  # noqa: E402
from app.operations import dispatch  # noqa: E402
from app.pages import read_timeline  # noqa: E402

_PAGE_PATH = '/status_pages/PAGE'
_POST_PATH = _PAGE_PATH + '/posts/POST'
_UPDATE_PATH = _POST_PATH + '/post_updates'
_IDS = {'page_id': 'PAGE', 'post_id': 'POST'}
_LIVE = {'message': 'A service has degraded.', 'status_id': 'STA', 'severity_id': 'SEV'}


def _update(update_id: str, stamp: str, reviewed: str) -> dict[str, Any]:
    """Construct an update with bare reference IDs as PagerDuty returns on some reads."""
    return {
        'id': update_id,
        'message': 'Fixture update',
        'reported_at': stamp,
        'reviewed_status': reviewed,
        'status': {'id': 'STA'},
        'severity': {'id': 'SEV'},
        'impacted_services': [{'service': {'id': 'COMP'}, 'impact': {'id': 'IMP'}}],
        'update_frequency_ms': None,
    }


class TestPagerDutyPages(OTestCase):
    """Use HTTP fixtures for pending entries and live posting safeguards."""

    def test_page_reads_include_pending_and_dereference_updates(self) -> None:
        """Read both review states completely and expand references using fixed REST paths."""
        first = _update('FIRST', '2026-01-01T09:00:00-04:00', 'approved')
        second = _update('SECOND', '2026-01-01T15:00:00+01:00', 'approved')
        pending = _update('PENDING', '2026-01-01T15:00:00Z', 'not_reviewed')
        provider_pending = {key: value for key, value in pending.items() if key != 'update_frequency_ms'}
        late = _update('LATE', '2026-01-01T16:00:00Z', 'approved')
        calls: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            """Return a reference-only post, split approved pages and a pending update."""
            calls.append(request)
            path = request.url.path
            if path == _POST_PATH:
                self.assertEqual(request.url.params.get_list('include[]'), ['status_page_post_update'])
                return httpx.Response(
                    200,
                    json={
                        'post': {
                            'id': 'POST',
                            'title': 'Fixture',
                            'post_type': 'incident',
                            'updates': [{'id': 'LATE', 'self': 'https://ignored.example'}],
                        }
                    },
                )
            if path == _UPDATE_PATH:
                review = request.url.params.get('reviewed_status')
                offset = int(request.url.params.get('offset', '0'))
                if review == 'not_reviewed':
                    return httpx.Response(200, json={'post_updates': [provider_pending], 'more': False, 'offset': 0})
                self.assertEqual(review, 'approved')
                return httpx.Response(
                    200,
                    json={'post_updates': [[second, first][offset]], 'more': offset == 0, 'limit': 1, 'offset': offset},
                )
            if path == _UPDATE_PATH + '/LATE':
                return httpx.Response(200, json={'post_update': late})
            return httpx.Response(200, json={'posts': [], 'more': False})

        client = PagerDutyClient('example-api-key', transport=httpx.MockTransport(handle))
        self.addCleanup(client.close)
        timeline = read_timeline(client, 'PAGE', 'POST')
        self.assertEqual(timeline['updates'], [first, second, pending, late])
        self.assertEqual(timeline['post']['id'], 'POST')
        dispatch(
            client,
            'browse_status_pages',
            'list_posts',
            page_id='PAGE',
            filters={
                'post_type': 'incident',
                'reviewed_status': 'not_reviewed',
                'status': ['OPEN', 'RES'],
            },
        )
        self.assertCountEqual(
            calls[-1].url.params.multi_items(),
            [
                ('post_type', 'incident'),
                ('reviewed_status', 'not_reviewed'),
                ('status[]', 'OPEN'),
                ('status[]', 'RES'),
            ],
        )

    def test_live_writes_enforce_time_and_notification_policy(self) -> None:
        """Prevent backdating incidents through live tools, and allow explicitly notified maintenance."""
        seen: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            """Expose an existing incident irrespective of caller claims."""
            seen.append(request)
            if request.method == 'GET':
                return httpx.Response(200, json={'post': {'id': 'POST', 'post_type': 'incident'}})
            return httpx.Response(201, json={'posted': True})

        client = PagerDutyClient('example-api-key', transport=httpx.MockTransport(handle))
        self.addCleanup(client.close)
        stamp = '2026-01-01T09:00:00Z'
        for body in (
            {'title': 'History bypass', 'post_type': 'incident', 'updates': [{**_LIVE, 'reported_at': stamp}]},
            {'title': 'Date bypass', 'post_type': 'incident', 'updates': [_LIVE], 'starts_at': stamp},
        ):
            with self.assertRaises(ToolFailure):
                dispatch(client, 'manage_status_pages', 'create_post', page_id='PAGE', body=body)
        self.assertEqual(seen, [])
        with self.assertRaises(ToolFailure):
            dispatch(client, 'manage_status_pages', 'create_post_update', **_IDS, body={**_LIVE, 'reported_at': stamp})
        with self.assertRaises(ToolFailure):
            dispatch(
                client,
                'manage_status_pages',
                'create_post_update',
                **_IDS,
                body={**_LIVE, 'reported_at': stamp, 'post_type': 'maintenance'},
            )
        self.assertEqual([request.method for request in seen], ['GET'])

        dispatch(
            client,
            'manage_status_pages',
            'create_post',
            page_id='PAGE',
            body={
                'title': 'Service maintenance',
                'post_type': 'maintenance',
                'starts_at': stamp,
                'ends_at': '2026-01-01T10:00:00Z',
                'updates': [
                    {
                        **_LIVE,
                        'notify_subscribers': True,
                        'impacted_services': [{'service_id': 'COMP', 'impact_id': 'IMP'}],
                    }
                ],
            },
        )
        post = json.loads(seen[-1].content)['post']
        self.assertEqual(post['starts_at'], stamp)
        self.assertTrue(post['updates'][0]['notify_subscribers'])
        self.assertEqual(
            post['updates'][0]['impacted_services'],
            [
                {
                    'service': {'id': 'COMP', 'type': 'status_page_service'},
                    'impact': {'id': 'IMP', 'type': 'status_page_impact'},
                },
            ],
        )

    def test_live_message_matches_pagerduty_length_limit(self) -> None:
        """Accept the documented limit for both write shapes and reject any longer message."""
        seen: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            """Capture validated requests destined for the PagerDuty API."""
            seen.append(request)
            return httpx.Response(201, json={'posted': True})

        client = PagerDutyClient('example-api-key', transport=httpx.MockTransport(handle))
        self.addCleanup(client.close)
        entry = {**_LIVE, 'message': 'm' * 7500}
        post = {'title': 'Fixture outage', 'post_type': 'incident', 'updates': [entry]}
        dispatch(client, 'manage_status_pages', 'create_post', page_id='PAGE', body=post)
        dispatch(client, 'manage_status_pages', 'create_post_update', **_IDS, body=entry)
        self.assertEqual(len(seen), 2)
        self.assertEqual(json.loads(seen[0].content)['post']['updates'][0]['message'], entry['message'])
        self.assertEqual(json.loads(seen[1].content)['post_update']['message'], entry['message'])
        too_long = {**entry, 'message': entry['message'] + 'm'}
        with self.assertRaises(ToolFailure):
            dispatch(client, 'manage_status_pages', 'create_post', page_id='PAGE', body={**post, 'updates': [too_long]})
        with self.assertRaises(ToolFailure):
            dispatch(client, 'manage_status_pages', 'create_post_update', **_IDS, body=too_long)
        self.assertEqual(len(seen), 2)
