# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Thin, dependency-injectable Google Docs API wrappers."""

import ipaddress
from collections.abc import Sequence
from typing import Any, cast
from urllib.parse import urlparse

from pydantic import TypeAdapter, ValidationError

from .auth import get_docs_service
from .schema_types import (
    ApplyStyleOperation,
    BatchResult,
    CreateTableOperation,
    DeleteRangeOperation,
    DocumentFragment,
    DocumentTree,
    InsertImageOperation,
    InsertTextOperation,
    ReplaceOptions,
    ReplaceReport,
    RequiredRevisionId,
    StructuralElement,
    SuggestionCommentAction,
    SuggestionId,
    Tab,
    TabId,
    TextStyle,
    UpdateOperation,
    WriteMode,
)

_REVISION_ID_ADAPTER = TypeAdapter(RequiredRevisionId)
_SUGGESTION_ID_ADAPTER = TypeAdapter(SuggestionId)
_TAB_ID_ADAPTER = TypeAdapter(TabId)
_COMMENT_MAX_UTF8 = 2048
_COMMENT_ACTIONS = {'resolve': 'RESOLVE', 'reopen': 'REOPEN'}
_FAILED_SUGGESTION_STATE = 'ALL_FAILED_UNKNOWN_REASON'


def _utf16_length(text: str) -> int:
    """Return Google Docs index width, measured in UTF-16 code units."""
    return len(text.encode('utf-16-le')) // 2


def _clip_text_run(
    content: str,
    run_start: int,
    start_index: int,
    end_index: int,
) -> tuple[int, int, str] | None:
    """Clip text on UTF-16 character boundaries within a half-open Docs range."""
    position = run_start
    kept: list[tuple[int, int, str]] = []
    for character in content:
        character_end = position + _utf16_length(character)
        # A split surrogate cannot be represented as valid JSON text, so a
        # character is returned only when the requested range contains it whole.
        if position >= start_index and character_end <= end_index:
            kept.append((position, character_end, character))
        position = character_end
    if not kept:
        return None
    return kept[0][0], kept[-1][1], ''.join(item[2] for item in kept)


def _overlaps(element: StructuralElement, start_index: int, end_index: int) -> bool:
    """Return whether an indexed structural element intersects a half-open range."""
    return (
        element.start_index is not None
        and element.end_index is not None
        and element.start_index < end_index
        and element.end_index > start_index
    )


def _clip_structural_element(
    element: StructuralElement,
    start_index: int,
    end_index: int,
) -> dict[str, Any] | None:
    """Return one recursively clipped structural element with its typed context."""
    if not _overlaps(element, start_index, end_index):
        return None
    payload = element.model_dump(exclude_none=True)
    payload['start_index'] = max(cast(int, element.start_index), start_index)
    payload['end_index'] = min(cast(int, element.end_index), end_index)

    if element.paragraph is not None:
        clipped_elements: list[dict[str, Any]] = []
        for child in element.paragraph.elements:
            if child.start_index is None or child.end_index is None:
                continue
            if child.start_index >= end_index or child.end_index <= start_index:
                continue
            child_payload = child.model_dump(exclude_none=True)
            if child.text_run is not None:
                clipped = _clip_text_run(
                    child.text_run.content,
                    child.start_index,
                    start_index,
                    end_index,
                )
                if clipped is None:
                    continue
                clipped_start, clipped_end, content = clipped
                child_payload['start_index'] = clipped_start
                child_payload['end_index'] = clipped_end
                child_payload['text_run']['content'] = content
            else:
                child_payload['start_index'] = max(child.start_index, start_index)
                child_payload['end_index'] = min(child.end_index, end_index)
            clipped_elements.append(child_payload)
        payload['paragraph']['elements'] = clipped_elements

    if element.table is not None:
        table_payload = payload['table']
        for row_index, row in enumerate(element.table.table_rows):
            row_payload = table_payload['table_rows'][row_index]
            for cell_index, cell in enumerate(row.table_cells):
                cell_payload = row_payload['table_cells'][cell_index]
                cell_overlaps = (
                    cell.start_index is not None
                    and cell.end_index is not None
                    and cell.start_index < end_index
                    and cell.end_index > start_index
                )
                if cell_overlaps:
                    cell_payload['start_index'] = max(cast(int, cell.start_index), start_index)
                    cell_payload['end_index'] = min(cast(int, cell.end_index), end_index)
                clipped_content = [
                    clipped_child
                    for child in cell.content
                    if (clipped_child := _clip_structural_element(child, start_index, end_index)) is not None
                ]
                cell_payload['content'] = clipped_content
    return payload


