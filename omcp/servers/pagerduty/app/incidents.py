# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""PagerDuty incidents, workflows, and evidence reads used by history reconstruction."""

from typing import Annotated, Any, Literal

from pydantic import Field, JsonValue

from .client import PagerDutyClient
from .operations import (
    Group,
    Operation,
    Payload,
    ResourceId,
    Text,
    Variants,
    get,
    invalid,
)

_INCIDENTS = '/incidents'
_INCIDENT = _INCIDENTS + '/{incident_id}'
_WORKFLOWS = '/incident_workflows'
_STATUSES = ('triggered', 'acknowledged', 'resolved')
_INCLUDES = (
    'acknowledgers',
    'agents',
    'assignees',
    'conference_bridge',
    'escalation_policies',
    'first_trigger_log_entries',
    'priorities',
    'services',
    'teams',
    'users',
)
_SORT_FIELDS = ('incident_number', 'created_at', 'resolved_at', 'urgency')
_SORTS = tuple(f'{key}{order}' for key in _SORT_FIELDS for order in ('', ':asc', ':desc'))
_LOG_FIELDS = 'time_zone since until is_overview include[]'
_LOG_INCLUDES = ('incidents', 'services', 'channels', 'teams')


class UserReference(Payload):
    """Identify a PagerDuty user."""

    id: ResourceId
    type: Literal['user_reference']


class PolicyReference(Payload):
    """Identify a PagerDuty escalation policy."""

    id: ResourceId
    type: Literal['escalation_policy_reference']


class ServiceReference(Payload):
    """Identify a PagerDuty technical service."""

    id: ResourceId
    type: Literal['service_reference']


class PriorityReference(Payload):
    """Identify an incident priority."""

    id: ResourceId
    type: Literal['priority', 'priority_reference']
    name: Text | None = None


class Assignee(Payload):
    """Assign an incident to a particular user."""

    assignee: UserReference


class IncidentType(Payload):
    """Select the account's incident type by name."""

    name: Text


class ConferenceBridge(Payload):
    """Supply the conference connection details for responders."""

    conference_number: Text | None = None
    conference_url: Text | None = None


class IncidentDetails(Payload):
    """Describe the original incident trigger."""

    type: Literal['incident_body']
    details: str | dict[str, JsonValue] | None = None


class IncidentFields(Payload):
    """Fields shared by incident creation and updates."""

    title: Text | None = None
    priority: PriorityReference | None = None
    urgency: Literal['low', 'high'] | None = None
    assignments: list[Assignee] | None = None
    incident_type: IncidentType | None = None
    escalation_policy: PolicyReference | None = None
    conference_bridge: ConferenceBridge | None = None


class CreateIncident(IncidentFields):
    """Create an incident on a technical service."""

    type: Literal['incident']
    title: Text
    service: ServiceReference
    body: IncidentDetails | None = None
    incident_key: Text | None = None


class IncidentUpdateFields(IncidentFields):
    """Share the writable fields accepted by both single and batch updates."""

    type: Literal['incident', 'incident_reference']
    status: Literal['triggered', 'acknowledged', 'resolved'] | None = None
    priority: PriorityReference | Text | Literal[''] | None = None
    resolution: str | None = None
    escalation_level: Annotated[int, Field(ge=1)] | None = None


class UpdateIncident(IncidentUpdateFields):
    """Update one incident, including reassignment to a technical service."""

    service: ServiceReference | None = None


class BatchIncident(IncidentUpdateFields):
    """Associate an incident edit with its target within a batch."""

    id: ResourceId


class BatchIncidents(Payload):
    """Carry individual incident edits in a single API request."""

    incidents: Annotated[list[BatchIncident], Field(min_length=1)]


class IncidentNote(Payload):
    """Provide the writable content of an incident note."""

    content: Text


class ResponderTarget(Payload):
    """Reference an eligible responder or escalation policy."""

    responder_request_target: UserReference | PolicyReference


class ResponderRequest(Payload):
    """Request responders using an identified requester and at least one target."""

    requester_id: ResourceId
    message: Text
    responder_request_targets: Annotated[list[ResponderTarget], Field(min_length=1)]


