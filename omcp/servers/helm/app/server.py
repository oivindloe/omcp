# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
from fastmcp import FastMCP
from http_run import run_http  # pylint: disable=import-error
from tool_guard import run_tool

from .tools import helm_get_values, helm_list, helm_status, helm_template

mcp = FastMCP('helm')

_LIST_RELEASES_DESCRIPTION = """List installed releases from configured Kubernetes contexts (read-only).

Searches all namespaces by default; set namespace or all_namespaces=false to
narrow the query."""
_STATUS_RELEASE_DESCRIPTION = "Get one installed release's status from a configured Kubernetes context (read-only)."
_GET_RELEASE_VALUES_DESCRIPTION = "Get one installed release's values from a configured Kubernetes context (read-only)."
_TEMPLATE_CHART_DESCRIPTION = """Render chart templates; this tool does not install, upgrade, or apply them.

chart may be a remote chart reference that Helm can resolve without client-local
state, or a filesystem path that already exists inside the Helm container.
Client-local workspace paths are unavailable unless they are separately mounted
into that container. values_yaml is transferred inline and can provide values
without requiring a client-side values file."""


def _ctx_summary(context: str | None) -> str | None:
    """Return the requested Kubernetes context as a compact log summary."""
    return f'context={context}' if context else None


@mcp.tool(description=_LIST_RELEASES_DESCRIPTION)
def helm_list_releases(
    namespace: str | None = None,
    all_namespaces: bool = True,
    filter_regex: str | None = None,
    context: str | None = None,
):
    """List installed Helm releases."""
    return run_tool(
        helm_list,
        namespace=namespace,
        all_namespaces=all_namespaces,
        filter_regex=filter_regex,
        context=context,
        tool='helm_list_releases',
        summary=_ctx_summary(context),
    )


@mcp.tool(description=_STATUS_RELEASE_DESCRIPTION)
def helm_status_release(
    release: str,
    namespace: str,
    context: str | None = None,
):
    """Get an installed Helm release's status."""
    return run_tool(
        helm_status,
        release=release,
        namespace=namespace,
        context=context,
        tool='helm_status_release',
        summary=_ctx_summary(context),
    )


@mcp.tool(description=_GET_RELEASE_VALUES_DESCRIPTION)
def helm_get_release_values(
    release: str,
    namespace: str,
    context: str | None = None,
    all_values: bool = False,
):
    """Get an installed Helm release's values."""
    return run_tool(
        helm_get_values,
        release=release,
        namespace=namespace,
        context=context,
        all_values=all_values,
        tool='helm_get_release_values',
        summary=_ctx_summary(context),
    )


@mcp.tool(description=_TEMPLATE_CHART_DESCRIPTION)
def helm_template_chart(
    chart: str,
    release_name: str = 'rendered-release',
    namespace: str | None = None,
    context: str | None = None,
    values_yaml: str | None = None,
    set_values: list[str] | None = None,
    version: str | None = None,
):
    """Render Helm chart templates without applying them."""
    return run_tool(
        helm_template,
        chart=chart,
        release_name=release_name,
        namespace=namespace,
        context=context,
        values_yaml=values_yaml,
        set_values=set_values,
        version=version,
        tool='helm_template_chart',
        summary=_ctx_summary(context),
    )


def run_server() -> None:
    """Serve Helm tools over FastMCP's maintained HTTP transport."""
    run_http(mcp, host='0.0.0.0', port=9188)  # nosec B104


if __name__ == '__main__':
    run_server()
