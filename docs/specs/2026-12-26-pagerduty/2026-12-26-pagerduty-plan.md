# PagerDuty MCP and status page history Implementation Plan

`/impl` prepares a linked worktree first. Create `2026-12-26-pagerduty-revision.md` beside this plan before Task 1 if absent. Do not read it during implementation. Run S_final after Task 4.

**Goal:** Provide the 18 default PagerDuty MCP tools and two tools for previewing and applying External Status Page history from resolved incidents or explicit entries.

**Architecture:** The host selects a token-file instance and renders a locally built Compose service. Its FastMCP process owns the REST client and a bounded cache of one-use previews. History uses the same incident and page operations as the default tools, with an additional approval and verification step for every historical mutation.

**Tech Stack:** Python 3.12+, FastMCP 3.4.4, Pydantic, httpx, Docker Compose, uv, OTestCase.

**Branch:** `feat/2026-12-26-pagerduty`

## Conventions

- Run commands from the worktree root. Gate every task with `./olib/scripts/orunr py test-all` and the explicit server suite below. There is no configured JS root. Host checks exclude the packaged server from some validation.
- One commit per task. Include the implementing status and revision file in Task 1. After each commit run `git fetch origin main && git rebase origin/main && git push -u origin HEAD`. Stop on conflicts. Use the workflow's pinned lease procedure only if the rebase rewrites a previously pushed workflow-owned branch.
- Give every function or method written or changed a brief docstring explaining purpose and assumptions. Import canonical modules directly, update callers and delete replaced modules without compatibility re-exports. Leave license headers to tooling.
- Use `OTestCase`, `OTransactionTestCase` or `OLiveServerTestCase` from `olib.py.django.test.cases` and `tests.django_setup.configure_django()`. Capture CLI output with `self.captureStdout()`. Avoid error, exception, warning, notice, deprecated and deprecation in test names.
- Code gets a failing test first. Authored surface gets no new test. Treat uncertainty as code. Test mixed logic and copy with fixture content without asserting live prose, per `olib/ai/skills/workflow/authored-surface.md`.
- Use the [approved design](2026-12-26-pagerduty-design.md) action matrix as the exact inventory and the [pinned REST schema](https://raw.githubusercontent.com/PagerDuty/api-schema/3606b1991e04a67afa3535ffd21ee7e5780dc5c5/reference/REST/openapiv3.json) for each operation's method, relative path, parameters, required fields, types, envelopes and examples. Consult the schema during development only. Keep fixtures synthetic, local and independent of implementation tables. Use `httpx.MockTransport` and an in-process FastMCP client. Never send live requests in tests.
- Below, `PD` means `omcp/servers/pagerduty`. Keep the isolated suite under `PD/checks/` without an `__init__.py`, outside host discovery. Run the shown command with the server dependencies layered over the existing test environment. If a new server dependency is needed include it in both the server project and this command.

## Task 1 — Select, package and connect a PagerDuty instance

**Test obligation:** code

**Files**

- Modify `omcp/auth/kinds.py`, `omcp/runtime/requirements.py`, `omcp/runtime/plan.py` and `omcp/runtime/compose.py` for auth classification, selected-instance validation, secret collection and rendering.
- Create `PD/__init__.py`, `PD/pyproject.toml`, `PD/Dockerfile`, `PD/app/__init__.py`, `PD/app/server.py` for lifecycle and guarded calls, and `PD/app/client.py` for transport, actor and pagination.
- Create `tests/test_pagerduty_runtime.py` and `PD/checks/test_client.py`.

**Interfaces and steps**

1. Add the tests below first. Run both suites and observe failures for the unregistered instance and missing client.
2. Extend the existing token-file set and `KNOWN_TYPES`. In `check_selected_instance` accept an omitted region as `us`, or exactly `us` or `eu`. Resolve `token_file` using `resolve_credential_path` and `_read_token_file`. In `collect_runtime_env` use the instance prefix plus `_USER_API_KEY` and `_REGION`. Render these as variable references for `PAGERDUTY_USER_API_KEY` and `PAGERDUTY_REGION` in `_render_pagerduty` with the same signature, build context, watch paths, port mapping, restart policy and registration pattern as ClickUp. Leave the starter catalog and host dependencies alone.
3. Package a Python 3.12-compatible server with fastmcp==3.4.4, httpx and pydantic. Copy the three shared helper modules like ClickUp. In `server.py` expose `mcp: FastMCP`, initialize a single reusable synchronous `PagerDutyClient` from env in the server lifespan and close on exit. Start `run_http` on `MCP_HTTP_PORT` at `/mcp`. Wrap calls with `run_tool(..., tool=name, retries=0)`. Use sanitized `ToolFailure` payloads and catch them outside the guard. Never log arguments, service response bodies or credentials, including via unexpected exception strings.
4. Implement `PagerDutyClient(token: str, region: str = "us", *, transport: httpx.BaseTransport | None = None)`, `close()`, and `request(method, path, *, action, ids, params=None, body=None, actor=False, headers=None) -> dict` for internal calls. Build paths from literal endpoint templates and validated encoded ID segments. Disallow empty, dot, path, query and URL inputs. Restrict hosts to the two in the design, disable redirects, use finite timeouts, token auth, JSON and the PagerDuty v2 Accept header with documented per-operation overrides. Resolve required From via GET /users/me and cache the user's email. Only allow trusted internal headers. Return decoded envelopes with continuation fields intact, retain per-item arrays (wrap a top-level array as `results`) and represent 204 explicitly. Surface sanitized action, IDs, status, service code, safe explanation and throttling hints. Distinguish forbidden, missing, invalid, malformed, transport and uncertain mutation outcomes. A failed read after a write never triggers replay.
5. Implement `iter_records(fetch, key: str)`, where `fetch` takes a continuation dict and returns a page. Follow `more` with advancing offset or `next_cursor` with cursor, never a returned URL. Reject malformed, incomplete or nonadvancing pages, including empty pages with more results. Preserve repeated query keys. History must be able to distinguish an empty complete result from incomplete reads.

**Tests and acceptance criteria**

- `test_pagerduty_selection_and_auth` covers both regions, invalid and unselected config, token status, doctor, missing token skips and client URL.
- `test_pagerduty_instances_are_isolated` checks default and custom token paths, two different instance credentials, 0600 env file, secret-free fragments and output, loopback and packaged build/watch paths.
- `test_client_hosts_actor_and_pages` checks auth, version, current-user lookup, repeated query keys, offset and cursor progression and client shutdown.
- `test_client_rejects_unsafe_targets_and_incomplete_pages` verifies no off-host call, no redirects or continuation loops.
- `test_client_failures_are_sanitized_and_never_replayed` covers 401/403/404/422/429, retry hints, invalid JSON, service and timeout failures, one write attempt, no token or private fixture data in output or logs.

A selected instance runs through existing CLI paths and the server imports and shuts down with a fake token. Build a wheel with `uv build --wheel --out-dir "$(mktemp -d)"` and verify the archive includes the Dockerfile, app, server project and shared helpers.

**Commands** — expect both suites to pass after implementation.

```sh
./olib/scripts/orunr py test-all
PYTHONPATH=omcp/servers/_shared:omcp/servers/pagerduty uv run --no-sync --with fastmcp==3.4.4 python -m unittest discover -s omcp/servers/pagerduty/checks
git commit -m "Package a token-file PagerDuty server and regional REST client"
git fetch origin main && git rebase origin/main && git push -u origin HEAD
```

## Task 2 — Expose all default tools and page discovery

**Test obligation:** code

**Files**

- Create `PD/app/operations.py` for validated dispatch, `PD/app/incidents.py` for incident and workflow actions, `PD/app/schedules.py` for both schedule versions, `PD/app/resources.py` for services, teams, policies, users, events, activity, alert grouping and orchestration, and `PD/app/pages.py` for page reads, live writes and typed reference builders.
- Modify `PD/app/server.py` to register the 18 grouped tools. Create `PD/checks/test_operations.py` and `PD/checks/test_pages.py`.

**Interfaces and steps**

1. Write the independent contract cases below for every action in the design. Run the server suite and verify missing tools fail.
2. Use typed grouped FastMCP handlers with action literals, explicit IDs and typed filter/body parameters. Include per-action required inputs, filters, fields and examples in discoverable schemas or descriptions. Validate action-specific combinations, extra fields, IDs, required query fields and body shapes before HTTP. A small internal operation table may specify method, template, path keys, accepted query keys, envelope and actor. Expose no generic HTTP tool. Use `dispatch(client, tool: str, action: str, **inputs) -> dict` as the single internal dispatch interface. Retain resource IDs and continuation metadata in responses. Use direct domain helpers where performing multiple reads.
3. Implement the incident group, including context mode mapping to `related_incidents`, `past_incidents`, `outlier_incident`, related change events and `/incident_workflows/{id}/instances`. Cover create, update including status and assignment, note and responder requests with their own envelopes. Provide internal reads of `/incidents/{id}/log_entries` and `/incidents/{id}/business_services/impacts` for reconstruction.
4. Implement the schedules group with explicit `version` choices `v2` and `v3` for overlapping actions. Use `/schedules`, `/oncalls` and `/v3/schedules` per schema. Distinguish legacy create_override and v3 create_overrides, require since and until for v3 shift and override lists, and preserve all batch results. Route rotation events through `/rotations/{rotation_id}/events`.
5. Implement all remaining resource groups. Distinguish `/teams/{id}/members` reads from `/teams/{id}/users/{user_id}` writes. For append_router_rule fetch the current router, validate the target set (default start), append to its rules only and PUT the writable orchestration path retaining other sets and catch-all. Reject missing or ambiguous targets before PUT.
6. Implement baseline page actions plus `list_services`, `list_posts`, `get_post_update`. Support post_type, status and reviewed_status filters and `include[]=status_page_post_update` where supported. Provide `read_timeline(client, page_id: str, post_id: str) -> dict` for complete ordered post and updates with IDs, timestamps and review state. Handle references, pagination and pending `not_reviewed` records. Missing required data must fail closed. Share `post_body` and `update_body` builders for whitelisted writable fields and typed references as in the pinned examples. Live creation supports incidents and maintenance. Default each notification flag to false and accept explicit opt-in. Reject incident reported_at on nested or standalone live writes, including attempts to mislabel an existing incident as maintenance. Allow maintenance schedule fields only on maintenance.

**Tests and acceptance criteria**

- `test_mcp_group_discovery_and_contracts` lists all 18 names through FastMCP, checks typed actions and executes parameterized examples for every baseline action against independently expected methods, paths, headers, params and bodies, including all context modes and overlapping schedule versions.
- `test_invalid_combinations_make_no_requests` covers unsupported actions, filters, malformed or missing IDs, missing windows and missing fields.
- `test_router_append_preserves_rules_and_catch_all` proves GET then one PUT retains unrelated rules and rejects unknown sets.
- `test_batch_and_browse_results_survive_dispatch` checks mixed results and pagination through MCP.
- `test_page_reads_include_pending_and_dereference_updates` exercises all extra reads and multi-page reference expansion.
- `test_live_writes_enforce_time_and_notification_policy` checks request envelopes, maintenance timing, notification opt-in, and no historical bypass.

Every design action is discoverable and callable through a fixed REST endpoint. No live posting operation can circumvent history approval.

**Commands** — expect both suites to pass.

```sh
./olib/scripts/orunr py test-all
PYTHONPATH=omcp/servers/_shared:omcp/servers/pagerduty uv run --no-sync --with fastmcp==3.4.4 python -m unittest discover -s omcp/servers/pagerduty/checks
git commit -m "Implement the default PagerDuty MCP action groups and status page discovery"
git fetch origin main && git rebase origin/main && git push -u origin HEAD
```

## Task 3 — Reconstruct, compare and preview historical timelines

**Test obligation:** code

**Files**

- Create `PD/app/timeline.py` for public models, validation and comparison, `PD/app/reconstruct.py` for incident-derived drafts and `PD/app/preview.py` for proposal construction and storage.
- Modify `PD/app/server.py` to register preview. Create `PD/checks/test_preview.py` and `PD/checks/fixtures.py` for reusable synthetic incident and page responses.

**Interfaces and steps**

1. Write preview tests first and see failing discovery. Register `preview_status_page_history(page_id: str, action, ...)` with typed action inputs for `reconstruct`, `create`, `edit_title`, `edit_update`, `add_update`, `delete_post` and `delete_update`. Reject conflicting input fields. Return a list of per-source preview results plus continuation for a query. Never issue a mutation.
2. Define a public entry with message, reported_at, status_id, severity_id, impacted_services as service_id/impact_id pairs, and nullable update_frequency_ms. Use typed partial changes preserving unset versus explicit null. Load complete destination services and incident statuses, severities and impacts. Resolve references by exact ID and validate page membership and post type. Compare timezone-aware RFC 3339 instants in UTC. Enforce design limits of 128, 5000 and 1–50 for new posts, nonblank text, valid ordered past or present instants and a resolved final entry for new history.
3. For reconstruct accept incident_id, 1–10 incident_ids, or since/until with service_ids, team_ids, offset and limit up to ten. Request resolved records only and return continuation without silent truncation. Fetch each resolved source with its paged logs and impacts. Use created_at, first intervening acknowledge_log_entry and resolved_at or final resolve_log_entry. Skip absent acknowledgement and never fabricate missing evidence. Match impacted business service IDs to page services' business_service.id, with explicit page service mappings for incomplete sources. Support operator choices for initial impact and severity and phase references. Use unambiguous destination descriptions for phase defaults and operational/all-good resolution. Otherwise include unresolved fields and candidate IDs. Return neutral public text and private source ID, time estimates and evidence separately. Keep failures per source.
4. For create accept title and entries with an optional source ID for revised drafts. For other actions fetch the specified incident post and full timeline. Apply only requested writable changes, preserve omitted fields and timestamps, reject duplicate or invalid insertions and reject removal of the last update. Return precise public before and after values, IDs, affected services, proposed position, current-state changes and notification/publication caveats.
5. For creates scan all incident posts including pending candidates using linked_resource incident ID or title and first instant. Compare normalized writable fields, ordered instants and service impacts. Exact duplicates return existing IDs. Conflicts require explicit correction and re-preview. Incomplete reads never imply absence. Share these checks with apply via `check_candidates(client, page_id, draft, source_id) -> list[dict]`.
6. Implement a process-scoped `PreviewStore` with a bounded ordered map, thread-safe access and injectable monotonic clock. `save(proposal) -> str` retains a detached immutable snapshot (e.g. serialized JSON) with a random opaque ID and 900-second expiry. `get(preview_id) -> dict` returns a fresh copy and rejects expired, lost or evicted IDs. `consume(preview_id)` atomically removes a still-valid entry or fails. Issue IDs only to complete, actionable proposals. Store operation, destination, selected IDs, before/after, references and source identifier without private raw records. Never persist to disk.

**Tests and acceptance criteria**

- `test_resolved_source_is_private_and_read_only` verifies correct chronology, two mapped services, no private titles, notes, identities, URLs or payloads, and only GETs.
- `test_reconstruction_handles_missing_evidence_and_choices` covers absent acknowledgement, resolution fallback, ambiguous references, invalid times, manual mapping and corrected re-preview.
- `test_sources_are_bounded_and_independent` checks ID and query selection, continuation, ten-source bound and independent failures.
- `test_explicit_history_validates_contents_and_instants` checks source-free creation, limits, UTC ordering, offsets, naive and future dates, foreign and maintenance references, unresolved final state.
- `test_preview_changes_only_targeted_fields` checks all five existing-post actions, explicit null, insertion position, duplicate entries, invalid targets, state changes and sole-update protection.
- `test_preview_compares_pending_and_existing_posts` covers linked matches, exact title/time, renamed conflicts, pending matches on later pages, incomplete reads and page isolation.
- `test_preview_store_lifetime_and_isolation` verifies expiry at 900 seconds, eviction, mutated caller data and consumption.

Preview returns only reviewable proposals with accurate notification policy. Invalid, incomplete, duplicate and conflicting proposals cannot be applied.

**Commands** — expect both suites to pass.

```sh
./olib/scripts/orunr py test-all
PYTHONPATH=omcp/servers/_shared:omcp/servers/pagerduty uv run --no-sync --with fastmcp==3.4.4 python -m unittest discover -s omcp/servers/pagerduty/checks
git commit -m "Preview reconstructed PagerDuty timelines and in-place history changes"
git fetch origin main && git rebase origin/main && git push -u origin HEAD
```

## Task 4 — Apply confirmed changes once, verify results and document operation

**Test obligation:** code

**Files**

- Create `PD/app/apply.py` for serialized application, mutation selection and reconciliation. Modify `PD/app/server.py` for tool registration and `PD/app/pages.py` for historical REST writes. Create `PD/checks/test_apply.py`.
- Add `PD/README.md` with setup, matrix, worked examples and smoke procedure. Link from `README.md`.

**Interfaces and steps**

1. Add failing tests for `apply_status_page_history(preview_id: str, confirm: bool, page_id: str | None = None, post_id: str | None = None, update_id: str | None = None)`. Use strict explicit true and reject replacements. The tool description directs the agent to show the preview and obtain operator approval. Require exact page and post IDs again for deletion and exact update ID for update deletion. Forbid an update ID for whole-post deletion.
2. Serialize applies for each page with a process-owned lock. Derive the lock key from the stored proposal. Inside the lock refetch the proposal, revalidate confirmation and current page references, then rescan duplicate candidates for creates or compare the entire fresh target snapshot including IDs and review state for other actions. Stop on incomplete reads, changes or new matches. Keep this ordering across synchronous worker threads.

```python
with page_lock:
    proposal = store.get(preview_id)
    validate_confirmation(proposal, confirm, page_id, post_id, update_id)
    recheck_destination(client, proposal)
    store.consume(preview_id)  # Also check expiry after potentially slow reads.
    result = write_once(client, proposal)
    return reconcile(client, proposal, result)
```

3. Implement `write_once(client, proposal) -> dict` using the design's exact endpoint table. A create is one incident POST with null maintenance fields, typed status_page, nested updates without a parent and no source link. A title PUT includes the complete writable post without updates. A standalone POST or PUT includes a typed parent. Force notify_subscribers false on every historical update. DELETE only the exact confirmed target and handle 204. Never write operational incidents.
4. Implement `reconcile(client, proposal, result) -> dict`. Return deleted identifiers and service result directly after deletion. Otherwise re-read the post and full updates, compare intended fields, order, instants and affected IDs, and expose available page, post and update IDs plus review state. Distinguish verified, pending approval, rejected and unverified/uncertain results. An unreadable response, lost acknowledgement or changed timestamp requires reconciliation instructions. Never retry a write, recreate or compensate.
5. Document configuration, token permissions, region, selection, missing credentials, account features, all tool actions, actual inputs and outputs, limits, preview edits, explicit history, approval and deletion confirmations. Include subscriber and uptime consequences, provider approval, duplicate matching limitations and external races. Describe a manual smoke on an authorized disposable page with no real subscribers, readback of timestamps and review status, checks for provider messages and separately confirmed cleanup. Do not perform live mutations. Verify wheel contents and exercise discovery from the packaged app using the same dependency overlay and shared module path.

**Tests and acceptance criteria**

- `test_apply_creates_one_verified_timeline` calls the MCP tools with a reconstructed and an explicit proposal, asserts exact nested request, false notification flags, no private source data and equivalent timezone readback.
- `test_apply_rejects_stale_and_unconfirmed_proposals` covers false, missing or mismatched confirmation, changed references, altered targets and pending duplicates, incomplete reads, eviction, expiry and expiry during recheck.
- `test_concurrent_and_repeated_apply_write_once` exercises competing same-page proposals and the same ID in parallel with deterministic thread coordination.
- `test_title_and_update_mutations_preserve_omitted_values` checks title PUT, standalone update creation and update PUT including typed parent, time, nullable interval and absence of read-only fields.
- `test_delete_requires_exact_ids_and_handles_empty_success` verifies both DELETE paths, sole-update refusal and no fallback to parent.
- `test_apply_distinguishes_approval_rejection_and_uncertainty` covers pending, provider denial, changed timestamps, malformed success, failed readback and lost response. Assert at most one mutation and no false verification.

All 20 tools are discoverable. A preview can produce at most one write. Readback and operator guidance make uncertain publication visible.

**Commands** — expect both suites to pass and the wheel to build.

```sh
./olib/scripts/orunr py test-all
PYTHONPATH=omcp/servers/_shared:omcp/servers/pagerduty uv run --no-sync --with fastmcp==3.4.4 python -m unittest discover -s omcp/servers/pagerduty/checks
uv build --wheel --out-dir "$(mktemp -d)"
git commit -m "Apply and verify confirmed PagerDuty history mutations and document usage"
git fetch origin main && git rebase origin/main && git push -u origin HEAD
```

## S_final — Code review

Run fresh checks from the prepared branch. Expect all checks to pass.

```sh
./olib/scripts/orunr py test-all --full
PYTHONPATH=omcp/servers/_shared:omcp/servers/pagerduty uv run --no-sync --with fastmcp==3.4.4 python -m unittest discover -s omcp/servers/pagerduty/checks
BASE_SHA=$(git merge-base HEAD origin/main)
HEAD_SHA=$(git rev-parse HEAD)
```

Dispatch `olib-reviewer` with the workspace contract, both SHAs, the PagerDuty tool and history scope, and the following files.

- `docs/specs/2026-12-26-pagerduty/2026-12-26-pagerduty-design.md`
- `docs/specs/2026-12-26-pagerduty/2026-12-26-pagerduty-plan.md`
- `docs/specs/2026-12-26-pagerduty/2026-12-26-pagerduty-review.md`

Report findings and track each Status in the review file. Under `/ship`, route actionable findings to the implementer and re-verify before PR creation.
