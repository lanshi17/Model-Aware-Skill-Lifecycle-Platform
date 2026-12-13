"""Core domain models and rules for the model-aware skill lifecycle."""

from skill_lifecycle.domain.errors import (
    AdapterNotAvailableError,
    ComparisonError,
    DecisionMismatchError,
    LifecycleError,
    PromotionError,
    StaleCandidateError,
)
from skill_lifecycle.domain.evaluation import (
    NEW_MODEL_CONFIGS,
    EvaluationRun,
    MetricDelta,
    RunConfig,
    RunMetrics,
    UpgradeComparison,
)
from skill_lifecycle.domain.model import Capability, ModelProfile
from skill_lifecycle.domain.operation import MergePlan, OperationKind, Provenance
from skill_lifecycle.domain.resolver import AdapterPolicy, ResolvedSkill, resolve_skill
from skill_lifecycle.domain.revision import (
    ApprovalDecision,
    AssetKind,
    CandidateRevision,
    PromotionResult,
    PromotionStatus,
    ReleaseRevision,
    ReleaseState,
    RevisionOrigin,
    ValidationOutcome,
    promote,
)
from skill_lifecycle.domain.skill import (
    Applicability,
    ModelAdapter,
    SkillCore,
    SkillDefinition,
)
from skill_lifecycle.domain.types import (
    AdapterKey,
    CommitSha,
    ContentRef,
    SemVer,
    SkillName,
    StepId,
    version_key,
)
from skill_lifecycle.domain.workflow import WorkflowDefinition, WorkflowStep

__all__ = [
    "NEW_MODEL_CONFIGS",
    "AdapterKey",
    "AdapterNotAvailableError",
    "AdapterPolicy",
    "Applicability",
    "ApprovalDecision",
    "AssetKind",
    "CandidateRevision",
    "Capability",
    "CommitSha",
    "ComparisonError",
    "ContentRef",
    "DecisionMismatchError",
    "EvaluationRun",
    "LifecycleError",
    "MergePlan",
    "MetricDelta",
    "ModelAdapter",
    "ModelProfile",
    "OperationKind",
    "PromotionError",
    "PromotionResult",
    "PromotionStatus",
    "Provenance",
    "ReleaseRevision",
    "ReleaseState",
    "ResolvedSkill",
    "RevisionOrigin",
    "RunConfig",
    "RunMetrics",
    "SemVer",
    "SkillCore",
    "SkillDefinition",
    "SkillName",
    "StaleCandidateError",
    "StepId",
    "UpgradeComparison",
    "ValidationOutcome",
    "WorkflowDefinition",
    "WorkflowStep",
    "promote",
    "resolve_skill",
    "version_key",
]
