# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Validate grouped MCP actions and dispatch only to fixed PagerDuty REST operations."""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from string import Formatter
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    JsonValue,
    StringConstraints,
    ValidationError,
)
from tool_guard import ToolFailure

from .client import PagerDutyClient, valid_id

JsonObject = dict[str, JsonValue]
FilterAtom = str | int | bool
Filters = dict[str, FilterAtom | list[str]]
Query = list[tuple[str, str | int | bool]]
JsonResult = dict[str, Any]

_OFFSET = 'limit offset total'
_BOOL_FIELDS = frozenset({'total', 'earliest', 'overflow', 'editable', 'is_overview'})
_DATE_FIELDS = frozenset({'since', 'until'})
_TIMESTAMP = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.(?P<fraction>\d+))?(?:Z|[+-]\d{2}:\d{2})')


def require_id(value: str) -> str:
    """Reject ID values outside the REST path segment format."""
    if not valid_id(value):
        raise ValueError('Expected a PagerDuty resource ID')
    return value


def instant(value: str, *, exact: bool = False) -> datetime:
    """Parse RFC 3339 and optionally reject values requiring submicrosecond rounding."""
    match = _TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError('Expected an RFC 3339 timestamp with a timezone')
    fraction = match['fraction'] or ''
    # datetime otherwise silently truncates any digits after the sixth place.
    # Extra zeros are exactly representable and safe to compare.
    if exact and fraction[6:].strip('0'):
        raise ValueError('Timestamp exceeds supported microsecond precision')
    return datetime.fromisoformat(value)


def _timestamp(value: str) -> str:
    """Validate a timestamp while retaining the operator's offset for the request."""
    instant(value)
    return value


ResourceId = Annotated[str, AfterValidator(require_id)]
Timestamp = Annotated[str, AfterValidator(_timestamp)]
Text = Annotated[str, StringConstraints(min_length=1, pattern=r'\S')]


class Payload(BaseModel):
    """Validate PagerDuty request fields strictly and reject unrecognized fields."""

    model_config = ConfigDict(extra='forbid', strict=True)


def invalid(action: str, message: str, ids: Mapping[str, Any] | None = None) -> ToolFailure:
    """Describe a local validation failure with an allowlisted message and safe identifiers."""
    return ToolFailure(
        {
            'error': {
                'kind': 'invalid',
                'action': action,
                'message': message,
                'ids': {name: value for name, value in (ids or {}).items() if valid_id(value)},
            },
        }
    )


def malformed(action: str, message: str, ids: Mapping[str, Any]) -> ToolFailure:
    """Describe an incomplete or contradictory upstream result without returning its private contents."""
    return ToolFailure({'error': {'kind': 'malformed', 'action': action, 'message': message, 'ids': dict(ids)}})


def _filter_value(
    key: str,
    value: Any,
    allowed: tuple[str, ...],
    *,
    limit: tuple[int, int],
    csv_sort: bool,
) -> Query:
    """Validate and encode one public filter using the documented PagerDuty wire format."""
    repeated = key.endswith('[]')
    base = key.removesuffix('[]')
    if repeated or (base == 'sort_by' and csv_sort and isinstance(value, list)):
        values = value if isinstance(value, list) else [value]
        if not values or not all(isinstance(item, str) and item.strip() for item in values):
            raise ValueError('Expected a nonempty list of strings')
        if allowed and any(item not in allowed for item in values):
            raise ValueError('Unsupported filter value')
        if base.endswith('_ids') or base == 'status':
            for item in values:
                require_id(item)
        if not repeated:
            if len(values) > 2 or len(set(values)) != len(values):
                raise ValueError('Expected at most two distinct sort keys')
            return [(key, ','.join(values))]
        return [(key, item) for item in values]

    if base in _BOOL_FIELDS:
        if type(value) is not bool:
            raise ValueError('Expected a boolean')
    elif base in ('offset', 'limit'):
        minimum, maximum = (0, 2**31 - 1) if base == 'offset' else limit
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError('Integer filter outside supported range')
    elif not isinstance(value, str) or not value.strip() or (allowed and value not in allowed):
        raise ValueError('Unsupported filter value')
    elif base in _DATE_FIELDS:
        instant(value)
    elif base.endswith('_id') or base in ('reassignment_team', 'include_next_oncall_for_user'):
        require_id(value)
    return [(key, value)]


