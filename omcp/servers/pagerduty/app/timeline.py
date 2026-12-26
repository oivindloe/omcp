# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Public timeline data, page-scoped references and comparisons used by history tools."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Self

from pydantic import Field, ValidationError, model_validator

from .client import PagerDutyClient, iter_records, valid_id
from .operations import (
    Payload,
    ResourceId,
    Text,
    Timestamp,
    dispatch,
    instant,
    invalid,
    malformed,
)
from .pages import MAX_POST_UPDATES, ServiceImpact, read_timeline

_TITLE_LIMIT = 128
_MESSAGE_LIMIT = 5000
PublicTitle = Annotated[Text, Field(max_length=_TITLE_LIMIT)]
HistoryMessage = Annotated[Text, Field(max_length=_MESSAGE_LIMIT)]
UpdateInterval = Annotated[int, Field(ge=0)]


class HistoryEntry(Payload):
    """Describe a public historical update with references to the destination status page."""

    message: HistoryMessage
    reported_at: Timestamp
    status_id: ResourceId
    severity_id: ResourceId
    impacted_services: list[ServiceImpact] = Field(default_factory=list)
    update_frequency_ms: UpdateInterval | None = None

    @model_validator(mode='after')
    def unique_services(self) -> Self:
        """Require a single impact per affected page service."""
        identifiers = {item.service_id for item in self.impacted_services}
        if len(identifiers) != len(self.impacted_services):
            raise ValueError('List each affected service only once')
        return self


class HistoryEntryPatch(Payload):
    """Correct selected fields; use null only to clear the update frequency."""

    message: HistoryMessage | None = None
    reported_at: Timestamp | None = None
    status_id: ResourceId | None = None
    severity_id: ResourceId | None = None
    impacted_services: list[ServiceImpact] | None = None
    update_frequency_ms: UpdateInterval | None = None

    @model_validator(mode='after')
    def reject_empty_or_null(self) -> Self:
        """Preserve omitted fields and reject clearing fields required for a public update."""
        supplied = self.model_fields_set
        if not supplied or any(getattr(self, key) is None for key in supplied - {'update_frequency_ms'}):
            raise ValueError('Supply at least one change; only update_frequency_ms can be null')
        return self


def label_key(value: str) -> str:
    """Normalize PagerDuty metadata labels for exact semantic matches."""
    return ' '.join(value.casefold().split())


def reference_id(value: Any) -> str | None:
    """Extract a safe ID from an expanded object or an ID-only PagerDuty reference."""
    identifier = value.get('id') if isinstance(value, dict) else None
    return identifier if valid_id(identifier) else None


@dataclass(frozen=True, slots=True)
class PageReferences:
    """Hold the destination IDs and public labels supported for incident posts."""

    page_id: str
    services: dict[str, dict[str, Any]]
    statuses: dict[str, dict[str, Any]]
    severities: dict[str, dict[str, Any]]
    impacts: dict[str, dict[str, Any]]

    def by_label(self, category: str, label: str) -> list[str]:
        """Return every incident reference matching a normalized label."""
        return sorted(
            identifier for identifier, record in getattr(self, category).items() if label_key(record['label']) == label
        )

    def choices(self, category: str) -> list[dict[str, str]]:
        """Return stable public ID and label choices for unresolved draft fields."""
        return [
            {'id': identifier, 'label': record['label']}
            for identifier, record in sorted(getattr(self, category).items())
        ]

    def snapshot(self, entries: list[dict[str, Any]], *, action: str) -> dict[str, dict[str, Any]]:
        """Validate and capture only the destination references used by the proposed entries."""
        selected: dict[str, set[str]] = {'services': set(), 'statuses': set(), 'severities': set(), 'impacts': set()}
        for entry in entries:
            selected['statuses'].add(entry['status_id'])
            selected['severities'].add(entry['severity_id'])
            for affected in entry['impacted_services']:
                selected['services'].add(affected['service_id'])
                selected['impacts'].add(affected['impact_id'])
        result: dict[str, dict[str, Any]] = {}
        for category, identifiers in selected.items():
            inventory = getattr(self, category)
            if identifiers - inventory.keys():
                raise invalid(
                    action,
                    f'The proposal uses a reference outside the incident page {category}.',
                    {'page_id': self.page_id},
                )
            result[category] = {identifier: inventory[identifier] for identifier in sorted(identifiers)}
        return result


def load_references(client: PagerDutyClient, page_id: str) -> PageReferences:
    """Read the entire destination reference inventory and exclude maintenance-only choices."""
    inventories: dict[str, dict[str, Any]] = {}
    for category in ('services', 'statuses', 'severities', 'impacts'):
        filters = {} if category == 'services' else {'post_type': 'incident'}

        def fetch(continuation: dict[str, Any]) -> dict[str, Any]:
            """Read the next page for the current reference category."""
            return dispatch(
                client, 'browse_status_pages', f'list_{category}', page_id=page_id, filters={**filters, **continuation}
            )

        inventory: dict[str, Any] = {}
        for record in iter_records(fetch, category):
            if 'status_page' in record and reference_id(record['status_page']) != page_id:
                raise malformed(
                    'load_references', 'PagerDuty returned metadata for a different page.', {'page_id': page_id}
                )
            if category != 'services' and record.get('post_type', 'incident') != 'incident':
                continue
            identifier = reference_id(record)
            label = record.get('name' if category == 'services' else 'description')
            if identifier is None or identifier in inventory or not isinstance(label, str) or not label.strip():
                raise malformed(
                    'load_references',
                    'PagerDuty returned invalid or duplicate status page metadata.',
                    {'page_id': page_id},
                )
            inventory[identifier] = {'label': label}
            if category == 'services':
                inventory[identifier]['business_service_id'] = reference_id(record.get('business_service'))
        inventories[category] = inventory
    return PageReferences(page_id=page_id, **inventories)


