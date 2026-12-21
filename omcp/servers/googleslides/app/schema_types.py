# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Alias-carrying type annotations for googleslides MCP tool parameters.

FastMCP validates tool arguments with Pydantic. List/object-shaped args accept a
native value or a JSON-encoded string so agents have one rule for every such
argument.
"""

from typing import Annotated, Any

from pydantic import AliasChoices, Field

# List/object-shaped args accept a native value or a JSON-encoded string.
JsonListArg = str | list[Any]
JsonObjectArg = str | dict[str, Any]

# Typed batch_update ops: native list or JSON string; `requests` alias like Sheets.
BatchOpsArg = Annotated[
    str | list[Any],
    Field(validation_alias=AliasChoices('ops', 'requests')),
]

# Snapshot include flags: native list, JSON array string, or comma-separated.
IncludeArg = Annotated[str | list[str], Field(validation_alias=AliasChoices('include', 'includes'))]
