# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Verify read-only historical reconstruction, previews and one-use proposal storage."""

import asyncio
from typing import Any
from unittest.mock import patch

from fastmcp import Client
from tool_guard import ToolFailure

from olib.py.django.test.cases import OTestCase
from tests.django_setup import configure_django

configure_django()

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
    T3,
    HistoryFixture,
    entry,
    resolved_entry,
)

_CHOICES = {'initial_impact_id': 'PARTIAL', 'initial_severity_id': 'MAJOR'}


class TestHistoryPreview(OTestCase):
    """Exercise historical previews through the tool and its underlying operations."""

    def setUp(self) -> None:
        """Create a fixture with an already-resolved incident and empty status page."""
        super().setUp()
        self.fixture = HistoryFixture()
        self.client = PagerDutyClient('example-api-key', transport=self.fixture.client())
        self.addCleanup(self.client.close)
        self.store = PreviewStore()

    def _preview(self, action: str, **inputs: Any) -> dict[str, Any]:
        """Build a proposal through the same guarded operation used by the server."""
        return preview_history(self.client, self.store, PAGE, action, **inputs)

    def _create(self, **updates: Any) -> dict[str, Any]:
        """Build a source-free creation preview with a valid default timeline."""
        return self._preview('create', **{'title': PUBLIC_TITLE, 'entries': [entry(), resolved_entry()], **updates})

    def test_resolved_source_is_private_and_read_only(self) -> None:
        """Reconstruct actual times without leaking incident titles, identities or note contents."""

        async def invoke() -> dict[str, Any]:
            """Use FastMCP discovery and the real typed preview tool."""
            with patch('app.server.PagerDutyClient', return_value=self.client):
                async with Client(mcp) as client:
                    self.assertIn('preview_status_page_history', {tool.name for tool in await client.list_tools()})
                    result = await client.call_tool(
                        'preview_status_page_history',
                        {
                            'action': 'reconstruct',
                            'page_id': PAGE,
                            'incident_id': INCIDENT,
                            'choices': _CHOICES,
                        },
                    )
                    return result.data

        result = asyncio.run(invoke())
        draft = result['results'][0]
        self.assertEqual(draft['status'], 'ready')
        proposal = draft['proposal']
        self.assertEqual(proposal['source_id'], INCIDENT)
        self.assertTrue(draft['preview_id'])
        entries = proposal['after']['entries']
        self.assertEqual([item['reported_at'] for item in entries], [T0, T1, T2])
        self.assertEqual([item['status_id'] for item in entries], ['DETECTED', 'INVESTIGATING', 'RESOLVED'])
        self.assertEqual([entry['impact_id'] for entry in entries[-1]['impacted_services']], ['OPERATIONAL'] * 2)
        self.assertEqual([entry['service_id'] for entry in entries[0]['impacted_services']], ['PAGE-A', 'PAGE-B'])
        self.assertEqual(draft['evidence']['times']['investigating']['log_id'], 'ACK1')
        for private in (PRIVATE_TEXT, 'private.example.test', 'TECHNICAL-SERVICE'):
            self.assertNotIn(private, repr(result))
        self.assertEqual({request.method for request in self.fixture.requests}, {'GET'})

    def test_reconstruction_handles_missing_evidence_and_choices(self) -> None:
        """An unresolved phase or mapping needs correction before a preview can be applied."""
        source = self.fixture.incidents[INCIDENT]
        source.pop('resolved_at')
        self.fixture.logs[INCIDENT] = [
            item for item in self.fixture.logs[INCIDENT] if item['type'] != 'acknowledge_log_entry'
        ]
        self.fixture.impacts[INCIDENT].append({'id': 'UNMAPPED', 'status': 'impacted', 'type': 'business_service'})
        self.fixture.refs['statuses'].append({'id': 'DETECTED-OTHER', 'description': 'Detected'})
        initial = self._preview('reconstruct', incident_id=INCIDENT)['results'][0]
        self.assertEqual(initial['status'], 'incomplete')
        self.assertNotIn('preview_id', initial)
        self.assertIn('UNMAPPED', initial['evidence']['unmapped_business_service_ids'])
        self.assertIn('DETECTED-OTHER', repr(initial['unresolved']))
        self.assertEqual(initial['evidence']['times']['resolved']['log_id'], 'RESOLVE')
        choices = {**_CHOICES, 'page_service_ids': ['PAGE-A'], 'phase_status_ids': {'detected': 'DETECTED'}}
        corrected = self._preview('reconstruct', incident_id=INCIDENT, choices=choices)['results'][0]
        self.assertEqual(corrected['status'], 'ready')
        self.assertEqual([item['reported_at'] for item in corrected['proposal']['after']['entries']], [T0, T2])
        source['created_at'] = '2035-01-01T00:00:00'
        time_problem = self._preview('reconstruct', incident_id=INCIDENT, choices=choices)['results'][0]
        self.assertEqual(time_problem['status'], 'incomplete')
        self.assertIn('detected.reported_at', {choice['field'] for choice in time_problem['unresolved']})
        self.assertNotIn('preview_id', time_problem)
        explicit = self._create(source_id=INCIDENT)
        self.assertEqual(explicit['results'][0]['status'], 'ready')

    def test_reconstruction_accepts_explicit_mapping_when_impact_read_is_incomplete(self) -> None:
        """Require manual mapping instead of treating a partial impact page as complete evidence."""
        self.fixture.incomplete_impacts = True
        uncertain = self._preview('reconstruct', incident_id=INCIDENT, choices=_CHOICES)['results'][0]
        self.assertEqual(uncertain['status'], 'incomplete')
        self.assertNotIn('preview_id', uncertain)
        self.assertEqual(uncertain['evidence']['impact_read_failure'], 'forbidden')
        choices = {**_CHOICES, 'page_service_ids': ['PAGE-B']}
        recovered = self._preview('reconstruct', incident_id=INCIDENT, choices=choices)['results'][0]
        self.assertEqual(recovered['status'], 'ready')
        self.assertTrue(
            all(
                [item['service_id'] for item in entry['impacted_services']] == ['PAGE-B']
                for entry in recovered['proposal']['after']['entries']
            )
        )

    def test_sources_are_bounded_and_independent(self) -> None:
        """Limit a resolved query to one requested page, and preserve results from other sources."""
        frozen = {**self.fixture.incidents[INCIDENT], 'id': 'ANOTHER'}
        self.fixture.incidents['ANOTHER'] = frozen
        self.fixture.impacts['ANOTHER'] = self.fixture.impacts[INCIDENT]
        result = self._preview('reconstruct', incident_ids=['MISSING', INCIDENT], choices=_CHOICES)
        self.assertEqual([item['status'] for item in result['results']], ['failed', 'ready'])
        related = self._preview(
            'reconstruct', since=T0, until=T3, service_ids=['TECH'], team_ids=['TEAM'], limit=1, choices=_CHOICES
        )
        self.assertEqual(len(related['results']), 1)
        self.assertEqual(related['continuation']['offset'], 1)
        query = next(request.url.params for request in self.fixture.requests if request.url.path == '/incidents')
        self.assertEqual(query.get_list('statuses[]'), ['resolved'])
        self.assertEqual(query.get_list('team_ids[]'), ['TEAM'])
        self.assertEqual(query.get_list('service_ids[]'), ['TECH'])
        self.fixture.incomplete_incident_query = True
        with self.assertRaises(ToolFailure):
            self._preview('reconstruct', since=T0, until=T3, limit=1, choices=_CHOICES)
        for inputs in (
            {'incident_ids': [str(i) for i in range(11)]},
            {'incident_id': INCIDENT, 'since': T0, 'until': T3},
            {'since': T0},
            {'incident_ids': [INCIDENT, INCIDENT]},
        ):
            with self.subTest(inputs=inputs), self.assertRaises(ToolFailure):
                self._preview('reconstruct', **inputs)

    def test_explicit_history_validates_contents_and_instants(self) -> None:
        """Check historical limits, UTC ordering, and destination-specific references."""
        accepted = self._create()
        self.assertEqual(accepted['results'][0]['status'], 'ready')
        self.assertIsNone(accepted['results'][0]['proposal']['source_id'])
        self.fixture.refs['statuses'].append(
            {'id': 'MAINTENANCE', 'description': 'scheduled', 'post_type': 'maintenance'}
        )
        bad = [
            {'title': ' '},
            {'title': 'x' * 129},
            {'entries': []},
            {'entries': [entry()] * 50 + [resolved_entry()]},
            {'entries': [entry(message='m' * 5001), resolved_entry()]},
            {'entries': [entry('2025-01-01T12:10:00'), resolved_entry()]},
            {'entries': [resolved_entry('2099-01-01T01:00:00Z')]},
            {'entries': [entry(T3), resolved_entry(T0)]},
            {'entries': [entry(), entry(T2)]},
            {'entries': [entry(status='MAINTENANCE'), resolved_entry()]},
            {'entries': [{**entry(), 'severity_id': 'FOREIGN'}, resolved_entry()]},
            {
                'entries': [
                    {**entry(), 'impacted_services': [{'service_id': 'TECH', 'impact_id': 'PARTIAL'}]},
                    resolved_entry(),
                ]
            },
        ]
        for kwargs in bad:
            with self.subTest(fields=list(kwargs)), self.assertRaises(ToolFailure):
                self._create(**kwargs)
        self.assertEqual({request.method for request in self.fixture.requests}, {'GET'})

    def test_preview_changes_only_targeted_fields(self) -> None:
        """Preview exact corrections, additions, and deletes while preserving unrelated values."""
        self.fixture.add_post('POST', [entry(frequency=60000), resolved_entry()])
        ids = {'post_id': 'POST', 'update_id': 'POST-1'}
        title = self._preview('edit_title', post_id='POST', title='Renamed incident')['results'][0]['proposal']
        self.assertEqual(title['after']['title'], 'Renamed incident')
        self.assertEqual(title['before']['entries'], title['after']['entries'])
        edit = self._preview('edit_update', **ids, changes={'update_frequency_ms': None})['results'][0]['proposal']
        self.assertIsNone(edit['after']['entries'][0]['update_frequency_ms'])
        self.assertEqual(edit['after']['entries'][0]['reported_at'], T0)
        self.assertEqual(edit['before']['entries'][1], edit['after']['entries'][1])
        addition = self._preview('add_update', post_id='POST', entry=entry(T1))['results'][0]['proposal']
        self.assertEqual(addition['position'], 1)
        self.assertEqual([item['reported_at'] for item in addition['after']['entries']], [T0, T1, T2])
        deleted_update = self._preview('delete_update', post_id='POST', update_id='POST-2')['results'][0]['proposal']
        self.assertTrue(deleted_update['current_state_change']['changed'])
        self.assertEqual([item['id'] for item in deleted_update['after']['entries']], ['POST-1'])
        deleted_post = self._preview('delete_post', post_id='POST')['results'][0]['proposal']
        self.assertIsNone(deleted_post['after'])
        self.assertTrue(deleted_post['current_state_change']['changed'])
        self.fixture.add_post('ONE', [resolved_entry()])
        for action, inputs in (
            ('delete_update', {'post_id': 'ONE', 'update_id': 'ONE-1'}),
            ('delete_update', {'post_id': 'POST', 'update_id': 'ONE-1'}),
            ('delete_post', ids),
            ('add_update', {'post_id': 'POST', 'entry': entry(frequency=60000)}),
            ('edit_update', {**ids, 'changes': {'message': None}}),
        ):
            with self.subTest(action=action, inputs=inputs), self.assertRaises(ToolFailure):
                self._preview(action, **inputs)
        self.assertEqual({request.method for request in self.fixture.requests}, {'GET'})

    def test_add_update_enforces_the_existing_post_limit(self) -> None:
        """Issue an approval ID for the fiftieth update and refuse a fifty-first."""
        records = [entry(message=f'Fixture update {index}') for index in range(50)]
        self.fixture.add_post('ROOM', records[:49])
        self.fixture.add_post('FULL', records)
        addition = entry(T1)
        ready = self._preview('add_update', post_id='ROOM', entry=addition)['results'][0]
        self.assertEqual(ready['status'], 'ready')
        self.assertEqual(len(ready['proposal']['after']['entries']), 50)
        self.assertTrue(ready['preview_id'])
        with self.assertRaises(ToolFailure):
            self._preview('add_update', post_id='FULL', entry=addition)

    def test_projection_ignores_unrelated_pending_and_rejected_updates(self) -> None:
        """Only approved entries and the specific proposed update affect the projected status."""
        self.fixture.add_post('MIXED', [entry(), resolved_entry(), resolved_entry(T3)])
        _, updates, _ = self.fixture.posts[PAGE]['MIXED']
        updates[1]['reviewed_status'] = 'not_reviewed'
        updates[2]['reviewed_status'] = 'rejected'

        for action, inputs in (
            ('edit_title', {'title': 'Renamed incident'}),
            ('delete_update', {'update_id': 'MIXED-2'}),
            ('edit_update', {'update_id': 'MIXED-2', 'changes': {'message': updates[1]['message']}}),
        ):
            with self.subTest(action=action):
                result = self._preview(action, post_id='MIXED', **inputs)['results'][0]
                state = result['proposal']['current_state_change']
                self.assertFalse(state['changed'])
                self.assertEqual(state['after_if_approved']['status_id'], 'DETECTED')

        for action, inputs in (
            ('add_update', {'entry': entry(T1, status='INVESTIGATING')}),
            ('edit_update', {'update_id': 'MIXED-2', 'changes': {'status_id': 'INVESTIGATING'}}),
        ):
            with self.subTest(action=action):
                result = self._preview(action, post_id='MIXED', **inputs)['results'][0]
                state = result['proposal']['current_state_change']
                self.assertTrue(state['changed'])
                self.assertEqual(state['before_approved']['status_id'], 'DETECTED')
                self.assertEqual(state['after_if_approved']['status_id'], 'INVESTIGATING')

    def test_preview_compares_pending_and_existing_posts(self) -> None:
        """Detect duplicates and linked conflicts across pages, including pending approval."""
        self.fixture.add_post('OTHER-POST', [entry(), resolved_entry()], page='OTHER')
        self.fixture.add_post('FIRST', [entry(), resolved_entry()], review='not_reviewed', title='Other topic')
        self.fixture.add_post('MATCH', [entry('2025-01-01T12:00:00Z'), resolved_entry()], review='not_reviewed')
        already = self._create()['results'][0]
        self.assertEqual(already['status'], 'already_present')
        self.assertEqual([candidate['post_id'] for candidate in already['candidates']], ['MATCH'])
        self.assertNotIn('preview_id', already)
        self.fixture.links_in_post_details_only = True
        self.fixture.add_post('RENAMED', [entry(), resolved_entry()], title='Renamed post', source_id=INCIDENT)
        conflict = self._create(source_id=INCIDENT)['results'][0]
        self.assertEqual(conflict['status'], 'conflict')
        self.assertEqual({candidate['post_id'] for candidate in conflict['candidates']}, {'MATCH', 'RENAMED'})
        self.assertNotIn('preview_id', conflict)
        self.fixture.incomplete_posts = True
        with self.assertRaises(ToolFailure):
            self._create(title='New incident')

    def test_preview_store_lifetime_and_isolation(self) -> None:
        """Exclude evicted, expired and consumed proposals and detach all stored values."""
        clock = [0.0]
        store = PreviewStore(capacity=2, clock=lambda: clock[0])
        first = store.save({'after': {'title': 'First'}})
        data = {'after': {'title': 'Second'}}
        second = store.save(data)
        data['after']['title'] = 'changed'
        stored = store.get(second)
        self.assertEqual(stored['after']['title'], 'Second')
        stored['after']['title'] = 'changed again'
        self.assertEqual(store.get(second)['after']['title'], 'Second')
        third = store.save({'after': {'title': 'Third'}})
        with self.assertRaises(ToolFailure):
            store.get(first)
        store.consume(second)
        with self.assertRaises(ToolFailure):
            store.consume(second)
        clock[0] = 899.9
        self.assertEqual(store.get(third)['after']['title'], 'Third')
        clock[0] = 900
        with self.assertRaises(ToolFailure):
            store.get(third)
