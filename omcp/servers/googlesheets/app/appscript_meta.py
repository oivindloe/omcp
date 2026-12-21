# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Spreadsheet developer-metadata helpers for bound Apps Script project ids."""

from typing import Any

BOUND_SCRIPT_METADATA_KEY = 'mcp.googlesheets.bound_script_id'


def _search_filter() -> dict[str, Any]:
    """Return a Sheets dataFilter that looks up bound-script metadata by key."""
    return {'developerMetadataLookup': {'metadataKey': BOUND_SCRIPT_METADATA_KEY}}


def _search_bound_metadata(sheets_service: Any, spreadsheet_id: str) -> dict[str, Any] | None:
    """Return the first matched developerMetadata entry, or None if absent."""
    response = (
        sheets_service.spreadsheets()
        .developerMetadata()
        .search(
            spreadsheetId=spreadsheet_id,
            body={'dataFilters': [_search_filter()]},
        )
        .execute()
    )
    matched = response.get('matchedDeveloperMetadata') or []
    if not matched:
        return None
    return matched[0].get('developerMetadata')


def get_bound_script_id(sheets_service: Any, spreadsheet_id: str) -> str | None:
    """Return stored script id for spreadsheet, or None if unset."""
    if not spreadsheet_id:
        raise ValueError('invalid_input:spreadsheet_id is required')
    metadata = _search_bound_metadata(sheets_service, spreadsheet_id)
    if metadata is None:
        return None
    return metadata.get('metadataValue')


def set_bound_script_id(sheets_service: Any, spreadsheet_id: str, script_id: str) -> None:
    """Create or update DOCUMENT-visibility metadata mapping to script_id."""
    if not spreadsheet_id:
        raise ValueError('invalid_input:spreadsheet_id is required')
    if not script_id:
        raise ValueError('invalid_input:script_id is required')

    existing = _search_bound_metadata(sheets_service, spreadsheet_id)
    if existing is not None and existing.get('metadataId') is not None:
        request = {
            'updateDeveloperMetadata': {
                'dataFilters': [{'developerMetadataLookup': {'metadataId': existing['metadataId']}}],
                'developerMetadata': {'metadataValue': script_id},
                'fields': 'metadataValue',
            }
        }
    else:
        request = {
            'createDeveloperMetadata': {
                'developerMetadata': {
                    'metadataKey': BOUND_SCRIPT_METADATA_KEY,
                    'metadataValue': script_id,
                    'location': {'spreadsheet': True},
                    'visibility': 'DOCUMENT',
                }
            }
        }

    (sheets_service.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [request]}).execute())
