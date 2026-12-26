# PagerDuty MCP

The local PagerDuty integration provides the actions in the [hosted MCP default tool group](https://docs.pagerduty.com/ai-automation/advance/pagerduty-mcp-server#tools-available) through PagerDuty's REST API. It also prepares and applies historical incident changes to existing External Status Pages. Account features and user permissions determine which operations PagerDuty allows. [PagerDuty External Status Page documentation](https://docs.pagerduty.com/incident-management/communicate/external-status-page)

## Configure and start

Use `omcp identity` to find the config directory. Add this instance to the relevant sections of `servers.yml`, using a free loopback port.

```yaml
servers:
  pagerduty-ops:
    type: pagerduty
    port: 9289
    region: us

profiles:
  default:
    - pagerduty-ops
```

Set `region` to `us` or `eu` for the account. Omitting it selects `us`. Save a [PagerDuty user REST API key](https://docs.pagerduty.com/account-admin/api-access-keys#generate-a-user-token-rest-api-key) in `<config_home>/credentials/pagerduty-ops` and restrict the file to mode `0600`. You can set `token_file` to an alternate absolute, home-relative, or config-relative path.

Writes that require a PagerDuty actor use the identity associated with the key. Choose a user with access to the incidents and status page you plan to use. Publishing and deleting history require write privileges on that page, and PagerDuty may still require approval. Keep the Compose port on loopback because the server can act with the configured user's permissions.

```bash
omcp auth status pagerduty-ops
omcp --only pagerduty-ops doctor
omcp --only pagerduty-ops up -d
omcp --only pagerduty-ops --show-cursor
```

The example serves MCP at `http://localhost:9289/mcp`. Use `--show-claude` for Claude Code configuration. Include any other instances you want to keep running in the same selection, since omcp uses one Compose project. A missing credential causes omcp to skip the affected instance and continue with the rest of the selection. omcp writes the key to a mode-`0600` runtime environment file, and Compose passes it to the container. The generated Compose fragments carry variable references.

## Tools

Use your MCP client's tool schemas to find the fields and examples for an action. Browse tools accept action-specific `filters` and return PagerDuty's continuation metadata. Management tools accept action-specific `body` fields. For schedules, provide `version: "v2"` or `version: "v3"` where an action supports both API versions.

| Tool | Actions |
| --- | --- |
| `browse_incidents` | `list`, `get`, `list_alerts`, `get_alert`, `list_notes`, `context` (related, past, outlier), `list_change_events`, `list_workflows`, `get_workflow` |
| `manage_incidents` | `create`, `update`, `add_note`, `add_responders`, `start_workflow` |
| `browse_services` | `list`, `get` |
| `manage_services` | `create`, `update` |
| `browse_schedules` | `list`, `get`, `list_users`, `list_oncalls`, `list_rotations`, `get_rotation`, `list_rotation_events`, `get_rotation_event`, `list_custom_shifts`, `get_custom_shift`, `list_overrides`, `get_override` |
| `manage_schedules` | `create`, `update`, `delete_schedule_v3`, `create_rotation`, `delete_rotation`, `create_rotation_event`, `update_rotation_event`, `delete_rotation_event`, `create_custom_shifts`, `update_custom_shift`, `delete_custom_shift`, `create_overrides`, `update_override`, `delete_override`, `create_override` |
| `browse_teams` | `list`, `get`, `list_members` |
| `manage_teams` | `create`, `update`, `delete`, `add_member`, `remove_member` |
| `browse_event_orchestrations` | `list`, `get`, `get_router`, `get_service`, `get_global` |
| `manage_event_orchestrations` | `update_router`, `append_router_rule` |
| `browse_alert_grouping` | `list`, `get` |
| `manage_alert_grouping` | `create`, `update`, `delete` |
| `browse_status_pages` | `list`, `list_severities`, `list_impacts`, `list_statuses`, `list_services`, `list_posts`, `get_post`, `list_post_updates`, `get_post_update` |
| `manage_status_pages` | `create_post`, `create_post_update` |
| `browse_escalation_policies` | `list`, `get` |
| `browse_users` | `list`, `get` |
| `browse_change_events` | `list`, `get`, `list_service` |
| `browse_activity` | `list_log_entries`, `get_log_entry` |
| `preview_status_page_history` | `reconstruct`, `create`, `edit_title`, `edit_update`, `add_update`, `delete_post`, `delete_update` |
| `apply_status_page_history` | Apply one saved preview after explicit approval |

Live status page writes accept incident and maintenance posts. An incident timestamp supplied by the operator goes through a history preview. Live notifications are opt-in. The live message limit is 7,500 characters per update.

## Rebuild history from an incident

Call `browse_status_pages` with `action: "list"` to find the target page ID. The page's `list_services`, `list_statuses`, `list_severities`, and `list_impacts` actions supply the IDs used in history. Use IDs from the destination page and incident post type.

Start with a read-only `preview_status_page_history` call.

```json
{
  "page_id": "PAGE_ID",
  "action": "reconstruct",
  "incident_id": "INCIDENT_ID",
  "choices": {
    "initial_impact_id": "PARTIAL_IMPACT_ID",
    "initial_severity_id": "MAJOR_SEVERITY_ID"
  }
}
```

You can also supply up to ten `incident_ids` or a resolved-incident search with `since` and `until`. A search accepts `team_ids`, technical `service_ids`, `offset`, and a `limit` of up to ten. Follow the returned `continuation` to get the next page of proposals. Each source has an independent result.

Reconstruction uses the incident's creation, intervening acknowledgement when present, and resolution times as estimates of customer impact. Read the neutral public wording and check it against what customers actually experienced. The source incident and evidence stay in the preview. When PagerDuty lacks a usable mapping or phase choice, supply explicit `choices.page_service_ids`, `choices.phase_status_ids`, or the severity and impact choices. For corrections to the generated public text or timestamps, submit the corrected entries through `action: "create"`, optionally including `source_id`.

## Preview explicit history

Use `preview_status_page_history` with a title and a timeline ordered from earliest to latest. The final entry must use the page's resolved incident status. Each timestamp must be in the past or present, include a time zone, and be representable at microsecond precision. A new history post supports 1–50 entries, a title of up to 128 characters, and messages of up to 5,000 characters. Adding an update to an existing post is also limited to 50 total entries.

```json
{
  "page_id": "PAGE_ID",
  "action": "create",
  "title": "Checkout latency",
  "entries": [
    {
      "message": "Checkout was slower than usual.",
      "reported_at": "2025-01-17T09:30:00-05:00",
      "status_id": "DETECTED_STATUS_ID",
      "severity_id": "MINOR_SEVERITY_ID",
      "impacted_services": [{"service_id": "CHECKOUT_PAGE_SERVICE_ID", "impact_id": "PARTIAL_IMPACT_ID"}],
      "update_frequency_ms": null
    },
    {
      "message": "Checkout latency returned to normal.",
      "reported_at": "2025-01-17T15:05:00Z",
      "status_id": "RESOLVED_STATUS_ID",
      "severity_id": "ALL_GOOD_SEVERITY_ID",
      "impacted_services": [{"service_id": "CHECKOUT_PAGE_SERVICE_ID", "impact_id": "OPERATIONAL_IMPACT_ID"}]
    }
  ]
}
```

The preview scans approved and pending posts for the source link when available or the same title and first timestamp. An `already_present` result provides the existing post ID. A `conflict` calls for selecting the post to correct or revising the draft. PagerDuty does not accept a source link on new historical posts. Renamed posts without that link and concurrent changes outside the integration can evade duplicate detection.

## Correct, publish, or remove a post

Use `browse_status_pages.list_posts` and `browse_status_pages.list_post_updates` to find exact IDs. `reviewed_status: "not_reviewed"` finds pending records. Use `get_post` with `filters.include: ["status_page_post_update"]` to expand its update references.

| Preview action | Inputs in addition to `page_id` |
| --- | --- |
| `edit_title` | `post_id` and the corrected `title` |
| `edit_update` | `post_id`, `update_id` and `changes` containing the writable fields to correct |
| `add_update` | `post_id` and one timestamped `entry` |
| `delete_update` | `post_id` and `update_id`. A sole update can only be removed through a separately previewed post deletion. |
| `delete_post` | `post_id` |

An update correction preserves omitted values. Clearing the interval uses an explicit null.

```json
{
  "page_id": "PAGE_ID",
  "action": "edit_update",
  "post_id": "POST_ID",
  "update_id": "UPDATE_ID",
  "changes": {
    "reported_at": "2025-01-17T15:04:00Z",
    "update_frequency_ms": null
  }
}
```

Review the proposed content, before and after values, affected services, and projected status. A ready result carries a `preview_id`. After the operator approves that exact preview, call `apply_status_page_history`.

```json
{"preview_id": "ID_FROM_PREVIEW", "confirm": true}
```

Deletion additionally requires the exact `page_id` and `post_id` again. For an update deletion, repeat `update_id` as well.

```json
{
  "preview_id": "ID_FROM_DELETE_UPDATE_PREVIEW",
  "confirm": true,
  "page_id": "PAGE_ID",
  "post_id": "POST_ID",
  "update_id": "UPDATE_ID"
}
```

Apply serializes writes to a page within one server process and rechecks the saved target and destination references before issuing a single write. Preview IDs expire after 15 minutes. A restart or cache eviction requires a fresh preview. A write attempt consumes the approval. The tool never repeats a write automatically, and outside writers can still change the page after the last check.

| Apply result | Meaning |
| --- | --- |
| `verified` | Readback matched the preview's content, order and timestamps. |
| `pending_approval` | Readback matched, and the applicable content awaits PagerDuty approval. |
| `rejected` | PagerDuty declined the request or marked the content as rejected. |
| `unverified` | A response arrived, but readback failed or differed from the intended result. |
| `uncertain` | The request may have succeeded, but the integration could not establish its outcome. |
| `deleted` | PagerDuty confirmed deletion of the exact IDs returned. |

Use the returned IDs, review states, and reconciliation instructions to inspect a pending, unverified, or uncertain result. Inspect the actual page before submitting another preview after an uncertain write.

Historical updates always request subscriber notifications to be disabled. A write remains unverified if PagerDuty does not explicitly return the disabled flag for the updates that were written. PagerDuty may still issue approval messages or trigger other provider automation. A backfill can appear publicly, change the most recent published incident status, and affect uptime metrics.

## Verify on a disposable page

1. Use a page and services you are authorized to change. Use a page with no real subscribers or notification destinations.
2. Preview one resolved incident with known times, check the page-local mappings and public wording, and approve that preview once.
3. Compare the saved timestamps and review state using `get_post` or `list_post_updates`. Check the page's rendered history and whether PagerDuty generated any approval or automation messages.
4. Preview a small correction and apply it. Check that unrelated updates and their timestamps stayed intact.
5. Create and review a separate deletion preview. Confirm deletion with the exact IDs and verify the disposable post is gone.

The repository tests use mocked REST responses and an in-process MCP client. They make no PagerDuty writes.
