# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Apply a confirmed historical proposal once and reconcile the resulting PagerDuty state."""

from _thread import LockType
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from tool_guard import ToolFailure

from .client import PagerDutyClient
from .pages import write_once
from .preview import PreviewStore, check_candidates
from .timeline import (
    load_references,
    read_snapshot,
    reference_id,
    same_contents,
    same_snapshot,
)

_RECONCILE = (
    'Use browse_status_pages to inspect the target post and its updates. '
    'For a new post without an ID, look for the title and first reported timestamp. '
    'Check the current state before creating another preview.'
)


@dataclass(slots=True)
class _PageLock:
    """Track a page lock and all callers holding or waiting for it."""

    mutex: LockType = field(default_factory=Lock)
    users: int = 0


class PageApplyLocks:
    """Serialize competing applies to one page without blocking other pages."""

    def __init__(self) -> None:
        """Keep locks only for pages with active or waiting applies."""
        self._entries: dict[str, _PageLock] = {}
        self._registry = Lock()

    @contextmanager
    def hold(self, page_id: str) -> Iterator[None]:
        """Hold the page lock across all rechecks, the write and readback."""
        with self._registry:
            entry = self._entries.setdefault(page_id, _PageLock())
            entry.users += 1
        try:
            with entry.mutex:
                yield
        finally:
            with self._registry:
                entry.users -= 1
                if entry.users == 0:
                    del self._entries[page_id]


def _result(proposal: dict[str, Any], status: str, **details: Any) -> dict[str, Any]:
    """Return identifiers common to every mutation disposition."""
    return {
        'status': status,
        'action': proposal['action'],
        'page_id': proposal['page_id'],
        'post_id': proposal['post_id'],
        'update_id': proposal['update_id'],
        **details,
    }


def _blocked(proposal: dict[str, Any], kind: str, message: str) -> ToolFailure:
    """Represent a safe refusal before any write has been attempted."""
    return ToolFailure(
        {
            'error': {
                'kind': kind,
                'message': message,
                'action': proposal['action'],
                'page_id': proposal['page_id'],
                'post_id': proposal['post_id'],
                'update_id': proposal['update_id'],
            }
        }
    )


def _validate_confirmation(
    proposal: dict[str, Any], confirm: bool, page_id: str | None, post_id: str | None, update_id: str | None
) -> None:
    """Require a literal confirmation and exact IDs on any destructive request."""
    if confirm is not True:
        raise _blocked(proposal, 'confirmation_required', 'Obtain operator approval and provide confirm=true.')
    supplied = {'page_id': page_id, 'post_id': post_id, 'update_id': update_id}
    changes = {name for name, identifier in supplied.items() if identifier is not None and identifier != proposal[name]}
    if changes:
        raise _blocked(proposal, 'confirmation_mismatch', 'The supplied IDs do not match the saved preview.')
    if proposal['action'] in ('delete_post', 'delete_update'):
        if page_id is None or post_id is None or (proposal['action'] == 'delete_update' and update_id is None):
            raise _blocked(proposal, 'confirmation_required', 'Repeat the exact target IDs to confirm deletion.')


def recheck_destination(client: PagerDutyClient, proposal: dict[str, Any]) -> None:
    """Fail closed when a destination reference, duplicate candidate or saved target has changed."""
    page_id = proposal['page_id']
    after = proposal['after']
    references = load_references(client, page_id)
    try:
        current_refs = references.snapshot(after['entries'] if after else [], action=proposal['action'])
    except ToolFailure:
        raise _blocked(proposal, 'stale_preview', 'A reference is no longer available. Create a new preview.') from None
    if current_refs != proposal['references']:
        raise _blocked(proposal, 'stale_preview', 'The destination references changed. Create a new preview.')
    if proposal['action'] == 'create':
        if check_candidates(client, page_id, after, proposal['source_id']):
            raise _blocked(
                proposal, 'stale_preview', 'A matching post appeared after preview. Inspect it before continuing.'
            )
    else:
        current = read_snapshot(client, page_id, proposal['post_id'])
        if not same_snapshot(current, proposal['before']):
            raise _blocked(proposal, 'stale_preview', 'The target post or its updates changed. Create a new preview.')


def _unverified(proposal: dict[str, Any], message: str, **details: Any) -> dict[str, Any]:
    """Describe an acknowledged write when the stored result cannot be verified."""
    return _result(proposal, 'unverified', message=message, guidance=_RECONCILE, **details)


def _response_ids(proposal: dict[str, Any], response: dict[str, Any]) -> tuple[str | None, str | None, list[str], bool]:
    """Extract safe write response IDs and check they describe the approved destination."""
    post_id = proposal['post_id']
    update_id = proposal['update_id']
    action = proposal['action']
    if action in ('create', 'edit_title'):
        post = response.get('post')
        returned = reference_id(post)
        if returned is None or (post_id is not None and returned != post_id):
            return post_id, update_id, [], False
        post_id = returned
        if 'status_page' in post and reference_id(post['status_page']) != proposal['page_id']:
            return None if action == 'create' else post_id, update_id, [], False
        updates = post.get('updates', [])
        if not isinstance(updates, list):
            return post_id, update_id, [], False
        identifiers = [reference_id(record) for record in updates]
        known = [identifier for identifier in identifiers if identifier is not None]
        return post_id, update_id, known, len(set(known)) == len(identifiers)

    update = response.get('post_update')
    returned = reference_id(update)
    if returned is None or (update_id is not None and update_id != returned):
        return post_id, update_id, [], False
    if 'post' in update and reference_id(update['post']) != post_id:
        return post_id, update_id, [], False
    return post_id, returned, [returned], True


