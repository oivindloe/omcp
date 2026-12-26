# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""PagerDuty schedule operations for legacy layers and v3 rotations and shifts."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from .incidents import UserReference
from .operations import (
    Group,
    Operation,
    Payload,
    ResourceId,
    Text,
    Timestamp,
    Variants,
    get,
    instant,
)

_V2 = '/schedules'
_V2_SCHEDULE = _V2 + '/{schedule_id}'
_V3 = '/v3/schedules'
_V3_SCHEDULE = _V3 + '/{schedule_id}'
_ROTATIONS = _V3_SCHEDULE + '/rotations'
_ROTATION = _ROTATIONS + '/{rotation_id}'
_EVENTS = _ROTATION + '/events'
_EVENT = _EVENTS + '/{event_id}'
_SHIFTS = _V3_SCHEDULE + '/custom_shifts'
_SHIFT = _SHIFTS + '/{custom_shift_id}'
_V2_OVERRIDES = _V2_SCHEDULE + '/overrides'
_V3_OVERRIDES = _V3_SCHEDULE + '/overrides'
_WINDOW = ('since', 'until')
_SHIFT_FILTERS = 'since until time_zone overflow'
_V3_PAGE = 'offset limit'
_Positive = Annotated[int, Field(ge=1)]


class TeamReference(Payload):
    """Identify the team owning a v3 schedule."""

    id: ResourceId
    type: Literal['team_reference']


class LayerUser(Payload):
    """Associate a user with a legacy layer's ordered rotation."""

    user: UserReference


class Restriction(Payload):
    """Limit a layer to a recurring time window in its time zone."""

    type: Literal['daily_restriction', 'weekly_restriction']
    duration_seconds: _Positive
    start_time_of_day: Annotated[str, Field(pattern=r'^(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d$')]
    start_day_of_week: Annotated[int, Field(ge=1, le=7)] | None = None

    @model_validator(mode='after')
    def match_restriction_type(self) -> Self:
        """Require an ISO weekday only for weekly restrictions."""
        if (self.type == 'weekly_restriction') != (self.start_day_of_week is not None):
            raise ValueError('Use start_day_of_week for weekly restrictions')
        return self


class ScheduleLayer(Payload):
    """Define a scheduled rotation using the legacy layers API."""

    id: ResourceId | None = None
    start: Timestamp
    end: Timestamp | None = None
    users: Annotated[list[LayerUser], Field(min_length=1)]
    restrictions: list[Restriction] | None = None
    rotation_virtual_start: Timestamp
    rotation_turn_length_seconds: _Positive
    name: Text | None = None


class LegacySchedule(Payload):
    """Create or update a schedule containing legacy schedule layers."""

    type: Literal['schedule']
    time_zone: Text
    name: Text | None = None
    description: str | None = None
    schedule_layers: list[ScheduleLayer] | None = None


class ScheduleV3(Payload):
    """Update configuration on a schedule that uses v3 rotations."""

    name: Text | None = None
    time_zone: Text
    description: str | None = None
    teams: list[TeamReference] | None = None


class CreateScheduleV3(ScheduleV3):
    """Create a named schedule with a time zone and optional team references."""

    name: Text


class ZonedDateTime(Payload):
    """Describe an instant together with the local zone used for recurrence."""

    date_time: Timestamp
    time_zone: Text


class ShiftMember(Payload):
    """Identify a user member or a deliberately empty slot."""

    type: Literal['user_member', 'empty_member']
    user_id: ResourceId | None = None

    @model_validator(mode='after')
    def match_member_type(self) -> Self:
        """Ensure a user ID is supplied only for a user member."""
        if (self.type == 'user_member') != (self.user_id is not None):
            raise ValueError('Use user_id for user members')
        return self


class AssignmentStrategy(Payload):
    """Define how the members take turns on the rotation."""

    type: Literal['rotating_member_assignment_strategy', 'every_member_assignment_strategy']
    shifts_per_member: _Positive | None = None
    members: Annotated[list[ShiftMember], Field(min_length=1, max_length=60)]


class RotationEvent(Payload):
    """Create or replace a recurring assignment in a v3 schedule rotation."""

    name: Text
    start_time: ZonedDateTime
    end_time: ZonedDateTime
    effective_since: Timestamp
    effective_until: Timestamp | None = None
    recurrence: list[Text]
    assignment_strategy: AssignmentStrategy

    @model_validator(mode='after')
    def validate_windows(self) -> Self:
        """Reject inverted shift or effective windows before contacting PagerDuty."""
        if instant(self.start_time.date_time) >= instant(self.end_time.date_time):
            raise ValueError('A rotation event end must follow its start')
        if self.effective_until is not None and instant(self.effective_since) >= instant(self.effective_until):
            raise ValueError('A rotation event must end after it becomes effective')
        return self


class ShiftAssignment(Payload):
    """Assign one v3 member to a custom shift."""

    type: Literal['shift_assignment']
    member: ShiftMember


class ShiftWindow(Payload):
    """Define an ordered time window for a custom shift or override."""

    start_time: Timestamp
    end_time: Timestamp

    @model_validator(mode='after')
    def validate_window(self) -> Self:
        """Require the shift to end after its start."""
        if instant(self.start_time) >= instant(self.end_time):
            raise ValueError('A shift end must follow its start')
        return self


class CustomShift(ShiftWindow):
    """Describe one custom shift and its assigned member."""

    type: Literal['custom_shift']
    assignments: Annotated[list[ShiftAssignment], Field(min_length=1, max_length=1)]


