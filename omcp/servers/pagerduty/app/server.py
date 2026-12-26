# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Serve PagerDuty tools over omcp's stateless HTTP transport."""

import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ValidationError
from fastmcp.server.dependencies import get_context
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from http_run import run_http
from mcp.types import CallToolRequestParams
from pydantic import Field, StrictBool
from pydantic import ValidationError as PydanticValidationError
from tool_guard import ToolFailure, run_tool

from .apply import PageApplyLocks, apply_history
from .client import PagerDutyClient
from .operations import (
    Filters,
    JsonObject,
    ResourceId,
    Timestamp,
    describe_group,
    dispatch,
)
from .pages import MAX_POST_UPDATES
from .preview import PreviewStore, preview_history
from .reconstruct import MAX_SOURCES, ReconstructionChoices
from .timeline import HistoryEntry, HistoryEntryPatch, PublicTitle

# Keep the exception tuple separate so host formatting preserves Python 3.12 syntax.
_VALIDATION_FAILURES = (ValidationError, PydanticValidationError)


class _SafeValidationMiddleware(Middleware):
    """Keep FastMCP's pre-dispatch validation failures free of argument values."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        """Replace raw framework validation details before they reach the MCP client."""
        try:
            return await call_next(context)
        except _VALIDATION_FAILURES:
            raise ValidationError('Invalid PagerDuty tool arguments. Check the tool input schema.') from None


def _redact_framework_diagnostics(record: logging.LogRecord) -> bool:
    """Strip validation payloads and tracebacks from FastMCP 3.4.4 server logs."""
    if isinstance(record.msg, str) and record.msg.startswith('Invalid arguments for tool '):
        record.msg = 'Invalid arguments for PagerDuty tool'
        record.args = ()
    record.exc_info = None
    record.exc_text = None
    return True


@asynccontextmanager
async def _lifespan(_server: FastMCP) -> AsyncIterator[dict[str, Any]]:
    """Create one client shared by all calls and close it on server shutdown."""
    client = PagerDutyClient(os.environ.get('PAGERDUTY_USER_API_KEY', ''), os.environ.get('PAGERDUTY_REGION', 'us'))
    # FastMCP logs the validation failure before middleware handles it.
    framework_logger = logging.getLogger('fastmcp.server.server')
    framework_logger.addFilter(_redact_framework_diagnostics)
    try:
        yield {'client': client, 'history_store': PreviewStore(), 'history_locks': PageApplyLocks()}
    finally:
        framework_logger.removeFilter(_redact_framework_diagnostics)
        client.close()


mcp = FastMCP('pagerduty', lifespan=_lifespan, mask_error_details=True, middleware=[_SafeValidationMiddleware()])


def get_pagerduty_client() -> PagerDutyClient:
    """Return the client owned by the active FastMCP server lifespan."""
    return get_context().lifespan_context['client']


def run_pagerduty_tool(fn: Callable[..., Any], *args: Any, tool: str, **kwargs: Any) -> Any:
    """Log a named tool invocation and return sanitized failures without replaying calls."""

    def guarded() -> Any:
        """Convert unexpected failures before the shared guard can log their text."""
        try:
            return fn(*args, **kwargs)
        except ToolFailure:
            raise
        except Exception:  # noqa: BLE001
            raise ToolFailure({'error': {'kind': 'internal', 'message': 'PagerDuty tool failed.'}}) from None

    try:
        return run_tool(guarded, tool=tool, retries=0)
    except ToolFailure as exc:
        return exc.payload


def _dispatch_tool(tool: str, action: str, **inputs: Any) -> dict[str, Any]:
    """Invoke one typed PagerDuty tool through the shared tool guard."""

    def call() -> dict[str, Any]:
        """Resolve the active server's client before executing the action."""
        return dispatch(get_pagerduty_client(), tool, action, **inputs)

    return run_pagerduty_tool(call, tool=tool)


