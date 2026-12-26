# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Exercise explicitly confirmed PagerDuty mutations with simulated provider readback."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from threading import Event
from typing import Any
from unittest.mock import patch

import httpx
from fastmcp import Client
from fastmcp.exceptions import ToolError
from tool_guard import ToolFailure

from olib.py.django.test.cases import OTestCase
from tests.django_setup import configure_django

configure_django()

from app.apply import PageApplyLocks, apply_history  # noqa: E402
from app.client import PagerDutyClient  # noqa: E402
from app.preview import PreviewStore, preview_history  # noqa: E402
from app.server import mcp  # noqa: E402
from fixtures import (  # noqa: E402
    INCIDENT,
    PAGE,
    PRIVATE_TEXT,
    PUBLIC_TITLE,
    T0,
    T1,
    T2,
    HistoryFixture,
    entry,
    resolved_entry,
)

_POSTS = f'/status_pages/{PAGE}/posts'
_CHOICES = {'initial_impact_id': 'PARTIAL', 'initial_severity_id': 'MAJOR'}


class WritableHistoryFixture(HistoryFixture):
    """Simulate one provider account for writes and independently constructed readback."""

    def __init__(self) -> None:
        """Set up writable records and mutation outcome controls."""
        super().__init__()
        self.mutations: list[httpx.Request] = []
        self.outcome = 'approved'
        self.after_mutation: Event | None = None
        self.release_mutation: Event | None = None
        self.on_read = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Return provider-shaped responses while recording every write attempt."""
        if request.method == 'GET':
            if self.on_read is not None:
                self.on_read()
            if self.mutations and self.outcome == 'readback_missing':
                return httpx.Response(503, json={'error': {'message': PRIVATE_TEXT}})
            return super().handle(request)
        self.mutations.append(request)
        if self.after_mutation is not None:
            self.after_mutation.set()
        if self.release_mutation is not None and not self.release_mutation.wait(5):
            raise AssertionError('Timed out waiting to release the fixture mutation')
        if self.outcome == 'timeout':
            raise httpx.ReadTimeout(PRIVATE_TEXT)
        if self.outcome == 'denied':
            return httpx.Response(403, json={'error': {'code': 2001, 'message': PRIVATE_TEXT}})
        if self.outcome == 'missing_id':
            return httpx.Response(201, json={'post': {}})
        if self.outcome == 'misleading_delete' and request.method == 'DELETE':
            return httpx.Response(200, json={'status': 204})
        self.assert_history_route(request.url.path)
        if request.url.path == _POSTS:
            response = self._create_post(json.loads(request.content)['post'])
            if self.outcome == 'lost_acknowledgement':
                raise httpx.ReadTimeout(PRIVATE_TEXT)
            return response
        return self._change_post(request)

    @staticmethod
    def assert_history_route(path: str) -> None:
        """Refuse to treat an operational incident write as a fixture status page mutation."""
        if not path.startswith(_POSTS):
            raise AssertionError(f'Unexpected write path {path}')

    def _readable_update(self, payload: dict[str, Any], identifier: str) -> dict[str, Any]:
        """Build the provider result with normalized timestamps and review status."""
        value = deepcopy(payload)
        stamp = value['reported_at']
        value['id'] = identifier
        value['reviewed_status'] = self.outcome if self.outcome in ('not_reviewed', 'rejected') else 'approved'
        if stamp == T0:
            value['reported_at'] = '2025-01-01T12:00:00Z'
        if self.outcome == 'timestamp_shifted':
            value['reported_at'] = '2025-01-01T12:10:00Z'
        if self.outcome == 'missing_notify':
            value.pop('notify_subscribers')
        if self.outcome == 'string_notify':
            value['notify_subscribers'] = 'true'
        if self.outcome == 'numeric_notify':
            value['notify_subscribers'] = 1
        if self.outcome == 'null_notify':
            value['notify_subscribers'] = None
        return value

    def _create_post(self, payload: dict[str, Any]) -> httpx.Response:
        """Store one incident with all of its nested updates."""
        key = f'WRITTEN-{len(self.mutations)}'
        updates = [self._readable_update(item, f'{key}-{i + 1}') for i, item in enumerate(payload['updates'])]
        post = {**payload, 'id': key, 'updates': [{'id': item['id']} for item in updates]}
        review = 'not_reviewed' if self.outcome in ('not_reviewed', 'rejected') else 'approved'
        self.posts[PAGE][key] = (post, updates, review)
        return httpx.Response(201, json={'post': post})

    def _change_post(self, request: httpx.Request) -> httpx.Response:
        """Apply a title edit or an exact post or update mutation to the fixture."""
        post_id, *rest = request.url.path.removeprefix(_POSTS + '/').split('/')
        post, updates, review = self.posts[PAGE][post_id]
        if request.method == 'DELETE':
            if not rest:
                del self.posts[PAGE][post_id]
            else:
                update_id = rest[1]
                post['updates'] = [ref for ref in post['updates'] if ref['id'] != update_id]
                updates[:] = [item for item in updates if item['id'] != update_id]
            return httpx.Response(204)
        body = json.loads(request.content)
        if not rest:
            post.update(body['post'])
            if self.outcome == 'unrelated_notification_changed':
                updates[0]['notify_subscribers'] = True
            if self.outcome == 'excess_precision':
                updates[0]['reported_at'] = '2025-01-01T12:00:00.1234567Z'
            return httpx.Response(200, json={'post': post})
        if request.method == 'POST':
            update_id = f'{post_id}-ADDED'
            new = self._readable_update(body['post_update'], update_id)
            post['updates'].append({'id': update_id})
            updates.append(new)
        else:
            update_id = rest[1]
            new = self._readable_update(body['post_update'], update_id)
            index = next(i for i, item in enumerate(updates) if item['id'] == update_id)
            updates[index] = new
        return httpx.Response(200, json={'post_update': new})


class TestApplyPagerDutyHistory(OTestCase):
    """Verify authority, replay protection, exact wire bodies and honest application outcomes."""

    def setUp(self) -> None:
        """Create an isolated pretend PagerDuty account and process-owned history state."""
        super().setUp()
        self.fixture = WritableHistoryFixture()
        self.client = PagerDutyClient('example-api-key', transport=self.fixture.client())
        self.addCleanup(self.client.close)
        self.store = PreviewStore()
        self.locks = PageApplyLocks()

    def _preview(self, action: str = 'create', **inputs: Any) -> str:
        """Save a complete preview through the real read-only implementation."""
        if action == 'create':
            inputs = {'title': PUBLIC_TITLE, 'entries': [entry(), resolved_entry()], **inputs}
        result = preview_history(self.client, self.store, PAGE, action, **inputs)
        return result['results'][0]['preview_id']

    def _apply(self, identifier: str, confirm: bool = True, **ids: Any) -> dict[str, Any]:
        """Apply one saved proposal through the same function used by FastMCP."""
        return apply_history(self.client, self.store, self.locks, identifier, confirm, **ids)

    def test_apply_creates_one_verified_timeline(self) -> None:
        """Write reconstructed and manual incident posts through MCP and verify their original times."""

        async def run() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
            """Confirm one reconstructed timeline and then one independent manual timeline."""
            with patch('app.server.PagerDutyClient', return_value=self.client):
                async with Client(mcp) as connected:
                    first = await connected.call_tool(
                        'preview_status_page_history',
                        {
                            'page_id': PAGE,
                            'action': 'reconstruct',
                            'incident_id': INCIDENT,
                            'choices': _CHOICES,
                        },
                    )
                    reviewed = first.data['results'][0]
                    preview_id = reviewed['preview_id']
                    with self.assertRaises(ToolError):
                        await connected.call_tool('apply_status_page_history', {'preview_id': preview_id})
                    with self.assertRaises(ToolError):
                        await connected.call_tool(
                            'apply_status_page_history', {'preview_id': preview_id, 'confirm': 'true'}
                        )
                    with self.assertRaises(ToolError):
                        await connected.call_tool(
                            'apply_status_page_history',
                            {
                                'preview_id': preview_id,
                                'confirm': True,
                                'body': {'title': 'Replacement'},
                            },
                        )
                    self.assertFalse(self.fixture.mutations)
                    approved = await connected.call_tool(
                        'apply_status_page_history',
                        {
                            'preview_id': preview_id,
                            'confirm': True,
                        },
                    )
                    second = await connected.call_tool(
                        'preview_status_page_history',
                        {
                            'page_id': PAGE,
                            'action': 'create',
                            'title': 'Separate incident',
                            'entries': [entry(), resolved_entry()],
                        },
                    )
                    manual = await connected.call_tool(
                        'apply_status_page_history',
                        {
                            'preview_id': second.data['results'][0]['preview_id'],
                            'confirm': True,
                        },
                    )
                    return approved.data, manual.data, reviewed['proposal']['after']

        first, second, reviewed_timeline = asyncio.run(run())
        self.assertEqual([first['status'], second['status']], ['verified', 'verified'])
        self.assertEqual(first['update_ids'], ['WRITTEN-1-1', 'WRITTEN-1-2', 'WRITTEN-1-3'])
        self.assertEqual([request.method for request in self.fixture.mutations], ['POST', 'POST'])
        self.assertEqual({request.url.path for request in self.fixture.mutations}, {_POSTS})
        actual = json.loads(self.fixture.mutations[0].content)['post']
        expected_updates = []
        for reviewed, (stamp, status, severity, impact) in zip(
            reviewed_timeline['entries'],
            (
                (T0, 'DETECTED', 'MAJOR', 'PARTIAL'),
                (T1, 'INVESTIGATING', 'MAJOR', 'PARTIAL'),
                (T2, 'RESOLVED', 'GOOD', 'OPERATIONAL'),
            ),
            strict=True,
        ):
            expected_updates.append(
                {
                    'type': 'status_page_post_update',
                    'reported_at': stamp,
                    'message': reviewed['message'],
                    'status': {'id': status, 'type': 'status_page_status'},
                    'severity': {'id': severity, 'type': 'status_page_severity'},
                    'impacted_services': [
                        {
                            'service': {'id': service, 'type': 'status_page_service'},
                            'impact': {'id': impact, 'type': 'status_page_impact'},
                        }
                        for service in ('PAGE-A', 'PAGE-B')
                    ],
                    'notify_subscribers': False,
                    'update_frequency_ms': None,
                }
            )
        self.assertEqual(
            actual,
            {
                'type': 'status_page_post',
                'title': reviewed_timeline['title'],
                'status_page': {'id': PAGE, 'type': 'status_page'},
                'post_type': 'incident',
                'starts_at': None,
                'ends_at': None,
                'updates': expected_updates,
            },
        )
        self.assertNotIn(PRIVATE_TEXT, repr(actual))

    def test_apply_rejects_stale_and_unconfirmed_proposals(self) -> None:
        """Stop before a write when approval, references, evidence or preview lifetime changes."""
        preview_id = self._preview()
        for confirm, ids in ((False, {}), (True, {'page_id': 'OTHER'}), (True, {'post_id': 'FOREIGN'})):
            with self.subTest(confirm=confirm, ids=ids), self.assertRaises(ToolFailure):
                self._apply(preview_id, confirm, **ids)
        self.fixture.refs['impacts'][0]['description'] = 'changed'
        with self.assertRaises(ToolFailure):
            self._apply(preview_id)
        self.fixture.refs['impacts'][0]['description'] = 'partial outage'
        self.fixture.incomplete_posts = True
        with self.assertRaises(ToolFailure):
            self._apply(preview_id)
        self.fixture.incomplete_posts = False
        self.fixture.add_post('NEW-PENDING', [entry(), resolved_entry()], review='not_reviewed')
        with self.assertRaises(ToolFailure):
            self._apply(preview_id)

        self.fixture.add_post('FIX', [entry(), resolved_entry()])
        edit_id = self._preview('edit_title', post_id='FIX', title='Corrected')
        self.fixture.posts[PAGE]['FIX'][1][0]['reviewed_status'] = 'not_reviewed'
        with self.assertRaises(ToolFailure):
            self._apply(edit_id)

        clock = [0.0]
        self.store = PreviewStore(capacity=1, clock=lambda: clock[0])
        evicted = self._preview(title='Evicted')
        expired = self._preview(title='Expired')
        with self.assertRaises(ToolFailure):
            self._apply(evicted)
        clock[0] = 900.0
        with self.assertRaises(ToolFailure):
            self._apply(expired)
        during = self._preview(title='Expires during reads')

        def expire() -> None:
            """Advance the fake clock while apply performs the fresh reference read."""
            clock[0] = 1800.0

        self.fixture.on_read = expire
        with self.assertRaises(ToolFailure):
            self._apply(during)
        self.assertFalse(self.fixture.mutations)

    def test_concurrent_and_repeated_apply_write_once(self) -> None:
        """Serialize same-page applies and make both same-ID and duplicate previews nonreplayable."""
        first, duplicate = self._preview(), self._preview()
        reached_apply_lock = Event()
        entered_mutation = Event()
        release_mutation = Event()

        class ObservedLocks(PageApplyLocks):
            """Signal arrival by the second worker without replacing the real page lock."""

            @contextmanager
            def hold(self, page_id: str):
                """Report worker arrival while retaining production serialization."""
                if entered_mutation.is_set():
                    reached_apply_lock.set()
                with super().hold(page_id):
                    yield

        self.locks = ObservedLocks()
        self.fixture.after_mutation = entered_mutation
        self.fixture.release_mutation = release_mutation
        with ThreadPoolExecutor(max_workers=3) as workers:
            primary = workers.submit(self._apply, first)
            self.assertTrue(entered_mutation.wait(5))
            secondary = workers.submit(self._apply, first)
            independent = workers.submit(self._apply, duplicate)
            try:
                self.assertTrue(reached_apply_lock.wait(5))
                self.assertFalse(independent.done())
            finally:
                release_mutation.set()
            self.assertEqual(primary.result(timeout=5)['status'], 'verified')
            for future in (secondary, independent):
                with self.assertRaises(ToolFailure):
                    future.result(timeout=5)
        self.assertEqual(len(self.fixture.mutations), 1)
        with self.assertRaises(ToolFailure):
            self._apply(first)

    def test_title_and_update_mutations_preserve_omitted_values(self) -> None:
        """Send only the approved writable fields for title, insertion and update edits."""
        self.fixture.add_post('EDIT', [entry(frequency=300000), resolved_entry()])
        title = self._preview('edit_title', post_id='EDIT', title='Corrected outage')
        self.assertEqual(self._apply(title)['status'], 'verified')
        sent = json.loads(self.fixture.mutations[-1].content)['post']
        self.assertEqual(
            sent,
            {
                'type': 'status_page_post',
                'title': 'Corrected outage',
                'post_type': 'incident',
                'status_page': {'id': PAGE, 'type': 'status_page'},
                'starts_at': None,
                'ends_at': None,
            },
        )
        self.assertEqual(self.fixture.mutations[-1].url.path, _POSTS + '/EDIT')

        edit = self._preview('edit_update', post_id='EDIT', update_id='EDIT-1', changes={'update_frequency_ms': None})
        self.assertEqual(self._apply(edit)['status'], 'verified')
        sent = json.loads(self.fixture.mutations[-1].content)['post_update']
        self.assertEqual(self.fixture.mutations[-1].method, 'PUT')
        self.assertEqual(self.fixture.mutations[-1].url.path, _POSTS + '/EDIT/post_updates/EDIT-1')
        self.assertEqual(sent['reported_at'], T0)
        self.assertIsNone(sent['update_frequency_ms'])
        self.assertEqual(sent['post'], {'id': 'EDIT', 'type': 'status_page_post'})
        self.assertFalse(sent['notify_subscribers'])
        self.assertNotIn('id', sent)
        self.assertNotIn('reviewed_status', sent)

        insert = self._preview('add_update', post_id='EDIT', entry=entry(T1, status='INVESTIGATING'))
        added = self._apply(insert)
        self.assertEqual((added['status'], added['update_id']), ('verified', 'EDIT-ADDED'))
        self.assertEqual(self.fixture.mutations[-1].method, 'POST')
        self.assertEqual(self.fixture.mutations[-1].url.path, _POSTS + '/EDIT/post_updates')
        sent = json.loads(self.fixture.mutations[-1].content)['post_update']
        self.assertEqual(sent['post'], {'id': 'EDIT', 'type': 'status_page_post'})
        self.assertEqual(sent['reported_at'], T1)
        self.assertFalse(sent['notify_subscribers'])

    def test_delete_requires_exact_ids_and_handles_empty_success(self) -> None:
        """Allow only expressly confirmed deletion of the exact saved post or update."""
        self.fixture.add_post('DEL', [entry(), resolved_entry()])
        delete_update = self._preview('delete_update', post_id='DEL', update_id='DEL-1')
        for ids in ({}, {'page_id': PAGE, 'post_id': 'DEL'}, {'page_id': PAGE, 'post_id': 'DEL', 'update_id': 'DEL-2'}):
            with self.subTest(ids=ids), self.assertRaises(ToolFailure):
                self._apply(delete_update, **ids)
        self.assertFalse(self.fixture.mutations)
        result = self._apply(delete_update, page_id=PAGE, post_id='DEL', update_id='DEL-1')
        self.assertEqual((result['status'], result['post_id'], result['update_id']), ('deleted', 'DEL', 'DEL-1'))
        self.assertEqual(result['service_result'], {'status': 204})
        self.assertEqual(self.fixture.mutations[-1].url.path, _POSTS + '/DEL/post_updates/DEL-1')

        with self.assertRaises(ToolFailure):
            self._preview('delete_update', post_id='DEL', update_id='DEL-2')
        delete_post = self._preview('delete_post', post_id='DEL')
        with self.assertRaises(ToolFailure):
            self._apply(delete_post, page_id=PAGE, post_id='DEL', update_id='DEL-2')
        result = self._apply(delete_post, page_id=PAGE, post_id='DEL')
        self.assertEqual((result['status'], result['post_id'], result['update_id']), ('deleted', 'DEL', None))
        self.assertEqual(result['service_result'], {'status': 204})
        self.assertEqual(self.fixture.mutations[-1].url.path, _POSTS + '/DEL')
        self.assertEqual([request.method for request in self.fixture.mutations], ['DELETE', 'DELETE'])

    def test_delete_requires_an_http_204_response(self) -> None:
        """A success-looking JSON property cannot confirm a deletion."""
        self.fixture.add_post('DEL', [entry(), resolved_entry()])
        preview_id = self._preview('delete_post', post_id='DEL')
        self.fixture.outcome = 'misleading_delete'
        result = self._apply(preview_id, page_id=PAGE, post_id='DEL')
        self.assertEqual(result['status'], 'unverified')
        self.assertEqual(result['service_result'], {'status': 200})
        self.assertIn('DEL', self.fixture.posts[PAGE])
        self.assertEqual(len(self.fixture.mutations), 1)

    def test_readback_requires_explicit_notification_suppression(self) -> None:
        """Verify suppression only when the written update reads back with a boolean false."""
        for outcome in ('missing_notify', 'string_notify', 'numeric_notify', 'null_notify'):
            with self.subTest(outcome=outcome):
                self.fixture.posts[PAGE].clear()
                self.fixture.mutations.clear()
                self.fixture.outcome = outcome
                result = self._apply(self._preview())
                self.assertEqual(result['status'], 'unverified')
                self.assertEqual(len(self.fixture.mutations), 1)
                if outcome != 'missing_notify':
                    self.assertEqual(result['read_failure']['kind'], 'malformed')

    def test_readback_checks_unaffected_notification_flags(self) -> None:
        """A title confirmation requires unchanged updates, including their notification flags."""
        self.fixture.add_post('FIX', [entry(), resolved_entry()])
        preview_id = self._preview('edit_title', post_id='FIX', title='Corrected outage')
        self.fixture.outcome = 'unrelated_notification_changed'
        result = self._apply(preview_id)
        self.assertEqual(result['status'], 'unverified')
        self.assertEqual(len(self.fixture.mutations), 1)

    def test_preview_rejects_a_timestamp_requiring_rounding(self) -> None:
        """An unsupported draft timestamp cannot receive an approval ID."""
        submicrosecond = '2025-01-01T12:00:00.1234567Z'
        with self.assertRaises(ToolFailure):
            self._preview(entries=[entry(submicrosecond), resolved_entry()])
        self.assertFalse(self.fixture.mutations)

    def test_readback_does_not_round_to_a_matching_timestamp(self) -> None:
        """A provider timestamp different only beyond microseconds cannot verify."""
        exact = '2025-01-01T12:00:00.123456Z'
        self.fixture.add_post('PREF', [entry(exact), resolved_entry()])
        preview_id = self._preview('edit_title', post_id='PREF', title='Corrected outage')
        self.fixture.outcome = 'excess_precision'
        result = self._apply(preview_id)
        self.assertEqual(result['status'], 'unverified')
        self.assertEqual(result['post_id'], 'PREF')
        self.assertEqual(len(self.fixture.mutations), 1)

    def test_apply_distinguishes_approval_rejection_and_uncertainty(self) -> None:
        """Never treat a denied, transformed or unreadable write as verified publication."""
        for outcome, expected in (
            ('not_reviewed', 'pending_approval'),
            ('rejected', 'rejected'),
            ('denied', 'rejected'),
            ('timestamp_shifted', 'unverified'),
            ('missing_id', 'unverified'),
            ('readback_missing', 'unverified'),
            ('timeout', 'uncertain'),
            ('lost_acknowledgement', 'uncertain'),
        ):
            with self.subTest(outcome=outcome):
                self.fixture.posts[PAGE].clear()
                self.fixture.mutations.clear()
                self.fixture.outcome = outcome
                identifier = self._preview()
                result = self._apply(identifier)
                self.assertEqual(result['status'], expected)
                self.assertNotIn(PRIVATE_TEXT, repr(result))
                self.assertEqual(len(self.fixture.mutations), 1)
                with self.assertRaises(ToolFailure):
                    self._apply(identifier)
                self.assertEqual(len(self.fixture.mutations), 1)
                if outcome in ('timestamp_shifted', 'readback_missing', 'not_reviewed', 'rejected'):
                    self.assertEqual(result['post_id'], 'WRITTEN-1')
                if outcome == 'lost_acknowledgement':
                    self.assertIn('WRITTEN-1', self.fixture.posts[PAGE])
                if expected in ('unverified', 'uncertain'):
                    self.assertTrue(result['guidance'])
