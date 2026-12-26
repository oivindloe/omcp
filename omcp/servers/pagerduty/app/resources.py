# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Standard PagerDuty resource routes and the read/append/write router operation."""

from typing import Annotated, Any, Literal, Self

from pydantic import Field, ValidationError, model_validator

from .client import PagerDutyClient
from .incidents import PolicyReference
from .operations import (
    Group,
    Operation,
    Payload,
    ResourceId,
    Text,
    get,
    invalid,
    malformed,
)

_SERVICES = '/services'
_SERVICE = _SERVICES + '/{service_id}'
_TEAMS = '/teams'
_TEAM = _TEAMS + '/{team_id}'
_MEMBER = _TEAM + '/users/{user_id}'
_ORCHESTRATIONS = '/event_orchestrations'
_ORCHESTRATION = _ORCHESTRATIONS + '/{orchestration_id}'
_ROUTER = _ORCHESTRATION + '/router'
_GROUPING = '/alert_grouping_settings'
_SETTING = _GROUPING + '/{setting_id}'
_POLICIES = '/escalation_policies'
_USERS = '/users'
_CHANGE_EVENTS = '/change_events'
_LOGS = '/log_entries'
_NAME_SORTS = ('name', 'name:asc', 'name:desc')
_SERVICE_INCLUDES = ('escalation_policies', 'teams', 'integrations', 'auto_pause_notifications_parameters')
_POLICY_INCLUDES = ('services', 'teams', 'targets', 'escalation_rule_assignment_strategies')
_USER_INCLUDES = ('contact_methods', 'notification_rules', 'teams', 'subdomains')
_LOG_INCLUDES = ('incidents', 'services', 'channels', 'teams')
_CHANGE_FILTERS = 'team_ids[] integration_ids[] since until'


class Urgency(Payload):
    """Choose a default urgency or severity-based assignment."""

    type: Literal['constant', 'use_support_hours'] | None = None
    urgency: Literal['low', 'high', 'severity_based'] | None = None


class UrgencyRule(Urgency):
    """Allow separate rules for periods within and outside support hours."""

    during_support_hours: Urgency | None = None
    outside_support_hours: Urgency | None = None


class SupportHours(Payload):
    """Define the local hours and weekdays when a service is staffed."""

    type: Literal['fixed_time_per_day'] | None = None
    time_zone: Text
    start_time: Text
    end_time: Text
    days_of_week: list[Annotated[int, Field(ge=1, le=7)]] | None = None


class SupportHoursPoint(Payload):
    """Reference the start or end of service support hours."""

    type: Literal['named_time']
    name: Literal['support_hours_start', 'support_hours_end']


class ScheduledAction(Payload):
    """Change incident urgency at the selected support hours boundary."""

    type: Literal['urgency_change']
    at: SupportHoursPoint
    to_urgency: Literal['high']


class AutoPause(Payload):
    """Configure automatic delay of transient alert notifications."""

    enabled: bool | None = None
    timeout: Literal[0, 120, 180, 300, 600, 900] | None = None


class GroupingConfiguration(Payload):
    """Describe time-based, content-based or intelligent grouping parameters."""

    timeout: Annotated[int, Field(ge=0)] | None = None
    time_window: Annotated[int, Field(ge=0, le=86400)] | None = None
    aggregate: Literal['all', 'any'] | None = None
    fields: list[Text] | None = None
    iag_fields: list[Text] | None = None


class ServiceGrouping(Payload):
    """Configure the legacy grouping policy at service level."""

    type: Literal['time', 'intelligent', 'content_based'] | None
    config: GroupingConfiguration | None = None


class Service(Payload):
    """Specify writable technical service fields."""

    type: Literal['service']
    name: Text | None = None
    description: str | None = None
    auto_resolve_timeout: Annotated[int, Field(ge=0)] | None = None
    acknowledgement_timeout: Annotated[int, Field(ge=0)] | None = None
    status: Literal['active', 'warning', 'critical', 'maintenance', 'disabled'] | None = None
    escalation_policy: PolicyReference
    response_play: ResourceId | None = None
    incident_urgency_rule: UrgencyRule | None = None
    support_hours: SupportHours | None = None
    scheduled_actions: list[ScheduledAction] | None = None
    alert_creation: Literal['create_incidents', 'create_alerts_and_incidents'] | None = None
    alert_grouping_parameters: ServiceGrouping | None = None
    alert_grouping: Literal['time', 'intelligent'] | None = None
    alert_grouping_timeout: Annotated[int, Field(ge=0)] | None = None
    auto_pause_notifications_parameters: AutoPause | None = None