def map_document(raw: dict[str, Any]) -> dict[str, Any]:
    """Map a Google Docs response to the stable bounded DocumentTree schema."""
    return DocumentTree.model_validate(raw).model_dump(exclude_none=True)


def _validate_revision_id(required_revision_id: str | None) -> str | None:
    """Validate an optional bounded non-empty optimistic concurrency id."""
    if required_revision_id is None:
        return None
    try:
        return _REVISION_ID_ADAPTER.validate_python(required_revision_id)
    except ValidationError as exc:
        raise ValueError('invalid_input:required_revision_id must be a non-empty revision id') from exc


def _validate_write_mode(write_mode: str) -> WriteMode:
    """Accept only direct edits or a batch that is entirely suggestions."""
    if write_mode not in {'edit', 'suggest'}:
        raise ValueError('invalid_input:write_mode must be edit or suggest')
    return cast(WriteMode, write_mode)


def _validate_suggestion_id(suggestion_id: str, *, label: str = 'suggestion_id') -> str:
    """Reject blank or control-character suggestion and post ids before transport."""
    try:
        return _SUGGESTION_ID_ADAPTER.validate_python(suggestion_id)
    except ValidationError as exc:
        raise ValueError(f'invalid_input:{label} must be a non-empty {label.removesuffix("_id")} id') from exc


def _validate_comment_content(content: str, *, allow_empty: bool) -> str:
    """Bound reply text to the Docs comment limit, measured in UTF-8 code units."""
    if not content and not allow_empty:
        raise ValueError('invalid_input:content must not be empty')
    if len(content.encode('utf-8')) > _COMMENT_MAX_UTF8:
        raise ValueError('invalid_input:content must be at most 2048 UTF-8 code units')
    return content


def _validate_comment_action(action: str | None) -> SuggestionCommentAction | None:
    """Map a caller action onto the Docs resolve/reopen reply action."""
    if action is None:
        return None
    if action not in _COMMENT_ACTIONS:
        raise ValueError('invalid_input:action must be resolve or reopen')
    return cast(SuggestionCommentAction, action)


def _write_control(required_revision_id: str | None, write_mode: WriteMode) -> dict[str, Any] | None:
    """Build Docs writeControl. Suggest mode applies to every request in the batch."""
    control: dict[str, Any] = {}
    if write_mode == 'suggest':
        control['writeMode'] = 'SUGGEST'
    if required_revision_id is not None:
        control['requiredRevisionId'] = required_revision_id
    return control or None


def _string_ids(value: Any) -> list[str]:
    """Return suggestion ids from one response field, or fail on a malformed list."""
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise RuntimeError('malformed Google Docs suggestion response')
    return list(value)


def _suggestion_metadata(result: dict[str, Any], *, suggest_mode: bool) -> dict[str, Any]:
    """Collect suggestion ids and fail when Google drops the suggestion thread.

    ``ALL_FAILED_UNKNOWN_REASON`` means the document model may already have
    changed while the suggestion or comment did not save. That state is checked
    before id lists, because a partial save can also return an unusable
    ``suggestionResponses`` entry.
    """
    state = result.get('commentUpdateState')
    if state is not None and not isinstance(state, str):
        raise RuntimeError('malformed Google Docs suggestion response')
    if state == _FAILED_SUGGESTION_STATE:
        raise RuntimeError(
            'suggestion_not_saved:Google committed the document model but did not save the suggestion or comment'
        )
    raw_responses = result.get('suggestionResponses')
    if raw_responses is None:
        responses: list[Any] = []
    elif isinstance(raw_responses, list):
        responses = raw_responses
    else:
        raise RuntimeError('malformed Google Docs suggestion response')
    created: list[str] = []
    updated: list[str] = []
    accepted: list[str] = []
    rejected: list[str] = []
    deleted: list[str] = []
    for item in responses:
        if not isinstance(item, dict):
            raise RuntimeError('malformed Google Docs suggestion response')
        created.extend(_string_ids(item.get('createdSuggestionIds')))
        updated.extend(_string_ids(item.get('updatedSummarySuggestionIds')))
        accepted.extend(_string_ids(item.get('acceptedSuggestionIds')))
        rejected.extend(_string_ids(item.get('rejectedSuggestionIds')))
        deleted.extend(_string_ids(item.get('deletedSuggestionIds')))
    metadata: dict[str, Any] = {}
    if suggest_mode or created:
        metadata['created_suggestion_ids'] = created
    if suggest_mode or updated:
        metadata['updated_summary_suggestion_ids'] = updated
    if accepted:
        metadata['accepted_suggestion_ids'] = accepted
    if rejected:
        metadata['rejected_suggestion_ids'] = rejected
    if deleted:
        metadata['deleted_suggestion_ids'] = deleted
    if state is not None:
        metadata['comment_update_state'] = state
    return metadata


