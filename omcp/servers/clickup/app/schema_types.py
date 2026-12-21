# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""JSON-schema-safe type aliases for local-clickup MCP tool parameters.

`typing.Any` serializes to an empty schema object ``{}``, which Cursor rejects
when listing tools (UI shows 0 tools / unable to list tools). Keep tool
parameter types concrete so FastMCP emits valid ``inputSchema`` fragments.
"""

# ClickUp assignees are usually numeric user ids; emails/usernames also appear.
AssigneeId = str | int
AssigneeList = list[AssigneeId]

# Custom field values span primitives, multi-select lists, and small objects.
JsonPrimitive = str | int | float | bool
CustomFieldValue = JsonPrimitive | list[JsonPrimitive] | dict[str, JsonPrimitive]
