"""Scoped, bounded SQLite history as an optional host supplement (7.1-7.5).

This is an explicit host-composed adapter behind the existing
:class:`~yantra.runtime.supplements.HostSupplementPort`. It reads exactly one
indexed history window from a principal-bound storage view and releases it as
one indivisible, optional, untrusted ``history`` supplement. It performs no
pagination, fallback, memory retrieval or live protocol reconstruction.

Security properties:

* the adapter is bound at construction to one trusted :class:`Principal`, one
  exact session identifier and explicit exclusive cursor/message/byte limits;
* owner, tenant, instance, session and purpose are checked before any storage
  call, and the injected live :class:`HistorySelectionAuthority` is consulted
  before the read with the exact immutable session/cursor/bounds and again
  before disclosure with the same selection and the finite ordered record IDs,
  so a revoked record or authority closes the turn;
* the returned window and eligible text are validated first, the trusted clock
  is read before the final authority, and nothing is awaited or read after the
  final authority;
* only ordinary visible ``user``/``assistant`` text is eligible. Historic
  ``system``/``developer``/``tool`` messages, tool calls, tool results,
  structured/media blocks and empty visible bodies make the whole window
  ineligible and fail closed as one unit;
* the rendered body contains only role labels and visible text; message ids,
  call ids, timestamps, provider extensions, metadata, arguments, observations
  and private reasoning are never forwarded, and the supplement is always
  untrusted user data rendered by the bounded compiler;
* emitted provenance binds the exact scoped selection and bounded revision with
  stable deterministic digests, while record and session identities stay out of
  model-facing text.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Protocol, runtime_checkable
from uuid import UUID

from pydantic import JsonValue, ValidationError

from yantra.context.assembly import MAX_SUPPLEMENT_TEXT_BYTES, HostSupplement
from yantra.context.errors import ContextContractError
from yantra.context.segments import SegmentKind
from yantra.context.tokens import utf8_length
from yantra.core.identity import Principal
from yantra.core.lineage import Classification
from yantra.core.messages import Message, MessageRole, ProvenanceSource, TextContent
from yantra.core.serialization import CanonicalJSONError, canonical_json_digest
from yantra.runtime.supplements import SupplementPurpose, SupplementRequest
from yantra.storage.sqlite_history import (
    MAX_HISTORY_WINDOW_BYTES,
    MAX_HISTORY_WINDOW_MESSAGES,
    HistoryWindow,
)

#: Base provenance identifiers; emitted values append deterministic digests so
#: distinct selections and revisions never share provenance.
HISTORY_SOURCE_REF_PREFIX = "history.session.window"
HISTORY_SOURCE_VERSION_PREFIX = "window.v1"
HISTORY_PROVENANCE_SCHEMA_VERSION = "yantra.runtime.history_provenance.v1"
_PROVENANCE_MAX_BYTES: Final = 1_048_576

_ELIGIBLE_ROLES = frozenset({MessageRole.USER, MessageRole.ASSISTANT})


@dataclass(frozen=True, slots=True)
class HistorySelection:
    """Immutable exact session/cursor/bounds for one bounded history read."""

    session_id: UUID
    after_ordinal: int
    max_messages: int
    max_bytes: int


@runtime_checkable
class HistoryWindowReader(Protocol):
    """Principal-bound storage view exposing the bounded history reader."""

    async def read_session_history_window(
        self,
        session_id: UUID,
        *,
        after_ordinal: int = 0,
        max_messages: int | None = None,
        max_bytes: int | None = None,
    ) -> HistoryWindow:
        """Return one bounded window for the bound principal's session."""
        ...


@runtime_checkable
class HistorySelectionAuthority(Protocol):
    """Host-owned live authorization check for one history selection.

    Implementations must consult current host state (session visibility,
    retention/revocation and principal scope) and must not trust cached
    booleans. The first call receives the exact immutable selection with
    ``record_ids=None`` before any storage read. The final call receives the
    same selection plus the finite ordered record IDs selected for disclosure
    after the returned window and eligible text have been validated. Neither
    call receives message content, metadata or provider extensions.
    """

    def is_authorized(
        self,
        *,
        principal: Principal,
        request: SupplementRequest,
        selection: HistorySelection,
        record_ids: tuple[UUID, ...] | None = None,
    ) -> bool:
        """Return whether this exact turn may select history."""
        ...


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _is_aware_datetime(value: object) -> bool:
    return (
        isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None
    )


