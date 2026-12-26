# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Build neutral public incident drafts from scoped PagerDuty evidence."""

from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import Field, ValidationError
from tool_guard import ToolFailure

from .client import PagerDutyClient, iter_records, valid_id
from .incidents import read_incident_impact_page, read_incident_log_page
from .operations import Payload, ResourceId, dispatch, instant, invalid, malformed
from .timeline import PageReferences, reference_id

MAX_SOURCES = 10
_DEFAULT_TITLE = 'Service incident'
_MESSAGES = {
    'detected': 'An incident was detected.',
    'investigating': 'The incident was investigated.',
    'resolved': 'The incident was resolved.',
}
_INCIDENT_ACK = 'acknowledge_log_entry'
_INCIDENT_RESOLUTION = 'resolve_log_entry'


class PhaseStatuses(Payload):
    """Choose explicit page status IDs for ambiguous reconstruction phases."""

    detected: ResourceId | None = None
    investigating: ResourceId | None = None
    resolved: ResourceId | None = None


class ReconstructionChoices(Payload):
    """Supply page-scoped mapping or impact choices absent from the incident evidence."""

    page_service_ids: Annotated[list[ResourceId], Field(min_length=1)] | None = None
    initial_impact_id: ResourceId | None = None
    initial_severity_id: ResourceId | None = None
    resolved_impact_id: ResourceId | None = None
    resolved_severity_id: ResourceId | None = None
    phase_status_ids: PhaseStatuses = Field(default_factory=PhaseStatuses)


def _time(value: Any) -> datetime | None:
    """Return a usable historical instant or identify missing or unusable evidence."""
    try:
        parsed = instant(value, exact=True)
    except ValueError:
        return None
    return parsed if parsed <= datetime.now(UTC) else None


