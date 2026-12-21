# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Alias-carrying type annotations for googlesheets MCP tool parameters.

FastMCP validates tool arguments with Pydantic, so `validation_alias` lets a
single parameter answer to several caller-facing names while the advertised
`inputSchema` still shows one canonical name. That matters twice over: every
tool schema is spent from an agent's context budget, and parameter *renames*
here have repeatedly broken live callers (`sheet_id` → `sheet` on 2026-07-26).

**Widen, never rename.** When a parameter needs a better name, add the new name
as the canonical one and keep the old name in its `AliasChoices`. Aliases are
deliberately undocumented in docstrings — they exist so old calls keep working,
not as an invitation to pick a spelling.

Verified against fastmcp 3.4.4: aliases resolve inside FastMCP's validation
layer, `required` is preserved, and docstring-derived descriptions still attach.
`test_googlesheets_tool_aliases.py` guards all three properties against
FastMCP upgrades.
"""

from typing import Annotated

from pydantic import AliasChoices, Field

# Sheet targeting: a tab title or a numeric sheet id. `int` is part of the type
# because the docs advertise "numeric sheet_id" and agents pass one unquoted.
SheetArg = Annotated[str | int, Field(validation_alias=AliasChoices('sheet', 'sheet_id', 'sheet_name'))]

# The same range concept historically got three parameter names. `range` is the
# name agents reach for first, so it is an alias for both spellings.
RangeA1Arg = Annotated[str, Field(validation_alias=AliasChoices('range_a1', 'range'))]
RangeNotationArg = Annotated[str, Field(validation_alias=AliasChoices('range_notation', 'range'))]

# List/object-shaped args accept a native value or a JSON-encoded string, so
# there is one rule for every such argument rather than a per-argument table.
JsonListArg = str | list
JsonObjectArg = str | dict

# `ranges` predates the JSON convention as a comma-separated A1 string. It now
# takes a native list or a JSON array too, so no list-shaped argument is an
# exception; `_coerce_range_list` in server.py sorts out which shape arrived.
# `range` is an alias so the "`range` works everywhere" rule holds here as well
# — one range is a legal batch.
RangesArg = Annotated[str | list, Field(validation_alias=AliasChoices('ranges', 'range'))]

# Aliases below are names a caller guesses from Sheets API vocabulary. Each one
# means *exactly* the same value as its canonical parameter — that is the bar
# for adding one. Notably absent: `start_row` for the 0-based `start_index` of
# the insert/delete row tools. `read_cells.start_row` is 1-based, so accepting
# the guessed name at face value would shift the insert by one row with no
# failure; rejecting it costs a round trip and names the right parameter.
BatchDataArg = Annotated[str | list, Field(validation_alias=AliasChoices('data', 'updates'))]
# `batch_requests` op entries spell these `source` / `destination`, and the docs
# route callers between the two surfaces, so each accepts the other's spelling.
SourceRangeArg = Annotated[str, Field(validation_alias=AliasChoices('source_range', 'source'))]
# Pivot source uses `range` only — not `source`, which batch ops spell differently.
PivotSourceRangeArg = Annotated[str, Field(validation_alias=AliasChoices('source_range', 'range'))]
OptionalPivotSourceRangeArg = Annotated[str | None, Field(validation_alias=AliasChoices('source_range', 'range'))]
DestinationRangeArg = Annotated[str, Field(validation_alias=AliasChoices('destination_range', 'destination'))]
BatchOpsArg = Annotated[str | list, Field(validation_alias=AliasChoices('ops', 'requests'))]
StartColArg = Annotated[int, Field(validation_alias=AliasChoices('start_col', 'start_column'))]
EndColArg = Annotated[int, Field(validation_alias=AliasChoices('end_col', 'end_column'))]
NumRowsArg = Annotated[int, Field(validation_alias=AliasChoices('num_rows', 'count'))]
NumColumnsArg = Annotated[int, Field(validation_alias=AliasChoices('num_columns', 'count'))]
