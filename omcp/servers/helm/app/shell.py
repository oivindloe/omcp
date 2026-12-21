# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
import json
import os
import subprocess  # nosec B404
import tempfile
from typing import Any

KUBECONFIG = os.getenv('HELM_MCP_KUBECONFIG', '/kubeconfig')
DEFAULT_TIMEOUT_SEC = int(os.getenv('HELM_MCP_DEFAULT_TIMEOUT_SEC', '20'))
MAX_OUTPUT_BYTES = int(os.getenv('HELM_MCP_MAX_OUTPUT_BYTES', '200000'))
ALLOWED_CONTEXTS_RAW = os.getenv('HELM_MCP_ALLOWED_CONTEXTS', '')
ALLOWED_CONTEXTS = {context.strip() for context in ALLOWED_CONTEXTS_RAW.split(',') if context.strip()}


class HelmCommandError(RuntimeError):
    """Error raised when helm execution fails."""


def _truncate_output(value: str) -> str:
    encoded = value.encode('utf-8', errors='replace')
    if len(encoded) <= MAX_OUTPUT_BYTES:
        return value
    truncated = encoded[:MAX_OUTPUT_BYTES].decode('utf-8', errors='ignore')
    return f"{truncated}\n\n[truncated to {MAX_OUTPUT_BYTES} bytes]"


def _ensure_context_allowed(context: str | None) -> None:
    if not context or not ALLOWED_CONTEXTS:
        return
    if context in ALLOWED_CONTEXTS:
        return
    allowed = ', '.join(sorted(ALLOWED_CONTEXTS))
    raise HelmCommandError(f"context '{context}' is not allowed. allowed contexts: {allowed}")


def run_helm(
    args: list[str],
    *,
    context: str | None = None,
    timeout_sec: int | None = None,
    truncate_output: bool = True,
) -> str:
    _ensure_context_allowed(context)

    cmd = ['helm', f"--kubeconfig={KUBECONFIG}"]
    if context:
        cmd.extend(['--kube-context', context])
    cmd.extend(args)

    try:
        proc = subprocess.run(  # nosec B603
            cmd,
            check=True,
            text=True,
            capture_output=True,
            timeout=timeout_sec or DEFAULT_TIMEOUT_SEC,
        )
        return _truncate_output(proc.stdout) if truncate_output else proc.stdout
    except subprocess.TimeoutExpired as exc:
        raise HelmCommandError(
            f"helm command timed out after {timeout_sec or DEFAULT_TIMEOUT_SEC}s: {' '.join(cmd)}"
        ) from exc
    except subprocess.CalledProcessError as exc:
        stderr = _truncate_output(exc.stderr or '')
        raise HelmCommandError(f"helm command failed: {stderr}") from exc


def run_helm_json(
    args: list[str],
    *,
    context: str | None = None,
    timeout_sec: int | None = None,
) -> Any:
    # Parse full output first; truncating before json parsing can corrupt payloads.
    output = run_helm(
        args,
        context=context,
        timeout_sec=timeout_sec,
        truncate_output=False,
    )
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise HelmCommandError('helm returned non-JSON output') from exc


def with_temp_values_file(values_yaml: str | None) -> str | None:
    if not values_yaml:
        return None

    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as temp:
        temp.write(values_yaml)
        temp.flush()
        return temp.name