def _unresolved(field: str, message: str, choices: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Describe a draft choice without reflecting private record contents."""
    return {'field': field, 'message': message, 'choices': choices or []}


def _phase_times(
    incident: dict[str, Any],
    logs: list[dict[str, Any]],
    source_id: str,
) -> tuple[dict[str, dict[str, str]], list[dict[str, Any]]]:
    """Identify the detection, optional intervening acknowledgement and final resolution evidence."""
    times: dict[str, dict[str, str]] = {}
    issues: list[dict[str, Any]] = []
    detected_at = _time(incident.get('created_at'))
    if detected_at is not None:
        times['detected'] = {'reported_at': incident['created_at'], 'source': 'incident.created_at'}
    else:
        issues.append(
            _unresolved('detected.reported_at', 'Supply the detection time. The incident has no usable creation time.')
        )

    acknowledgements: list[tuple[datetime, dict[str, str]]] = []
    resolutions: list[tuple[datetime, dict[str, str]]] = []
    bad_acknowledgement = False
    bad_resolution = False
    seen: set[str] = set()
    for row in logs:
        kind = row.get('type')
        row_id = reference_id(row)
        if not isinstance(kind, str) or row_id is None or row_id in seen:
            raise malformed(
                'reconstruct',
                'Incident activity did not return a complete set of distinct records.',
                {'incident_id': source_id},
            )
        seen.add(row_id)
        if kind not in (_INCIDENT_ACK, _INCIDENT_RESOLUTION):
            continue
        if 'incident' in row and reference_id(row['incident']) != source_id:
            continue
        reported_at = _time(row.get('created_at'))
        if reported_at is None:
            if kind == _INCIDENT_ACK:
                bad_acknowledgement = True
            else:
                bad_resolution = True
            continue
        evidence = {'reported_at': row['created_at'], 'source': kind, 'log_id': row_id}
        target = acknowledgements if kind == _INCIDENT_ACK else resolutions
        target.append((reported_at, evidence))

    resolved_at = _time(incident.get('resolved_at'))
    if resolved_at is not None:
        times['resolved'] = {'reported_at': incident['resolved_at'], 'source': 'incident.resolved_at'}
    elif resolutions and not bad_resolution:
        resolved_at, times['resolved'] = max(resolutions, key=lambda item: item[0])
    else:
        issues.append(
            _unresolved(
                'resolved.reported_at',
                'Supply the resolution time. PagerDuty returned no reliable resolution timestamp.',
            )
        )
    if resolved_at is not None and detected_at is not None and resolved_at < detected_at:
        issues.append(_unresolved('resolved.reported_at', 'Resolution predates detection. Correct the reported times.'))
    if bad_acknowledgement:
        issues.append(
            _unresolved(
                'investigating.reported_at',
                'Correct or omit acknowledgement. At least one acknowledgement has no usable timestamp.',
            )
        )
    if detected_at is not None and resolved_at is not None:
        between = [(stamp, evidence) for stamp, evidence in acknowledgements if detected_at < stamp < resolved_at]
        if between:
            _, times['investigating'] = min(between, key=lambda item: item[0])
    return times, issues


def _choose_reference(
    references: PageReferences,
    category: str,
    field: str,
    selected: str | None,
    issues: list[dict[str, Any]],
    *,
    label: str | None = None,
    require_label: bool = False,
) -> str | None:
    """Select a validated explicit ID or one unambiguous PagerDuty metadata label."""
    candidates = references.by_label(category, label) if label is not None else []
    inventory = getattr(references, category)
    if selected is not None:
        if selected in inventory and (not require_label or selected in candidates):
            return selected
        issues.append(
            _unresolved(
                field, 'Choose a matching incident reference on this status page.', references.choices(category)
            )
        )
        return None
    if len(candidates) == 1:
        return candidates[0]
    choices = references.choices(category)
    if candidates:
        choices = [item for item in choices if item['id'] in candidates]
    issues.append(_unresolved(field, 'Choose the applicable status page reference.', choices))
    return None


def _map_services(
    impacts: list[dict[str, Any]],
    references: PageReferences,
    choices: ReconstructionChoices,
    issues: list[dict[str, Any]],
) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """Map impacted business services to page-local IDs, with explicit overrides when needed."""
    by_business_service: dict[str, list[str]] = {}
    for identifier, service in references.services.items():
        if service['business_service_id'] is not None:
            by_business_service.setdefault(service['business_service_id'], []).append(identifier)
    mappings = {
        record['id']: sorted(by_business_service.get(record['id'], []))
        for record in impacts
        if record.get('type') == 'business_service'
        and record.get('status') == 'impacted'
        and valid_id(record.get('id'))
    }
    unmapped = sorted(identifier for identifier, values in mappings.items() if len(values) != 1)
    explicit = choices.page_service_ids
    if explicit is not None:
        if len(explicit) == len(set(explicit)) and set(explicit) <= references.services.keys():
            return explicit, mappings, unmapped
    elif mappings and not unmapped:
        return sorted(values[0] for values in mappings.values()), mappings, unmapped
    issues.append(
        _unresolved(
            'page_service_ids',
            'Choose page services for the affected business services.',
            references.choices('services'),
        )
    )
    return [], mappings, unmapped


def _read_impacts(client: PagerDutyClient, incident_id: str) -> tuple[list[dict[str, Any]], str | None]:
    """Treat unavailable or partial business impact results as requiring an operator mapping."""
    try:
        records = list(iter_records(lambda page: read_incident_impact_page(client, incident_id, **page), 'services'))
    except ToolFailure as exc:
        return [], exc.payload['error']['kind']
    identifiers = [reference_id(record) for record in records]
    if (
        None in identifiers
        or len(set(identifiers)) != len(identifiers)
        or any(
            record.get('type') != 'business_service' or record.get('status') not in ('impacted', 'not_impacted')
            for record in records
        )
    ):
        return [], 'malformed'
    return records, None


def reconstruct_draft(
    client: PagerDutyClient,
    references: PageReferences,
    incident_id: str,
    choices: ReconstructionChoices,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Create an editable public draft and minimal private evidence for one resolved source incident."""
    source = dispatch(client, 'browse_incidents', 'get', incident_id=incident_id).get('incident')
    if not isinstance(source, dict) or source.get('id') != incident_id:
        raise malformed('reconstruct', 'PagerDuty did not return the requested incident.', {'incident_id': incident_id})
    if source.get('status') != 'resolved':
        raise invalid(
            'reconstruct', 'Automatic reconstruction requires a resolved incident.', {'incident_id': incident_id}
        )
    logs = list(iter_records(lambda page: read_incident_log_page(client, incident_id, **page), 'log_entries'))
    impacts, impact_failure = _read_impacts(client, incident_id)
    times, issues = _phase_times(source, logs, incident_id)
    services, mappings, unmapped = _map_services(impacts, references, choices, issues)
    initial_impact = _choose_reference(references, 'impacts', 'initial_impact_id', choices.initial_impact_id, issues)
    initial_severity = _choose_reference(
        references, 'severities', 'initial_severity_id', choices.initial_severity_id, issues
    )
    resolved_impact = _choose_reference(
        references, 'impacts', 'resolved_impact_id', choices.resolved_impact_id, issues, label='operational'
    )
    resolved_severity = _choose_reference(
        references, 'severities', 'resolved_severity_id', choices.resolved_severity_id, issues, label='all good'
    )
    entries = []
    for phase, message in _MESSAGES.items():
        if phase == 'investigating' and phase not in times:
            continue
        status = _choose_reference(
            references,
            'statuses',
            f'phase_status_ids.{phase}',
            getattr(choices.phase_status_ids, phase),
            issues,
            label=phase,
            require_label=phase == 'resolved',
        )
        impact = resolved_impact if phase == 'resolved' else initial_impact
        entries.append(
            {
                'message': message,
                'reported_at': times.get(phase, {}).get('reported_at'),
                'status_id': status,
                'severity_id': resolved_severity if phase == 'resolved' else initial_severity,
                'impacted_services': [{'service_id': identifier, 'impact_id': impact} for identifier in services],
                'update_frequency_ms': None,
            }
        )
    evidence = {
        'incident_id': incident_id,
        'times': times,
        'time_note': 'PagerDuty incident activity times are estimates of customer impact.',
        'page_service_mappings': mappings,
        'unmapped_business_service_ids': unmapped,
        'impact_read_failure': impact_failure,
    }
    return {'title': _DEFAULT_TITLE, 'entries': entries}, evidence, issues


def _query_sources(client: PagerDutyClient, filters: dict[str, Any]) -> tuple[list[str], dict[str, Any] | None]:
    """Read one bounded page of resolved incident IDs and preserve its continuation."""
    page = dispatch(client, 'browse_incidents', 'list', filters={**filters, 'statuses': ['resolved']})
    rows = page.get('incidents')
    more = page.get('more')
    total = page.get('total')
    offset = filters['offset']
    if (
        not isinstance(rows, list)
        or len(rows) > filters['limit']
        or type(more) is not bool
        or type(page.get('offset')) is not int
        or page['offset'] != offset
        or (more and (type(page.get('limit')) is not int or len(rows) != page['limit'] or not rows))
        or (total is not None and (type(total) is not int or total < 0 or more != (total > offset + len(rows))))
    ):
        raise malformed('reconstruct', 'PagerDuty returned invalid incident pagination.', {})
    identifiers = [reference_id(row) for row in rows]
    if None in identifiers or len(set(identifiers)) != len(identifiers):
        raise malformed('reconstruct', 'PagerDuty returned a missing or duplicate source incident ID.', {})
    continuation = {**filters, 'offset': offset + page['limit']} if more else None
    return identifiers, continuation


def select_sources(client: PagerDutyClient, inputs: dict[str, Any]) -> tuple[list[str], dict[str, Any] | None]:
    """Choose one source, a bounded explicit list or a single resolved query page."""
    incident_id = inputs.get('incident_id')
    incident_ids = inputs.get('incident_ids')
    filters = {key: value for key, value in inputs.items() if key not in ('incident_id', 'incident_ids', 'choices')}
    modes = [incident_id is not None, incident_ids is not None, bool(filters)]
    if sum(modes) != 1:
        raise invalid('reconstruct', 'Choose one incident ID, an incident ID list, or a bounded incident date query.')
    if incident_id is not None:
        if not valid_id(incident_id):
            raise invalid('reconstruct', 'Use a valid PagerDuty incident ID.')
        return [incident_id], None
    if incident_ids is not None:
        if (
            not isinstance(incident_ids, list)
            or not 1 <= len(incident_ids) <= MAX_SOURCES
            or not all(valid_id(item) for item in incident_ids)
            or len(incident_ids) != len(set(incident_ids))
        ):
            raise invalid('reconstruct', f'Provide between 1 and {MAX_SOURCES} distinct incident IDs.')
        return incident_ids, None
    limit = filters.get('limit', MAX_SOURCES)
    offset = filters.get('offset', 0)
    if not filters.keys() >= {'since', 'until'} or type(limit) is not int or not 1 <= limit <= MAX_SOURCES:
        raise invalid('reconstruct', f'Provide since and until with a page limit of at most {MAX_SOURCES}.')
    return _query_sources(client, {**filters, 'offset': offset, 'limit': limit})


def parse_choices(value: Any) -> ReconstructionChoices:
    """Validate optional reconstruction choices without exposing rejected input values."""
    try:
        return ReconstructionChoices.model_validate({} if value is None else value)
    except ValidationError:
        raise invalid('reconstruct', 'Check the supplied reconstruction choices and their page-local IDs.') from None
