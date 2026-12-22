# Calendar Connectors (Google Calendar MCP and Microsoft Graph)

## Overview
Unified calendar contract plus two provider backends for explicit availability,
event changes, invitations and cross-provider scheduling (dream_build.md
§20.1–20.5). Multiple calendars under one account are separately selectable; no
default calendar is ever inferred from free text.

## Status
Implemented and unit-tested against mocked provider boundaries:
- `src/yantra/integrations/calendar/contract.py`
  - `CalendarBinding`, `CalendarEvent`, `EventMutation`, `AvailabilityQuery`,
    `AvailabilitySnapshot`, `EventPreview`, `EventResult`.
  - Timed events use naive local wall times plus an explicit IANA timezone
    resolved via `zoneinfo`; nonexistent DST gap or ambiguous fold wall times
    raise `CalendarTimeAmbiguityError` unless an explicit `gap_resolution` /
    `fold` is supplied.
  - All-day events use local `date` boundaries (end exclusive) and never a
    midnight UTC instant (no UTC instant for all-day previews).
  - Validation: end after start, required title, bounded explicit `RRULE:`
    recurrence (no CR/LF/NUL), up to 100 validated bare attendee emails that are
    never inferred, bounded identifiers and text fields.
  - `EventPreview` includes selected calendar, timezone, local/UTC boundaries,
    attendees, notification setting, notification consequence text, recurrence,
    occurrence scope and a deterministic sha256 `preview_digest` for approval
    binding.
  - Free/busy snapshots are best-effort (`complete | partial | unknown`) and
    never claim a lock on availability (`claims_lock` is always false).
- `src/yantra/integrations/calendar/google.py`
  - Semantics map over the MCP catalog `ToolSemantics`: `list_calendars`,
    `list_events`, `get_event`, `search_events`, `suggest_time` are READ_ONLY;
    `create_event`, `update_event` are REVERSIBLE; `delete_event`,
    `respond_to_event` are IRREVERSIBLE calendar effects (notifications require
    explicit approval).
  - Writes require `approved_digest == preview_digest`, account/calendar
    binding match and a calendar write scope. Provider elicitation is denied
    with `provider_confirmation_required` unless a trusted host confirmation
    callback approves it.
  - Update/cancel read the current provider version and yield `CONFLICT`
    without any write when the expected version is missing or stale.
  - `suggest_time` returns completeness `unknown` unless the provider reports
    complete free/busy data.
  - Ambiguous create reports `UNKNOWN`; reconciliation matches title + start +
    calendar exactly and never asserts existence on zero or multiple matches.
  - Quota permit acquired per tool call; `QuotaExhaustedError` blocks dispatch.
- `src/yantra/integrations/calendar/microsoft.py`
  - Graph routes: `GET /me/calendars`,
    `GET /me/calendars/{id}/calendarView` (bounded ≤62 day window, page size
    ≤50, same-origin nextLink validation), `POST /me/calendar/getSchedule`,
    `POST /me/calendars/{id}/events`, `PATCH /me/events/{id}` with `If-Match`,
    `POST /me/events/{id}/cancel`, and DELETE only when explicitly configured.
  - Internal request guard refuses foreign origins, unknown methods/routes,
    `/sendMail` and `/messages` paths before token lookup, quota or HTTP;
    `Mail.Send` is refused at binding validation; reads require
    `Calendars.Read`-class scopes and writes require `Calendars.ReadWrite`.
  - Create sends a deterministic `transactionId` derived from the effect id;
    ambiguous create is `UNKNOWN` and reconciliation re-sends the same
    `transactionId` without creating a duplicate.
  - Update/cancel compare provider `changeKey` and return `CONFLICT` without
    any PATCH/cancel when stale.
  - Quota permit acquired per request; 429 records `Retry-After` on the permit.
- `src/yantra/integrations/calendar/effects.py`
  - `CalendarEffectExecutor` implements `SealedEffectExecutor` for
    `DurableEffectCoordinator`; confirmed/updated/cancelled results settle as
    accepted provider-acknowledged evidence, `UNKNOWN` maps to
    dispatch-uncertain, and conflicts/denials/failures map to rejected.
- Tests: `tests/unit/test_v1_calendar_contract.py`,
  `tests/unit/test_v1_calendar_connectors.py`.

Requires live verification (not yet performed):
- Real Google Calendar MCP tool discovery for account-specific scopes, preview
  limitations, actual attendee notification behavior and `suggest_time`
  free/busy coverage.
- Real Microsoft Entra delegated consent with `Calendars.Read` /
  `Calendars.ReadWrite` (and confirmation that `Mail.Send` is absent from the
  OAuth request), live `getSchedule`/`calendarView` behavior, organizer cancel
  rules, Graph idempotent `transactionId` replay and real tenant quota pressure.
- Windows/macOS cross-platform verification of these connector paths.

## Known Limitations
- Graph recurring event writes are not implemented: create/update with an
  explicit RRULE returns `UNSUPPORTED`, as does `following` occurrence scope.
  No recurrence is expanded or silently altered.
- Graph list/read returns normalized fields only; provider-shaped Graph
  recurrence objects are not converted back to RRULE strings.
- Notifications are displayed in the preview and passed to the provider, but
  the exact delivery behavior remains provider/account-dependent and requires
  live verification.
- Availability snapshots acknowledge races with other calendar clients; they
  are never locks on availability.