@dataclass(frozen=True, slots=True)
class Operation:
    """One REST contract with an optional domain-specific request implementation."""

    method: str
    path: str
    query: str = ''
    choices: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    required_query: tuple[str, ...] = ()
    limit: tuple[int, int] = (1, 100)
    csv_sort: bool = False
    body: type[Payload] | None = None
    envelope: str | None = None
    actor: bool = False
    empty_body: bool = False
    optional_body: bool = False
    extra_ids: tuple[str, ...] = ()
    required_extra: tuple[str, ...] = ()
    handler: Callable[..., JsonResult] | None = None

    @property
    def path_ids(self) -> tuple[str, ...]:
        """Find the explicit identifiers required by this literal endpoint template."""
        return tuple(name for _, name, _, _ in Formatter().parse(self.path) if name is not None)

    def describe(self) -> str:
        """Summarize accepted inputs directly from the route and payload definition."""
        parts = [f'{name} (required)' for name in self.path_ids + self.required_extra]
        parts.extend(name for name in self.extra_ids if name not in self.required_extra)
        if self.query:
            filters = []
            for name in self.query.split():
                base = name.removesuffix('[]')
                options = self.choices.get(base)
                repeatable = name.endswith('[]') or (base == 'sort_by' and self.csv_sort)
                kind = (
                    list(options)
                    if options
                    else (
                        'RFC 3339'
                        if base in _DATE_FIELDS
                        else 'bool' if base in _BOOL_FIELDS else 'integer' if base in ('limit', 'offset') else 'string'
                    )
                )
                required = '' if base in self.required_query else '?'
                filters.append(f'{base}{required}: {kind}' + (' (repeatable)' if repeatable else ''))
            parts.append(f"filters {{{', '.join(filters)}}}")
        if self.body:
            parts.append(f'body: {self.body.__name__}' + ('?' if self.optional_body else ''))
        return ', '.join(parts) or 'no extra inputs'

    def invoke(self, client: PagerDutyClient, action: str, inputs: dict[str, Any]) -> JsonResult:
        """Validate the full combination before any actor lookup or upstream request."""
        path_ids = self.path_ids
        ids = {name: inputs.pop(name) for name in path_ids + self.extra_ids if name in inputs}
        if not all(name in ids for name in path_ids + self.required_extra) or not all(
            valid_id(value) for value in ids.values()
        ):
            needed = ', '.join(path_ids + self.required_extra)
            raise invalid(action, f'Provide valid resource IDs for this action. Required IDs are {needed}.', ids)
        filters = inputs.pop('filters', {})
        value = inputs.pop('body', None)
        if inputs:
            raise invalid(action, 'Some arguments do not apply to this action.', ids)
        params = self._query_params(action, filters, ids)
        wire_body = self._body(action, value, ids)
        if self.handler:
            return self.handler(client, action=action, ids=ids, params=params, body=wire_body)
        return client.request(
            self.method, self.path, action=action, ids=ids, params=params, body=wire_body, actor=self.actor
        )

    def _query_params(self, action: str, filters: Any, ids: dict[str, str]) -> Query:
        """Enforce per-action query keys, types and required windows."""
        keys = {name.removesuffix('[]'): name for name in self.query.split()}
        if not isinstance(filters, dict) or filters.keys() - keys.keys() or set(self.required_query) - filters.keys():
            raise invalid(action, 'Check the supported filters and supply all required filters.', ids)
        try:
            if 'since' in filters and 'until' in filters and instant(filters['since']) > instant(filters['until']):
                raise ValueError('Reversed time window')
            if 'before' in filters and 'after' in filters:
                raise ValueError('Conflicting cursors')
            if 'date_range' in filters and filters.keys() & _DATE_FIELDS:
                raise ValueError('Conflicting date range filters')
            params: Query = []
            for key, value in filters.items():
                params.extend(
                    _filter_value(keys[key], value, self.choices.get(key, ()), limit=self.limit, csv_sort=self.csv_sort)
                )
            return params
        except ValueError:
            raise invalid(action, 'A filter value or date window is invalid for this action.', ids) from None

    def _body(self, action: str, body: Any, ids: dict[str, str]) -> dict[str, Any] | None:
        """Build only the documented JSON envelope after validating the writable fields."""
        if self.body is None:
            if body is not None and (not self.empty_body or body != {}):
                raise invalid(action, 'This action does not accept a request body.', ids)
            return {} if self.empty_body else None
        if body is None and self.optional_body:
            return None
        if not isinstance(body, dict):
            raise invalid(action, 'Supply an object for the request body.', ids)
        try:
            checked = self.body.model_validate(body).model_dump(exclude_unset=True, mode='json')
        except ValidationError:
            raise invalid(action, f'Check the fields and types in the {self.body.__name__} body.', ids) from None
        return {self.envelope: checked} if self.envelope else checked


