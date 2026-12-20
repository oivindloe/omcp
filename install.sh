#!/usr/bin/env bash
# Copyright 2026 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

set -euo pipefail

# Install omcp-next from the public omcp repository.
# curl -fsSL https://raw.githubusercontent.com/oivindloe/omcp/main/install.sh | bash

if [[ "$(uname -s)" != "Linux" ]]; then
  echo "omcp-next is Linux-only in this release; macOS support comes later." >&2
  exit 1
fi

ORIGINAL_PATH="${PATH}"

if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
  PATH="${HOME}/.local/bin:${PATH}"
  export PATH
fi

if ! uv python find '>=3.12' >/dev/null 2>&1; then
  uv python install 3.12
fi

uv tool install --force --python '>=3.12' 'git+https://github.com/oivindloe/omcp.git@main'

tool_bin="${HOME}/.local/bin"
if [[ ":${ORIGINAL_PATH}:" != *":${tool_bin}:"* ]]; then
  echo "Add ${tool_bin} to PATH, for example:" >&2
  echo '  export PATH="${HOME}/.local/bin:${PATH}"' >&2
  exit 1
fi