class CustomShifts(Payload):
    """Create one or more shifts while preserving the API's per-item results."""

    custom_shifts: Annotated[list[CustomShift], Field(min_length=1)]


class CreateOverrideV3(ShiftWindow):
    """Override a v3 member for a specific rotation or custom shift."""

    type: Literal['override_shift'] | None = None
    rotation_id: ResourceId | None = None
    custom_shift_id: ResourceId | None = None
    overridden_member: ShiftMember
    overriding_member: ShiftMember

    @model_validator(mode='after')
    def validate_shift(self) -> Self:
        """Require each override to target exactly one rotation or custom shift."""
        if (self.rotation_id is None) == (self.custom_shift_id is None):
            raise ValueError('Choose a rotation or a custom shift')
        return self


class OverrideV3(ShiftWindow):
    """Update the members and window of an existing v3 override."""

    type: Literal['override_shift']
    overridden_member: ShiftMember | None = None
    overriding_member: ShiftMember


class OverridesV3(Payload):
    """Create one or more v3 overrides with per-item results."""

    overrides: Annotated[list[CreateOverrideV3], Field(min_length=1)]


class LegacyOverride(Payload):
    """Assign a user to a window on a legacy schedule."""

    start: Timestamp
    end: Timestamp
    user: UserReference
    time_zone: Text | None = None

    @model_validator(mode='after')
    def validate_window(self) -> Self:
        """Require the override to end after its start."""
        if instant(self.start) >= instant(self.end):
            raise ValueError('An override end must follow its start')
        return self


class LegacyOverrides(Payload):
    """Submit legacy overrides in PagerDuty's batch-shaped envelope."""

    overrides: Annotated[list[LegacyOverride], Field(min_length=1)]


GROUPS: dict[str, Group] = {
    'browse_schedules': {
        'list': Variants(
            'version',
            {
                'v2': get(
                    _V2,
                    'query include[] time_zone include_next_oncall_for_user since until team_ids[]',
                    paged=True,
                    include=('schedule_layers', 'overrides_subschedule', 'final_schedule'),
                ),
                'v3': get(_V3, 'query team_ids[] user_id', paged=True),
            },
        ),
        'get': Variants(
            'version',
            {
                'v2': get(_V2_SCHEDULE, 'time_zone since until overflow include_next_oncall_for_user'),
                'v3': get(
                    _V3_SCHEDULE, 'since until time_zone overflow include[]', include=('final_schedule', 'users')
                ),
            },
        ),
        'list_users': get(_V2_SCHEDULE + '/users', 'since until'),
        'list_oncalls': get(
            '/oncalls',
            'time_zone include[] user_ids[] escalation_policy_ids[] schedule_ids[] since until earliest',
            paged=True,
            include=('escalation_policies', 'users', 'schedules'),
        ),
        'list_rotations': get(_ROTATIONS, _V3_PAGE, limit=(1, 1000)),
        'get_rotation': get(_ROTATION),
        'list_rotation_events': get(_EVENTS, _V3_PAGE, limit=(1, 1000)),
        'get_rotation_event': get(_EVENT),
        'list_custom_shifts': get(_SHIFTS, _SHIFT_FILTERS, required=_WINDOW),
        'get_custom_shift': get(_SHIFT),
        'list_overrides': Variants(
            'version',
            {
                'v2': get(_V2_OVERRIDES, 'since until editable overflow', required=_WINDOW),
                'v3': get(_V3_OVERRIDES, _SHIFT_FILTERS, required=_WINDOW),
            },
        ),
        'get_override': get(_V3_OVERRIDES + '/{override_id}'),
    },
    'manage_schedules': {
        'create': Variants(
            'version',
            {
                'v2': Operation('POST', _V2, 'overflow', body=LegacySchedule, envelope='schedule'),
                'v3': Operation('POST', _V3, body=CreateScheduleV3, envelope='schedule'),
            },
        ),
        'update': Variants(
            'version',
            {
                'v2': Operation('PUT', _V2_SCHEDULE, 'overflow', body=LegacySchedule, envelope='schedule'),
                'v3': Operation('PUT', _V3_SCHEDULE, body=ScheduleV3, envelope='schedule'),
            },
        ),
        'delete_schedule_v3': Operation('DELETE', _V3_SCHEDULE),
        'create_rotation': Operation('POST', _ROTATIONS, empty_body=True),
        'delete_rotation': Operation('DELETE', _ROTATION),
        'create_rotation_event': Operation('POST', _EVENTS, body=RotationEvent, envelope='event'),
        'update_rotation_event': Operation('PUT', _EVENT, body=RotationEvent, envelope='event'),
        'delete_rotation_event': Operation('DELETE', _EVENT),
        'create_custom_shifts': Operation('POST', _SHIFTS, body=CustomShifts),
        'update_custom_shift': Operation('PUT', _SHIFT, body=CustomShift, envelope='custom_shift'),
        'delete_custom_shift': Operation('DELETE', _SHIFT),
        'create_overrides': Operation('POST', _V3_OVERRIDES, body=OverridesV3),
        'update_override': Operation('PUT', _V3_OVERRIDES + '/{override_id}', body=OverrideV3, envelope='override'),
        'delete_override': Variants(
            'version',
            {
                'v2': Operation('DELETE', _V2_OVERRIDES + '/{override_id}'),
                'v3': Operation('DELETE', _V3_OVERRIDES + '/{override_id}'),
            },
        ),
        'create_override': Operation('POST', _V2_OVERRIDES, body=LegacyOverrides),
    },
}