def get(
    path: str,
    query: str = '',
    *,
    paged: bool = False,
    required: tuple[str, ...] = (),
    limit: tuple[int, int] = (1, 100),
    csv_sort: bool = False,
    **choices: tuple[str, ...],
) -> Operation:
    """Declare a fixed GET route with its supported filters."""
    parts = ' '.join((query, _OFFSET)) if paged else query
    return Operation('GET', path, parts, choices=choices, required_query=required, limit=limit, csv_sort=csv_sort)


@dataclass(frozen=True, slots=True)
class Variants:
    """Select distinct REST operations for an action by an explicit switch or ID presence."""

    parameter: str
    operations: Mapping[str, Operation]
    by_id_presence: bool = False

    def select(self, action: str, inputs: dict[str, Any]) -> Operation:
        """Select a version, context mode or single versus batch endpoint."""
        choice = (
            ('single' if self.parameter in inputs else 'batch')
            if self.by_id_presence
            else inputs.pop(self.parameter, None)
        )
        if not isinstance(choice, str) or choice not in self.operations:
            raise invalid(action, f"Choose {self.parameter} from {', '.join(self.operations)}.")
        return self.operations[choice]


Group = dict[str, Operation | Variants]


@cache
def _groups() -> dict[str, Group]:
    """Load per-domain contracts after their shared dispatch types are defined."""
    from . import incidents, pages, resources, schedules

    return {**incidents.GROUPS, **schedules.GROUPS, **resources.GROUPS, **pages.GROUPS}


def _schema_type(schema: dict[str, Any]) -> str:
    """Render a readable field type from the validated model's JSON schema."""
    if '$ref' in schema:
        return schema['$ref'].rsplit('/', 1)[-1]
    if 'enum' in schema:
        return ' | '.join(map(repr, schema['enum']))
    if 'const' in schema:
        return repr(schema['const'])
    if 'anyOf' in schema:
        return ' | '.join(_schema_type(option) for option in schema['anyOf'])
    if schema.get('type') == 'array':
        return f"list[{_schema_type(schema['items'])}]"
    return schema.get('type', 'JSON')


def describe_group(tool: str, purpose: str, example: str) -> str:
    """Build discoverable action documentation from the same route contracts used for dispatch."""
    lines = [purpose, '', 'Fields marked ? are optional. Use an object for filters and body.', '', 'Actions:']
    payloads: dict[str, dict[str, Any]] = {}
    for action, route in _groups()[tool].items():
        variants = route.operations if isinstance(route, Variants) else {'': route}
        for selector, op in variants.items():
            selection = f' ({route.parameter}={selector})' if isinstance(route, Variants) else ''
            if isinstance(route, Variants) and route.by_id_presence:
                selection = ' (with incident_id)' if selector == 'single' else ' (batch without incident_id)'
            lines.append(f'- {action}{selection}: {op.describe()}')
            if op.body and op.body.__name__ not in payloads:
                schema = op.body.model_json_schema()
                payloads.update(schema.pop('$defs', {}))
                payloads[op.body.__name__] = schema
    if payloads:
        lines.extend(('', 'Body fields:'))
        for name, schema in sorted(payloads.items()):
            required = schema.get('required', ())
            fields = ', '.join(
                f"{key}{'' if key in required else '?'}: {_schema_type(item)}"
                for key, item in schema.get('properties', {}).items()
            )
            lines.append(f'- {name}: {{{fields}}}')
    return '\n'.join([*lines, '', f'Example: {example}'])


def dispatch(client: PagerDutyClient, tool: str, action: str, **inputs: Any) -> JsonResult:
    """Validate an MCP action and execute its fixed operation without dropping response metadata."""
    route = _groups().get(tool, {}).get(action)
    if route is None:
        raise invalid(action, 'Unsupported PagerDuty action.')
    supplied = {name: value for name, value in inputs.items() if value is not None}
    if isinstance(route, Variants):
        route = route.select(action, supplied)
    return route.invoke(client, action, supplied)