class CreateService(Service):
    """Require a name when adding a technical service."""

    name: Text


class Team(Payload):
    """Set the team name, description, and default membership role."""

    type: Literal['team']
    name: Text
    description: str | None = None
    default_role: Literal['manager', 'none'] | None = None


class Membership(Payload):
    """Assign a user's role within a specific team."""

    role: Literal['observer', 'responder', 'manager']


class GroupingService(Payload):
    """Identify a technical service in an alert grouping settings request."""

    id: ResourceId
    type: Literal['service_reference'] | None = None


class AlertGrouping(Payload):
    """Describe a grouping policy and the services to which it applies."""

    name: str | None = None
    description: str | None = None
    type: Literal['content_based', 'content_based_intelligent', 'intelligent', 'time']
    config: GroupingConfiguration
    services: Annotated[list[GroupingService], Field(min_length=1)]

    @model_validator(mode='after')
    def validate_configuration(self) -> Self:
        """Require the parameter family associated with the selected grouping type."""
        config = self.config
        fields = config.model_fields_set
        allowed = {
            'time': {'timeout'},
            'intelligent': {'time_window', 'iag_fields'},
            'content_based': {'time_window', 'aggregate', 'fields'},
            'content_based_intelligent': {'time_window', 'aggregate', 'fields'},
        }[self.type]
        if fields - allowed or self.type == 'content_based_intelligent' and len(self.services) != 1:
            raise ValueError('This configuration is incompatible with the alert grouping type')
        if config.timeout not in (None, 0) and not 60 <= config.timeout <= 86400:
            raise ValueError('Time grouping timeout is outside PagerDuty limits')
        maximum = 86400 if self.type == 'content_based' else 3600
        if config.time_window not in (None, 0) and not 300 <= config.time_window <= maximum:
            raise ValueError('Grouping time window is outside PagerDuty limits')
        return self


class DynamicRoute(Payload):
    """Select a destination using a field in the incoming event."""

    source: Text
    regex: Text
    lookup_by: Literal['service_name', 'service_id']


class RouteAction(Payload):
    """Route a matching event to either a fixed or a dynamic destination."""

    route_to: ResourceId | None = None
    dynamic_route_to: DynamicRoute | None = None

    @model_validator(mode='after')
    def choose_target(self) -> Self:
        """Require exactly one way to choose the destination."""
        if (self.route_to is None) == (self.dynamic_route_to is None):
            raise ValueError('Choose a fixed or dynamic route')
        return self


class RouteCondition(Payload):
    """Supply an Event Orchestration condition in PagerDuty's expression language."""

    expression: Text


class RouterRule(Payload):
    """Add a labeled rule with conditions and a routing action."""

    label: str | None = None
    conditions: list[RouteCondition] | None = None
    disabled: bool | None = None
    actions: RouteAction

    @model_validator(mode='after')
    def validate_dynamic_route(self) -> Self:
        """Keep dynamic rules unconditional as required by PagerDuty."""
        if self.actions.dynamic_route_to is not None and self.conditions:
            raise ValueError('Dynamic routing cannot have conditions')
        return self


class ExistingRouterRule(RouterRule):
    """Retain the rule ID accepted in PagerDuty's router update request."""

    id: ResourceId | None = None


class RouterSet(Payload):
    """Carry one ordered set of rules."""

    id: ResourceId
    rules: list[ExistingRouterRule]


class CatchAllAction(Payload):
    """Route unmatched events to a service ID or the reserved unrouted destination."""

    route_to: ResourceId


class CatchAll(Payload):
    """Specify the router's fallback for unmatched events."""

    actions: CatchAllAction


class Router(Payload):
    """Specify the update request's writable router data."""

    sets: Annotated[list[RouterSet], Field(min_length=1)]
    catch_all: CatchAll | None = None


def _append_router_rule(
    client: PagerDutyClient, *, action: str, ids: dict[str, str], params: Any, body: dict[str, Any]
) -> dict[str, Any]:
    """Fetch the router, retain its existing rules and update exactly one targeted set."""
    del params
    target = ids.get('set_id', 'start')
    response = client.request('GET', _ROUTER, action=action, ids=ids)
    path = response.get('orchestration_path')
    if not isinstance(path, dict) or path.get('catch_all') is None:
        raise malformed(action, 'PagerDuty did not return the complete router and catch-all.', ids)
    # Keep rule IDs, which PagerDuty accepts in updates, and omit response-only
    # path metadata such as self, version, creation and modification details.
    try:
        snapshot = Router.model_validate({'sets': path.get('sets'), 'catch_all': path['catch_all']})
    except ValidationError:
        raise malformed(action, 'PagerDuty returned incompatible router data.', ids) from None
    router = snapshot.model_dump(exclude_unset=True, mode='json')
    matches = [rule_set for rule_set in router['sets'] if rule_set['id'] == target]
    if len(matches) != 1:
        raise invalid(action, 'Select an existing, unambiguous router set.', ids)
    if body['actions'].get('dynamic_route_to') is not None and matches[0]['rules']:
        raise invalid(action, 'PagerDuty requires a dynamic routing rule to be first in the set.', ids)
    matches[0]['rules'].append(body)
    return client.request('PUT', _ROUTER, action=action, ids=ids, body={'orchestration_path': router})