def _public_entry(update: dict[str, Any]) -> dict[str, Any]:
    """Extract comparison and write fields from a verified PagerDuty update."""
    return {
        'id': update['id'],
        'reviewed_status': update['reviewed_status'],
        'notify_subscribers': update.get('notify_subscribers'),
        'message': update['message'],
        'reported_at': update['reported_at'],
        'status_id': reference_id(update['status']),
        'severity_id': reference_id(update['severity']),
        'impacted_services': [
            {'service_id': reference_id(item['service']), 'impact_id': reference_id(item['impact'])}
            for item in update['impacted_services']
        ],
        'update_frequency_ms': update['update_frequency_ms'],
    }


def read_snapshot(client: PagerDutyClient, page_id: str, post_id: str) -> dict[str, Any]:
    """Read a complete incident snapshot without preserving internal provider metadata."""
    timeline = read_timeline(client, page_id, post_id)
    post = timeline['post']
    if post['post_type'] != 'incident':
        raise invalid(
            'read_history', 'History changes require an incident post.', {'page_id': page_id, 'post_id': post_id}
        )
    return {
        'post_id': post_id,
        'title': post['title'],
        'post_type': post['post_type'],
        'starts_at': post.get('starts_at'),
        'ends_at': post.get('ends_at'),
        'entries': [_public_entry(update) for update in timeline['updates']],
    }


def validate_title(title: Any, *, action: str) -> str:
    """Require a nonblank public title within the status page title limit."""
    if not isinstance(title, str) or not title.strip() or len(title) > _TITLE_LIMIT:
        raise invalid(action, f'The public title must be between 1 and {_TITLE_LIMIT} characters.')
    return title


def validate_past(timestamp: str, *, action: str) -> datetime:
    """Return a historical instant while rejecting malformed or future input."""
    try:
        value = instant(timestamp, exact=True)
    except ValueError:
        raise invalid(action, 'Use a timezone-aware RFC 3339 timestamp at microsecond precision or less.') from None
    if value > datetime.now(UTC):
        raise invalid(action, 'Historical timestamps cannot be in the future.')
    return value


def validate_entry(raw: Any, *, action: str) -> dict[str, Any]:
    """Validate a new historical entry without ever accepting a notification override."""
    try:
        item = HistoryEntry.model_validate(raw).model_dump(mode='json')
    except ValidationError:
        raise invalid(
            action, f'Check the update fields, including the required timestamp and {_MESSAGE_LIMIT}-character limit.'
        ) from None
    validate_past(item['reported_at'], action=action)
    return item


def validate_patch(raw: Any) -> dict[str, Any]:
    """Validate changed keys and preserve the distinction between absent fields and explicit null."""
    try:
        changes = HistoryEntryPatch.model_validate(raw).model_dump(mode='json', exclude_unset=True)
    except ValidationError:
        raise invalid('edit_update', 'Supply writable changes. Only update_frequency_ms can be cleared.') from None
    if 'reported_at' in changes:
        validate_past(changes['reported_at'], action='edit_update')
    service_ids = [affected['service_id'] for affected in changes.get('impacted_services', [])]
    if len(service_ids) != len(set(service_ids)):
        raise invalid('edit_update', 'List each affected service only once.')
    return changes


def new_timeline(title: Any, entries: Any, references: PageReferences) -> dict[str, Any]:
    """Validate a new historical post's content, chronology and resolved final status."""
    title = validate_title(title, action='create')
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_POST_UPDATES:
        raise invalid('create', f'Provide between 1 and {MAX_POST_UPDATES} historical updates.')
    checked = [validate_entry(item, action='create') for item in entries]
    dates = [instant(item['reported_at'], exact=True) for item in checked]
    if dates != sorted(dates):
        raise invalid('create', 'Order updates chronologically using their timestamps.')
    validate_no_duplicates(checked, action='create')
    references.snapshot(checked, action='create')
    if checked[-1]['status_id'] not in references.by_label('statuses', 'resolved'):
        raise invalid('create', 'The final update of a new historical post must have a resolved incident status.')
    return {
        'post_id': None,
        'title': title,
        'post_type': 'incident',
        'starts_at': None,
        'ends_at': None,
        'entries': checked,
    }


def entry_signature(entry: dict[str, Any]) -> tuple[Any, ...]:
    """Compare public update content, ignoring delivery policy and provider IDs."""
    return (
        entry['message'],
        instant(entry['reported_at'], exact=True),
        entry['status_id'],
        entry['severity_id'],
        tuple(sorted((item['service_id'], item['impact_id']) for item in entry['impacted_services'])),
        entry.get('update_frequency_ms'),
    )


def validate_no_duplicates(entries: list[dict[str, Any]], *, action: str) -> None:
    """Refuse timelines containing repeated updates with the same public content and instant."""
    if len({entry_signature(item) for item in entries}) != len(entries):
        raise invalid(action, 'The proposed history includes a duplicate update.')


def same_contents(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Compare the title and ordered public contents without depending on wire formatting."""
    return left['title'] == right['title'] and tuple(map(entry_signature, left['entries'])) == tuple(
        map(entry_signature, right['entries'])
    )


def same_snapshot(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Compare complete persisted state, including IDs, review state and notification fields."""
    keys = ('post_id', 'post_type', 'starts_at', 'ends_at')
    if any(left.get(key) != right.get(key) for key in keys) or not same_contents(left, right):
        return False
    identity_fields = ('id', 'reviewed_status', 'notify_subscribers')
    return all(
        all(a.get(field) == b.get(field) for field in identity_fields)
        for a, b in zip(left['entries'], right['entries'], strict=True)
    )
