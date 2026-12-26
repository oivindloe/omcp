# Fix Python annotation failures in OMCP containers

**Date:** 2026-12-26
**Branch:** `fix/container-annotations`

## Problem

Several container modules referenced names before Python had defined them. Python 3.12 and 3.13 evaluate these annotations while loading modules, so affected services exited during startup.

## Approach

**Tests:** Code, with failing tests first.

Use `typing.Self` for classmethod factories, define the job record before its registry, and give the recursive Docs models explicit string aliases. Run imports under the interpreters used by the images.

## Changes

- Fix return annotations in the ClickUp client, the proxy entry points, and the shared Drive media request.
- Define the Google job record before the registry references it.
- Preserve the Docs response schema with explicit forward references.

## Verification

- `./olib/scripts/orunr py test tests.test_install` reproduced the import failures before the fixes and passed afterward.
- All ten first-party Docker images and the authenticated proxy completed MCP initialization on an isolated network. Affected servers used Python 3.12.16, and the proxy used Python 3.13.13.

## Review

Ready to merge. No findings. The factories return the class they construct, the job type is defined before its first use, and the Docs schema retains its recursive fields. The regression tests exercise imports on Python 3.12 and 3.13 and generate the Docs schema.

| # | Severity | Status | Location | Finding | Notes |
|---|----------|--------|----------|---------|-------|

## Links

- PR: https://github.com/oivindloe/omcp/pull/12
