import pytest

from app.services.vendor_status import (
    EvidenceState,
    FindingState,
    RequirementStatusInput,
    ReviewDecision,
    VendorStatus,
    VendorStatusInput,
    VendorStatusService,
)


@pytest.fixture
def service() -> VendorStatusService:
    return VendorStatusService()


def test_no_active_requirements_is_draft(service: VendorStatusService) -> None:
    assert service.derive_status(VendorStatusInput(requirements=())) is VendorStatus.DRAFT


@pytest.mark.parametrize(
    "evidence_state",
    [
        EvidenceState.MISSING,
        EvidenceState.PROCESSING_FAILED,
        EvidenceState.UNSUPPORTED,
    ],
)
def test_missing_or_unusable_required_evidence_needs_action(
    service: VendorStatusService, evidence_state: EvidenceState
) -> None:
    snapshot = VendorStatusInput(
        requirements=(RequirementStatusInput(evidence_state=evidence_state),)
    )

    assert service.derive_status(snapshot) is VendorStatus.ACTION_REQUIRED


@pytest.mark.parametrize(
    "finding_state",
    [FindingState.GAP, FindingState.INSUFFICIENT_EVIDENCE],
)
def test_gap_findings_need_action(
    service: VendorStatusService, finding_state: FindingState
) -> None:
    snapshot = VendorStatusInput(
        requirements=(
            RequirementStatusInput(
                evidence_state=EvidenceState.READY_FOR_REVIEW,
                finding_state=finding_state,
            ),
        )
    )

    assert service.derive_status(snapshot) is VendorStatus.ACTION_REQUIRED


def test_changes_requested_needs_action(service: VendorStatusService) -> None:
    snapshot = VendorStatusInput(
        requirements=(RequirementStatusInput(evidence_state=EvidenceState.READY_FOR_REVIEW),),
        latest_review_decision=ReviewDecision.CHANGES_REQUESTED,
    )

    assert service.derive_status(snapshot) is VendorStatus.ACTION_REQUIRED


def test_only_human_rejection_produces_rejected(service: VendorStatusService) -> None:
    snapshot = VendorStatusInput(
        requirements=(
            RequirementStatusInput(
                evidence_state=EvidenceState.READY_FOR_REVIEW,
                finding_state=FindingState.GAP,
            ),
        ),
        latest_review_decision=ReviewDecision.REJECTED,
    )

    assert service.derive_status(snapshot) is VendorStatus.REJECTED


@pytest.mark.parametrize(
    "requirement",
    [
        RequirementStatusInput(evidence_state=EvidenceState.PROCESSING),
        RequirementStatusInput(
            evidence_state=EvidenceState.READY_FOR_REVIEW,
            finding_state=FindingState.UNABLE_TO_DETERMINE,
        ),
        RequirementStatusInput(evidence_state=EvidenceState.READY_FOR_REVIEW),
    ],
)
def test_incomplete_processing_or_review_is_under_review(
    service: VendorStatusService, requirement: RequirementStatusInput
) -> None:
    snapshot = VendorStatusInput(requirements=(requirement,))

    assert service.derive_status(snapshot) is VendorStatus.UNDER_REVIEW


def test_approval_requires_all_current_findings_satisfied(
    service: VendorStatusService,
) -> None:
    snapshot = VendorStatusInput(
        requirements=(
            RequirementStatusInput(
                evidence_state=EvidenceState.READY_FOR_REVIEW,
                finding_state=FindingState.SATISFIED,
            ),
            RequirementStatusInput(evidence_state=EvidenceState.READY_FOR_REVIEW),
        ),
        latest_review_decision=ReviewDecision.APPROVED,
    )

    assert service.derive_status(snapshot) is VendorStatus.UNDER_REVIEW


def test_approval_requires_human_approval_and_satisfied_findings(
    service: VendorStatusService,
) -> None:
    snapshot = VendorStatusInput(
        requirements=(
            RequirementStatusInput(
                evidence_state=EvidenceState.READY_FOR_REVIEW,
                finding_state=FindingState.SATISFIED,
            ),
        ),
        latest_review_decision=ReviewDecision.APPROVED,
    )

    assert service.derive_status(snapshot) is VendorStatus.APPROVED
