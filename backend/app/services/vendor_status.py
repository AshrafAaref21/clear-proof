from dataclasses import dataclass
from enum import StrEnum


class VendorStatus(StrEnum):
    DRAFT = "draft"
    UNDER_REVIEW = "under_review"
    ACTION_REQUIRED = "action_required"
    APPROVED = "approved"
    REJECTED = "rejected"


class EvidenceState(StrEnum):
    MISSING = "missing"
    PROCESSING = "processing"
    READY_FOR_REVIEW = "ready_for_review"
    PROCESSING_FAILED = "processing_failed"
    UNSUPPORTED = "unsupported"


class FindingState(StrEnum):
    SATISFIED = "satisfied"
    GAP = "gap"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    UNABLE_TO_DETERMINE = "unable_to_determine"


class ReviewDecision(StrEnum):
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    REJECTED = "rejected"


@dataclass(frozen=True)
class RequirementStatusInput:
    evidence_state: EvidenceState
    finding_state: FindingState | None = None


@dataclass(frozen=True)
class VendorStatusInput:
    requirements: tuple[RequirementStatusInput, ...]
    latest_review_decision: ReviewDecision | None = None


class VendorStatusService:
    def derive_status(self, snapshot: VendorStatusInput) -> VendorStatus:
        decision = snapshot.latest_review_decision
        if decision is ReviewDecision.REJECTED:
            return VendorStatus.REJECTED

        if decision is ReviewDecision.CHANGES_REQUESTED:
            return VendorStatus.ACTION_REQUIRED

        evidence_states = tuple(requirement.evidence_state for requirement in snapshot.requirements)
        finding_states = tuple(requirement.finding_state for requirement in snapshot.requirements)

        if any(
            state
            in {
                EvidenceState.MISSING,
                EvidenceState.PROCESSING_FAILED,
                EvidenceState.UNSUPPORTED,
            }
            for state in evidence_states
        ):
            return VendorStatus.ACTION_REQUIRED

        if any(
            state in {FindingState.GAP, FindingState.INSUFFICIENT_EVIDENCE}
            for state in finding_states
        ):
            return VendorStatus.ACTION_REQUIRED

        if not snapshot.requirements:
            return VendorStatus.DRAFT

        if (
            any(state is FindingState.UNABLE_TO_DETERMINE for state in finding_states)
            or EvidenceState.PROCESSING in evidence_states
        ):
            return VendorStatus.UNDER_REVIEW

        if (
            decision is ReviewDecision.APPROVED
            and all(state is EvidenceState.READY_FOR_REVIEW for state in evidence_states)
            and all(state is FindingState.SATISFIED for state in finding_states)
        ):
            return VendorStatus.APPROVED

        return VendorStatus.UNDER_REVIEW
