# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Call the personal Gmail mailbox without sending or deleting mail.

This client exposes list, get, message label edits, label create and update, and
draft creation. It has no mark_read and no method for users.messages.send,
drafts.send, messages.trash, messages.delete, messages.batchDelete,
threads.trash, threads.delete, or label delete. Reads retry transient HTTP
statuses. Writes do not.
"""

import base64
import re
import unicodedata
from collections.abc import Mapping, Sequence
from email.message import EmailMessage
from typing import Any

from googleapiclient.errors import HttpError

from .api_retry import execute_with_retry
from .auth import USER_ID, AuthConfigurationError, build_gmail
from .label_palette import (
    LABEL_LIST_VISIBILITY,
    MESSAGE_LIST_VISIBILITY,
    validate_color,
)
from .projection import project_labels, project_message_full, project_message_summary

_MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
_MAX_MIME_DEPTH = 50
_RECONSENT = 'Personal OAuth credentials require re-consent with https://www.googleapis.com/auth/gmail.modify'
_SCOPE_REASONS = frozenset({'insufficientPermissions', 'ACCESS_TOKEN_SCOPE_INSUFFICIENT'})
_MUTABLE_SYSTEM_LABELS = frozenset({'INBOX', 'UNREAD', 'STARRED', 'IMPORTANT', 'SPAM'})
_MAILBOX_RE = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
    r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+'
)


def _is_insufficient_scope(exc: HttpError) -> bool:
    """Return whether a 403 reports an insufficient OAuth grant."""
    status = int(getattr(exc.resp, 'status', 0) or 0)
    if status != 403:
        return False
    details = getattr(exc, 'error_details', None)
    if not isinstance(details, list):
        return False
    return any(isinstance(item, dict) and item.get('reason') in _SCOPE_REASONS for item in details)


def _require_id(value: object, field: str) -> str:
    """Reject a blank Gmail id without echoing caller-controlled text."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'invalid_input:{field} is required')
    return value


def _label_entries(value: Sequence[str], field: str) -> list[str]:
    """Copy a label id-or-name list, rejecting strings and blank entries."""
    if isinstance(value, str):
        raise ValueError(f'invalid_input:{field} must be a list of labels')
    entries: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError('invalid_input:label must be a non-empty id or name')
        entries.append(item)
    return entries


