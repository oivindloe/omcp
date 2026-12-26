# Report OMCP startup prerequisites and test the installed probe

**Date:** 2026-12-26
**Branch:** `fix/omcp-readiness`

## Problem

`omcp doctor` checks the selected ports but leaves operators to discover missing startup prerequisites during `up`. The installer always resolves the archive from `main`, so a caller tracking that branch cannot ensure the download matches its observed revision.

## Approach

**Tests:** Code, with failing tests first.

Use the runtime's existing catalog and prerequisite checks in doctor. Add a commit argument to the installer and verify the published wheel layout with an isolated Docker smoke test.

## Changes

- Doctor reports readiness and skips without refreshing hosted grants or creating runtime state.
- The installer accepts an optional commit SHA. Invocations without an argument use the archive for `main`.
- The opt-in smoke test builds and installs a wheel, starts the installed probe under a unique Compose project, and verifies MCP initialization.

## Verification

- `./olib/scripts/orunr py test-all --full` passed.
- `OMCP_TEST_DOCKER=1 ./olib/scripts/orunr py test tests.test_install` passed, including the installed probe smoke test.

## Review

Ready to merge at `37c9d5c`. No findings. Doctor uses the runtime prerequisite checks without refreshing grants. The installer validates the commit before downloading it, and the smoke test isolates Docker resources from the running stack.

| # | Severity | Status | Location | Finding | Notes |
|---|----------|--------|----------|---------|-------|

## Links

- PR: https://github.com/oivindloe/omcp/pull/11
