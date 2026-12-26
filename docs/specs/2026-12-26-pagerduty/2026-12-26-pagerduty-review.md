# PagerDuty MCP and status page history — Code Review

> Agent-generated from `superpowers/requesting-code-review`. Update **Status** as feedback is addressed.

**Design:** [2026-12-26-pagerduty-design.md](./2026-12-26-pagerduty-design.md)
**Plan:** [2026-12-26-pagerduty-plan.md](./2026-12-26-pagerduty-plan.md)
**Branch:** `feat/2026-12-26-pagerduty`
**Review range:** `3f5c23f27ab26c927bf5a8384d812d49adfe7a0c..16baf556e5535706964f948151f0ef6e091494c6` (2026-12-26)

## Assessment

**Ready to merge?** Yes

The 18 default tools and two history tools are present. Re-review verified all four fixes and their test coverage.

## Strengths

- The client restricts requests to the configured region, sanitizes failures and avoids replaying writes.
- Reconstruction separates source evidence from public updates. Confirmation consumes an immutable proposal under a page lock after checking for changes.
- The tests exercise MCP discovery, REST request shapes, concurrent applies and uncertain responses with simulated PagerDuty data.

## Issues

### Critical

None.

### Important

| # | Status | Location | Finding | Notes |
|---|--------|----------|---------|-------|
| 1 | Fixed | `omcp/servers/pagerduty/app/apply.py:185` | Readback accepts any notification value except literal true. A create returned `verified` with a missing flag, the string `"true"` or the number 1. Require literal false on every written update before verifying. Reject malformed flags during timeline validation and cover absent and malformed readback in tests. | Reproduced with mock responses. |
| 2 | Fixed | `omcp/servers/pagerduty/app/resources.py:249` | Restricting the router fallback to `unrouted` prevents updating or appending to routers that send unmatched events to a service. Accept a validated service ID as well and test preservation through GET and PUT. | The pinned router endpoint describes both fallbacks. A service destination reproduced `malformed` during append. |
| 3 | Fixed | `omcp/servers/pagerduty/app/preview.py:358` | Adding to a post with 50 updates produces a ready preview for 51 entries. Enforce the designed limit before saving the proposal and test adding to 49 and 50 entries. | The pinned `StatusPagePost.updates` also specifies a maximum of 50. |
| 4 | Fixed | `omcp/servers/pagerduty/checks/test_apply.py:237` | The wire-contract test hardcodes all three production reconstruction sentences and the production title through a fixture. A wording edit would fail a behavior test. Use injected fixture wording or compare the request against the reviewed preview while retaining independent assertions on times, references and privacy. | Repository authored-surface rule. |

### Minor

None.

## Re-review

The re-review covered `3f5c23f27ab26c927bf5a8384d812d49adfe7a0c..b0566b792733911c278adf80da277b9a68650a21`. Written updates now require explicit notification suppression on readback. Router updates preserve service fallbacks, insertion respects the 50-entry limit, and the request test compares public wording with the reviewed proposal. The full Python checks and all 34 isolated tests passed. No new findings.

## Recommendations

- Use the documented disposable-page procedure to confirm account-specific timestamp persistence and approval behavior before backfilling production history.
