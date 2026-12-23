#!/usr/bin/env bash
# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

set -euo pipefail

# Install omcp from the public omcp GitHub source archive (main branch).
# curl -fsSL https://raw.githubusercontent.com/oivindloe/omcp/main/install.sh | bash

os_name="$(uname -s)"
if [[ "${os_name}" != "Linux" && "${os_name}" != "Darwin" ]]; then
  echo "omcp supports Linux and macOS." >&2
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

tmpdir="$(mktemp -d)"
trap 'rm -rf "${tmpdir}"' EXIT

archive="${tmpdir}/main.tar.gz"
curl -fsSL -o "${archive}" \
  'https://github.com/oivindloe/omcp/archive/refs/heads/main.tar.gz'
tar -xzf "${archive}" -C "${tmpdir}"

extracted="${tmpdir}/omcp-main"
if [[ ! -f "${extracted}/pyproject.toml" ]]; then
  echo "Downloaded archive did not contain omcp-main/pyproject.toml" >&2
  exit 1
fi

uv tool install --force --python '>=3.12' "${extracted}"

legacy_bin="${HOME}/.local/bin/omcp-next"
if [[ -e "${legacy_bin}" || -L "${legacy_bin}" ]]; then
  rm -f "${legacy_bin}"
fi

tool_bin="${HOME}/.local/bin"
if [[ ":${ORIGINAL_PATH}:" != *":${tool_bin}:"* ]]; then
  echo "Add ${tool_bin} to PATH, for example:" >&2
  echo '  export PATH="${HOME}/.local/bin:${PATH}"' >&2
  exit 1
fi
