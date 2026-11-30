"""Typed lineage derivation, payload references and configuration epochs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo
from itertools import pairwise
from uuid import UUID

import pytest
from pydantic import ValidationError

from yantra.core.lineage import (
    MAX_DEPENDENCIES,
    MAX_SOURCES,
    Classification,
    ConfigEpoch,
    DenialReason,
    DisclosureSurface,
    Lineage,
    LineageDerivationError,
    PayloadRef,
    SourceKind,
    authorize_lineage_access,
    derive_lineage,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
EARLY = NOW + timedelta(hours=1)
LATE = NOW + timedelta(hours=3)
DIGEST = "a" * 64
PREFERENCE_DIGEST = "b" * 64
OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
OTHER_OWNER = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")


def _source(**overrides: object) -> Lineage:
    values: dict[str, object] = {
        "owner_id": OWNER,
        "account_id": "account-one",
        "source_kind": SourceKind.ACCOUNT,
        "source_ref": "document-1",
        "source_version": "v1",
        "classification": Classification.PUBLIC,
        "purposes": ("chat", "retrieval"),
        "destinations": ("local", "model"),
        "provider_policy_version": 7,
        "expires_at": LATE,
        "deletion_dependency_ids": ("dep-a",),
        "content_digest": None,
    }
    values.update(overrides)
    return Lineage.model_validate(values)


def _epoch(**overrides: object) -> ConfigEpoch:
    values: dict[str, object] = {
        "version": 4,
        "schema_version": 1,
        "preference_digest": PREFERENCE_DIGEST,
        "policy_version": 7,
        "grant_version": 2,
        "resource_ceiling_version": 3,
    }
    values.update(overrides)
    return ConfigEpoch.model_validate(values)


def test_lineage_derivation_intersects_authority_and_preserves_sources() -> None:
    first = _source(
        purposes=("chat", "retrieval"),
        destinations=("local", "model"),
        expires_at=LATE,
        deletion_dependency_ids=("dep-a", "dep-b"),
        content_digest=DIGEST,
    )
    second = _source(
        source_ref="document-2",
        source_version="v9",
        classification=Classification.SENSITIVE,
        purposes=("export", "retrieval"),
        destinations=("model", "remote"),
        expires_at=EARLY,
        deletion_dependency_ids=("dep-b", "dep-c"),
        content_digest=DIGEST,
    )

    derived = derive_lineage([first, second])

    # Intersection of scopes, shortest expiry, strongest classification.
    assert derived.purposes == ("retrieval",)
    assert derived.destinations == ("model",)
    assert derived.classification is Classification.SENSITIVE
    assert derived.expires_at == EARLY
    assert derived.provider_policy_version == 7
    # No digest is ever derived or retained on the aggregate.
    assert derived.content_digest is None
    # Every source record survives intact: account, version, dependencies.
    assert derived.sources == (first, second)
    assert derived.sources[0].account_id == "account-one"
    assert derived.sources[1].source_version == "v9"
    assert derived.deletion_dependency_ids == ("dep-a", "dep-b", "dep-c")
    assert derived.account_id == "account-one"
    assert derived.source_kind is SourceKind.ACCOUNT

    allowed = authorize_lineage_access(
        derived,
        owner_id=OWNER,
        current_provider_policy_version=7,
        purpose="retrieval",
        destination="model",
        surface=DisclosureSurface.MODEL,
        snapshot=_epoch(),
        current=_epoch(),
        now=NOW,
    )
    assert allowed.allowed is True
    assert allowed.reasons == ()

    # Scopes that do not intersect leave no authority for the dropped terms.
    disjoint = derive_lineage(
        [
            _source(purposes=("chat",), destinations=("local",)),
            _source(purposes=("export",), destinations=("remote",)),
        ]
    )
    assert disjoint.purposes == ()
    assert disjoint.destinations == ()
    denied = authorize_lineage_access(
        disjoint,
        owner_id=OWNER,
        current_provider_policy_version=7,
        purpose="chat",
        destination="local",
        surface=DisclosureSurface.LOCAL,
        snapshot=_epoch(),
        current=_epoch(),
        now=NOW,
    )
    assert denied.allowed is False
    assert set(denied.reasons) == {
        DenialReason.PURPOSE_NOT_PERMITTED,
        DenialReason.DESTINATION_NOT_PERMITTED,
    }


def test_lineage_classification_uses_documented_severity_order() -> None:
    order = [
        Classification.PUBLIC,
        Classification.USER_PRIVATE,
        Classification.SENSITIVE,
        Classification.CREDENTIAL,
    ]
    observed = []
    for left, right in pairwise(order):
        observed.append(
            derive_lineage(
                [_source(classification=left), _source(classification=right)]
            ).classification
        )
        observed.append(
            derive_lineage(
                [_source(classification=right), _source(classification=left)]
            ).classification
        )
    assert observed == [
        Classification.USER_PRIVATE,
        Classification.USER_PRIVATE,
        Classification.SENSITIVE,
        Classification.SENSITIVE,
        Classification.CREDENTIAL,
        Classification.CREDENTIAL,
    ]


def test_lineage_rejects_empty_cross_owner_and_over_limit_inputs() -> None:
    with pytest.raises(LineageDerivationError):
        derive_lineage([])
    with pytest.raises(LineageDerivationError):
        derive_lineage([_source(), _source(owner_id=OTHER_OWNER)])

    crowded = [_source(source_ref=f"document-{index}") for index in range(MAX_SOURCES + 1)]
    with pytest.raises(LineageDerivationError):
        derive_lineage(crowded)

    too_many_dependencies = tuple(f"dep-{index}" for index in range(MAX_DEPENDENCIES))
    extra_dependencies = tuple(f"extra-{index}" for index in range(MAX_DEPENDENCIES))
    with pytest.raises(LineageDerivationError):
        derive_lineage(
            [
                _source(deletion_dependency_ids=too_many_dependencies),
                _source(source_ref="document-2", deletion_dependency_ids=extra_dependencies),
            ]
        )

    with pytest.raises(LineageDerivationError):
        derive_lineage([_source(), _source(provider_policy_version=8)])


def test_lineage_source_kinds_are_explicit_and_mixed_scope_is_unknown() -> None:
    local = _source(account_id=None, source_kind=SourceKind.LOCAL)
    assert local.source_kind is SourceKind.LOCAL
    assert derive_lineage([local, local]).source_kind is SourceKind.LOCAL

    mixed = derive_lineage([local, _source()])
    assert mixed.source_kind is SourceKind.UNKNOWN
    assert mixed.account_id is None

    unknown = _source(account_id=None, source_kind=SourceKind.UNKNOWN)
    decision = authorize_lineage_access(
        unknown,
        owner_id=OWNER,
        current_provider_policy_version=7,
        purpose="chat",
        destination="local",
        surface=DisclosureSurface.LOCAL,
        snapshot=_epoch(),
        current=_epoch(),
        now=NOW,
    )
    assert decision.allowed is False
    assert DenialReason.UNKNOWN_PROVENANCE in decision.reasons

    with pytest.raises(ValidationError):
        _source(account_id=None, source_kind=SourceKind.ACCOUNT)
    with pytest.raises(ValidationError):
        _source(source_kind=SourceKind.LOCAL)


def test_expiry_is_aware_and_exact_deadline_denies() -> None:
    with pytest.raises(ValidationError):
        _source(expires_at=datetime(2026, 1, 1, 12, 0))
    with pytest.raises(ValueError, match="timezone-aware"):
        authorize_lineage_access(
            _source(),
            owner_id=OWNER,
            current_provider_policy_version=7,
            purpose="chat",
            destination="local",
            surface=DisclosureSurface.LOCAL,
            snapshot=_epoch(),
            current=_epoch(),
            now=datetime(2026, 1, 1, 12, 0),
        )

    derived = derive_lineage([_source(expires_at=EARLY)])
    at_deadline = authorize_lineage_access(
        derived,
        owner_id=OWNER,
        current_provider_policy_version=7,
        purpose="chat",
        destination="local",
        surface=DisclosureSurface.LOCAL,
        snapshot=_epoch(),
        current=_epoch(),
        now=EARLY,
    )
    assert at_deadline.allowed is False
    assert DenialReason.EXPIRED in at_deadline.reasons

    just_before = authorize_lineage_access(
        derived,
        owner_id=OWNER,
        current_provider_policy_version=7,
        purpose="chat",
        destination="local",
        surface=DisclosureSurface.LOCAL,
        snapshot=_epoch(),
        current=_epoch(),
        now=EARLY - timedelta(microseconds=1),
    )
    assert just_before.allowed is True


def test_revoked_grant_epoch_denies_replay() -> None:
    lineage = derive_lineage([_source(purposes=("retrieval",), destinations=("model",))])
    pinned = _epoch(grant_version=2)
    revoked = _epoch(grant_version=3)

    def _decide(current: ConfigEpoch) -> bool:
        return authorize_lineage_access(
            lineage,
            owner_id=OWNER,
            current_provider_policy_version=7,
            purpose="retrieval",
            destination="model",
            surface=DisclosureSurface.MODEL,
            snapshot=pinned,
            current=current,
            now=NOW,
        ).allowed

    assert _decide(pinned) is True
    denied = authorize_lineage_access(
        lineage,
        owner_id=OWNER,
        current_provider_policy_version=7,
        purpose="retrieval",
        destination="model",
        surface=DisclosureSurface.MODEL,
        snapshot=pinned,
        current=revoked,
        now=NOW,
    )
    assert denied.allowed is False
    assert DenialReason.STALE_AUTHORIZATION in denied.reasons

    # Replaying the pinned epoch against the revoked live epoch stays denied.
    assert _decide(revoked) is False
    replay = authorize_lineage_access(
        lineage,
        owner_id=OWNER,
        current_provider_policy_version=7,
        purpose="retrieval",
        destination="model",
        surface=DisclosureSurface.MODEL,
        snapshot=_epoch(grant_version=2),
        current=revoked,
        now=NOW,
    )
    assert replay.allowed is False
    assert replay.reasons == (DenialReason.STALE_AUTHORIZATION,)

    # Policy and resource-ceiling changes invalidate the pinned epoch too.
    assert _decide(_epoch(policy_version=8)) is False
    assert _decide(_epoch(resource_ceiling_version=4)) is False
    assert _decide(_epoch(version=3)) is False
    # Preference updates alone do not invalidate a pinned run.
    assert _decide(_epoch(preference_digest="c" * 64)) is True


def test_credential_classification_never_reaches_model_or_remote_surfaces() -> None:
    derived = derive_lineage(
        [
            _source(classification=Classification.SENSITIVE, purposes=("retrieval",)),
            _source(classification=Classification.CREDENTIAL, purposes=("retrieval",)),
        ]
    )
    assert derived.classification is Classification.CREDENTIAL

    for surface in (DisclosureSurface.MODEL, DisclosureSurface.REMOTE):
        decision = authorize_lineage_access(
            derived,
            owner_id=OWNER,
            current_provider_policy_version=7,
            purpose="retrieval",
            destination="model",
            surface=surface,
            snapshot=_epoch(),
            current=_epoch(),
            now=NOW,
        )
        assert decision.allowed is False
        assert DenialReason.CREDENTIAL_DISCLOSURE in decision.reasons

    local = authorize_lineage_access(
        derived,
        owner_id=OWNER,
        current_provider_policy_version=7,
        purpose="retrieval",
        destination="model",
        surface=DisclosureSurface.LOCAL,
        snapshot=_epoch(),
        current=_epoch(),
        now=NOW,
    )
    assert local.allowed is True


def test_payload_ref_is_metadata_only_and_epoch_versions_are_typed() -> None:
    reference = PayloadRef(
        ref="artifact-1",
        size=1024,
        media_type="text/plain",
        lineage_id="lineage-1",
        version=2,
    )
    assert reference.model_dump() == {
        "ref": "artifact-1",
        "size": 1024,
        "media_type": "text/plain",
        "lineage_id": "lineage-1",
        "version": 2,
    }
    with pytest.raises(TypeError):
        authorize_lineage_access(
            reference,  # type: ignore[arg-type]
            owner_id=OWNER,
            current_provider_policy_version=7,
            purpose="chat",
            destination="local",
            surface=DisclosureSurface.LOCAL,
            snapshot=_epoch(),
            current=_epoch(),
            now=NOW,
        )
    with pytest.raises(ValidationError):
        reference.version = 3  # type: ignore[misc]
    with pytest.raises(ValidationError):
        ConfigEpoch(
            version=0,
            schema_version=1,
            preference_digest=PREFERENCE_DIGEST,
            policy_version=7,
            grant_version=2,
            resource_ceiling_version=3,
        )
    with pytest.raises(ValidationError):
        _epoch(preference_digest="not-a-digest")
    with pytest.raises(ValidationError):
        _source(content_digest="not-a-digest")


def test_lineage_owner_id_is_uuid_even_when_it_begins_with_a_digit() -> None:
    # Principal.owner_id is a UUID, so a digit-leading UUID must be accepted
    # and no free-form identifier string may stand in for an owner.
    assert str(OWNER)[0].isdigit()

    lineage = _source()
    assert lineage.owner_id == OWNER
    assert isinstance(lineage.owner_id, UUID)

    derived = derive_lineage([lineage])
    assert derived.owner_id == OWNER
    assert isinstance(derived.owner_id, UUID)
    # Canonical text is normalised to the UUID value.
    assert _source(owner_id=str(OWNER)).owner_id == OWNER

    with pytest.raises(ValidationError):
        _source(owner_id="owner-alpha")


def test_access_denies_a_different_authenticated_owner() -> None:
    lineage = derive_lineage([_source()])

    allowed = authorize_lineage_access(
        lineage,
        owner_id=OWNER,
        current_provider_policy_version=7,
        purpose="chat",
        destination="local",
        surface=DisclosureSurface.LOCAL,
        snapshot=_epoch(),
        current=_epoch(),
        now=NOW,
    )
    assert allowed.allowed is True

    denied = authorize_lineage_access(
        lineage,
        owner_id=OTHER_OWNER,
        current_provider_policy_version=7,
        purpose="chat",
        destination="local",
        surface=DisclosureSurface.LOCAL,
        snapshot=_epoch(),
        current=_epoch(),
        now=NOW,
    )
    assert denied.allowed is False
    assert denied.reasons == (DenialReason.OWNER_MISMATCH,)


def test_provider_policy_version_is_explicit_and_independent_of_the_epoch() -> None:
    # A record processed under policy 9 is eligible while the resolved current
    # provider policy is 9, even though the runtime epoch carries policy 7.
    lineage = _source(provider_policy_version=9)
    epochs = _epoch()

    eligible = authorize_lineage_access(
        lineage,
        owner_id=OWNER,
        current_provider_policy_version=9,
        purpose="chat",
        destination="local",
        surface=DisclosureSurface.LOCAL,
        snapshot=epochs,
        current=epochs,
        now=NOW,
    )
    assert eligible.allowed is True

    stale_record = authorize_lineage_access(
        lineage,
        owner_id=OWNER,
        current_provider_policy_version=8,
        purpose="chat",
        destination="local",
        surface=DisclosureSurface.LOCAL,
        snapshot=epochs,
        current=epochs,
        now=NOW,
    )
    assert stale_record.allowed is False
    assert stale_record.reasons == (DenialReason.POLICY_VERSION_MISMATCH,)

    # The epoch policy matches the record, but the resolved current provider
    # policy does not: the explicit input governs, not ConfigEpoch.policy_version.
    matching_epoch = _source()
    moved_policy = authorize_lineage_access(
        matching_epoch,
        owner_id=OWNER,
        current_provider_policy_version=8,
        purpose="chat",
        destination="local",
        surface=DisclosureSurface.LOCAL,
        snapshot=_epoch(),
        current=_epoch(),
        now=NOW,
    )
    assert moved_policy.allowed is False
    assert moved_policy.reasons == (DenialReason.POLICY_VERSION_MISMATCH,)


class _OffsetlessTZ(tzinfo):
    """A tzinfo that yields no UTC offset, i.e. effectively naive."""

    def utcoffset(self, dt: datetime | None) -> None:
        return None

    def dst(self, dt: datetime | None) -> None:
        return None


def test_awareness_requires_a_concrete_utc_offset() -> None:
    offsetless = datetime(2026, 1, 1, 12, 0, tzinfo=_OffsetlessTZ())
    assert offsetless.tzinfo is not None
    assert offsetless.utcoffset() is None

    with pytest.raises(ValidationError):
        _source(expires_at=offsetless)
    with pytest.raises(ValueError, match="timezone-aware"):
        authorize_lineage_access(
            _source(),
            owner_id=OWNER,
            current_provider_policy_version=7,
            purpose="chat",
            destination="local",
            surface=DisclosureSurface.LOCAL,
            snapshot=_epoch(),
            current=_epoch(),
            now=offsetless,
        )


def test_scope_validator_messages_are_bounded_and_payload_free() -> None:
    with pytest.raises(ValidationError) as term_error:
        _source(purposes=("Chat!",))
    term_messages = [error["msg"] for error in term_error.value.errors()]
    assert all("Chat!" not in message for message in term_messages)
    assert all(len(message) <= 64 for message in term_messages)

    with pytest.raises(ValidationError) as dependency_error:
        _source(deletion_dependency_ids=("dep a",))
    dependency_messages = [error["msg"] for error in dependency_error.value.errors()]
    assert all("dep a" not in message for message in dependency_messages)
    assert all(len(message) <= 64 for message in dependency_messages)
