# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Exercise discoverable PagerDuty actions end to end over synthetic REST responses."""

import asyncio
import json
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import httpx
from fastmcp import Client
from fastmcp.exceptions import ToolError
from tool_guard import ToolFailure

from olib.py.django.test.cases import OTestCase
from tests.django_setup import configure_django

configure_django()

from app.client import PagerDutyClient  # noqa: E402
from app.operations import dispatch  # noqa: E402
from app.server import mcp  # noqa: E402

_A = '2026-01-01T01:00:00Z'
_B = '2026-01-01T02:00:00Z'
_WINDOW = {'since': _A, 'until': _B}
_INCIDENT = {'incident_id': 'INC'}
_SCHEDULE = {'schedule_id': 'SCH'}
_ROTATION = {**_SCHEDULE, 'rotation_id': 'ROT'}
_EVENT = {**_ROTATION, 'event_id': 'EVE'}
_OVERRIDE = {**_SCHEDULE, 'override_id': 'OVR'}
_SHIFT = {**_SCHEDULE, 'custom_shift_id': 'SHI'}
_TEAM = {'team_id': 'TEA'}
_MEMBER = {**_TEAM, 'user_id': 'USR'}
_ORCHESTRATION = {'orchestration_id': 'ORC'}
_GROUPING = {'setting_id': 'SET'}
_PAGE = {'page_id': 'PAG'}
_POST = {**_PAGE, 'post_id': 'POS'}
_USER = {'id': 'USR', 'type': 'user_reference'}
_POLICY = {'id': 'POL', 'type': 'escalation_policy_reference'}
_OVERRIDE_V2 = {'start': _A, 'end': _B, 'user': _USER}
_SHIFT_MEMBER = {'type': 'user_member', 'user_id': 'USR'}
_OVERRIDE_V3 = {
    'type': 'override_shift',
    'rotation_id': 'ROT',
    'start_time': _A,
    'end_time': _B,
    'overridden_member': {'type': 'empty_member'},
    'overriding_member': _SHIFT_MEMBER,
}
_CUSTOM_SHIFT = {
    'type': 'custom_shift',
    'start_time': _A,
    'end_time': _B,
    'assignments': [{'type': 'shift_assignment', 'member': _SHIFT_MEMBER}],
}
_ROTATION_EVENT = {
    'name': 'On-call',
    'start_time': {'date_time': _A, 'time_zone': 'UTC'},
    'end_time': {'date_time': _B, 'time_zone': 'UTC'},
    'effective_since': _A,
    'recurrence': ['RRULE:FREQ=DAILY'],
    'assignment_strategy': {'type': 'rotating_member_assignment_strategy', 'members': [_SHIFT_MEMBER]},
}
_RULE = {
    'label': 'Route queue events',
    'conditions': [{'expression': "event.summary matches 'queue'"}],
    'actions': {'route_to': 'SVC'},
}
_ROUTER = {'sets': [{'id': 'start', 'rules': [_RULE]}], 'catch_all': {'actions': {'route_to': 'unrouted'}}}
_LIVE = {'message': 'An issue is being investigated.', 'status_id': 'STA', 'severity_id': 'SEV'}
_WIRE_UPDATE = {
    'type': 'status_page_post_update',
    'message': _LIVE['message'],
    'status': {'id': 'STA', 'type': 'status_page_status'},
    'severity': {'id': 'SEV', 'type': 'status_page_severity'},
    'impacted_services': [],
    'update_frequency_ms': None,
    'notify_subscribers': False,
}
_GROUPS = {
    'browse_incidents',
    'manage_incidents',
    'browse_services',
    'manage_services',
    'browse_schedules',
    'manage_schedules',
    'browse_teams',
    'manage_teams',
    'browse_event_orchestrations',
    'manage_event_orchestrations',
    'browse_alert_grouping',
    'manage_alert_grouping',
    'browse_status_pages',
    'manage_status_pages',
    'browse_escalation_policies',
    'browse_users',
    'browse_change_events',
    'browse_activity',
    'preview_status_page_history',
    'apply_status_page_history',
}