def _label_index(
    labels: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    """Build first-match-wins id and name indexes over projected label records."""
    by_id: dict[str, Mapping[str, Any]] = {}
    by_name: dict[str, Mapping[str, Any]] = {}
    for label in labels:
        label_id = label.get('id')
        name = label.get('name')
        if isinstance(label_id, str) and label_id not in by_id:
            by_id[label_id] = label
        if isinstance(name, str) and name not in by_name:
            by_name[name] = label
    return by_id, by_name


def _resolve_labels(entries: Sequence[str], labels: Sequence[Mapping[str, Any]]) -> list[str]:
    """Resolve ids or exact names to unique user-label ids or the five mutable system ids, in first-seen order."""
    by_id, by_name = _label_index(labels)
    resolved: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        matched = by_id.get(entry)
        if matched is None:
            matched = by_name.get(entry)
        if matched is None:
            raise ValueError('invalid_input:unknown label')
        label_id = matched.get('id')
        if not isinstance(label_id, str) or not label_id:
            raise ValueError('invalid_input:unknown label')
        if matched.get('type') != 'user' and label_id not in _MUTABLE_SYSTEM_LABELS:
            raise ValueError('invalid_input:label cannot be changed')
        if label_id in seen:
            continue
        seen.add(label_id)
        resolved.append(label_id)
    return resolved


def _resolve_user_label(entry: str, labels: Sequence[Mapping[str, Any]]) -> str:
    """Resolve an exact id, else an exact name, to one user-label id."""
    by_id, by_name = _label_index(labels)
    matched = by_id.get(entry)
    if matched is None:
        matched = by_name.get(entry)
    if matched is None:
        raise ValueError('invalid_input:unknown label')
    label_id = matched.get('id')
    if not isinstance(label_id, str) or not label_id:
        raise ValueError('invalid_input:unknown label')
    if matched.get('type') != 'user':
        raise ValueError('invalid_input:label cannot be changed')
    return label_id


def _message_labels(message_id: str, response: Any) -> dict[str, Any]:
    """Project a modify response down to the message id and label ids."""
    payload = response if isinstance(response, dict) else {}
    resolved = payload.get('id')
    label_ids = payload.get('labelIds')
    cleaned = [item for item in label_ids if isinstance(item, str)] if isinstance(label_ids, list) else []
    return {
        'message_id': resolved if isinstance(resolved, str) and resolved else message_id,
        'label_ids': cleaned,
    }


def _decode_base64url(value: str) -> bytes:
    """Decode Gmail's unpadded base64url attachment bytes."""
    try:
        encoded = value.encode('ascii')
        encoded += b'=' * (-len(encoded) % 4)
        return base64.b64decode(encoded, altchars=b'-_', validate=True)
    except UnicodeEncodeError:
        raise ValueError('invalid_input:attachment data is not base64url') from None

    except ValueError:
        raise ValueError('invalid_input:attachment data is not base64url') from None


def _matching_mime(part: Any, attachment_id: str, depth: int = 0) -> tuple[bool, str | None]:
    """Find the MIME type of the part that owns attachment_id.

    The boolean distinguishes a match with an unknown type from no match, so a
    nameless part does not fall through to a nested part.
    """
    if depth > _MAX_MIME_DEPTH or not isinstance(part, dict):
        return False, None
    body = part.get('body')
    if isinstance(body, dict) and body.get('attachmentId') == attachment_id:
        mime = part.get('mimeType')
        if isinstance(mime, str) and mime.strip():
            return True, mime.split(';', 1)[0].strip().lower()
        return True, None
    children = part.get('parts')
    if not isinstance(children, list):
        return False, None
    for child in children:
        found, mime = _matching_mime(child, attachment_id, depth + 1)
        if found:
            return True, mime
    return False, None


def _mailboxes(value: object, field: str, *, required: bool) -> list[str]:
    """Accept a list of bare local@domain mailboxes and reject header injection."""
    if value is None:
        if required:
            raise ValueError(f'invalid_input:{field} is required')
        return []
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise ValueError(f'invalid_input:{field} must be a list of bare mailboxes')
    addresses: list[str] = []
    for item in value:
        if not isinstance(item, str) or _MAILBOX_RE.fullmatch(item) is None:
            raise ValueError(f'invalid_input:{field} must be a bare mailbox')
        addresses.append(item)
    if required and not addresses:
        raise ValueError(f'invalid_input:{field} is required')
    return addresses


_SUBJECT_BREAKS = frozenset('\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029')


def _one_line_subject(subject: str) -> str:
    """Reject subjects that the email package would treat as another header line."""
    if not isinstance(subject, str) or any(char in _SUBJECT_BREAKS for char in subject):
        raise ValueError('invalid_input:subject must be one line')
    return subject


def _draft_message(to: Sequence[str], cc: Sequence[str], bcc: Sequence[str], subject: str, body: str) -> str:
    """Build a text/plain UTF-8 message and return Gmail's base64url raw form."""
    message = EmailMessage()
    message['To'] = ', '.join(to)
    if cc:
        message['Cc'] = ', '.join(cc)
    if bcc:
        message['Bcc'] = ', '.join(bcc)
    message['Subject'] = subject
    message.set_content(body, subtype='plain', charset='utf-8')
    return base64.urlsafe_b64encode(message.as_bytes()).decode('ascii')


def _label_name(value: object) -> str:
    """Accept one non-blank label name line and return it unchanged."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError('invalid_input:name must be one non-empty line')
    for char in value:
        if unicodedata.category(char) in {'Cc', 'Zl', 'Zp'}:
            raise ValueError('invalid_input:name must be one non-empty line')
    return value


def _visibility(value: object, allowed: frozenset[str], field: str) -> str:
    """Return a Gmail visibility value that is in the allowed set."""
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f'invalid_input:{field} is invalid')
    return value


def _single_label(response: Any) -> dict[str, Any]:
    """Project one Gmail label resource, failing when Gmail returned no label id."""
    projected = project_labels([response]) if isinstance(response, dict) else []
    if not projected:
        raise ValueError('api_failure:Gmail did not return a label id')
    return projected[0]


def _draft_result(response: Any) -> dict[str, str]:
    """Keep draft, message, and thread ids that Gmail actually returned."""
    payload = response if isinstance(response, dict) else {}
    draft_id = payload.get('id')
    if not isinstance(draft_id, str) or not draft_id:
        raise ValueError('api_failure:Gmail did not return a draft id')
    result = {'draft_id': draft_id}
    message = payload.get('message')
    if isinstance(message, dict):
        message_id = message.get('id')
        thread_id = message.get('threadId')
        if isinstance(message_id, str) and message_id:
            result['message_id'] = message_id
        if isinstance(thread_id, str) and thread_id:
            result['thread_id'] = thread_id
    return result


def _child(resource: Any, name: str) -> Any:
    """Return a discovery sub-resource, calling it when the client exposes a method."""
    method = getattr(resource, name)
    if callable(method):
        return method()
    return method


class GmailClient:
    """Read mail and apply label or draft changes for userId=me."""

    def __init__(self, service: Any | None = None) -> None:
        """Accept an injected discovery resource so tests never open a socket."""
        self._service = service

    def _resource(self) -> Any:
        """Return the injected Gmail resource, building one only when needed."""
        if self._service is None:
            self._service = build_gmail()
        return self._service

    def _execute(self, request: Any, *, retry: bool) -> Any:
        """Run one discovery request. Writes pass retry=False and run once."""

        def invoke() -> Any:
            """Execute once and hide provider bodies from scope failures."""
            try:
                return request.execute()
            except HttpError as exc:
                if _is_insufficient_scope(exc):
                    raise AuthConfigurationError(_RECONSENT) from None
                raise

        if retry:
            return execute_with_retry(invoke)
        return invoke()

    def list_messages(self, query: str, max_results: int = 20, page_token: str | None = None) -> dict[str, Any]:
        """List one page of message summaries. The body is not included."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError('invalid_input:query is required')
        if isinstance(max_results, bool) or not isinstance(max_results, int) or not 1 <= max_results <= 50:
            raise ValueError('invalid_input:max_results must be between 1 and 50')
        params: dict[str, Any] = {'userId': USER_ID, 'q': query, 'maxResults': max_results}
        if isinstance(page_token, str) and page_token:
            params['pageToken'] = page_token
        listed = self._execute(self._messages().list(**params), retry=True)
        raw_messages = listed.get('messages') if isinstance(listed, dict) else None
        messages: list[dict[str, Any]] = []
        if isinstance(raw_messages, list):
            for item in raw_messages:
                if not isinstance(item, dict):
                    continue
                message_id = item.get('id')
                if not isinstance(message_id, str) or not message_id:
                    continue
                full = self._execute(
                    self._messages().get(userId=USER_ID, id=message_id, format='full'),
                    retry=True,
                )
                if isinstance(full, dict):
                    messages.append(project_message_summary(full))
        result: dict[str, Any] = {'messages': messages}
        token = listed.get('nextPageToken') if isinstance(listed, dict) else None
        if isinstance(token, str) and token:
            result['next_page_token'] = token
        return result

    def get_message(self, message_id: str) -> dict[str, Any]:
        """Fetch one message in format full and return its bounded projection."""
        message_id = _require_id(message_id, 'message_id')
        full = self._execute(
            self._messages().get(userId=USER_ID, id=message_id, format='full'),
            retry=True,
        )
        if not isinstance(full, dict):
            raise ValueError('api_failure:Gmail did not return a message')
        return project_message_full(full)

    def list_labels(self) -> dict[str, Any]:
        """Return id, name, type, and color and visibility when Gmail returns them."""
        listed = self._execute(self._labels().list(userId=USER_ID), retry=True)
        raw = listed.get('labels') if isinstance(listed, dict) else None
        return {'labels': project_labels(raw)}

    def get_attachment(self, message_id: str, attachment_id: str) -> dict[str, Any]:
        """Return standard base64 for one attachment, or fail above 10 MiB.

        The MIME type comes from the matching format=full part. It is null when
        that part has no type. The failure text never includes attachment bytes.
        """
        message_id = _require_id(message_id, 'message_id')
        attachment_id = _require_id(attachment_id, 'attachment_id')
        message = self._execute(
            self._messages().get(userId=USER_ID, id=message_id, format='full'),
            retry=True,
        )
        payload = message.get('payload') if isinstance(message, dict) else None
        _found, mime_type = _matching_mime(payload, attachment_id)
        attachment = self._execute(
            self._messages().attachments().get(userId=USER_ID, messageId=message_id, id=attachment_id),
            retry=True,
        )
        data = attachment.get('data') if isinstance(attachment, dict) else None
        reported = attachment.get('size') if isinstance(attachment, dict) else None
        if isinstance(reported, int) and not isinstance(reported, bool) and reported > _MAX_ATTACHMENT_BYTES:
            raise ValueError('attachment_too_large:decoded attachment exceeds 10 MiB')
        if not isinstance(data, str) or not data:
            raise ValueError('invalid_input:attachment data is missing')
        decoded = _decode_base64url(data)
        if len(decoded) > _MAX_ATTACHMENT_BYTES:
            raise ValueError('attachment_too_large:decoded attachment exceeds 10 MiB')
        return {
            'attachment_id': attachment_id,
            'size': len(decoded),
            'mime_type': mime_type,
            'data_base64': base64.b64encode(decoded).decode('ascii'),
        }

    def modify_labels(
        self,
        message_id: str,
        add: Sequence[str] = (),
        remove: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Add or remove labels after resolving user labels and the five system labels.

        User labels and INBOX, UNREAD, STARRED, IMPORTANT, and SPAM are resolved
        before one unretried modify. Every other system label fails before that
        call.
        """
        message_id = _require_id(message_id, 'message_id')
        add_entries = _label_entries(add, 'add')
        remove_entries = _label_entries(remove, 'remove')
        if not add_entries and not remove_entries:
            raise ValueError('invalid_input:at least one label change is required')
        listed = self._execute(self._labels().list(userId=USER_ID), retry=True)
        raw_labels = listed.get('labels') if isinstance(listed, dict) else None
        labels = project_labels(raw_labels)
        add_ids = _resolve_labels(add_entries, labels)
        remove_ids = _resolve_labels(remove_entries, labels)
        if set(add_ids) & set(remove_ids):
            raise ValueError('invalid_input:label cannot be both added and removed')
        body: dict[str, list[str]] = {}
        if add_ids:
            body['addLabelIds'] = add_ids
        if remove_ids:
            body['removeLabelIds'] = remove_ids
        response = self._execute(
            self._messages().modify(userId=USER_ID, id=message_id, body=body),
            retry=False,
        )
        return _message_labels(message_id, response)

    def create_label(
        self,
        name: str,
        background_color: str | None = None,
        text_color: str | None = None,
        label_list_visibility: str | None = None,
        message_list_visibility: str | None = None,
    ) -> dict[str, Any]:
        """Create one user label with one unretried users.labels.create."""
        name = _label_name(name)
        body: dict[str, Any] = {'name': name}
        if background_color is not None or text_color is not None:
            background, text = validate_color(background_color, text_color)
            body['color'] = {'backgroundColor': background, 'textColor': text}
        if label_list_visibility is not None:
            body['labelListVisibility'] = _visibility(
                label_list_visibility,
                LABEL_LIST_VISIBILITY,
                'label_list_visibility',
            )
        if message_list_visibility is not None:
            body['messageListVisibility'] = _visibility(
                message_list_visibility,
                MESSAGE_LIST_VISIBILITY,
                'message_list_visibility',
            )
        response = self._execute(
            self._labels().create(userId=USER_ID, body=body),
            retry=False,
        )
        return _single_label(response)

    def update_label(
        self,
        label: str,
        name: str | None = None,
        background_color: str | None = None,
        text_color: str | None = None,
        clear_color: bool = False,
        label_list_visibility: str | None = None,
        message_list_visibility: str | None = None,
    ) -> dict[str, Any]:
        """Apply name, color, or visibility changes to one user label with one unretried full update."""
        label = _require_id(label, 'label')
        if name is not None:
            name = _label_name(name)
        colors_given = background_color is not None or text_color is not None
        if clear_color and colors_given:
            raise ValueError('invalid_input:clear_color cannot be combined with a color')
        background = text = ''
        if colors_given:
            background, text = validate_color(background_color, text_color)
        new_label_list_visibility = (
            _visibility(label_list_visibility, LABEL_LIST_VISIBILITY, 'label_list_visibility')
            if label_list_visibility is not None
            else None
        )
        new_message_list_visibility = (
            _visibility(message_list_visibility, MESSAGE_LIST_VISIBILITY, 'message_list_visibility')
            if message_list_visibility is not None
            else None
        )
        if (
            name is None
            and not colors_given
            and not clear_color
            and label_list_visibility is None
            and message_list_visibility is None
        ):
            raise ValueError('invalid_input:at least one label change is required')
        listed = self._execute(self._labels().list(userId=USER_ID), retry=True)
        raw_labels = listed.get('labels') if isinstance(listed, dict) else None
        label_id = _resolve_user_label(label, project_labels(raw_labels))
        current = self._execute(self._labels().get(userId=USER_ID, id=label_id), retry=True)
        if not isinstance(current, dict):
            raise ValueError('api_failure:Gmail did not return a label')
        current_name = current.get('name')
        if not isinstance(current_name, str) or not current_name:
            raise ValueError('api_failure:Gmail did not return a label')
        body: dict[str, Any] = {'id': label_id, 'name': current_name}
        for key in ('labelListVisibility', 'messageListVisibility'):
            value = current.get(key)
            if isinstance(value, str) and value:
                body[key] = value
        current_color = current.get('color')
        if (
            isinstance(current_color, dict)
            and isinstance(current_color.get('backgroundColor'), str)
            and isinstance(current_color.get('textColor'), str)
        ):
            body['color'] = {
                'backgroundColor': current_color['backgroundColor'],
                'textColor': current_color['textColor'],
            }
        if name is not None:
            body['name'] = name
        if colors_given:
            body['color'] = {'backgroundColor': background, 'textColor': text}
        if clear_color:
            body.pop('color', None)
        if new_label_list_visibility is not None:
            body['labelListVisibility'] = new_label_list_visibility
        if new_message_list_visibility is not None:
            body['messageListVisibility'] = new_message_list_visibility
        response = self._execute(
            self._labels().update(userId=USER_ID, id=label_id, body=body),
            retry=False,
        )
        return _single_label(response)

    def create_draft(
        self,
        to: Sequence[str],
        body: str,
        cc: Sequence[str] | None = None,
        bcc: Sequence[str] | None = None,
        subject: str = '',
    ) -> dict[str, str]:
        """Create one text/plain draft. This never calls drafts.send or messages.send."""
        recipients = _mailboxes(to, 'to', required=True)
        copied = _mailboxes(cc, 'cc', required=False)
        hidden = _mailboxes(bcc, 'bcc', required=False)
        subject = _one_line_subject(subject)
        if not isinstance(body, str) or not body.strip():
            raise ValueError('invalid_input:body must contain text')
        raw = _draft_message(recipients, copied, hidden, subject, body)
        created = self._execute(
            self._drafts().create(userId=USER_ID, body={'message': {'raw': raw}}),
            retry=False,
        )
        return _draft_result(created)

    def _messages(self) -> Any:
        """Return users.messages for the personal mailbox."""
        return _child(_child(self._resource(), 'users'), 'messages')

    def _labels(self) -> Any:
        """Return users.labels for the personal mailbox."""
        return _child(_child(self._resource(), 'users'), 'labels')

    def _drafts(self) -> Any:
        """Return users.drafts for the personal mailbox."""
        return _child(_child(self._resource(), 'users'), 'drafts')