@mcp.tool(
    description=describe_group(
        'browse_incidents',
        'Browse PagerDuty incidents, alerts, notes, related events and workflows.',
        '{"action":"list","filters":{"statuses":["resolved"],"limit":10}}',
    )
)
def browse_incidents(
    action: Literal[
        'list',
        'get',
        'list_alerts',
        'get_alert',
        'list_notes',
        'context',
        'list_change_events',
        'list_workflows',
        'get_workflow',
    ],
    incident_id: str | None = None,
    alert_id: str | None = None,
    workflow_id: str | None = None,
    context: Literal['related', 'past', 'outlier'] | None = None,
    filters: Filters | None = None,
) -> dict[str, Any]:
    """Browse PagerDuty incidents, alerts, notes, related events and workflows."""
    return _dispatch_tool('browse_incidents', **locals())


@mcp.tool(
    description=describe_group(
        'manage_incidents',
        'Create and update incidents, write notes, request responders or run workflows.',
        '{"action":"update","incident_id":"INC","body":{"type":"incident_reference","status":"acknowledged"}}',
    )
)
def manage_incidents(
    action: Literal['create', 'update', 'add_note', 'add_responders', 'start_workflow'],
    incident_id: str | None = None,
    workflow_id: str | None = None,
    instance_id: str | None = None,
    filters: Filters | None = None,
    body: JsonObject | None = None,
) -> dict[str, Any]:
    """Create and update incidents, write notes, request responders or run workflows."""
    return _dispatch_tool('manage_incidents', **locals())


@mcp.tool(
    description=describe_group(
        'browse_services',
        'Browse PagerDuty technical services.',
        '{"action":"get","service_id":"SVC","filters":{"include":["teams"]}}',
    )
)
def browse_services(
    action: Literal['list', 'get'],
    service_id: str | None = None,
    filters: Filters | None = None,
) -> dict[str, Any]:
    """Browse PagerDuty technical services."""
    return _dispatch_tool('browse_services', **locals())


@mcp.tool(
    description=describe_group(
        'manage_services',
        'Create or update PagerDuty technical services.',
        '{"action":"create","body":{"type":"service","name":"Payments","escalation_policy":{"id":"POL","type":"escalation_policy_reference"}}}',
    )
)
def manage_services(
    action: Literal['create', 'update'],
    service_id: str | None = None,
    body: JsonObject | None = None,
) -> dict[str, Any]:
    """Create or update PagerDuty technical services."""
    return _dispatch_tool('manage_services', **locals())


@mcp.tool(
    description=describe_group(
        'browse_schedules',
        'Browse legacy and v3 schedules, on-calls, rotations, shifts and overrides.',
        '{"action":"list","version":"v3","filters":{"limit":25}}',
    )
)
def browse_schedules(
    action: Literal[
        'list',
        'get',
        'list_users',
        'list_oncalls',
        'list_rotations',
        'get_rotation',
        'list_rotation_events',
        'get_rotation_event',
        'list_custom_shifts',
        'get_custom_shift',
        'list_overrides',
        'get_override',
    ],
    version: Literal['v2', 'v3'] | None = None,
    schedule_id: str | None = None,
    rotation_id: str | None = None,
    event_id: str | None = None,
    custom_shift_id: str | None = None,
    override_id: str | None = None,
    filters: Filters | None = None,
) -> dict[str, Any]:
    """Browse legacy and v3 schedules, on-calls, rotations, shifts and overrides."""
    return _dispatch_tool('browse_schedules', **locals())