@dataclass(frozen=True)
class Case:
    """A tool call and independently specified REST expectation."""

    tool: str
    action: str
    method: str
    path: str
    inputs: dict[str, Any] = field(default_factory=dict)
    query: tuple[tuple[str, str], ...] = ()
    body: dict[str, Any] | None = None
    actor: bool = False
    before: tuple[tuple[str, dict[str, Any]], ...] = ()


def _cases() -> Iterator[Case]:
    """Cover every hosted action and choose both REST versions where they overlap."""
    yield Case(
        'browse_incidents',
        'list',
        'GET',
        '/incidents',
        {
            'filters': {
                'service_ids': ['SVC', 'SV2'],
                'statuses': ['resolved'],
                'limit': 2,
                'sort_by': ['created_at:desc', 'urgency'],
            }
        },
        (
            ('service_ids[]', 'SVC'),
            ('service_ids[]', 'SV2'),
            ('statuses[]', 'resolved'),
            ('limit', '2'),
            ('sort_by', 'created_at:desc,urgency'),
        ),
    )
    for action, suffix, extra in (
        ('get', '', {}),
        ('list_alerts', '/alerts', {}),
        ('get_alert', '/alerts/ALT', {'alert_id': 'ALT'}),
        ('list_notes', '/notes', {}),
        ('list_change_events', '/related_change_events', {}),
        ('context', '/related_incidents', {'context': 'related'}),
        ('context', '/past_incidents', {'context': 'past'}),
        ('context', '/outlier_incident', {'context': 'outlier'}),
    ):
        yield Case('browse_incidents', action, 'GET', f'/incidents/INC{suffix}', {**_INCIDENT, **extra})
    yield Case('browse_incidents', 'list_workflows', 'GET', '/incident_workflows')
    yield Case('browse_incidents', 'get_workflow', 'GET', '/incident_workflows/WFL', {'workflow_id': 'WFL'})
    incident = {'type': 'incident', 'title': 'Service latency', 'service': {'id': 'SVC', 'type': 'service_reference'}}
    yield Case(
        'manage_incidents', 'create', 'POST', '/incidents', {'body': incident}, body={'incident': incident}, actor=True
    )
    for status in ('acknowledged', 'resolved', 'triggered'):
        updated = {
            'type': 'incident_reference',
            'status': status,
            'assignments': [{'assignee': _USER}],
            'priority': 'P1',
            'service': {'id': 'NEWSVC', 'type': 'service_reference'},
        }
        yield Case(
            'manage_incidents',
            'update',
            'PUT',
            '/incidents/INC',
            {**_INCIDENT, 'body': updated},
            body={'incident': updated},
            actor=True,
        )
    batch = {'incidents': [{'id': 'INC', 'type': 'incident_reference', 'status': 'resolved', 'priority': 'P2'}]}
    yield Case('manage_incidents', 'update', 'PUT', '/incidents', {'body': batch}, body=batch, actor=True)
    note = {'content': 'Investigating latency'}
    yield Case(
        'manage_incidents',
        'add_note',
        'POST',
        '/incidents/INC/notes',
        {**_INCIDENT, 'body': note},
        body={'note': note},
        actor=True,
    )
    responders = {
        'requester_id': 'USR',
        'message': 'Please investigate',
        'responder_request_targets': [{'responder_request_target': _USER}],
    }
    yield Case(
        'manage_incidents',
        'add_responders',
        'POST',
        '/incidents/INC/responder_requests',
        {**_INCIDENT, 'body': responders},
        body=responders,
    )
    yield Case(
        'manage_incidents',
        'start_workflow',
        'POST',
        '/incident_workflows/WFL/instances',
        {**_INCIDENT, 'workflow_id': 'WFL'},
        body={'incident_workflow_instance': {'incident': {'id': 'INC', 'type': 'incident_reference'}}},
    )

    for body, version, prefix in (
        ({'type': 'schedule', 'name': 'Weekdays', 'time_zone': 'UTC'}, 'v2', ''),
        ({'name': 'Weekdays', 'time_zone': 'UTC'}, 'v3', '/v3'),
    ):
        versioned = {'version': version}
        yield Case('browse_schedules', 'list', 'GET', f'{prefix}/schedules', versioned)
        yield Case('browse_schedules', 'get', 'GET', f'{prefix}/schedules/SCH', {**_SCHEDULE, **versioned})
        yield Case(
            'manage_schedules',
            'create',
            'POST',
            f'{prefix}/schedules',
            {**versioned, 'body': body},
            body={'schedule': body},
        )
        yield Case(
            'manage_schedules',
            'update',
            'PUT',
            f'{prefix}/schedules/SCH',
            {**_SCHEDULE, **versioned, 'body': body},
            body={'schedule': body},
        )
        yield Case(
            'browse_schedules',
            'list_overrides',
            'GET',
            f'{prefix}/schedules/SCH/overrides',
            {**_SCHEDULE, **versioned, 'filters': _WINDOW},
            tuple(_WINDOW.items()),
        )
        yield Case(
            'manage_schedules',
            'delete_override',
            'DELETE',
            f'{prefix}/schedules/SCH/overrides/OVR',
            {**_OVERRIDE, **versioned},
        )

    yield Case('browse_schedules', 'list_users', 'GET', '/schedules/SCH/users', _SCHEDULE)
    yield Case(
        'browse_schedules',
        'list_oncalls',
        'GET',
        '/oncalls',
        {'filters': {'schedule_ids': ['SCH'], 'earliest': True}},
        (('schedule_ids[]', 'SCH'), ('earliest', 'true')),
    )
    for action, suffix, inputs in (
        ('list_rotations', '/rotations', _SCHEDULE),
        ('get_rotation', '/rotations/ROT', _ROTATION),
        ('list_rotation_events', '/rotations/ROT/events', _ROTATION),
        ('get_rotation_event', '/rotations/ROT/events/EVE', _EVENT),
        ('get_custom_shift', '/custom_shifts/SHI', _SHIFT),
        ('get_override', '/overrides/OVR', _OVERRIDE),
    ):
        yield Case('browse_schedules', action, 'GET', '/v3/schedules/SCH' + suffix, inputs)
    yield Case(
        'browse_schedules',
        'list_custom_shifts',
        'GET',
        '/v3/schedules/SCH/custom_shifts',
        {**_SCHEDULE, 'filters': _WINDOW},
        tuple(_WINDOW.items()),
    )
    for action, suffix, inputs in (
        ('delete_schedule_v3', '', _SCHEDULE),
        ('delete_rotation', '/rotations/ROT', _ROTATION),
        ('delete_rotation_event', '/rotations/ROT/events/EVE', _EVENT),
        ('delete_custom_shift', '/custom_shifts/SHI', _SHIFT),
    ):
        yield Case('manage_schedules', action, 'DELETE', '/v3/schedules/SCH' + suffix, inputs)
    yield Case('manage_schedules', 'create_rotation', 'POST', '/v3/schedules/SCH/rotations', _SCHEDULE, body={})
    for action, method, suffix, ids, body, wire in (
        (
            'create_rotation_event',
            'POST',
            '/rotations/ROT/events',
            _ROTATION,
            _ROTATION_EVENT,
            {'event': _ROTATION_EVENT},
        ),
        (
            'update_rotation_event',
            'PUT',
            '/rotations/ROT/events/EVE',
            _EVENT,
            _ROTATION_EVENT,
            {'event': _ROTATION_EVENT},
        ),
        (
            'create_custom_shifts',
            'POST',
            '/custom_shifts',
            _SCHEDULE,
            {'custom_shifts': [_CUSTOM_SHIFT]},
            {'custom_shifts': [_CUSTOM_SHIFT]},
        ),
        ('update_custom_shift', 'PUT', '/custom_shifts/SHI', _SHIFT, _CUSTOM_SHIFT, {'custom_shift': _CUSTOM_SHIFT}),
        (
            'create_overrides',
            'POST',
            '/overrides',
            _SCHEDULE,
            {'overrides': [_OVERRIDE_V3]},
            {'overrides': [_OVERRIDE_V3]},
        ),
        (
            'update_override',
            'PUT',
            '/overrides/OVR',
            _OVERRIDE,
            (v3_edit := {key: val for key, val in _OVERRIDE_V3.items() if key != 'rotation_id'}),
            {'override': v3_edit},
        ),
    ):
        yield Case('manage_schedules', action, method, '/v3/schedules/SCH' + suffix, {**ids, 'body': body}, body=wire)
    custom_shift_override = {key: value for key, value in _OVERRIDE_V3.items() if key != 'rotation_id'}
    custom_shift_override['custom_shift_id'] = 'SHI'
    v3_batch = {'overrides': [custom_shift_override]}
    yield Case(
        'manage_schedules',
        'create_overrides',
        'POST',
        '/v3/schedules/SCH/overrides',
        {**_SCHEDULE, 'body': v3_batch},
        body=v3_batch,
    )
    legacy = {'overrides': [{**_OVERRIDE_V2, 'time_zone': 'UTC'}]}
    yield Case(
        'manage_schedules',
        'create_override',
        'POST',
        '/schedules/SCH/overrides',
        {**_SCHEDULE, 'body': legacy},
        body=legacy,
    )

    for group, path, id_key, resource_id in (
        ('services', '/services', 'service_id', 'SVC'),
        ('teams', '/teams', 'team_id', 'TEA'),
        ('event_orchestrations', '/event_orchestrations', 'orchestration_id', 'ORC'),
        ('alert_grouping', '/alert_grouping_settings', 'setting_id', 'SET'),
        ('escalation_policies', '/escalation_policies', 'policy_id', 'POL'),
        ('users', '/users', 'user_id', 'USR'),
        ('change_events', '/change_events', 'event_id', 'EVT'),
    ):
        yield Case(f'browse_{group}', 'list', 'GET', path)
        yield Case(f'browse_{group}', 'get', 'GET', f'{path}/{resource_id}', {id_key: resource_id})
    service = {'type': 'service', 'name': 'Example', 'escalation_policy': _POLICY}
    team = {'type': 'team', 'name': 'Operations'}
    grouping = {'type': 'time', 'config': {'timeout': 600}, 'services': [{'id': 'SVC', 'type': 'service_reference'}]}
    for group, path, resource_id, body, envelope in (
        ('services', '/services', {'service_id': 'SVC'}, service, 'service'),
        ('teams', '/teams', _TEAM, team, 'team'),
        ('alert_grouping', '/alert_grouping_settings', _GROUPING, grouping, 'alert_grouping_setting'),
    ):
        yield Case(f'manage_{group}', 'create', 'POST', path, {'body': body}, body={envelope: body})
        yield Case(
            f'manage_{group}',
            'update',
            'PUT',
            f'{path}/{next(iter(resource_id.values()))}',
            {**resource_id, 'body': body},
            body={envelope: body},
        )
    yield Case('manage_alert_grouping', 'delete', 'DELETE', '/alert_grouping_settings/SET', _GROUPING)
    yield Case('browse_teams', 'list_members', 'GET', '/teams/TEA/members', _TEAM)
    yield Case('manage_teams', 'delete', 'DELETE', '/teams/TEA', _TEAM)
    yield Case(
        'manage_teams',
        'add_member',
        'PUT',
        '/teams/TEA/users/USR',
        {**_MEMBER, 'body': {'role': 'observer'}},
        body={'role': 'observer'},
    )
    yield Case('manage_teams', 'remove_member', 'DELETE', '/teams/TEA/users/USR', _MEMBER)
    for action in ('global', 'router'):
        yield Case(
            'browse_event_orchestrations', f'get_{action}', 'GET', f'/event_orchestrations/ORC/{action}', _ORCHESTRATION
        )
    yield Case(
        'browse_event_orchestrations', 'get_service', 'GET', '/event_orchestrations/services/SVC', {'service_id': 'SVC'}
    )
    path = '/event_orchestrations/ORC/router'
    yield Case(
        'manage_event_orchestrations',
        'update_router',
        'PUT',
        path,
        {**_ORCHESTRATION, 'body': _ROUTER},
        body={'orchestration_path': _ROUTER},
    )
    yield Case(
        'manage_event_orchestrations',
        'append_router_rule',
        'PUT',
        path,
        {**_ORCHESTRATION, 'body': _RULE},
        body={'orchestration_path': _ROUTER},
        before=((path, {'orchestration_path': {**_ROUTER, 'sets': [{'id': 'start', 'rules': []}]}}),),
    )
    yield Case('browse_change_events', 'list_service', 'GET', '/services/SVC/change_events', {'service_id': 'SVC'})
    yield Case('browse_activity', 'list_log_entries', 'GET', '/log_entries')
    yield Case('browse_activity', 'get_log_entry', 'GET', '/log_entries/LOG', {'log_entry_id': 'LOG'})

    yield Case('browse_status_pages', 'list', 'GET', '/status_pages')
    for name in ('severities', 'impacts', 'statuses', 'services', 'posts'):
        yield Case('browse_status_pages', f'list_{name}', 'GET', f'/status_pages/PAG/{name}', _PAGE)
    yield Case('browse_status_pages', 'get_post', 'GET', '/status_pages/PAG/posts/POS', _POST)
    yield Case('browse_status_pages', 'list_post_updates', 'GET', '/status_pages/PAG/posts/POS/post_updates', _POST)
    yield Case(
        'browse_status_pages',
        'get_post_update',
        'GET',
        '/status_pages/PAG/posts/POS/post_updates/UPD',
        {**_POST, 'update_id': 'UPD'},
    )
    yield Case(
        'manage_status_pages',
        'create_post',
        'POST',
        '/status_pages/PAG/posts',
        {**_PAGE, 'body': {'title': 'Latency', 'post_type': 'incident', 'updates': [_LIVE]}},
        body={
            'post': {
                'type': 'status_page_post',
                'post_type': 'incident',
                'title': 'Latency',
                'starts_at': None,
                'ends_at': None,
                'status_page': {'id': 'PAG', 'type': 'status_page'},
                'updates': [_WIRE_UPDATE],
            }
        },
    )
    yield Case(
        'manage_status_pages',
        'create_post_update',
        'POST',
        '/status_pages/PAG/posts/POS/post_updates',
        {**_POST, 'body': _LIVE},
        body={'post_update': {**_WIRE_UPDATE, 'post': {'id': 'POS', 'type': 'status_page_post'}}},
    )


