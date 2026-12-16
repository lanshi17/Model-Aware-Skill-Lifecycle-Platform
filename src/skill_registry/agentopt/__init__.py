"""Microsoft AgentOpt family contracts, adapters, and service helpers."""

from skill_registry.agentopt.adapters import (
    EvalOptOptimizer,
    EvaluatorOptimizer,
    FreeHandHarness,
    Resource2SkillGenerator,
    SkillAnalyzer,
    SkillGenerator,
    SkillLensAnalyzer,
    SkillOptOptimizer,
    SkillOptSleepOptimizer,
)
from skill_registry.agentopt.errors import (
    AgentOptError,
    UnsupportedAgentOptComponentError,
)
from skill_registry.agentopt.models import (
    AgentOptComponent,
    ComponentSpec,
    ComponentStatus,
    EvaluatorOptimizationProposal,
    EvaluatorOptimizationRequest,
    SkillAnalysisReport,
    SkillAnalysisRequest,
    SkillGenerationProposal,
    SkillGenerationRequest,
)
from skill_registry.agentopt.registry import (
    component_specs,
    get_component_spec,
    require_connectable,
)
from skill_registry.agentopt.service import (
    AgentOptService,
    SkillGenerationOutcome,
)

__all__ = [
    "AgentOptComponent",
    "AgentOptError",
    "AgentOptService",
    "ComponentSpec",
    "ComponentStatus",
    "EvalOptOptimizer",
    "EvaluatorOptimizationProposal",
    "EvaluatorOptimizationRequest",
    "EvaluatorOptimizer",
    "FreeHandHarness",
    "Resource2SkillGenerator",
    "SkillAnalysisReport",
    "SkillAnalysisRequest",
    "SkillAnalyzer",
    "SkillGenerationOutcome",
    "SkillGenerationProposal",
    "SkillGenerationRequest",
    "SkillGenerator",
    "SkillLensAnalyzer",
    "SkillOptOptimizer",
    "SkillOptSleepOptimizer",
    "UnsupportedAgentOptComponentError",
    "component_specs",
    "get_component_spec",
    "require_connectable",
]
