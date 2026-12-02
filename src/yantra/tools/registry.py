"""In-process deterministic tool registry."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from pydantic import ValidationError as PydanticValidationError

from yantra.core.errors import (
    DuplicateToolError,
    InvalidToolDefinitionError,
    ToolNotFoundError,
)
from yantra.core.tools_schema import ProviderToolSchema
from yantra.tools._worker import WORKER_HANDLER_IDS
from yantra.tools.base import SideEffect, ToolDefinition
from yantra.tools.draft_policy import (
    MAIL_DRAFT_WRITE_OPERATIONS,
    MAIL_READ_OPERATIONS,
    PROHIBITED_MAIL_OPERATIONS,
    MailAdapterRegistration,
    MailOperationKind,
)
from yantra.tools.execution import ToolExecutionBoundaryMode
from yantra.tools.policy import AccountRef

__all__ = [
    "MailAdmissionStatus",
    "MailOperationAdmission",
    "ToolRegistry",
]


class MailAdmissionStatus(StrEnum):
    """Where an adapter-registered mail tool ended up in this registry."""

    ADMITTED = "admitted"
    """Executable and advertised: an explicitly classified read operation."""

    QUARANTINED = "quarantined"
    """Classified draft write, recorded but never executable or advertised."""


@dataclass(frozen=True, slots=True)
class MailOperationAdmission:
    """One adapter-declared tool name and the authority this registry granted it."""

    tool_name: str
    kind: MailOperationKind
    status: MailAdmissionStatus


def _validate_definition(tool: ToolDefinition) -> None:
    """Validate one definition's boundary reference and schemas."""
    if (
        tool.execution_boundary == ToolExecutionBoundaryMode.SUBPROCESS
        and tool.worker_handler_id not in WORKER_HANDLER_IDS
    ):
        raise InvalidToolDefinitionError("tool references an unregistered trusted worker handler")
    try:
        tool.input_model.model_json_schema()
        if tool.output_model is not None:
            tool.output_model.model_json_schema()
        tool.provider_schema()
    except (PydanticValidationError, TypeError, ValueError) as exc:
        raise InvalidToolDefinitionError(f"tool {tool.name!r} has an invalid schema") from exc