class TestPagerDutyOperations(OTestCase):
    """Verify the deployed tool schemas, input validation and route dispatch."""

    @asynccontextmanager
    async def _connect(self, handler):
        """Start the real MCP server with a synthetic HTTP transport for one connection."""
        client = PagerDutyClient('example-api-key', transport=httpx.MockTransport(handler))
        with patch('app.server.PagerDutyClient', return_value=client):
            async with Client(mcp) as connected:
                yield connected

    def test_mcp_group_discovery_and_contracts(self) -> None:
        """Call each discoverable action using representative schemas and inspect the request."""
        expected: list[Case] = []
        before: list[tuple[str, dict[str, Any]]] = []

        def handle(request: httpx.Request) -> httpx.Response:
            """Verify auth, endpoint and encoding, then return an unmistakable fixture result."""
            self.assertEqual(request.headers['Accept'], 'application/vnd.pagerduty+json;version=2')
            if request.url.path == '/users/me':
                self.assertEqual(request.method, 'GET')
                return httpx.Response(200, json={'user': {'email': 'fixture@example.test'}})
            if before:
                path, result = before.pop(0)
                self.assertEqual((request.method, request.url.path), ('GET', path))
                return httpx.Response(200, json=result)
            case = expected.pop(0)
            self.assertEqual((request.method, request.url.path), (case.method, case.path))
            self.assertCountEqual(request.url.params.multi_items(), case.query)
            self.assertEqual(json.loads(request.content) if request.content else None, case.body)
            self.assertEqual(request.headers.get('From'), 'fixture@example.test' if case.actor else None)
            return httpx.Response(200, json={'result': case.action})

        async def run() -> None:
            """Discover tools and submit the synthetic contract cases."""
            async with self._connect(handle) as connected:
                tools = {tool.name: tool for tool in await connected.list_tools()}
                self.assertEqual(set(tools), _GROUPS)
                for case in _cases():
                    with self.subTest(tool=case.tool, action=case.action, inputs=case.inputs):
                        values = tools[case.tool].inputSchema['properties']['action']['enum']
                        self.assertIn(case.action, values)
                        self.assertIn(case.action, tools[case.tool].description)
                        expected[:] = [case]
                        before[:] = case.before
                        result = await connected.call_tool(case.tool, {'action': case.action, **case.inputs})
                        self.assertEqual(result.data, {'result': case.action})
                        self.assertFalse(expected)
                        self.assertFalse(before)

        asyncio.run(run())

    def test_invalid_combinations_make_no_requests(self) -> None:
        """Reject invalid actions, paths, filter values, schedule versions and write bodies before HTTP."""
        sent: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            """Record any unexpected outbound request."""
            sent.append(request)
            return httpx.Response(200, json={})

        invalid = [
            ('browse_incidents', 'get', {'incident_id': 'INC/next'}),
            ('browse_incidents', 'get', {}),
            ('browse_incidents', 'list', {'incident_id': 'INC'}),
            ('browse_incidents', 'list', {'filters': {'status': 'resolved'}}),
            ('browse_incidents', 'list', {'filters': {'statuses': ['bogus']}}),
            ('browse_incidents', 'list', {'filters': {'offset': True}}),
            ('browse_incidents', 'context', _INCIDENT),
            ('browse_schedules', 'list', {}),
            ('browse_schedules', 'list_overrides', {**_SCHEDULE, 'version': 'v3', 'filters': {'since': _A}}),
            ('browse_schedules', 'list_custom_shifts', {**_SCHEDULE, 'filters': {'since': _B, 'until': _A}}),
            ('manage_incidents', 'create', {'body': {'title': 'Missing service'}}),
            ('manage_incidents', 'add_note', {**_INCIDENT, 'body': {'content': 'note', 'extra': 3}}),
            (
                'manage_incidents',
                'update',
                {
                    'body': {
                        'incidents': [
                            {
                                'id': 'INC',
                                'type': 'incident_reference',
                                'service': {'id': 'SVC', 'type': 'service_reference'},
                            }
                        ]
                    }
                },
            ),
            (
                'manage_schedules',
                'create_overrides',
                {
                    **_SCHEDULE,
                    'body': {
                        'overrides': [{key: value for key, value in _OVERRIDE_V3.items() if key != 'rotation_id'}]
                    },
                },
            ),
            (
                'manage_schedules',
                'create_overrides',
                {**_SCHEDULE, 'body': {'overrides': [{**_OVERRIDE_V3, 'custom_shift_id': 'SHI'}]}},
            ),
            ('manage_schedules', 'create_rotation_event', {**_ROTATION, 'body': {'name': 'Missing fields'}}),
        ]

        async def run() -> None:
            """Submit bad combinations through the actual typed handlers."""
            async with self._connect(handle) as connected:
                for tool, action, inputs in invalid:
                    with self.subTest(tool=tool, action=action, inputs=inputs):
                        result = await connected.call_tool(tool, {'action': action, **inputs})
                        self.assertEqual(result.data['error']['kind'], 'invalid')
                with self.assertRaises(ToolError):
                    await connected.call_tool('browse_incidents', {'action': 'unavailable'})

        asyncio.run(run())
        self.assertEqual(sent, [])

    def test_router_append_preserves_rules_and_catch_all(self) -> None:
        """Append to a unique target set while retaining identities and configuration of existing rules."""
        sent: list[httpx.Request] = []
        start = {'id': 'start', 'rules': [{**_RULE, 'id': 'EXISTING', 'disabled': True}]}
        other = {'id': 'another', 'rules': []}
        source = {
            'type': 'router',
            'self': 'https://untrusted.example.test',
            'sets': [start, other],
            'catch_all': {'actions': {'route_to': 'FALLBACK-SERVICE'}},
        }

        def handle(request: httpx.Request) -> httpx.Response:
            """Return a router with read-only fields and capture the replacement."""
            sent.append(request)
            if request.method == 'GET':
                return httpx.Response(200, json={'orchestration_path': source})
            return httpx.Response(200, json={'updated': True})

        client = PagerDutyClient('example-api-key', transport=httpx.MockTransport(handle))
        self.addCleanup(client.close)
        result = dispatch(client, 'manage_event_orchestrations', 'append_router_rule', **_ORCHESTRATION, body=_RULE)
        self.assertEqual(result, {'updated': True})
        self.assertEqual([request.method for request in sent], ['GET', 'PUT'])
        replacement = json.loads(sent[-1].content)['orchestration_path']
        self.assertEqual(
            replacement['sets'],
            [{'id': 'start', 'rules': [{**_RULE, 'id': 'EXISTING', 'disabled': True}, _RULE]}, other],
        )
        self.assertEqual(replacement['catch_all'], source['catch_all'])
        self.assertNotIn('self', replacement)

        sent.clear()
        dispatch(client, 'manage_event_orchestrations', 'update_router', **_ORCHESTRATION, body=replacement)
        self.assertEqual([request.method for request in sent], ['PUT'])
        self.assertEqual(json.loads(sent[-1].content)['orchestration_path']['catch_all'], source['catch_all'])

        sent.clear()
        with self.assertRaises(ToolFailure):
            dispatch(
                client,
                'manage_event_orchestrations',
                'append_router_rule',
                **_ORCHESTRATION,
                body=_RULE,
                set_id='missing',
            )
        self.assertEqual([request.method for request in sent], ['GET'])

    def test_batch_and_browse_results_survive_dispatch(self) -> None:
        """Return every batch result and preserve continuation metadata for the caller."""
        items = [{'status': 201, 'id': 'NEW'}, {'status': 422, 'message': 'Fixture conflict'}]
        page = {'schedules': [{'id': 'SCH'}], 'offset': 0, 'limit': 1, 'more': True}

        def handle(request: httpx.Request) -> httpx.Response:
            """Reply with either mixed per-item results or a paged resource."""
            return httpx.Response(201, json=items) if request.method == 'POST' else httpx.Response(200, json=page)

        async def run() -> None:
            """Check the wrapper leaves top-level response data intact."""
            async with self._connect(handle) as connected:
                result = await connected.call_tool(
                    'manage_schedules',
                    {'action': 'create_custom_shifts', **_SCHEDULE, 'body': {'custom_shifts': [_CUSTOM_SHIFT]}},
                )
                self.assertEqual(result.data, {'results': items})
                result = await connected.call_tool('browse_schedules', {'action': 'list', 'version': 'v3'})
                self.assertEqual(result.data, page)

        asyncio.run(run())