def _reply_post_id(result: dict[str, Any]) -> str | None:
    """Return the post id Docs assigns to a newly inserted suggestion reply."""
    replies = result.get('replies')
    if not isinstance(replies, list) or not replies or not isinstance(replies[0], dict):
        return None
    added = replies[0].get('addCommentReply')
    if not isinstance(added, dict):
        return None
    post = added.get('post')
    if not isinstance(post, dict):
        return None
    post_id = post.get('postId')
    if not isinstance(post_id, str) or not post_id:
        return None
    return post_id


def _find_tab(tabs: list[Tab], tab_id: str) -> Tab | None:
    """Find one tab recursively by its stable Google tab id."""
    for tab in tabs:
        if tab.tab_properties.tab_id == tab_id:
            return tab
        if found := _find_tab(tab.child_tabs, tab_id):
            return found
    return None


def _validate_update(operation: UpdateOperation | dict[str, Any]) -> UpdateOperation:
    """Normalize one caller operation and expose concise input failures."""
    if isinstance(operation, UpdateOperation):
        return operation
    try:
        return UpdateOperation.model_validate(operation)
    except ValidationError as exc:
        raise ValueError('invalid_input:update operation is malformed or unsupported') from exc


def _encoded_text_style(style: TextStyle) -> dict[str, Any]:
    """Serialize a style to Google aliases, dropping null fields."""
    return style.model_dump(by_alias=True, exclude_none=True)


def _style_request(start_index: int, end_index: int, style: TextStyle) -> dict[str, Any]:
    """Encode a non-empty typed style with Google aliases and an alias field mask.

    Callers must pass a style that serializes to at least one field; an empty
    mask is invalid Google Docs ``updateTextStyle`` input.
    """
    encoded_style = _encoded_text_style(style)
    return {
        'updateTextStyle': {
            'range': {'startIndex': start_index, 'endIndex': end_index},
            'textStyle': encoded_style,
            'fields': ','.join(sorted(encoded_style)),
        }
    }


def _validate_public_image_url(uri: str) -> None:
    """Reject deterministic non-public image URI forms without DNS resolution."""
    parsed = urlparse(uri)
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
        raise ValueError('invalid_input:insert_image url must use http or https with a hostname')
    if parsed.username is not None or parsed.password is not None:
        raise ValueError('invalid_input:insert_image url must not contain user information')
    hostname = parsed.hostname.rstrip('.').lower()
    if hostname == 'localhost' or hostname.endswith(('.localhost', '.local', '.localdomain')):
        raise ValueError('invalid_input:insert_image url hostname must be publicly routable')
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return
    if not address.is_global:
        raise ValueError('invalid_input:insert_image url IP address must be publicly routable')


def _operation_requests(operation: UpdateOperation) -> list[dict[str, Any]]:
    """Convert one typed operation to one or more Google batchUpdate requests."""
    value = operation.root
    if isinstance(value, InsertTextOperation):
        requests = [{'insertText': {'location': {'index': value.index}, 'text': value.text}}]
        if value.style and value.text and _encoded_text_style(value.style):
            requests.append(_style_request(value.index, value.index + _utf16_length(value.text), value.style))
        return requests
    if isinstance(value, DeleteRangeOperation):
        return [{'deleteContentRange': {'range': {'startIndex': value.start_index, 'endIndex': value.end_index}}}]
    if isinstance(value, CreateTableOperation):
        return [
            {
                'insertTable': {
                    'rows': value.rows,
                    'columns': value.columns,
                    'location': {'index': value.index},
                }
            }
        ]
    if isinstance(value, InsertImageOperation):
        if value.base64_data is not None:
            raise ValueError('unsupported_input:base64 images require hosting; provide a publicly fetchable URL')
        uri = value.url or ''
        _validate_public_image_url(uri)
        image: dict[str, Any] = {'uri': uri, 'location': {'index': value.index}}
        if value.width_pt is not None and value.height_pt is not None:
            image['objectSize'] = {
                'width': {'magnitude': float(value.width_pt), 'unit': 'PT'},
                'height': {'magnitude': float(value.height_pt), 'unit': 'PT'},
            }
        return [{'insertInlineImage': image}]
    if isinstance(value, ApplyStyleOperation):
        return [_style_request(value.start_index, value.end_index, value.style)]
    raise ValueError('invalid_input:update operation is unsupported')


