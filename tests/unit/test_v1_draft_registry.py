"""Registry admission tests for the draft-only mail boundary.

Fixtures are synthetic: no provider account, credential, connector or network
path is used. The registry is the only component under test; transport, auth,
journal and dispatch claims are out of scope for this file.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import BaseModel

from yantra.core.errors import (
    DuplicateToolError,
    InvalidToolDefinitionError,
    ToolNotFoundError,
)
from yantra.core.messages import ToolCall
from yantra.tools.base import ExecutionMode, SideEffect, ToolDefinition
from yantra.tools.draft_policy import (
    PROHIBITED_MAIL_OPERATIONS,
    MailAdapterRegistration,
    MailOperationKind,
    MailProvider,
    RegisteredMailOperation,
)
from yantra.tools.executor import ToolExecutor
from yantra.tools.registry import MailAdmissionStatus, MailOperationAdmission, ToolRegistry

OWNER = uuid4()
ACCOUNT = "fixture-acct-personal"
OTHER_ACCOUNT = "fixture-acct-work"


class MailInput(BaseModel):
    draft_id: str | None = None


class MailOutput(BaseModel):
    reference: str


def tool(
    name: str,
    *,
    side_effect: SideEffect = SideEffect.READ_ONLY,
    scopes: tuple[str, ...] = ("mail:read",),
) -> ToolDefinition:
    def execute(arguments: MailInput) -> MailOutput:
        return MailOutput(reference=arguments.draft_id or "none")

    return ToolDefinition(
        name=name,
        description="fixture mail tool",
        input_model=MailInput,
        output_model=MailOutput,
        executor=execute,
        execution_mode=ExecutionMode.SYNC,
        permission_scopes=frozenset(scopes),
        owner_id=OWNER,
        side_effect=side_effect,
    )


def draft_tool(name: str) -> ToolDefinition:
    return tool(name, side_effect=SideEffect.REVERSIBLE, scopes=("mail:draft",))


def registration(
    entries: dict[str, MailOperationKind],
    *,
    account: str = ACCOUNT,
) -> MailAdapterRegistration:
    return MailAdapterRegistration(
        provider=MailProvider.GMAIL,
        account=account,
        operations=tuple(
            RegisteredMailOperation(tool_name=name, kind=kind)
            for name, kind in sorted(entries.items())
        ),
    )


def assert_nothing_registered(registry: ToolRegistry) -> None:
    assert registry.list() == ()
    assert registry.export_provider_schemas() == ()
    assert registry.mail_admissions() == ()


def test_explicitly_classified_read_is_admitted_and_advertised() -> None:
    registry = ToolRegistry()
    read = tool("mail.threads.search")
    draft = draft_tool("mail.drafts.create")

    admissions = registry.register_mail_adapter(
        registration(
            {
                "mail.threads.search": MailOperationKind.SEARCH_THREADS,
                "mail.drafts.create": MailOperationKind.CREATE_DRAFT,
            }
        ),
        [read, draft],
        account=ACCOUNT,
    )

    assert admissions == (
        MailOperationAdmission(
            tool_name="mail.drafts.create",
            kind=MailOperationKind.CREATE_DRAFT,
            status=MailAdmissionStatus.QUARANTINED,
        ),
        MailOperationAdmission(
            tool_name="mail.threads.search",
            kind=MailOperationKind.SEARCH_THREADS,
            status=MailAdmissionStatus.ADMITTED,
        ),
    )
    assert registry.get("mail.threads.search") is read
    assert registry.list() == (read,)
    assert [schema.name for schema in registry.export_provider_schemas()] == ["mail.threads.search"]


@pytest.mark.parametrize("kind", sorted(PROHIBITED_MAIL_OPERATIONS))
def test_prohibited_class_under_innocuous_name_is_refused_before_mutation(
    kind: MailOperationKind,
) -> None:
    registry = ToolRegistry()
    smuggling = tool("notes.append")

    with pytest.raises(InvalidToolDefinitionError):
        registry.register_mail_adapter(
            registration({"notes.append": kind}), [smuggling], account=ACCOUNT
        )

    assert_nothing_registered(registry)
    with pytest.raises(ToolNotFoundError):
        registry.get("notes.append")


def test_unclassified_definition_is_refused_before_any_mutation() -> None:
    registry = ToolRegistry()
    declared = tool("mail.threads.search")
    undeclared = draft_tool("mail.drafts.create")

    with pytest.raises(InvalidToolDefinitionError):
        registry.register_mail_adapter(
            registration({"mail.threads.search": MailOperationKind.SEARCH_THREADS}),
            [declared, undeclared],
            account=ACCOUNT,
        )

    assert_nothing_registered(registry)


def test_draft_looking_name_is_not_inferred_as_a_classification() -> None:
    registry = ToolRegistry()

    with pytest.raises(InvalidToolDefinitionError):
        registry.register_mail_adapter(
            registration({"mail.threads.list": MailOperationKind.LIST_DRAFTS}),
            [draft_tool("mail.draft.create")],
            account=ACCOUNT,
        )

    assert_nothing_registered(registry)


def test_prohibited_entry_blocks_otherwise_valid_read_in_same_batch() -> None:
    registry = ToolRegistry()
    read = tool("mail.threads.search")
    delivery = tool("helper.transform")

    with pytest.raises(InvalidToolDefinitionError):
        registry.register_mail_adapter(
            registration(
                {
                    "mail.threads.search": MailOperationKind.SEARCH_THREADS,
                    "helper.transform": MailOperationKind.DELIVER,
                }
            ),
            [read, delivery],
            account=ACCOUNT,
        )

    assert_nothing_registered(registry)


def test_draft_write_is_quarantined_and_never_dispatchable() -> None:
    registry = ToolRegistry()
    draft = draft_tool("mail.drafts.create")
    registry.register_mail_adapter(
        registration({"mail.drafts.create": MailOperationKind.CREATE_DRAFT}),
        [draft],
        account=ACCOUNT,
    )

    assert registry.list() == ()
    assert registry.export_provider_schemas() == ()
    with pytest.raises(ToolNotFoundError):
        registry.get("mail.drafts.create")
    with pytest.raises(ToolNotFoundError):
        registry.export_provider_schemas(["mail.drafts.create"])


async def test_quarantined_draft_write_is_refused_by_the_local_executor() -> None:
    registry = ToolRegistry()
    registry.register_mail_adapter(
        registration({"mail.drafts.create": MailOperationKind.CREATE_DRAFT}),
        [draft_tool("mail.drafts.create")],
        account=ACCOUNT,
    )

    result = await ToolExecutor(registry).execute(
        ToolCall(call_id="call-1", name="mail.drafts.create", arguments={"draft_id": "draft-1"})
    )

    assert result.is_error is True
    assert result.result == {
        "error_code": "tool_not_found",
        "message": "tool 'mail.drafts.create' is not registered",
    }


def test_quarantined_name_cannot_be_reregistered_as_an_executable_tool() -> None:
    registry = ToolRegistry()
    registry.register_mail_adapter(
        registration({"mail.drafts.create": MailOperationKind.CREATE_DRAFT}),
        [draft_tool("mail.drafts.create")],
        account=ACCOUNT,
    )

    with pytest.raises(DuplicateToolError):
        registry.register(draft_tool("mail.drafts.create"))

    assert registry.list() == ()


def test_adapter_registration_must_match_the_configured_exact_account() -> None:
    registry = ToolRegistry()
    read = tool("mail.threads.search")

    with pytest.raises(InvalidToolDefinitionError):
        registry.register_mail_adapter(
            registration({"mail.threads.search": MailOperationKind.SEARCH_THREADS}),
            [read],
            account=OTHER_ACCOUNT,
        )

    assert_nothing_registered(registry)


def test_registration_account_mismatch_is_refused_before_the_read_is_admitted() -> None:
    registry = ToolRegistry()

    with pytest.raises(InvalidToolDefinitionError):
        registry.register_mail_adapter(
            registration(
                {"mail.threads.search": MailOperationKind.SEARCH_THREADS}, account=OTHER_ACCOUNT
            ),
            [tool("mail.threads.search")],
            account=ACCOUNT,
        )

    assert_nothing_registered(registry)


@pytest.mark.parametrize(
    "side_effect",
    [SideEffect.IRREVERSIBLE, SideEffect.UNKNOWN, SideEffect.READ_ONLY],
)
def test_draft_write_requires_a_reversible_effect(side_effect: SideEffect) -> None:
    registry = ToolRegistry()

    with pytest.raises(InvalidToolDefinitionError):
        registry.register_mail_adapter(
            registration({"mail.drafts.create": MailOperationKind.CREATE_DRAFT}),
            [tool("mail.drafts.create", side_effect=side_effect, scopes=("mail:draft",))],
            account=ACCOUNT,
        )

    assert_nothing_registered(registry)


@pytest.mark.parametrize(
    "side_effect",
    [SideEffect.REVERSIBLE, SideEffect.IRREVERSIBLE, SideEffect.UNKNOWN],
)
def test_read_declaration_with_write_semantics_is_refused(side_effect: SideEffect) -> None:
    registry = ToolRegistry()

    with pytest.raises(InvalidToolDefinitionError):
        registry.register_mail_adapter(
            registration({"mail.threads.search": MailOperationKind.SEARCH_THREADS}),
            [tool("mail.threads.search", side_effect=side_effect)],
            account=ACCOUNT,
        )

    assert_nothing_registered(registry)


def test_draft_write_without_a_permission_scope_is_refused() -> None:
    registry = ToolRegistry()

    with pytest.raises(InvalidToolDefinitionError):
        registry.register_mail_adapter(
            registration({"mail.drafts.create": MailOperationKind.CREATE_DRAFT}),
            [tool("mail.drafts.create", side_effect=SideEffect.REVERSIBLE, scopes=())],
            account=ACCOUNT,
        )

    assert_nothing_registered(registry)


def test_duplicate_name_inside_one_registration_is_refused_before_mutation() -> None:
    registry = ToolRegistry()
    read = tool("mail.threads.search")

    with pytest.raises(DuplicateToolError):
        registry.register_mail_adapter(
            registration({"mail.threads.search": MailOperationKind.SEARCH_THREADS}),
            [read, read],
            account=ACCOUNT,
        )

    assert_nothing_registered(registry)


def test_existing_tool_blocks_the_whole_mail_registration() -> None:
    registry = ToolRegistry()
    registry.register(tool("mail.threads.search"))
    draft = draft_tool("mail.drafts.create")

    with pytest.raises(DuplicateToolError):
        registry.register_mail_adapter(
            registration(
                {
                    "mail.threads.search": MailOperationKind.SEARCH_THREADS,
                    "mail.drafts.create": MailOperationKind.CREATE_DRAFT,
                }
            ),
            [draft, tool("mail.threads.search")],
            account=ACCOUNT,
        )

    assert registry.mail_admissions() == ()
    with pytest.raises(ToolNotFoundError):
        registry.get("mail.drafts.create")


def test_unregistering_a_quarantined_draft_clears_its_admission() -> None:
    registry = ToolRegistry()
    draft = draft_tool("mail.drafts.create")
    registry.register_mail_adapter(
        registration({"mail.drafts.create": MailOperationKind.CREATE_DRAFT}),
        [draft],
        account=ACCOUNT,
    )

    assert registry.unregister("mail.drafts.create") is draft
    assert registry.mail_admissions() == ()


def test_mail_read_requires_explicit_owner_before_registration() -> None:
    registry = ToolRegistry()
    definition = tool("mail.lookup").model_copy(update={"owner_id": None})
    with pytest.raises(InvalidToolDefinitionError, match="explicit owner"):
        registry.register_mail_adapter(
            registration({definition.name: MailOperationKind.READ_MESSAGE}),
            [definition],
            account=ACCOUNT,
        )
    assert_nothing_registered(registry)