def _validated_bounds(
    after_ordinal: object, max_messages: object, max_bytes: object
) -> tuple[int, int, int]:
    if isinstance(after_ordinal, bool) or not isinstance(after_ordinal, int) or after_ordinal < 0:
        raise ContextContractError("the history cursor must be a non-negative ordinal")
    if (
        isinstance(max_messages, bool)
        or not isinstance(max_messages, int)
        or not 1 <= max_messages <= MAX_HISTORY_WINDOW_MESSAGES
    ):
        raise ContextContractError("the history message limit is out of range")
    if (
        isinstance(max_bytes, bool)
        or not isinstance(max_bytes, int)
        or not 1 <= max_bytes <= MAX_HISTORY_WINDOW_BYTES
    ):
        raise ContextContractError("the history byte limit is out of range")
    return after_ordinal, max_messages, max_bytes


def _selection_document(selection: HistorySelection) -> dict[str, JsonValue]:
    return {
        "session_id": str(selection.session_id),
        "after_ordinal": selection.after_ordinal,
        "max_messages": selection.max_messages,
        "max_bytes": selection.max_bytes,
    }


def _provenance_digest(document: dict[str, JsonValue]) -> str:
    try:
        return canonical_json_digest(
            document,
            schema_version=HISTORY_PROVENANCE_SCHEMA_VERSION,
            max_bytes=_PROVENANCE_MAX_BYTES,
        )
    except CanonicalJSONError:
        raise ContextContractError("history provenance is not bounded canonical JSON") from None


def history_selection_digest(selection: HistorySelection) -> str:
    """Return the deterministic digest of the exact scoped history selection."""
    return _provenance_digest({"selection": _selection_document(selection)})


def history_revision_digest(
    selection: HistorySelection,
    record_ids: tuple[UUID, ...],
    *,
    next_ordinal: int | None,
    window_bytes: int,
) -> str:
    """Return the deterministic digest of the bounded window revision."""
    return _provenance_digest(
        {
            "selection": _selection_document(selection),
            "record_ids": [str(record_id) for record_id in record_ids],
            "next_ordinal": next_ordinal,
            "window_bytes": window_bytes,
        }
    )


def _validate_window(window: object, *, selection: HistorySelection) -> HistoryWindow:
    if not isinstance(window, HistoryWindow):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ContextContractError("history selection returned an invalid window")
    if window.session_id != selection.session_id:
        raise ContextContractError("history window belongs to a different session")
    if len(window.messages) > selection.max_messages or window.window_bytes > selection.max_bytes:
        raise ContextContractError("history window exceeds its declared bounds")
    return window


def _require_eligible_message(message: Message) -> None:
    if message.role not in _ELIGIBLE_ROLES:
        raise ContextContractError("history window contains a non-user/assistant role")
    if message.tool_calls or message.tool_result is not None:
        raise ContextContractError("history window contains tool protocol content")
    if not message.content:
        raise ContextContractError("history window contains an empty message")


def _render_window(window: HistoryWindow) -> str:
    """Render the whole eligible window as one bounded untrusted data record.

    Bytes are counted while each role prefix and text block is appended, so an
    oversized window is refused before any large join and is never truncated.
    """
    chunks: list[str] = []
    total_bytes = 0
    for message in window.messages:
        _require_eligible_message(message)
        separator = "\n\n" if chunks else ""
        prefix = f"{message.role.value}: "
        parts: list[str] = [separator, prefix]
        added = utf8_length(separator) + utf8_length(prefix)
        if total_bytes + added > MAX_SUPPLEMENT_TEXT_BYTES:
            raise ContextContractError("history window exceeds the supplement text cap")
        for position, block in enumerate(message.content):
            if not isinstance(block, TextContent):
                raise ContextContractError("history window contains non-text content")
            block_separator = "\n" if position else ""
            added += utf8_length(block_separator) + utf8_length(block.text)
            if total_bytes + added > MAX_SUPPLEMENT_TEXT_BYTES:
                raise ContextContractError("history window exceeds the supplement text cap")
            parts.extend((block_separator, block.text))
        total_bytes += added
        chunks.append("".join(parts))
    return "".join(chunks)


