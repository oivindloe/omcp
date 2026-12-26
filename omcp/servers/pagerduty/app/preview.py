# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Build read-only PagerDuty history proposals and store temporary approval requests."""

import json
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from typing import Any

from tool_guard import ToolFailure

from .client import PagerDutyClient, iter_records, valid_id
from .operations import dispatch, instant, invalid, malformed
from .pages import MAX_POST_UPDATES
from .reconstruct import parse_choices, reconstruct_draft, select_sources
from .timeline import (
    PageReferences,
    entry_signature,
    load_references,
    new_timeline,
    read_snapshot,
    reference_id,
    same_contents,
    same_snapshot,
    validate_entry,
    validate_patch,
    validate_title,
)

_PREVIEW_TTL = 900
_DEFAULT_CAPACITY = 128
_NOTICE = {
    'notify_subscribers': False,
    'publication': (
        'History changes may be public, affect uptime metrics or trigger PagerDuty approval messages '
        'or other provider automation.'
    ),
    'duplicates': (
        'A reconstructed post has no writable source link. Duplicate detection can miss a renamed '
        'post or a concurrent external change.'
    ),
}
_ACTION_FIELDS = {
    'reconstruct': {
        'incident_id',
        'incident_ids',
        'since',
        'until',
        'service_ids',
        'team_ids',
        'offset',
        'limit',
        'choices',
    },
    'create': {'title', 'entries', 'source_id'},
    'edit_title': {'post_id', 'title'},
    'edit_update': {'post_id', 'update_id', 'changes'},
    'add_update': {'post_id', 'entry'},
    'delete_post': {'post_id'},
    'delete_update': {'post_id', 'update_id'},
}


class PreviewStore:
    """Hold detached one-use proposals in a bounded process-local cache."""

    def __init__(self, *, capacity: int = _DEFAULT_CAPACITY, clock: Callable[[], float] = monotonic) -> None:
        """Set the retained proposal count and use a monotonic time source for expiry."""
        if capacity < 1:
            raise ValueError('The preview capacity must be positive')
        self._capacity = capacity
        self._clock = clock
        self._lock = Lock()
        self._items: OrderedDict[str, tuple[float, str]] = OrderedDict()

    def save(self, proposal: dict[str, Any]) -> str:
        """Save a detached JSON snapshot for 15 minutes and return a fresh opaque ID."""
        snapshot = json.dumps(proposal, ensure_ascii=False, allow_nan=False)
        with self._lock:
            self._discard_expired()
            while len(self._items) >= self._capacity:
                self._items.popitem(last=False)
            identifier = token_urlsafe(24)
            while identifier in self._items:
                identifier = token_urlsafe(24)
            self._items[identifier] = self._clock() + _PREVIEW_TTL, snapshot
        return identifier

    def _discard_expired(self) -> None:
        """Remove expired entries from the front of the insertion-ordered cache under its lock."""
        now = self._clock()
        while self._items and next(iter(self._items.values()))[0] <= now:
            self._items.popitem(last=False)

    def _read(self, preview_id: str, *, consume: bool) -> str:
        """Fetch or atomically consume one unexpired proposal under the cache lock."""
        self._discard_expired()
        record = self._items.pop(preview_id, None) if consume else self._items.get(preview_id)
        if record is None:
            raise ToolFailure(
                {
                    'error': {
                        'kind': 'preview_unavailable',
                        'action': 'apply_history',
                        'message': 'This preview is unavailable. Create a new preview before applying.',
                    }
                }
            )
        return record[1]

    def get(self, preview_id: str) -> dict[str, Any]:
        """Return a copy so a caller cannot mutate the stored proposal."""
        with self._lock:
            snapshot = self._read(preview_id, consume=False)
        return json.loads(snapshot)

    def consume(self, preview_id: str) -> None:
        """Invalidate a preview before any confirmed mutation can be sent."""
        with self._lock:
            self._read(preview_id, consume=True)