def _matches(proposal: dict[str, Any], actual: dict[str, Any], update_id: str | None, known_ids: list[str]) -> bool:
    """Compare the intended writable state and maintain unaffected update identities and review states."""
    expected = proposal['after']
    if any(expected[key] != actual[key] for key in ('post_type', 'starts_at', 'ends_at')) or not same_contents(
        expected, actual
    ):
        return False
    ids = {entry['id'] for entry in actual['entries']}
    if set(known_ids) - ids:
        return False
    for index, (before, saved) in enumerate(zip(expected['entries'], actual['entries'], strict=True)):
        target_write = update_id is not None and index == proposal['position']
        expected_id = update_id if target_write else before.get('id')
        if expected_id is not None and saved['id'] != expected_id:
            return False
        if target_write and proposal['action'] == 'add_update':
            if any(entry['id'] == update_id for entry in proposal['before']['entries']):
                return False
        if target_write or proposal['action'] == 'create':
            if saved.get('notify_subscribers') is not False:
                return False
        elif before.get('reviewed_status') != saved['reviewed_status'] or before.get('notify_subscribers') != saved.get(
            'notify_subscribers'
        ):
            return False
    return True


def _review_status(action: str, update_id: str | None, states: dict[str, str]) -> str:
    """Classify review for the published material, excluding unrelated pending updates."""
    if update_id is not None:
        affected = {states[update_id]}
    else:
        affected = set(states.values())
        if action == 'edit_title' and 'approved' in affected:
            return 'verified'
    if 'rejected' in affected:
        return 'rejected'
    if 'not_reviewed' in affected:
        return 'pending_approval'
    return 'verified'


def reconcile(client: PagerDutyClient, proposal: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Verify persisted history by reading the exact post once, never repeating the mutation."""
    if proposal['action'] in ('delete_post', 'delete_update'):
        if result.get('status') != 204:
            return _unverified(proposal, 'PagerDuty returned an unexpected deletion response.', service_result=result)
        return _result(proposal, 'deleted', service_result={'status': 204})

    post_id, update_id, known_ids, valid = _response_ids(proposal, result)
    details: dict[str, Any] = {'post_id': post_id, 'update_id': update_id, 'update_ids': known_ids}
    if not valid or post_id is None:
        return _unverified(proposal, 'PagerDuty did not confirm the expected resource identifiers.', **details)
    try:
        actual = read_snapshot(client, proposal['page_id'], post_id)
    except ToolFailure as exc:
        return _unverified(
            proposal,
            'The request was acknowledged, but the saved timeline could not be read.',
            **details,
            read_failure=exc.payload['error'],
        )

    states = {item['id']: item['reviewed_status'] for item in actual['entries']}
    details['update_ids'] = list(dict.fromkeys([*states, *known_ids]))
    details['review_states'] = states
    if not _matches(proposal, actual, update_id, known_ids):
        return _unverified(
            proposal, 'PagerDuty saved a different timeline or timestamp than the preview.', **details, actual=actual
        )
    status = _review_status(proposal['action'], update_id, states)
    messages = {
        'verified': 'PagerDuty returned the requested timeline and timestamps.',
        'pending_approval': 'The saved history matches the preview and awaits PagerDuty approval.',
        'rejected': 'PagerDuty marked the affected history as rejected.',
    }
    return _result(proposal, status, **details, message=messages[status])


def apply_history(
    client: PagerDutyClient,
    store: PreviewStore,
    locks: PageApplyLocks,
    preview_id: str,
    confirm: bool,
    *,
    page_id: str | None = None,
    post_id: str | None = None,
    update_id: str | None = None,
) -> dict[str, Any]:
    """Check permission, freshness and uniqueness immediately before issuing one confirmed mutation."""
    initial = store.get(preview_id)
    _validate_confirmation(initial, confirm, page_id, post_id, update_id)
    with locks.hold(initial['page_id']):
        proposal = store.get(preview_id)
        _validate_confirmation(proposal, confirm, page_id, post_id, update_id)
        recheck_destination(client, proposal)
        # Expiry is checked again after the reads. Even an uncertain response
        # leaves the approval consumed, because PagerDuty may have applied it.
        store.consume(preview_id)
        try:
            result = write_once(client, proposal)
        except ToolFailure as exc:
            failure = exc.payload['error']
            uncertain = failure['kind'] == 'uncertain_mutation'
            return _result(
                proposal,
                'uncertain' if uncertain else 'rejected',
                message=failure['message'],
                error=failure,
                guidance=(
                    _RECONCILE
                    if uncertain
                    else 'Check the PagerDuty rejection and obtain a new preview before retrying.'
                ),
            )
        except Exception:  # noqa: BLE001
            return _result(
                proposal, 'uncertain', message='The write result could not be established.', guidance=_RECONCILE
            )
        return reconcile(client, proposal, result)
