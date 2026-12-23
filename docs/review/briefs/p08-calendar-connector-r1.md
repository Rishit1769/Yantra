FORCE-Task: T-R-CALENDAR-connector
FORCE-Domain: calendar-connectors

# Goal
In /Users/rishitsingh/Coding /Yantra implement the unified calendar contract with a Google Calendar MCP backend and a Microsoft Graph backend. Spec dream_build.md §20.1–20.5 (lines 3509-3635). Reuse: MCP catalog (src/yantra/integrations/mcp/catalog.py), accounts/quota/policy (src/yantra/integrations/accounts/), Graph request-guard pattern from src/yantra/integrations/mail/outlook.py (copy the pattern, do not import private helpers), SealedEffectExecutor (src/yantra/runtime/durable_effects.py). Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- New package src/yantra/integrations/calendar/ (__init__.py, contract.py, google.py, microsoft.py).
- contract.py: exactly `CalendarBinding{account_id, calendar_id, display_name, timezone, access_role}`, `CalendarEvent{account_id, calendar_id, provider_event_id?, version?, title, start, end, timezone, all_day, location?, description?, attendees, recurrence?, response_status?, notification_policy}`, `EventMutation{operation: create|update|cancel, account_id, calendar_id, event_id?, expected_version?, event_fields, occurrence_scope?: single|series|following, notify_attendees}`, `AvailabilityQuery{account_id, calendar_ids, time_min, time_max, timezone, participant_refs?}`. Validation: IANA timezone (zoneinfo); timed events: start/end are naive local wall times + timezone resolved via zoneinfo; nonexistent (DST gap) or ambiguous (fold) local times raise `CalendarTimeAmbiguityError` unless the caller supplies explicit `fold`/`gap_resolution`; end > start; all-day uses `date` boundaries (end exclusive) never midnight UTC; title required; recurrence must be explicit RRULE string bounded (<=512, must start with "RRULE:", no newlines); attendees: validated emails (no CR/LF), <=100, never inferred. `EventPreview{calendar, timezone, start/end local+UTC, attendees, notify_attendees, notification consequence text, recurrence, occurrence_scope}` + sha256 `preview_digest` for approval binding.
- Free/busy result type `AvailabilitySnapshot{busy intervals, source, completeness: complete|partial|unknown, retrieved_at}` — never claims a lock.
- google.py: semantics map for list_calendars, list_events, get_event, search_events, suggest_time (read), create_event, update_event, delete_event, respond_to_event (REVERSIBLE/IRREVERSIBLE writes; notifications are calendar effects). Writes require `approved_digest == preview_digest` and expected_version for update/cancel when the provider returns a version (mismatch/stale => CONFLICT requiring renewed approval, no overwrite). suggest_time unknown completeness => report unknown. Provider elicitation => DENIED provider_confirmation_required unless trusted callback.
- microsoft.py: Graph `GET /me/calendars`, `GET /me/calendars/{id}/calendarView?startDateTime&endDateTime` (bounded window <= 62 days, page size<=50, nextLink same-origin validation), `POST /me/calendar/getSchedule` for availability, `POST /me/calendars/{id}/events` with `transactionId` (deterministic from effect id) for create idempotency, `PATCH /me/events/{id}` with If-Match changeKey, cancel via `POST /me/events/{id}/cancel` (organizer) or DELETE only when explicitly approved. Scope: Calendars.Read for reads, Calendars.ReadWrite for writes; refuse Mail.Send in binding. Request guard refuses any /sendMail or /messages paths.
- Effects: `CalendarEffectExecutor` (SealedEffectExecutor) per backend; ambiguous create => UNKNOWN; reconcile via transactionId (Graph) or exact search (Google: title+start+calendar match; else UNKNOWN, never assert event exists). `EventResult{state: CONFIRMED|UPDATED|CANCELLED|CONFLICT|UNSUPPORTED|DENIED|FAILED|UNKNOWN, provider_event_id?, version?, receipt?}`.
- Quota acquire per call (accounts/quota.py).

# Scope
May create/edit only: src/yantra/integrations/calendar/*.py, tests/unit/test_v1_calendar_contract.py, tests/unit/test_v1_calendar_connectors.py, docs/features/calendar.md (new; Implemented vs requires live verification). Off-limits: mail/*, mcp/*, accounts/* semantics, dream_build.md. Do not stage or commit.

# Red first
Tests: New York spring-forward 02:30 raises ambiguity error without resolution; fall-back 01:30 needs explicit fold; all-day event serializes dates not UTC instants; end<=start rejected; RRULE with newline rejected; Graph create sends transactionId and stale changeKey update => CONFLICT without PATCH; Graph paths for sendMail refused pre-dispatch; Google create without matching approved digest refused; Google suggest_time partial => completeness unknown; ambiguous create => UNKNOWN and reconcile; quota.

# Checks
uv run pytest -q tests/unit/test_v1_calendar_contract.py tests/unit/test_v1_calendar_connectors.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
