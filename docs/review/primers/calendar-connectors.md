Calendar (approved §20). src/yantra/integrations/calendar (6b569fc).
contract.py: CalendarBinding, CalendarEvent, EventMutation, AvailabilityQuery exact fields; IANA zones; DST gap/fold raise CalendarTimeAmbiguityError unless explicit resolution; all-day uses dates; RRULE bounded no newlines; attendees never inferred; EventPreview + preview_digest binds approval; AvailabilitySnapshot completeness complete|partial|unknown.
google.py: MCP catalog semantics (list/search/get/suggest_time reads; create/update/delete/respond writes) require approved digest; stale version => CONFLICT; elicitation not fabricated.
microsoft.py: Graph calendars, calendarView (<=62 days), getSchedule, create with transactionId, PATCH/cancel with If-Match; sendMail/messages paths refused; recurrence writes UNSUPPORTED.
EventResult states CONFIRMED|UPDATED|CANCELLED|CONFLICT|UNSUPPORTED|DENIED|FAILED|UNKNOWN; ambiguous => UNKNOWN + reconcile.
Tests: test_v1_calendar_contract.py, test_v1_calendar_connectors.py.