def _continuation_posts(
    client: PagerDutyClient, page_id: str, review: str, continuation: dict[str, Any]
) -> dict[str, Any]:
    """List one page of incident posts with its requested review filter."""
    return dispatch(
        client,
        'browse_status_pages',
        'list_posts',
        page_id=page_id,
        filters={'post_type': 'incident', 'reviewed_status': review, **continuation},
    )


def _post_link(post: dict[str, Any], page_id: str, post_id: str) -> str | None:
    """Resolve the linked incident without copying provider metadata into the proposal."""
    link = post.get('linked_resource')
    if link is None:
        return None
    identifier = reference_id(link)
    if identifier is None:
        raise malformed(
            'check_candidates',
            'PagerDuty returned an incomplete linked resource.',
            {'page_id': page_id, 'post_id': post_id},
        )
    return identifier if link.get('type') in (None, 'incident', 'incident_reference') else None


def _listed_posts(client: PagerDutyClient, page_id: str) -> dict[str, tuple[str, str | None]]:
    """Merge complete approved and pending lists while rejecting inconsistent metadata."""
    posts: dict[str, tuple[str, str | None]] = {}
    for review in ('approved', 'not_reviewed'):

        def fetch(continuation: dict[str, Any]) -> dict[str, Any]:
            """Use the same review filter for every page in this scan."""
            return _continuation_posts(client, page_id, review, continuation)

        seen_in_filter: set[str] = set()
        for post in iter_records(fetch, 'posts'):
            post_id = reference_id(post)
            title = post.get('title')
            if (
                post_id is None
                or post_id in seen_in_filter
                or not isinstance(title, str)
                or post.get('post_type') != 'incident'
                or ('status_page' in post and reference_id(post['status_page']) != page_id)
            ):
                raise malformed(
                    'check_candidates', 'PagerDuty returned an invalid or repeated incident post.', {'page_id': page_id}
                )
            seen_in_filter.add(post_id)
            linked = _post_link(post, page_id, post_id)
            if post_id in posts:
                previous_title, previous_link = posts[post_id]
                if previous_title != title or (
                    linked is not None and previous_link is not None and linked != previous_link
                ):
                    raise malformed(
                        'check_candidates',
                        'A status page post changed during duplicate detection.',
                        {'page_id': page_id, 'post_id': post_id},
                    )
                linked = linked or previous_link
            posts[post_id] = (title, linked)
    return posts


def check_candidates(
    client: PagerDutyClient, page_id: str, draft: dict[str, Any], source_id: str | None
) -> list[dict[str, Any]]:
    """Compare new history against complete lists in both pending and approved states."""
    candidates: list[dict[str, Any]] = []
    first_instant = instant(draft['entries'][0]['reported_at'], exact=True)
    for post_id, (title, link) in _listed_posts(client, page_id).items():
        # A summary can omit the link on a renamed post, so resolve it in
        # the full post before ruling out a source-linked candidate.
        if source_id is not None and link is None:
            detail = dispatch(client, 'browse_status_pages', 'get_post', page_id=page_id, post_id=post_id).get('post')
            if (
                reference_id(detail) != post_id
                or detail.get('title') != title
                or detail.get('post_type') != 'incident'
                or ('status_page' in detail and reference_id(detail['status_page']) != page_id)
            ):
                raise malformed(
                    'check_candidates',
                    'A status page post changed during duplicate detection.',
                    {'page_id': page_id, 'post_id': post_id},
                )
            link = _post_link(detail, page_id, post_id)
        linked_match = source_id is not None and link == source_id
        if title != draft['title'] and not linked_match:
            continue
        existing = read_snapshot(client, page_id, post_id)
        if existing['title'] != title:
            raise malformed(
                'check_candidates',
                'A candidate post changed during duplicate detection.',
                {'page_id': page_id, 'post_id': post_id},
            )
        time_match = title == draft['title'] and first_instant == instant(
            existing['entries'][0]['reported_at'], exact=True
        )
        if linked_match or time_match:
            candidates.append(
                {
                    'post_id': post_id,
                    'match': 'exact' if same_contents(existing, draft) else 'conflict',
                    'linked_incident': linked_match,
                    'title_and_time': time_match,
                    'review_states': sorted({entry['reviewed_status'] for entry in existing['entries']}),
                }
            )
    return candidates