@mcp.tool(
    description=describe_group(
        'manage_schedules',
        'Create and update schedules or change members, rotations, shifts and overrides.',
        '{"action":"create","version":"v3","body":{"name":"Primary on-call","time_zone":"UTC"}}',
    )
)
def manage_schedules(
    action: Literal[
        'create',
        'update',
        'delete_schedule_v3',
        'create_rotation',
        'delete_rotation',
        'create_rotation_event',
        'update_rotation_event',
        'delete_rotation_event',
        'create_custom_shifts',
        'update_custom_shift',
        'delete_custom_shift',
        'create_overrides',
        'update_override',
        'delete_override',
        'create_override',
    ],
    version: Literal['v2', 'v3'] | None = None,
    schedule_id: str | None = None,
    rotation_id: str | None = None,
    event_id: str | None = None,
    custom_shift_id: str | None = None,
    override_id: str | None = None,
    filters: Filters | None = None,
    body: JsonObject | None = None,
) -> dict[str, Any]:
    """Create and update schedules or change members, rotations, shifts and overrides."""
    return _dispatch_tool('manage_schedules', **locals())


@mcp.tool(
    description=describe_group(
        'browse_teams',
        'Browse teams and team memberships.',
        '{"action":"list_members","team_id":"TEA","filters":{"include":["users"]}}',
    )
)
def browse_teams(
    action: Literal['list', 'get', 'list_members'],
    team_id: str | None = None,
    filters: Filters | None = None,
) -> dict[str, Any]:
    """Browse teams and team memberships."""
    return _dispatch_tool('browse_teams', **locals())


@mcp.tool(
    description=describe_group(
        'manage_teams',
        'Create, update or delete teams and manage team membership.',
        '{"action":"add_member","team_id":"TEA","user_id":"USR","body":{"role":"responder"}}',
    )
)
def manage_teams(
    action: Literal['create', 'update', 'delete', 'add_member', 'remove_member'],
    team_id: str | None = None,
    user_id: str | None = None,
    filters: Filters | None = None,
    body: JsonObject | None = None,
) -> dict[str, Any]:
    """Create, update or delete teams and manage team membership."""
    return _dispatch_tool('manage_teams', **locals())


@mcp.tool(
    description=describe_group(
        'browse_event_orchestrations',
        'Browse PagerDuty Event Orchestrations and routing rules.',
        '{"action":"get_router","orchestration_id":"ORC"}',
    )
)
def browse_event_orchestrations(
    action: Literal['list', 'get', 'get_router', 'get_service', 'get_global'],
    orchestration_id: str | None = None,
    service_id: str | None = None,
    filters: Filters | None = None,
) -> dict[str, Any]:
    """Browse PagerDuty Event Orchestrations and routing rules."""
    return _dispatch_tool('browse_event_orchestrations', **locals())


@mcp.tool(
    description=describe_group(
        'manage_event_orchestrations',
        'Update a router or append one rule while retaining the existing rules and catch-all.',
        '{"action":"append_router_rule","orchestration_id":"ORC","body":{"label":"Payments","actions":{"route_to":"SVC"}}}',
    )
)
def manage_event_orchestrations(
    action: Literal['update_router', 'append_router_rule'],
    orchestration_id: str | None = None,
    set_id: str | None = None,
    body: JsonObject | None = None,
) -> dict[str, Any]:
    """Update a router or append one rule while retaining the existing rules and catch-all."""
    return _dispatch_tool('manage_event_orchestrations', **locals())


@mcp.tool(
    description=describe_group(
        'browse_alert_grouping',
        'Browse alert grouping settings and their associated technical services.',
        '{"action":"list","filters":{"service_ids":["SVC"]}}',
    )
)
def browse_alert_grouping(
    action: Literal['list', 'get'],
    setting_id: str | None = None,
    filters: Filters | None = None,
) -> dict[str, Any]:
    """Browse alert grouping settings and their associated technical services."""
    return _dispatch_tool('browse_alert_grouping', **locals())


@mcp.tool(
    description=describe_group(
        'manage_alert_grouping',
        'Create, update or delete an alert grouping setting.',
        '{"action":"create","body":{"type":"time","services":[{"id":"SVC"}],"config":{"timeout":600}}}',
    )
)
def manage_alert_grouping(
    action: Literal['create', 'update', 'delete'],
    setting_id: str | None = None,
    body: JsonObject | None = None,
) -> dict[str, Any]:
    """Create, update or delete an alert grouping setting."""
    return _dispatch_tool('manage_alert_grouping', **locals())


