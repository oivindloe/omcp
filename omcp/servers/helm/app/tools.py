# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
import os
from typing import Any

from .shell import HelmCommandError, run_helm, run_helm_json, with_temp_values_file


def helm_list(
    namespace: str | None = None,
    all_namespaces: bool = True,
    filter_regex: str | None = None,
    context: str | None = None,
) -> list[dict[str, Any]]:
    args = ['list', '-o', 'json']
    if namespace:
        args.extend(['-n', namespace])
    elif all_namespaces:
        args.append('-A')

    if filter_regex:
        args.extend(['--filter', filter_regex])

    result = run_helm_json(args, context=context)
    if isinstance(result, list):
        return result
    raise HelmCommandError('helm list returned unexpected payload')


def helm_status(
    release: str,
    namespace: str,
    context: str | None = None,
) -> dict[str, Any]:
    args = ['status', release, '-n', namespace, '-o', 'json']
    try:
        result = run_helm_json(args, context=context)
        if isinstance(result, dict):
            return result
        raise HelmCommandError('helm status returned unexpected payload')
    except HelmCommandError as exc:
        # Some helm/status combinations still return plain text even when JSON is requested.
        # Fallback to plain text instead of failing the MCP tool call.
        if 'non-JSON output' not in str(exc):
            raise

    text_output = run_helm(['status', release, '-n', namespace], context=context)
    return {
        'release': release,
        'namespace': namespace,
        'context': context,
        'format': 'text',
        'raw': text_output,
    }


def helm_get_values(
    release: str,
    namespace: str,
    context: str | None = None,
    all_values: bool = False,
) -> dict[str, Any]:
    args = ['get', 'values', release, '-n', namespace, '-o', 'json']
    if all_values:
        args.append('--all')

    result = run_helm_json(args, context=context)
    if isinstance(result, dict):
        return result
    raise HelmCommandError('helm get values returned unexpected payload')


def helm_template(
    chart: str,
    release_name: str = 'rendered-release',
    namespace: str | None = None,
    context: str | None = None,
    values_yaml: str | None = None,
    set_values: list[str] | None = None,
    version: str | None = None,
) -> str:
    args = ['template', release_name, chart]
    if namespace:
        args.extend(['-n', namespace])
    if version:
        args.extend(['--version', version])
    if set_values:
        for set_value in set_values:
            args.extend(['--set', set_value])

    values_file_path = with_temp_values_file(values_yaml)
    try:
        if values_file_path:
            args.extend(['-f', values_file_path])
        return run_helm(args, context=context)
    finally:
        if values_file_path:
            os.unlink(values_file_path)