class ToolRegistry:
    """A local registry; callers still must authorize each invocation separately."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}
        self._quarantined_mail: dict[str, ToolDefinition] = {}
        self._mail_admissions: dict[str, MailOperationAdmission] = {}

    def register(self, tool: ToolDefinition) -> None:
        """Validate and register one tool, rejecting duplicate names.

        A name quarantined by a mail adapter registration is refused here as
        well, so a draft write cannot be made executable by re-registering the
        same name through the ordinary trusted-code entry point.
        """
        if tool.name in self._tools or tool.name in self._quarantined_mail:
            raise DuplicateToolError(f"tool {tool.name!r} is already registered")
        _validate_definition(tool)
        self._tools[tool.name] = tool

    def register_mail_adapter(
        self,
        registration: MailAdapterRegistration,
        definitions: Iterable[ToolDefinition],
        *,
        account: AccountRef,
    ) -> tuple[MailOperationAdmission, ...]:
        """Admit the tools of one trusted mail adapter registration.

        This is the only entry point that gives a mail operation mail
        semantics. Each definition must be classified by the exact tool name in
        the adapter registration; a name the adapter did not declare classifies
        as ``UNCLASSIFIED`` and is refused. No name, provider or description is
        inspected to infer a classification.

        Admission is all-or-nothing: every definition is validated before the
        registry is mutated, so a single prohibited or unclassified declaration
        leaves no partial registration and nothing to advertise. Prohibited
        operation classes (delivery, alternate delivery, mailbox mutation,
        calendar invitation, ambiguous writes) are refused outright; they have
        no approval, grant or configuration override.

        ``account`` is the exact account this host is configured to connect. A
        registration naming another account is refused, so an adapter cannot
        widen the account surface by being registered against the wrong host
        configuration.

        Classified reads become executable and advertised. Classified draft
        writes are recorded as ``QUARANTINED``: they are never listed or
        exported as provider schemas and cannot be resolved for execution,
        because durable occurrence debit, single-use dispatch claims and
        journal mediation (P05/P08) do not exist yet.
        """
        if registration.account != account:
            raise InvalidToolDefinitionError(
                "mail adapter registration does not match the configured exact account"
            )

        pending: list[tuple[ToolDefinition, MailOperationKind]] = []
        seen: set[str] = set()
        owner_id: UUID | None = None
        for definition in definitions:
            kind = registration.kind_for(definition.name)
            if kind is MailOperationKind.UNCLASSIFIED:
                raise InvalidToolDefinitionError(
                    f"mail tool {definition.name!r} has no adapter operation classification"
                )
            if kind in PROHIBITED_MAIL_OPERATIONS:
                raise InvalidToolDefinitionError(
                    f"mail tool {definition.name!r} declares a prohibited operation class"
                )
            if definition.owner_id is None or (
                owner_id is not None and definition.owner_id != owner_id
            ):
                raise InvalidToolDefinitionError("mail adapter tools must share one explicit owner")
            owner_id = definition.owner_id
            if kind in MAIL_DRAFT_WRITE_OPERATIONS:
                if definition.side_effect is not SideEffect.REVERSIBLE:
                    raise InvalidToolDefinitionError(
                        f"mail draft tool {definition.name!r} must declare a reversible effect"
                    )
                if not definition.permission_scopes:
                    raise InvalidToolDefinitionError(
                        f"mail draft tool {definition.name!r} must declare a permission scope"
                    )
            elif kind in MAIL_READ_OPERATIONS:
                if definition.side_effect is not SideEffect.READ_ONLY:
                    raise InvalidToolDefinitionError(
                        f"mail read tool {definition.name!r} must declare a read-only effect"
                    )
            else:
                raise InvalidToolDefinitionError(
                    f"mail tool {definition.name!r} has an unrecognized operation class"
                )
            if definition.name in seen:
                raise DuplicateToolError(
                    f"tool {definition.name!r} is repeated in this registration"
                )
            if definition.name in self._tools or definition.name in self._quarantined_mail:
                raise DuplicateToolError(f"tool {definition.name!r} is already registered")
            _validate_definition(definition)
            seen.add(definition.name)
            pending.append((definition, kind))

        admissions: list[MailOperationAdmission] = []
        for definition, kind in pending:
            if kind in MAIL_DRAFT_WRITE_OPERATIONS:
                self._quarantined_mail[definition.name] = definition
                status = MailAdmissionStatus.QUARANTINED
            else:
                self._tools[definition.name] = definition
                status = MailAdmissionStatus.ADMITTED
            admission = MailOperationAdmission(
                tool_name=definition.name,
                kind=kind,
                status=status,
            )
            self._mail_admissions[definition.name] = admission
            admissions.append(admission)
        return tuple(sorted(admissions, key=lambda admission: admission.tool_name))

    def mail_admissions(self) -> tuple[MailOperationAdmission, ...]:
        """List adapter admissions in stable name order, admitted and quarantined."""
        return tuple(self._mail_admissions[name] for name in sorted(self._mail_admissions))

    def get(self, name: str, *, version: int | None = None) -> ToolDefinition:
        """Return a registered tool by exact name and, when given, exact version.

        The unversioned lookup remains the established entry point. One
        definition is registered per name, so a requested version that differs
        from the registered immutable version is an unknown tool version. A
        quarantined mail draft operation is never returned, because no journal
        mediation exists to debit an occurrence or settle an ambiguous write.
        """
        try:
            tool = self._tools[name]
        except KeyError as exc:
            if name in self._quarantined_mail:
                raise ToolNotFoundError(
                    f"tool {name!r} is a quarantined mail draft operation and cannot be dispatched"
                ) from exc
            raise ToolNotFoundError(f"tool {name!r} is not registered") from exc
        if version is not None and tool.version != version:
            raise ToolNotFoundError(f"tool {name!r} version {version} is not registered")
        return tool

    def list(self) -> tuple[ToolDefinition, ...]:
        """List definitions in stable name-sorted order.

        Quarantined mail draft operations are never listed.
        """
        return tuple(self._tools[name] for name in sorted(self._tools))

    def unregister(self, name: str) -> ToolDefinition:
        """Remove and return a registered or quarantined tool by exact name."""
        if name in self._quarantined_mail:
            self._mail_admissions.pop(name, None)
            return self._quarantined_mail.pop(name)
        try:
            tool = self._tools.pop(name)
        except KeyError as exc:
            raise ToolNotFoundError(f"tool {name!r} is not registered") from exc
        self._mail_admissions.pop(name, None)
        return tool

    def export_provider_schemas(
        self, names: Iterable[str] | None = None
    ) -> tuple[ProviderToolSchema, ...]:
        """Export only capability and parameters, optionally for a selected subset.

        Omitting ``names`` keeps the established all-tools behavior. Metadata
        such as version, scopes, risk, handlers, timeouts, and byte bounds is
        never exported, and an unregistered selection fails closed. Adapter
        registrations therefore never advertise a prohibited operation, and a
        quarantined draft write is indistinguishable from an unknown tool.
        """
        if names is None:
            return tuple(tool.provider_schema() for tool in self.list())
        if isinstance(names, str):
            raise TypeError("names must be an iterable of tool names, not a string")
        selected = sorted(set(names))
        missing = [name for name in selected if name not in self._tools]
        if missing:
            raise ToolNotFoundError(f"tool {missing[0]!r} is not registered")
        return tuple(self._tools[name].provider_schema() for name in selected)