GROUPS: dict[str, Group] = {
    'browse_services': {
        'list': get(
            _SERVICES,
            'query team_ids[] time_zone sort_by include[] name',
            paged=True,
            sort_by=_NAME_SORTS,
            include=_SERVICE_INCLUDES,
        ),
        'get': get(_SERVICE, 'include[]', include=_SERVICE_INCLUDES),
    },
    'manage_services': {
        'create': Operation('POST', _SERVICES, body=CreateService, envelope='service'),
        'update': Operation('PUT', _SERVICE, body=Service, envelope='service'),
    },
    'browse_teams': {
        'list': get(_TEAMS, 'query', paged=True),
        'get': get(_TEAM, 'include[]', include=('privileges',)),
        'list_members': get(_TEAM + '/members', 'include[]', paged=True, include=('users',)),
    },
    'manage_teams': {
        'create': Operation('POST', _TEAMS, body=Team, envelope='team'),
        'update': Operation('PUT', _TEAM, body=Team, envelope='team'),
        'delete': Operation('DELETE', _TEAM, 'reassignment_team'),
        'add_member': Operation('PUT', _MEMBER, body=Membership, optional_body=True),
        'remove_member': Operation('DELETE', _MEMBER),
    },
    'browse_event_orchestrations': {
        'list': get(
            _ORCHESTRATIONS,
            'limit offset sort_by',
            sort_by=('name:asc', 'name:desc', 'routes:asc', 'routes:desc', 'created_at:asc', 'created_at:desc'),
        ),
        'get': get(_ORCHESTRATION),
        'get_router': get(_ROUTER),
        'get_service': get(_ORCHESTRATIONS + '/services/{service_id}', 'include[]', include=('migrated_metadata',)),
        'get_global': get(_ORCHESTRATION + '/global'),
    },
    'manage_event_orchestrations': {
        'update_router': Operation('PUT', _ROUTER, body=Router, envelope='orchestration_path'),
        'append_router_rule': Operation(
            'PUT', _ROUTER, body=RouterRule, extra_ids=('set_id',), handler=_append_router_rule
        ),
    },
    'browse_alert_grouping': {
        'list': get(_GROUPING, 'after before total limit service_ids[]'),
        'get': get(_SETTING),
    },
    'manage_alert_grouping': {
        'create': Operation('POST', _GROUPING, body=AlertGrouping, envelope='alert_grouping_setting'),
        'update': Operation('PUT', _SETTING, body=AlertGrouping, envelope='alert_grouping_setting'),
        'delete': Operation('DELETE', _SETTING),
    },
    'browse_escalation_policies': {
        'list': get(
            _POLICIES,
            'query user_ids[] team_ids[] include[] sort_by',
            paged=True,
            include=_POLICY_INCLUDES,
            sort_by=_NAME_SORTS,
        ),
        'get': get(_POLICIES + '/{policy_id}', 'include[]', include=_POLICY_INCLUDES),
    },
    'browse_users': {
        'list': get(_USERS, 'query team_ids[] include[]', paged=True, include=_USER_INCLUDES),
        'get': get(_USERS + '/{user_id}', 'include[]', include=(*_USER_INCLUDES, 'calendar_urls')),
    },
    'browse_change_events': {
        'list': get(_CHANGE_EVENTS, _CHANGE_FILTERS, paged=True),
        'get': get(_CHANGE_EVENTS + '/{event_id}'),
        'list_service': get(_SERVICE + '/change_events', _CHANGE_FILTERS, paged=True),
    },
    'browse_activity': {
        'list_log_entries': get(
            _LOGS,
            'time_zone since until is_overview include[] team_ids[]',
            paged=True,
            include=_LOG_INCLUDES,
        ),
        'get_log_entry': get(_LOGS + '/{log_entry_id}', 'time_zone include[]', include=_LOG_INCLUDES),
    },
}