class DocsClient:
    """Expose structured Docs reads and typed, dependency-injected writes."""

    def __init__(
        self,
        docs: Any | None = None,
    ) -> None:
        """Accept an injected Docs API boundary for tests."""
        self._docs = docs
        self._documents_injected = docs is not None

    @property
    def documents(self) -> Any:
        """Return the Docs documents resource, building it only when needed."""
        if self._docs is None:
            self._docs = get_docs_service()
        if self._documents_injected:
            return self._docs
        documents = getattr(self._docs, 'documents', None)
        # Discovery resources synthesize methods at runtime, beyond Pylint's
        # callable inference; the guard preserves the injected-resource path.
        return documents() if callable(documents) else self._docs  # pylint: disable=not-callable

    def get_document(self, document_id: str) -> dict[str, Any]:
        """Fetch and map every tab and document-tab collection."""
        # Inline mode keeps structural indexes aligned with pending suggestions,
        # which is the view a later suggest-mode write has to target.
        raw = cast(
            dict[str, Any],
            self.documents.get(
                documentId=document_id,
                includeTabsContent=True,
                suggestionsViewMode='SUGGESTIONS_INLINE',
            ).execute(),
        )
        return map_document(raw)

    def read_range(
        self,
        document_id: str,
        start_index: int,
        end_index: int,
        *,
        tab_id: TabId | None = None,
    ) -> dict[str, Any]:
        """Read a UTF-16 range from one tab body, defaulting to the first tab."""
        if start_index < 1:
            raise ValueError('invalid_input:start_index must be >= 1')
        if end_index <= start_index:
            raise ValueError('invalid_input:end_index must be greater than start_index')
        document = DocumentTree.model_validate(self.get_document(document_id))
        selected_tab_id: str | None = None
        body = document.body
        named_styles = document.named_styles
        if tab_id is not None:
            try:
                normalized_tab_id = _TAB_ID_ADAPTER.validate_python(tab_id)
            except ValidationError as exc:
                raise ValueError('invalid_input:tab_id must be a non-empty tab id') from exc
            selected = _find_tab(document.tabs, normalized_tab_id)
            if selected is None:
                raise ValueError('invalid_input:unknown tab_id')
            selected_tab_id = selected.tab_properties.tab_id
            body = selected.document_tab.body
            named_styles = selected.document_tab.named_styles
        elif document.tabs:
            default_tab = document.tabs[0]
            selected_tab_id = default_tab.tab_properties.tab_id
            body = default_tab.document_tab.body
            named_styles = default_tab.document_tab.named_styles
        content = [
            clipped
            for element in body.content
            if (clipped := _clip_structural_element(element, start_index, end_index)) is not None
        ]
        fragment = DocumentFragment.model_validate(
            {
                'document_id': document.document_id,
                'title': document.title,
                'revision_id': document.revision_id,
                'tab_id': selected_tab_id,
                'start_index': start_index,
                'end_index': end_index,
                'body': {'content': content},
                'named_styles': named_styles,
            }
        )
        return fragment.model_dump(exclude_none=True)

    def _dispatch_batch(
        self,
        document_id: str,
        requests: list[dict[str, Any]],
        *,
        required_revision_id: str | None,
        write_mode: WriteMode,
    ) -> dict[str, Any]:
        """Send one non-retried batchUpdate and attach suggestion-thread metadata."""
        body: dict[str, Any] = {'requests': requests}
        control = _write_control(required_revision_id, write_mode)
        if control is not None:
            body['writeControl'] = control
        result = cast(
            dict[str, Any],
            self.documents.batchUpdate(
                documentId=document_id,
                body=body,
            ).execute(),
        )
        if not isinstance(result, dict):
            raise RuntimeError('malformed Google Docs suggestion response')
        return result

    def batch_update(
        self,
        document_id: str,
        updates: Sequence[UpdateOperation | dict[str, Any]],
        *,
        required_revision_id: RequiredRevisionId | None = None,
        write_mode: str = 'edit',
    ) -> dict[str, Any]:
        """Convert typed operations and send one non-retried Docs batchUpdate.

        ``required_revision_id`` is optimistic revision control, not an
        idempotency key; callers must decide how to recover from a mismatch.
        ``write_mode='suggest'`` turns every request in this batch into a
        suggestion. Do not mix thread actions into that batch.
        """
        if not updates:
            raise ValueError('invalid_input:updates must be a non-empty list')
        mode = _validate_write_mode(write_mode)
        normalized_revision_id = _validate_revision_id(required_revision_id)
        operations = [_validate_update(operation) for operation in updates]
        requests: list[Any] = []
        for operation in operations:
            requests.extend(_operation_requests(operation))
        result = self._dispatch_batch(
            document_id,
            requests,
            required_revision_id=normalized_revision_id,
            write_mode=mode,
        )
        write_control = result.get('writeControl') or {}
        payload = BatchResult(
            document_id=document_id,
            operation_count=len(operations),
            request_count=len(requests),
            replies=result.get('replies') or [],
            revision_id=write_control.get('requiredRevisionId'),
            write_control=write_control,
        ).model_dump(exclude={'success'}, exclude_none=True)
        payload.update(_suggestion_metadata(result, suggest_mode=mode == 'suggest'))
        return payload

    def insert_text(
        self,
        document_id: str,
        index: int,
        text: str,
        *,
        style: dict[str, Any] | None = None,
        required_revision_id: RequiredRevisionId | None = None,
        write_mode: str = 'edit',
    ) -> dict[str, Any]:
        """Insert text and optionally style its UTF-16 range under revision control."""
        if index < 1:
            raise ValueError('invalid_input:index must be >= 1')
        operation = _validate_update({'op': 'insert_text', 'index': index, 'text': text, 'style': style})
        return self.batch_update(
            document_id,
            [operation],
            required_revision_id=required_revision_id,
            write_mode=write_mode,
        )

    def replace_text(
        self,
        document_id: str,
        find: str,
        replace: str,
        *,
        options: ReplaceOptions,
        required_revision_id: RequiredRevisionId | None = None,
        write_mode: str = 'edit',
    ) -> dict[str, Any]:
        """Replace matching text and return occurrence and revision metadata."""
        if not find:
            raise ValueError('invalid_input:find must not be empty')
        mode = _validate_write_mode(write_mode)
        normalized_revision_id = _validate_revision_id(required_revision_id)
        replace_request: dict[str, Any] = {
            'containsText': {'text': find, 'matchCase': options.match_case},
            'replaceText': replace,
        }
        if options.tab_ids:
            replace_request['tabsCriteria'] = {'tabIds': options.tab_ids}
        result = self._dispatch_batch(
            document_id,
            [{'replaceAllText': replace_request}],
            required_revision_id=normalized_revision_id,
            write_mode=mode,
        )
        # A failed suggestion save can come back with an empty per-request reply.
        # Classify that before treating the missing occurrence count as malformed.
        metadata = _suggestion_metadata(result, suggest_mode=mode == 'suggest')
        replies = result.get('replies')
        replace_reply = replies[0].get('replaceAllText') if isinstance(replies, list) and replies else None
        if not isinstance(replace_reply, dict) or 'occurrencesChanged' not in replace_reply:
            raise RuntimeError('malformed Google Docs replace response')
        changed = replace_reply['occurrencesChanged']
        if not isinstance(changed, int) or isinstance(changed, bool) or changed < 0:
            raise RuntimeError('malformed Google Docs replace response')
        write_control = result.get('writeControl') or {}
        payload = ReplaceReport(
            document_id=document_id,
            occurrences_changed=changed,
            revision_id=write_control.get('requiredRevisionId'),
            write_control=write_control,
        ).model_dump(exclude={'success'}, exclude_none=True)
        payload.update(metadata)
        return payload

    def _suggestion_action(
        self,
        document_id: str,
        request: dict[str, Any],
        *,
        required_revision_id: RequiredRevisionId | None,
    ) -> dict[str, Any]:
        """Send one suggestion-thread request as a direct edit, never suggest mode.

        Docs applies ``writeMode`` to the entire batch. Accept, reject, delete,
        and comment requests are thread actions, so they stay on the default
        edit mode even when the caller is reviewing a suggestion.
        """
        result = self._dispatch_batch(
            document_id,
            [request],
            required_revision_id=_validate_revision_id(required_revision_id),
            write_mode='edit',
        )
        write_control = result.get('writeControl') or {}
        payload = BatchResult(
            document_id=document_id,
            operation_count=1,
            request_count=1,
            replies=result.get('replies') or [],
            revision_id=write_control.get('requiredRevisionId'),
            write_control=write_control,
        ).model_dump(exclude={'success'}, exclude_none=True)
        payload.update(_suggestion_metadata(result, suggest_mode=False))
        reply_post_id = _reply_post_id(result)
        if reply_post_id is not None:
            payload['reply_post_id'] = reply_post_id
        return payload

    def accept_suggestion(
        self,
        document_id: str,
        suggestion_id: str,
        *,
        required_revision_id: RequiredRevisionId | None = None,
    ) -> dict[str, Any]:
        """Commit one suggestion thread into the document."""
        return self._suggestion_action(
            document_id,
            {'acceptSuggestion': {'suggestionId': _validate_suggestion_id(suggestion_id)}},
            required_revision_id=required_revision_id,
        )

    def reject_suggestion(
        self,
        document_id: str,
        suggestion_id: str,
        *,
        required_revision_id: RequiredRevisionId | None = None,
    ) -> dict[str, Any]:
        """Discard one suggestion thread without applying its edit."""
        return self._suggestion_action(
            document_id,
            {'rejectSuggestion': {'suggestionId': _validate_suggestion_id(suggestion_id)}},
            required_revision_id=required_revision_id,
        )

    def delete_suggestion(
        self,
        document_id: str,
        suggestion_id: str,
        *,
        required_revision_id: RequiredRevisionId | None = None,
    ) -> dict[str, Any]:
        """Delete one suggestion thread authored by the calling identity."""
        return self._suggestion_action(
            document_id,
            {'deleteSuggestion': {'suggestionId': _validate_suggestion_id(suggestion_id)}},
            required_revision_id=required_revision_id,
        )

    def reply_to_suggestion(
        self,
        document_id: str,
        suggestion_id: str,
        content: str,
        *,
        action: str | None = None,
        required_revision_id: RequiredRevisionId | None = None,
    ) -> dict[str, Any]:
        """Reply to a suggestion thread, optionally resolving or reopening it."""
        normalized_action = _validate_comment_action(action)
        text = _validate_comment_content(content, allow_empty=normalized_action is not None)
        post: dict[str, Any] = {}
        if text:
            post['content'] = text
        if normalized_action is not None:
            post['commentAction'] = _COMMENT_ACTIONS[normalized_action]
        return self._suggestion_action(
            document_id,
            {
                'addCommentReply': {
                    'suggestionId': _validate_suggestion_id(suggestion_id),
                    'post': post,
                }
            },
            required_revision_id=required_revision_id,
        )

    def update_suggestion_reply(
        self,
        document_id: str,
        suggestion_id: str,
        post_id: str,
        content: str,
        *,
        required_revision_id: RequiredRevisionId | None = None,
    ) -> dict[str, Any]:
        """Replace the text of one reply on a suggestion thread."""
        return self._suggestion_action(
            document_id,
            {
                'updateCommentPost': {
                    'suggestionId': _validate_suggestion_id(suggestion_id),
                    'postId': _validate_suggestion_id(post_id, label='post_id'),
                    'content': _validate_comment_content(content, allow_empty=False),
                }
            },
            required_revision_id=required_revision_id,
        )

    def delete_suggestion_reply(
        self,
        document_id: str,
        suggestion_id: str,
        post_id: str,
        *,
        required_revision_id: RequiredRevisionId | None = None,
    ) -> dict[str, Any]:
        """Delete one reply the caller authored on a suggestion thread."""
        return self._suggestion_action(
            document_id,
            {
                'deleteCommentReply': {
                    'suggestionId': _validate_suggestion_id(suggestion_id),
                    'postId': _validate_suggestion_id(post_id, label='post_id'),
                }
            },
            required_revision_id=required_revision_id,
        )


def get_client() -> DocsClient:
    """Create a client per tool call so authorized transports are never global."""
    return DocsClient()