def _start_workflow(
    client: PagerDutyClient, *, action: str, ids: dict[str, str], params: Any, body: Any
) -> dict[str, Any]:
    """Start the identified workflow for the supplied incident reference."""
    del params, body
    instance = {'incident': {'id': ids['incident_id'], 'type': 'incident_reference'}}
    if 'instance_id' in ids:
        instance['id'] = ids['instance_id']
    payload = {'incident_workflow_instance': instance}
    return client.request('POST', _WORKFLOWS + '/{workflow_id}/instances', action=action, ids=ids, body=payload)


def read_incident_log_page(client: PagerDutyClient, incident_id: str, **filters: Any) -> dict[str, Any]:
    """Read one page of incident activity for a complete reconstruction."""
    route = get(_INCIDENT + '/log_entries', _LOG_FIELDS, paged=True, include=_LOG_INCLUDES)
    return route.invoke(client, 'list_incident_logs', {'incident_id': incident_id, 'filters': filters})


def read_incident_impact_page(client: PagerDutyClient, incident_id: str, **continuation: Any) -> dict[str, Any]:
    """Read business service impacts using only the API's cursor continuation."""
    if continuation.keys() - {'cursor'} or ('cursor' in continuation and not isinstance(continuation['cursor'], str)):
        raise invalid('list_incident_impacts', 'Invalid cursor continuation.')
    return client.request(
        'GET',
        _INCIDENT + '/business_services/impacts',
        action='list_incident_impacts',
        ids={'incident_id': incident_id},
        params=continuation,
    )


GROUPS: dict[str, Group] = {
    'browse_incidents': {
        'list': get(
            _INCIDENTS,
            'date_range incident_key service_ids[] team_ids[] user_ids[] urgencies[] time_zone statuses[] '
            'sort_by include[] since until',
            paged=True,
            csv_sort=True,
            date_range=('all',),
            urgencies=('high', 'low'),
            statuses=_STATUSES,
            sort_by=_SORTS,
            include=_INCLUDES,
        ),
        'get': get(_INCIDENT, 'include[]', include=(*_INCLUDES, 'custom_fields')),
        'list_alerts': get(
            _INCIDENT + '/alerts',
            'alert_key statuses[] sort_by include[]',
            paged=True,
            statuses=('triggered', 'resolved'),
            sort_by=tuple(
                f'{field}{order}' for field in ('created_at', 'resolved_at') for order in ('', ':asc', ':desc')
            ),
            include=('services', 'first_trigger_log_entries', 'incidents'),
        ),
        'get_alert': get(_INCIDENT + '/alerts/{alert_id}'),
        'list_notes': get(_INCIDENT + '/notes'),
        'context': Variants(
            'context',
            {
                'related': get(
                    _INCIDENT + '/related_incidents', 'additional_details[]', additional_details=('incident',)
                ),
                'past': get(_INCIDENT + '/past_incidents', 'limit total', limit=(1, 999)),
                'outlier': get(
                    _INCIDENT + '/outlier_incident', 'since additional_details[]', additional_details=('incident',)
                ),
            },
        ),
        'list_change_events': get(_INCIDENT + '/related_change_events', 'limit'),
        'list_workflows': get(_WORKFLOWS, 'query include[]', paged=True, include=('steps', 'team')),
        'get_workflow': get(_WORKFLOWS + '/{workflow_id}'),
    },
    'manage_incidents': {
        'create': Operation('POST', _INCIDENTS, body=CreateIncident, envelope='incident', actor=True),
        'update': Variants(
            'incident_id',
            {
                'single': Operation('PUT', _INCIDENT, body=UpdateIncident, envelope='incident', actor=True),
                'batch': Operation('PUT', _INCIDENTS, 'limit offset total', body=BatchIncidents, actor=True),
            },
            by_id_presence=True,
        ),
        'add_note': Operation('POST', _INCIDENT + '/notes', body=IncidentNote, envelope='note', actor=True),
        'add_responders': Operation('POST', _INCIDENT + '/responder_requests', body=ResponderRequest),
        'start_workflow': Operation(
            'POST',
            _WORKFLOWS + '/{workflow_id}/instances',
            extra_ids=('incident_id', 'instance_id'),
            required_extra=('incident_id',),
            handler=_start_workflow,
        ),
    },
}
