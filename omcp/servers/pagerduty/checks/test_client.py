# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Check PagerDuty's wire contract against a mock HTTP transport."""

import asyncio
from typing import Any
from unittest.mock import patch

import httpx
from fastmcp import Client
from fastmcp.exceptions import ToolError
from tool_guard import ToolFailure

from olib.py.django.test.cases import OTestCase
from tests.django_setup import configure_django

configure_django()

from app.client import PagerDutyClient, iter_records  # noqa: E402
from app.server import mcp, run_pagerduty_tool  # noqa: E402

_FIXTURE_KEY = 'fixture-token-keep-private'


class TestPagerDutyClient(OTestCase):
    """Verify transport, paging and error semantics without a PagerDuty account."""

    def test_client_hosts_actor_and_pages(self) -> None:
        """Resolve the current user once, preserve repeated keys and follow continuation metadata."""
        seen: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            """Serve identity plus three shapes of successful mutation responses."""
            seen.append(request)
            self.assertEqual(request.headers['Authorization'], f'Token token={_FIXTURE_KEY}')
            self.assertEqual(request.headers['Accept'], 'application/vnd.pagerduty+json;version=2')
            self.assertEqual(request.headers['Content-Type'], 'application/json')
            if request.url.path == '/users/me':
                return httpx.Response(200, json={'user': {'email': 'fixture@example.test'}})
            self.assertEqual(request.headers['From'], 'fixture@example.test')
            self.assertEqual(request.url.params.get_list('include[]'), ['one', 'two'])
            if request.method == 'DELETE':
                return httpx.Response(204)
            return httpx.Response(200, json=[{'id': 'UPDATE'}])

        for region, host in (('us', 'api.pagerduty.com'), ('eu', 'api.eu.pagerduty.com')):
            with self.subTest(region=region):
                seen.clear()
                client = PagerDutyClient(_FIXTURE_KEY, region, transport=httpx.MockTransport(handle))
                self.addCleanup(client.close)
                for method, expected in (('PUT', {'results': [{'id': 'UPDATE'}]}), ('DELETE', {'status': 204})):
                    result = client.request(
                        method,
                        '/incidents/{incident_id}',
                        action='update',
                        ids={'incident_id': 'P1'},
                        actor=True,
                        params=[('include[]', 'one'), ('include[]', 'two')],
                    )
                    self.assertEqual(result, expected)
                self.assertEqual([request.url.host for request in seen], [host] * 3)
                self.assertEqual(
                    [request.url.path for request in seen], ['/users/me', '/incidents/P1', '/incidents/P1']
                )
                client.close()
                self.assertTrue(client._http.is_closed)

        for metadata in (
            [{'offset': 0, 'limit': 1, 'more': True}, {'offset': 1, 'limit': 1, 'more': False}],
            [{'next_cursor': 'next-token'}, {'next_cursor': None}],
        ):
            continuations: list[dict[str, Any]] = []

            def fetch(continuation: dict[str, Any]) -> dict[str, Any]:
                """Return two pages with a URL that must never be used for pagination."""
                index = len(continuations)
                continuations.append(continuation)
                return {
                    'rows': [{'id': str(index)}],
                    'next': 'https://untrusted.example.test',
                    **metadata[index],
                }

            self.assertEqual(list(iter_records(fetch, 'rows')), [{'id': '0'}, {'id': '1'}])
            self.assertEqual(continuations[0], {})
            self.assertEqual(continuations[1], {'offset': 1} if 'offset' in metadata[0] else {'cursor': 'next-token'})

    def test_client_rejects_unsafe_targets_and_incomplete_pages(self) -> None:
        """Reject caller-controlled URL fragments, redirects and incomplete pages."""
        seen: list[str] = []

        def redirect(request: httpx.Request) -> httpx.Response:
            """Offer a credential-stealing off-host redirect."""
            seen.append(request.url.host)
            return httpx.Response(307, headers={'location': 'https://untrusted.example.test'})

        client = PagerDutyClient(_FIXTURE_KEY, transport=httpx.MockTransport(redirect))
        self.addCleanup(client.close)
        for unsafe in ('', '.', '..', 'one/two', 'A?B', 'A#B', '%2f', 'https://example.test', 'A\\B', 'A\nB'):
            with self.subTest(unsafe=unsafe):
                with self.assertRaises(ToolFailure):
                    client.request('GET', '/incidents/{id}', action='get', ids={'id': unsafe})
        with self.assertRaises(ToolFailure):
            client.request('GET', '//untrusted.example.test', action='get', ids={})
        with self.assertRaises(ToolFailure):
            client.request('GET', '/users/me', action='get', ids={}, headers={'Authorization': 'spoofed'})
        self.assertEqual(seen, [])
        with self.assertRaises(ToolFailure):
            client.request('GET', '/users/me', action='get', ids={})
        self.assertEqual(seen, ['api.pagerduty.com'])

        for page in (
            {},
            {'rows': []},
            {'rows': [{'id': 'A'}], 'more': True, 'offset': 0, 'limit': 0},
            {'rows': [{'id': 'A'}], 'more': True, 'offset': 0, 'limit': 1},
            {'rows': [{'id': 'A'}], 'next_cursor': 'same'},
            {'rows': [], 'next_cursor': 'more'},
            {'rows': [None], 'more': False},
        ):
            with self.subTest(page=page):
                with self.assertRaises(ToolFailure):
                    list(iter_records(lambda _continuation: page, 'rows'))
        self.assertEqual(list(iter_records(lambda _: {'rows': [], 'more': False}, 'rows')), [])

    def test_offset_paging_remembers_the_expected_record_count(self) -> None:
        """Reject an early end even when the final page omits the total."""
        pages = [
            {'rows': [{'id': 'FIRST'}], 'offset': 0, 'limit': 1, 'more': True, 'total': 2},
            {'rows': [], 'offset': 1, 'limit': 1, 'more': False},
        ]

        def fetch(continuation: dict[str, Any]) -> dict[str, Any]:
            """Supply two offset pages with only one of the two promised records."""
            return pages[continuation.get('offset', 0)]

        with self.assertRaises(ToolFailure):
            list(iter_records(fetch, 'rows'))
        pages[1]['rows'] = [{'id': 'SECOND'}]
        self.assertEqual(list(iter_records(fetch, 'rows')), [{'id': 'FIRST'}, {'id': 'SECOND'}])

    def test_client_failures_are_sanitized_and_never_replayed(self) -> None:
        """Expose typed failure details while keeping upstream text and tool arguments private."""
        private = 'internal-confidential-body'
        cases = [
            (httpx.Response(code, json={'error': {'code': 2001, 'message': private}}), kind, 'GET')
            for code, kind in (
                (401, 'unauthorized'),
                (403, 'forbidden'),
                (404, 'missing'),
                (422, 'invalid'),
                (503, 'service'),
            )
        ]
        cases += [
            (httpx.Response(429, headers={'ratelimit-reset': '17'}), 'throttled', 'GET'),
            (httpx.Response(200, text=private), 'malformed', 'GET'),
            (httpx.Response(200, text=private), 'uncertain_mutation', 'POST'),
            (httpx.Response(503, text=private), 'uncertain_mutation', 'POST'),
            (httpx.ReadTimeout(private), 'transport', 'GET'),
            (httpx.ReadTimeout(private), 'uncertain_mutation', 'POST'),
        ]
        for response, kind, method in cases:
            with self.subTest(kind=kind):
                seen: list[httpx.Request] = []

                def handle(request: httpx.Request) -> httpx.Response:
                    """Return or raise one synthetic upstream outcome."""
                    seen.append(request)
                    if isinstance(response, Exception):
                        raise response
                    return response

                client = PagerDutyClient(_FIXTURE_KEY, transport=httpx.MockTransport(handle))
                self.addCleanup(client.close)
                with self.assertLogs('call_log', level='INFO') as logs:
                    result = run_pagerduty_tool(
                        client.request, method, '/incidents/{id}', action='update', ids={'id': 'P1'}, tool='fixture'
                    )
                self.assertEqual(len(seen), 1)
                failure = result['error']
                self.assertEqual(failure['kind'], kind)
                self.assertEqual(failure['action'], 'update')
                self.assertEqual(failure['ids'], {'id': 'P1'})
                if isinstance(response, httpx.Response):
                    self.assertEqual(failure['http_status'], response.status_code)
                if kind == 'invalid':
                    self.assertEqual(failure['service_code'], 2001)
                if kind == 'throttled':
                    self.assertEqual(failure['retry_after_seconds'], 17)
                for value in (private, _FIXTURE_KEY):
                    self.assertNotIn(value, f'{result!r} {logs.output!r}')

        def unexpected() -> None:
            """Simulate an exception that contains sensitive details."""
            raise ValueError(private)

        with self.assertLogs('call_log', level='INFO') as logs:
            result = run_pagerduty_tool(unexpected, tool='fixture')
        self.assertEqual(result['error']['kind'], 'internal')
        self.assertNotIn(private, f'{result!r} {logs.output!r}')

    def test_invalid_typed_mcp_call_hides_rejected_value(self) -> None:
        """Keep argument-validation diagnostics free of the submitted private value."""
        private = 'unpublishable-incident-details'

        @mcp.tool
        def fixture_typed(count: int) -> int:
            """Declare a typed tool to exercise framework validation before dispatch."""
            return count

        self.addCleanup(mcp.local_provider.remove_tool, 'fixture_typed')

        async def connect() -> str:
            """Send an invalid argument through the MCP boundary."""
            async with Client(mcp) as connected:
                with self.assertRaises(ToolError) as failure:
                    await connected.call_tool('fixture_typed', {'count': private})
                return str(failure.exception)

        with (
            patch.dict('os.environ', PAGERDUTY_USER_API_KEY=_FIXTURE_KEY),
            self.assertLogs('fastmcp.server.server', level='WARNING') as logs,
        ):
            failure_text = asyncio.run(connect())
        self.assertNotIn(private, repr(logs.output))
        self.assertNotIn(private, failure_text)

    def test_server_lifespan_closes_the_client(self) -> None:
        """Boot FastMCP with a fake token and close its shared client on shutdown."""
        closed: list[PagerDutyClient] = []
        original_close = PagerDutyClient.close

        def record_close(client: PagerDutyClient) -> None:
            """Record the actual client closed during server shutdown."""
            original_close(client)
            closed.append(client)

        async def connect() -> None:
            """Open and close an in-process MCP connection."""
            async with Client(mcp) as connected:
                await connected.ping()

        with (
            patch.dict('os.environ', PAGERDUTY_USER_API_KEY=_FIXTURE_KEY, PAGERDUTY_REGION='eu'),
            patch.object(PagerDutyClient, 'close', record_close),
        ):
            asyncio.run(connect())
        self.assertEqual(len(closed), 1)
        self.assertTrue(closed[0]._http.is_closed)
