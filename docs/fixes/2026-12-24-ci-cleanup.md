# Fix detached Vitest cleanup in CI

**Date:** 2026-12-24
**Branch:** `fix/ci-cleanup`

## Problem

The shared Vitest cleanup test failed on GitHub Actions because a detached child still held its file lock after the runner timed out.

## Approach

Use the merged submodule revision that checks process ancestry when the runner restricts access to child environments. The shared suite already covers that restriction.

## Changes

- Update the `olib` submodule to `0f3cf0d`.

## Verification

- Full Python tests passed with `./olib/scripts/orunr py test-all --full`.
- The light-runner command `./olib/scripts/orunr dev test-all --parallel 4 --full-log-on-failure` passed with browser tests disabled, as in CI.
- Public license and cleanliness checks passed.

## Review

| # | Severity | Status | Location | Finding | Notes |
|---|----------|--------|----------|---------|-------|

## Links

- [Failing GitHub Actions run](https://github.com/oivindloe/omcp/actions/runs/51430966496)

- [Pull request](https://github.com/oivindloe/omcp/pull/9)