@mcp.tool(
    description=describe_group(
        'browse_status_pages',
        'Browse External Status Pages, posts, updates and page metadata.',
        '{"action":"list_posts","page_id":"PAGE","filters":{"post_type":"incident","reviewed_status":"not_reviewed"}}',
    )
)
def browse_status_pages(
    action: Literal[
        'list',
        'list_severities',
        'list_impacts',
        'list_statuses',
        'get_post',
        'list_post_updates',
        'list_services',
        'list_posts',
        'get_post_update',
    ],
    page_id: str | None = None,
    post_id: str | None = None,
    update_id: str | None = None,
    filters: Filters | None = None,
) -> dict[str, Any]:
    """Browse External Status Pages, posts, updates and page metadata."""
    return _dispatch_tool('browse_status_pages', **locals())


@mcp.tool(
    description=describe_group(
        'manage_status_pages',
        'Publish live incident and maintenance posts and updates. Subscriber notifications are opt-in. Use the history preview tool for backdated incident updates.',
        '{"action":"create_post_update","page_id":"PAGE","post_id":"POST","body":{"message":"Investigating","status_id":"STA","severity_id":"SEV"}}',
    )
)
def manage_status_pages(
    action: Literal['create_post', 'create_post_update'],
    page_id: str | None = None,
    post_id: str | None = None,
    body: JsonObject | None = None,
) -> dict[str, Any]:
    """Publish live incident and maintenance posts and updates. Subscriber notifications are opt-in. Use the history preview tool for backdated incident updates."""
    return _dispatch_tool('manage_status_pages', **locals())


@mcp.tool(
    description=describe_group(
        'browse_escalation_policies',
        'Browse PagerDuty escalation policies.',
        '{"action":"list","filters":{"include":["targets"],"limit":10}}',
    )
)
def browse_escalation_policies(
    action: Literal['list', 'get'],
    policy_id: str | None = None,
    filters: Filters | None = None,
) -> dict[str, Any]:
    """Browse PagerDuty escalation policies."""
    return _dispatch_tool('browse_escalation_policies', **locals())


@mcp.tool(
    description=describe_group(
        'browse_users',
        'Browse PagerDuty user records.',
        '{"action":"list","filters":{"team_ids":["TEA"]}}',
    )
)
def browse_users(
    action: Literal['list', 'get'],
    user_id: str | None = None,
    filters: Filters | None = None,
) -> dict[str, Any]:
    """Browse PagerDuty user records."""
    return _dispatch_tool('browse_users', **locals())


@mcp.tool(
    description=describe_group(
        'browse_change_events',
        'Browse account or service-specific PagerDuty Change Events.',
        '{"action":"list_service","service_id":"SVC","filters":{"limit":10}}',
    )
)
def browse_change_events(
    action: Literal['list', 'get', 'list_service'],
    event_id: str | None = None,
    service_id: str | None = None,
    filters: Filters | None = None,
) -> dict[str, Any]:
    """Browse account or service-specific PagerDuty Change Events."""
    return _dispatch_tool('browse_change_events', **locals())


@mcp.tool(
    description=describe_group(
        'browse_activity',
        'Browse the PagerDuty account activity log.',
        '{"action":"list_log_entries","filters":{"is_overview":true,"limit":10}}',
    )
)
def browse_activity(
    action: Literal['list_log_entries', 'get_log_entry'],
    log_entry_id: str | None = None,
    filters: Filters | None = None,
) -> dict[str, Any]:
    """Browse the PagerDuty account activity log."""
    return _dispatch_tool('browse_activity', **locals())


def get_history_store() -> PreviewStore:
    """Return the process-local history store owned by the active server lifespan."""
    return get_context().lifespan_context['history_store']