def _public_state(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Summarize the latest status, severity and service impacts in the supplied entries."""
    if not entries:
        return None
    entry = entries[-1]
    return {
        'status_id': entry['status_id'],
        'severity_id': entry['severity_id'],
        'impacted_services': sorted(entry['impacted_services'], key=lambda item: item['service_id']),
    }


def _proposal(
    references: PageReferences,
    action: str,
    *,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    post_id: str | None = None,
    update_id: str | None = None,
    source_id: str | None = None,
    position: int | None = None,
) -> dict[str, Any]:
    """Return the exact public change and the destination reference snapshot for apply."""
    prior = before['entries'] if before else []
    subsequent = after['entries'] if after else []
    before_state = _public_state([entry for entry in prior if entry['reviewed_status'] == 'approved'])
    # Approval applies only to the updates being proposed. Other pending or
    # rejected entries remain outside the projected public state.
    changed_update = action == 'edit_update' and not same_snapshot(before, after)
    proposed_position = position if action == 'add_update' or changed_update else None
    after_state = _public_state(
        [
            entry
            for index, entry in enumerate(subsequent)
            if action == 'create' or entry.get('reviewed_status') == 'approved' or index == proposed_position
        ]
    )
    return {
        'action': action,
        'page_id': references.page_id,
        'post_id': post_id,
        'update_id': update_id,
        'source_id': source_id,
        'position': position,
        'before': before,
        'after': after,
        'references': references.snapshot(after['entries'] if after else [], action=action),
        'current_state_change': {
            'changed': before_state != after_state,
            'before_approved': before_state,
            'after_if_approved': after_state,
        },
    }


def _create_result(
    client: PagerDutyClient,
    store: PreviewStore,
    references: PageReferences,
    title: Any,
    entries: Any,
    source_id: str | None,
) -> dict[str, Any]:
    """Validate and deduplicate an explicit or reconstructed creation before issuing a preview ID."""
    draft = new_timeline(title, entries, references)
    proposal = _proposal(references, 'create', before=None, after=draft, source_id=source_id)
    candidates = check_candidates(client, references.page_id, draft, source_id)
    if candidates:
        conflict = any(item['match'] == 'conflict' for item in candidates)
        return {
            'status': 'conflict' if conflict else 'already_present',
            'proposal': proposal,
            'candidates': candidates,
            'message': (
                'Choose an existing post to correct, or revise the draft and preview again.'
                if conflict
                else 'This timeline is already present on the destination status page.'
            ),
        }
    return {'status': 'ready', 'proposal': proposal, 'candidates': [], 'preview_id': store.save(proposal)}


def _check_new_entry(
    entries: list[dict[str, Any]], candidate: dict[str, Any], *, action: str, target: str | None = None
) -> None:
    """Reject duplicate additions or corrections without invalidating unrelated existing updates."""
    signature = entry_signature(candidate)
    if any(entry['id'] != target and entry_signature(entry) == signature for entry in entries):
        raise invalid(action, 'The proposed update duplicates an existing timeline entry.')


def _preview_change(
    client: PagerDutyClient,
    store: PreviewStore,
    references: PageReferences,
    action: str,
    inputs: dict[str, Any],
) -> dict[str, Any]:
    """Preview the requested mutation on an existing incident post without changing it."""
    post_id = inputs.get('post_id')
    update_id = inputs.get('update_id')
    if not valid_id(post_id) or (action in ('edit_update', 'delete_update') and not valid_id(update_id)):
        raise invalid(action, 'Provide the exact post ID and, for update changes, the update ID.')
    before = read_snapshot(client, references.page_id, post_id)
    after = deepcopy(before)
    entries = after['entries']
    position = None
    if action == 'delete_post':
        after = None
    elif action == 'edit_title':
        after['title'] = validate_title(inputs.get('title'), action=action)
    elif action == 'add_update':
        if len(entries) >= MAX_POST_UPDATES:
            raise invalid(action, f'The post already has {MAX_POST_UPDATES} updates.')
        update = validate_entry(inputs.get('entry'), action=action)
        _check_new_entry(entries, update, action=action)
        update['notify_subscribers'] = False
        entries.append(update)
        entries.sort(key=lambda item: instant(item['reported_at'], exact=True))
        position = next(index for index, item in enumerate(entries) if item is update)
    else:
        position = next((index for index, item in enumerate(entries) if item['id'] == update_id), None)
        if position is None:
            raise invalid(
                action,
                'The update ID does not belong to the specified post.',
                {'page_id': references.page_id, 'post_id': post_id, 'update_id': update_id},
            )
        if action == 'delete_update':
            if len(entries) == 1:
                raise invalid(action, 'The sole update cannot be removed. Preview a post deletion if intended.')
            entries.pop(position)
        else:
            changed = {**entries[position], **validate_patch(inputs.get('changes'))}
            if entry_signature(changed) != entry_signature(entries[position]):
                _check_new_entry(entries, changed, action=action, target=update_id)
                entries[position] = {**changed, 'notify_subscribers': False}
                entries.sort(key=lambda item: instant(item['reported_at'], exact=True))
                position = next(index for index, item in enumerate(entries) if item['id'] == update_id)
    proposal = _proposal(
        references, action, before=before, after=after, post_id=post_id, update_id=update_id, position=position
    )
    if after is not None and same_snapshot(before, after):
        return {'status': 'unchanged', 'proposal': proposal, 'message': 'The public contents are already as requested.'}
    return {'status': 'ready', 'proposal': proposal, 'preview_id': store.save(proposal)}


def preview_history(
    client: PagerDutyClient, store: PreviewStore, page_id: str, action: str, **inputs: Any
) -> dict[str, Any]:
    """Read a destination and prepare independent historical proposals, with no writes."""
    inputs = {name: value for name, value in inputs.items() if value is not None}
    if action not in _ACTION_FIELDS or inputs.keys() - _ACTION_FIELDS[action] or not valid_id(page_id):
        raise invalid(action, 'Check the destination and supply only fields applicable to this preview action.')
    result: dict[str, Any] = {
        'page_id': page_id,
        'action': action,
        'policy': dict(_NOTICE),
        'results': [],
        'continuation': None,
    }
    if action == 'reconstruct':
        ids, continuation = select_sources(client, inputs)
        choices = parse_choices(inputs.get('choices'))
        references = load_references(client, page_id)
        result['continuation'] = continuation
        for incident_id in ids:
            try:
                draft, evidence, unresolved = reconstruct_draft(client, references, incident_id, choices)
                if unresolved:
                    outcome = {'status': 'incomplete', 'draft': draft, 'unresolved': unresolved}
                else:
                    outcome = _create_result(client, store, references, draft['title'], draft['entries'], incident_id)
                result['results'].append({**outcome, 'evidence': evidence, 'source_id': incident_id})
            except ToolFailure as exc:
                result['results'].append({'status': 'failed', 'source_id': incident_id, **exc.payload})
        return result

    references = load_references(client, page_id)
    if action == 'create':
        source_id = inputs.get('source_id')
        if source_id is not None and not valid_id(source_id):
            raise invalid(action, 'The optional source ID must be a valid PagerDuty incident ID.')
        outcome = _create_result(client, store, references, inputs.get('title'), inputs.get('entries'), source_id)
    else:
        outcome = _preview_change(client, store, references, action, inputs)
    result['results'].append(outcome)
    return result