class HistorySupplementAdapter:
    """Host-composed port releasing one scoped SQLite history window per turn.

    The adapter is bound to one principal-bound storage view, one exact session
    and explicit exclusive cursor/limits. It reads at most one window per turn
    and never paginates, retries with different bounds or opens another source.
    """

    def __init__(
        self,
        *,
        storage: HistoryWindowReader,
        principal: Principal,
        session_id: UUID,
        authority: HistorySelectionAuthority,
        after_ordinal: int,
        max_messages: int,
        max_bytes: int,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(storage, HistoryWindowReader):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ContextContractError("a principal-bound history storage view is required")
        if not isinstance(principal, Principal):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ContextContractError("an authenticated Principal is required")
        if not isinstance(session_id, UUID):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ContextContractError("an exact history session identifier is required")
        if not isinstance(authority, HistorySelectionAuthority):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ContextContractError("a host HistorySelectionAuthority is required")
        validated_after, validated_messages, validated_bytes = _validated_bounds(
            after_ordinal, max_messages, max_bytes
        )
        self._selection = HistorySelection(
            session_id=session_id,
            after_ordinal=validated_after,
            max_messages=validated_messages,
            max_bytes=validated_bytes,
        )
        self._storage = storage
        self._principal = principal
        self._authority = authority
        self._clock = clock or _utc_now

    async def supplements_for_turn(self, request: SupplementRequest) -> Sequence[HostSupplement]:
        """Return zero or one optional history supplement, or fail closed."""
        if not isinstance(request, SupplementRequest):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ContextContractError("a SupplementRequest is required")
        self._require_request_scope(request)
        if not self._is_authorized(request):
            raise ContextContractError("history selection is not currently authorized")
        selection = self._selection
        try:
            window = await self._storage.read_session_history_window(
                selection.session_id,
                after_ordinal=selection.after_ordinal,
                max_messages=selection.max_messages,
                max_bytes=selection.max_bytes,
            )
        except Exception:  # noqa: BLE001 - storage failures fail closed without leaking
            raise ContextContractError("history window could not be read") from None
        self._require_request_scope(request)
        validated = _validate_window(window, selection=selection)
        if not validated.messages:
            return ()
        text = _render_window(validated)
        if not text:
            return ()
        record_ids = tuple(message.message_id for message in validated.messages)
        source_ref = f"{HISTORY_SOURCE_REF_PREFIX}:{history_selection_digest(selection)}"
        revision_digest = history_revision_digest(
            selection,
            record_ids,
            next_ordinal=validated.next_ordinal,
            window_bytes=validated.window_bytes,
        )
        source_version = f"{HISTORY_SOURCE_VERSION_PREFIX}:{revision_digest}"
        retrieved_at = self._current_time()
        if not self._is_authorized(request, record_ids=record_ids):
            raise ContextContractError("history selection is no longer authorized")
        try:
            supplement = HostSupplement(
                kind=SegmentKind.HISTORY,
                owner_id=self._principal.owner_id,
                tenant_id=self._principal.tenant_id,
                source_ref=source_ref,
                source_version=source_version,
                retrieved_at=retrieved_at,
                sensitivity=Classification.USER_PRIVATE,
                provenance=ProvenanceSource.EXTERNAL,
                text=text,
            )
        except ValidationError:
            raise ContextContractError("history evidence is not context-compatible") from None
        return (supplement,)

    def _require_request_scope(self, request: SupplementRequest) -> None:
        if request.purpose is not SupplementPurpose.AGENT_MODEL_TURN:
            raise ContextContractError("history request purpose is outside the bound turn")
        if request.session_id is None:
            raise ContextContractError("history selection requires an exact session")
        if request.session_id != self._selection.session_id:
            raise ContextContractError("history request session is outside the bound session")
        if (
            request.owner_id != self._principal.owner_id
            or request.tenant_id != self._principal.tenant_id
            or request.instance_id != self._principal.instance_id
        ):
            raise ContextContractError("history request is outside the principal scope")

    def _is_authorized(
        self, request: SupplementRequest, *, record_ids: tuple[UUID, ...] | None = None
    ) -> bool:
        try:
            return (
                self._authority.is_authorized(
                    principal=self._principal,
                    request=request,
                    selection=self._selection,
                    record_ids=record_ids,
                )
                is True
            )
        except Exception:  # noqa: BLE001 - failures must fail closed without leaking
            return False

    def _current_time(self) -> datetime:
        try:
            value = self._clock()
        except Exception:  # noqa: BLE001 - a broken clock must fail closed
            raise ContextContractError("the history clock failed") from None
        if not _is_aware_datetime(value):
            raise ContextContractError("the history clock must return a timezone-aware datetime")
        return value


__all__ = [
    "HISTORY_SOURCE_REF_PREFIX",
    "HISTORY_SOURCE_VERSION_PREFIX",
    "HistorySelection",
    "HistorySelectionAuthority",
    "HistorySupplementAdapter",
    "HistoryWindowReader",
    "history_revision_digest",
    "history_selection_digest",
]