@mcp.tool
def preview_status_page_history(
    page_id: ResourceId,
    action: Literal['reconstruct', 'create', 'edit_title', 'edit_update', 'add_update', 'delete_post', 'delete_update'],
    *,
    incident_id: ResourceId | None = None,
    incident_ids: Annotated[list[ResourceId], Field(min_length=1, max_length=MAX_SOURCES)] | None = None,
    since: Timestamp | None = None,
    until: Timestamp | None = None,
    service_ids: list[ResourceId] | None = None,
    team_ids: list[ResourceId] | None = None,
    offset: Annotated[int, Field(ge=0)] | None = None,
    limit: Annotated[int, Field(ge=1, le=MAX_SOURCES)] | None = None,
    choices: ReconstructionChoices | None = None,
    title: PublicTitle | None = None,
    entries: Annotated[list[HistoryEntry], Field(min_length=1, max_length=MAX_POST_UPDATES)] | None = None,
    source_id: ResourceId | None = None,
    post_id: ResourceId | None = None,
    update_id: ResourceId | None = None,
    entry: HistoryEntry | None = None,
    changes: HistoryEntryPatch | None = None,
) -> dict[str, Any]:
    """Preview one or more historical status page changes without making any writes.

    Reconstruct: Supply incident_id, incident_ids, or since and until. A date query
    also accepts service_ids, team_ids, offset and limit. Use choices for page
    service, status, severity and impact mappings that the source cannot establish.

    Create: Supply a public title and chronological entries with a resolved final
    status. Use optional source_id to retain the incident for duplicate checking.

    Edit title: Supply post_id and title. Edit update: Supply post_id, update_id and
    changes. In changes, omitted fields are preserved and a null interval clears
    the interval. Add update: Supply post_id and one entry. Delete post: Supply
    post_id. Delete update: Supply both post_id and update_id.

    Show the exact proposal, including the current-state and notification policy,
    to the operator before any confirmation. Only actionable results contain an
    opaque preview ID. It expires after 15 minutes.
    """
    inputs = locals().copy()
    del inputs['page_id'], inputs['action']

    def call() -> dict[str, Any]:
        """Build the requested preview against the process-owned client and store."""
        return preview_history(get_pagerduty_client(), get_history_store(), page_id, action, **inputs)

    return run_pagerduty_tool(call, tool='preview_status_page_history')


@mcp.tool
def apply_status_page_history(
    preview_id: str,
    confirm: StrictBool,
    *,
    page_id: ResourceId | None = None,
    post_id: ResourceId | None = None,
    update_id: ResourceId | None = None,
) -> dict[str, Any]:
    """Apply a previously previewed change once after explicit operator approval.

    Show the complete preview to the operator and obtain their approval before
    calling this tool with confirm=true. For delete_post, repeat both page_id and
    post_id. For delete_update, repeat page_id, post_id and update_id. Use a fresh
    preview if it is missing, stale, expired, or already applied. Inspect the
    current status page after an uncertain write before attempting more changes.
    """

    def call() -> dict[str, Any]:
        """Use the process-owned preview cache and page locks for this operation."""
        state = get_context().lifespan_context
        return apply_history(
            state['client'],
            state['history_store'],
            state['history_locks'],
            preview_id,
            confirm,
            page_id=page_id,
            post_id=post_id,
            update_id=update_id,
        )

    return run_pagerduty_tool(call, tool='apply_status_page_history')


def main() -> None:
    """Serve at the configured port and suppress HTTP request details in logs."""
    for name in ('httpx', 'httpcore'):
        logging.getLogger(name).setLevel(logging.WARNING)
    # The container listens on its interface while Compose publishes only on host loopback.
    run_http(mcp, host='0.0.0.0', port=int(os.environ['MCP_HTTP_PORT']), path='/mcp')  # nosec B104


if __name__ == '__main__':
    main()
