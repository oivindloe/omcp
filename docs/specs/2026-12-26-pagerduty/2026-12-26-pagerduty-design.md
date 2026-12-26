# PagerDuty MCP and status page history

**Branch:** `feat/2026-12-26-pagerduty`
Status: **design**

## Outcome

Add one local `pagerduty` server to omcp. It provides the default PagerDuty MCP operations through PagerDuty's REST API. An operator can also rebuild an External Status Page from resolved PagerDuty incidents, supply an explicit historical timeline, correct existing entries, and remove an erroneous update or post with confirmation.

For example, an operator selects a resolved outage from last week, inspects a proposed timeline, corrects its customer impact and approves it. One new page post records the outage and its resolution at their original times. A subsequent correction changes the identified update in place. The source incident and its responders are untouched throughout.

## Basis and scope

The baseline is the [hosted PagerDuty MCP default `full-tools` group](https://docs.pagerduty.com/ai-automation/advance/pagerduty-mcp-server#tools-available) as documented on 2026-12-26. The matrix below fixes the functional contract. Exclude opt-in AI agents, early access groups, hosted OAuth, and the archived local MCP package. The server supplies the operations directly, with documented inputs and outputs, without depending on a second MCP endpoint or its private schemas.

The [External Status Page guide](https://docs.pagerduty.com/incident-management/communicate/external-status-page) distinguishes operational incidents from page posts and describes approvals, impact levels and subscriber controls. Page features and writes depend on the account plan and user permissions. History targets existing PagerDuty External Status Pages. Page provisioning, subscription management, postmortems, recurring synchronization, third-party import formats and historical maintenance reconstruction are outside this feature.

The [PagerDuty REST OpenAPI snapshot](https://github.com/PagerDuty/api-schema/blob/3606b1991e04a67afa3535ffd21ee7e5780dc5c5/reference/REST/openapiv3.json) defines the wire contract. In particular, `StatusPagePostPostRequest` allows 1–50 nested updates, each with its own writable `reported_at`. `StatusPagePostUpdateRequest` accepts that field on create and edit. Post-level `starts_at` and `ends_at` apply only to maintenance. Account behavior may constrain backdating or editing a resolved post. Verify persisted times and report any discrepancy.

## Runtime and boundaries

- **Catalog and runtime.** Accept `type: pagerduty`, an ordinary instance port, optional `region` (`us` by default or `eu`) and the standard optional `token_file`. Reject invalid regions in selected-instance validation. Classify a PagerDuty user API token as token-file auth with the standard default path `<config_home>/credentials/<instance>`. Reuse auth status, doctor, missing-token skips, selection and client config. Leave the starter catalog unchanged.
- **Packaging.** Follow ClickUp's local Compose build under `omcp/servers/pagerduty/` with a server-specific dependency file, Dockerfile and `app/`. Use the packaged servers build context and watch the server and shared helpers. Map the selected port on loopback to `MCP_HTTP_PORT`, expose stateless HTTP at `/mcp` and pass the region and `PAGERDUTY_USER_API_KEY` from the per-instance configuration and private runtime env. Never embed a secret value in generated YAML. Keep FastMCP dependencies out of the host CLI.
- **Server.** Register the named tools below with discoverable actions, typed inputs, required IDs, supported filters, request fields and examples. Reject unknown actions, missing or incompatible fields, and invalid IDs before dispatch. Reuse the shared HTTP runner, call logging and tool guard, with tool-level retries disabled for writes. Each process owns a reusable HTTP client and closes it on shutdown.
- **REST client.** Select only `https://api.pagerduty.com` or `https://api.eu.pagerduty.com` by region. Use token authentication, PagerDuty version headers, content types, required actor identity from the authenticated user where applicable, and endpoint-specific headers. Use fixed endpoint templates and encoded path components. Do not follow arbitrary response URLs or forward credentials on redirects. Bound request timeouts. Separate HTTP handling and pagination from domain actions.
- **Domain operations.** Group related API actions behind explicit handlers. Support resource-specific envelopes, repeated query keys, date windows, filters, includes, and offset or cursor pagination. Browse operations return records, IDs and continuation metadata. Surface individual results on multi-item writes. The history module consumes these same incident and page operations. It owns timeline construction, preview validation, comparisons, confirmation and readback.
- **Failures.** Return structured errors with action, relevant IDs, HTTP status and usable service details, including throttling hints. Distinguish permission, missing resource, validation, transport and uncertain write outcomes. Keep secrets, raw headers and private incident bodies out of logs and errors. Never automatically replay a mutation, including when a downstream read fails.

## Default tool contract

Each row names one MCP tool. Each action must be callable against the documented REST operation with applicable parameters. Support legacy and v3 schedule operations with explicit version selection where they overlap. Keep the same grouped tool names for client discovery. Extra history actions are listed separately.

| Tool | Actions |
| --- | --- |
| `browse_incidents` | `list`, `get`, `list_alerts`, `get_alert`, `list_notes`, `context` (related, past, outlier), `list_change_events`, `list_workflows`, `get_workflow` |
| `manage_incidents` | `create`, `update` (including acknowledge, reassign and resolve), `add_note`, `add_responders`, `start_workflow` |
| `browse_services` | `list`, `get` |
| `manage_services` | `create`, `update` |
| `browse_schedules` | `list`, `get`, `list_users`, `list_oncalls`, `list_rotations`, `get_rotation`, `list_rotation_events`, `get_rotation_event`, `list_custom_shifts`, `get_custom_shift`, `list_overrides`, `get_override` |
| `manage_schedules` | `create`, `update`, `delete_schedule_v3`, `create_rotation`, `delete_rotation`, `create_rotation_event`, `update_rotation_event`, `delete_rotation_event`, `create_custom_shifts`, `update_custom_shift`, `delete_custom_shift`, `create_overrides`, `update_override`, `delete_override`, `create_override` |
| `browse_teams` | `list`, `get`, `list_members` |
| `manage_teams` | `create`, `update`, `delete`, `add_member`, `remove_member` |
| `browse_event_orchestrations` | `list`, `get`, `get_router`, `get_service`, `get_global` |
| `manage_event_orchestrations` | `update_router`, `append_router_rule` (preserve existing rules and catch-all) |
| `browse_alert_grouping` | `list`, `get` |
| `manage_alert_grouping` | `create`, `update`, `delete` |
| `browse_status_pages` | `list`, `list_severities`, `list_impacts`, `list_statuses`, `get_post`, `list_post_updates` |
| `manage_status_pages` | `create_post`, `create_post_update` |
| `browse_escalation_policies` | `list`, `get` |
| `browse_users` | `list`, `get` |
| `browse_change_events` | `list`, `get`, `list_service` |
| `browse_activity` | `list_log_entries`, `get_log_entry` |

Default status page creation supports live incidents and maintenance. Subscriber notification defaults to false and requires explicit opt-in for live operations. Route caller-supplied incident update timestamps through the history workflow to avoid bypassing preview. Keep ordinary live operations available without a history preview.

## Rebuilding and correcting history

### Discovery

Extend `browse_status_pages` with `list_services`, `list_posts` and `get_post_update`. List incident posts with pagination and supported status and review filters. Fetch individual posts with expanded updates or page through their updates to obtain the actual timeline. Return IDs, labels, review state and timestamps when available. Handle references that contain only IDs. Include pending posts and updates when checking for duplicates and stale previews.

### Assemble a draft

Add `preview_status_page_history`, a read-only tool with the following operations. Every call names a destination page. Each proposal concerns one incident post.

- **Reconstruct.** Accept a resolved PagerDuty incident ID, a bounded list of IDs, or a paginated resolved-incident query with explicit `since` and `until` and optional service and team filters. Return separate draft results and continuation information. Limit a single preview to ten sources, with no silent truncation. A failure on one source does not discard the others.
- **Create.** Accept a public title and explicit ordered timeline without requiring a source incident. This also allows an operator to revise any reconstructed draft and preview it again, retaining the source ID for comparison when supplied.
- **Edit.** Accept a post ID and a title change, or a post ID plus an update ID and changed update fields. Fetch the existing resource, merge only supplied writable fields and show the diff. Allow correcting message, time, status, severity, service impacts and update interval. Preserve omitted fields, including original timestamps, except for forced notification suppression. Never send read-only fields or replace all updates when editing a title.
- **Add update.** Accept an existing post ID and one timestamped entry. Compare its proposed position with the current timeline. Reject invalid ordering or a duplicate entry and leave any service-side restrictions visible to the operator.
- **Delete post or delete update.** Require the exact post ID and, for one update, its ID. Show the target, affected timeline and resulting state. Deleting an update must never fall back to deleting its parent. Reject removal of the sole update and direct the operator to preview a separate post deletion if intended.

For reconstruction, fetch each incident and its log entries. Derive detected time from `created_at`, the first intervening acknowledgement from the timestamp of an acknowledgement log entry when available, and resolution from `resolved_at` or the final matching resolution log entry. Show uncertain or missing times and require corrections before publication. Skip an absent acknowledgement. Preserve actual chronology and distinct phases. Label incident times as estimates of customer impact. Never invent a timestamp or silently substitute the current time.

Generate neutral public wording for each phase. Keep source IDs and evidence in the private preview metadata. Do not copy internal notes, private titles, alert payloads, log text, identities or links into the public draft. Map affected business service IDs from incident impacts to the selected page's service references. Allow operator-supplied mappings when impact data is unavailable or incomplete. Resolve detected, investigating and resolved statuses against that page's incident metadata. Request explicit initial impact and severity when the source does not establish them. For resolution propose the page's operational impact and all-good severity where unambiguous. Show unresolved choices with candidate IDs. An incomplete proposal remains editable and cannot be applied.

Validate all references against the target page and post type. Require a nonempty title of up to 128 characters, nonempty messages within the documented page limit of 5,000 characters, 1–50 entries, and timezone-aware RFC 3339 times in the past or present. Compare instants in UTC. Require chronological order and a resolved final status for a new historical post. Display edits that would change the current page status prominently. Never send an incident's technical service ID as a status page service ID.

### Review and apply

Each preview shows the precise public contents, destination, source when applicable, timestamps, service impacts, before and after values, operation, duplicate candidates and notification policy. Check existing incident posts for a matching linked incident or matching title and first timestamp. A matching existing timeline returns its ID as already present. A conflicting match requires the operator to select an existing ID for correction or adjust the draft and preview again. Never choose a destructive overwrite by fuzzy match. PagerDuty does not expose a writable source link on this request. Explain the limits of detecting duplicates after renames or concurrent external changes.

Return a short-lived opaque preview ID only for a complete, actionable proposal. Keep a bounded process-local collection of immutable proposals with a 15-minute expiry. It is independent of HTTP sessions. Expired, evicted or lost previews require another read-only preview. Keep no local database or file of incident data.

Add `apply_status_page_history` accepting a preview ID and explicit confirmation. The tool description instructs the agent to show the proposal and obtain operator approval first. For deletion, require the page ID and post ID again, plus the update ID for an individual update. Reject absent, mismatched, stale or consumed confirmations. Accept no replacement contents at apply time. Recheck page references and duplicate candidates for creates, and compare the current target timeline to the preview snapshot for changes. If reads are incomplete or the target changed, stop before writing. Serialize competing applies for the same page within the process and consume the proposal before issuing the mutation. External writers can still race the final read.

Use the following operations relative to `/status_pages/{page_id}/posts`.

| Change | Request |
| --- | --- |
| Create history | One POST with a `post` envelope, incident type, status page reference, title, null maintenance times and all updates nested in chronological order. Omit nested parent references. |
| Edit a title | PUT `/{post_id}` with the full writable `post` envelope and no updates. |
| Insert or edit an update | POST `/{post_id}/post_updates` or PUT `/{post_id}/post_updates/{update_id}` with a `post_update` envelope and parent reference. |
| Delete | DELETE the exact post or update path and handle an empty 204 response. |

Supply typed references, message, `reported_at`, impacted services, severity, status, nullable `update_frequency_ms` and `notify_subscribers: false` on every history update, including nested ones. Do not expose a notification override for history. Title changes and deletes have no such switch. Show that backfills can be publicly visible, may affect uptime metrics and may trigger provider-side approval messages or other automation. Never promise complete silence or bypass PagerDuty approval.

After creation or update, read back the affected post and updates to verify timing by instant, order, intended changes and review status. Return page, post and update IDs and distinguish verified, pending approval, rejected and uncertain outcomes. Report unexpected timestamps or an unreadable confirmation as unverified with available IDs and reconciliation instructions. A timeout after sending a request may mean it succeeded. Never retry, recreate, compensate by deleting or report verified publication on uncertain evidence. Following deletion return the exact deleted identifiers and the service result.

## Acceptance and verification

1. A wheel installation can select, diagnose, start and discover a PagerDuty instance through existing omcp commands. Test US and EU hosts, custom and missing token files, separate credentials for two instances, loopback binding, env-file permissions and secret-free generated fragments and logs.
2. Exercise MCP tool discovery and every baseline action against mocked REST responses. Verify method, path, actor and version headers where applicable, request body and query encoding, pagination, unsupported actions, authorization failures, throttling, malformed responses and no replay on ambiguous writes. Run tests that actually import the server in its dependency environment because the host configuration excludes server code from some checks.
3. A fixture with a resolved incident, acknowledgement, private notes and two affected services produces a reviewable public timeline with correct mapped IDs, no private content and zero writes. Cover missing mappings and timestamps, corrected previews, multiple pages, pending approvals, exact and conflicting duplicates, and a source that fails in a group.
4. Confirming a preview creates one incident post containing all timestamped updates with subscriber notifications disabled. Verify timezone offsets, nested and standalone request shapes, provider rejection or timestamp changes, stale and expired previews, concurrent or repeated apply, a lost response and a failed readback. Ensure no history path writes to operational incidents.
5. Verify in-place title and update edits preserve unrelated fields, explicit creation works without source records, and a missing or incorrect deletion confirmation cannot remove resources. Check individual and whole-post deletion, including HTTP 204.
6. Document catalog setup, user-token permissions, limits, the default action matrix and examples of preview, correction, publication, verification and deletion. Run `./olib/scripts/orunr py test-all` plus server-specific tests. Provide a disposable-page smoke procedure for checking actual timestamp persistence, approval and notification behavior. Automated tests never publish to a real account.
