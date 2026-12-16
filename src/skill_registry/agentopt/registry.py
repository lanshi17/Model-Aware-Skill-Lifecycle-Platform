"""Registry of Microsoft AgentOpt family components and reuse status."""

from __future__ import annotations

from skill_registry.agentopt.errors import (
    AgentOptError,
    UnsupportedAgentOptComponentError,
)
from skill_registry.agentopt.models import (
    AgentOptComponent,
    ComponentSpec,
    ComponentStatus,
)

_COMPONENTS: dict[AgentOptComponent, ComponentSpec] = {
    AgentOptComponent.SKILL_LENS: ComponentSpec(
        component=AgentOptComponent.SKILL_LENS,
        display_name="SkillLens",
        role="skill analysis",
        status=ComponentStatus.MAINLINE,
        upstream_url="https://github.com/microsoft/SkillLens",
    ),
    AgentOptComponent.SKILL_OPT: ComponentSpec(
        component=AgentOptComponent.SKILL_OPT,
        display_name="SkillOpt",
        role="skill optimization",
        status=ComponentStatus.MAINLINE,
        upstream_url="https://github.com/microsoft/SkillOpt",
    ),
    AgentOptComponent.RESOURCE2SKILL: ComponentSpec(
        component=AgentOptComponent.RESOURCE2SKILL,
        display_name="Resource2Skill",
        role="skill generation",
        status=ComponentStatus.MAINLINE,
        upstream_url="https://github.com/microsoft/Resource2Skill",
    ),
    AgentOptComponent.EVAL_OPT: ComponentSpec(
        component=AgentOptComponent.EVAL_OPT,
        display_name="EvalOpt",
        role="evaluator optimization",
        status=ComponentStatus.MAINLINE,
        upstream_url="https://github.com/microsoft/EvalOpt",
    ),
    AgentOptComponent.SKILLOPT_SLEEP: ComponentSpec(
        component=AgentOptComponent.SKILLOPT_SLEEP,
        display_name="SkillOpt-Sleep",
        role="offline experience replay",
        status=ComponentStatus.AUXILIARY,
        upstream_url="https://github.com/microsoft/SkillOpt",
    ),
    AgentOptComponent.FREEHAND: ComponentSpec(
        component=AgentOptComponent.FREEHAND,
        display_name="FreeHand",
        role="harness comparison",
        status=ComponentStatus.AUXILIARY,
        upstream_url="https://github.com/microsoft/FreeHand",
    ),
    AgentOptComponent.ENV_OPT: ComponentSpec(
        component=AgentOptComponent.ENV_OPT,
        display_name="EnvOpt",
        role="environment optimization (not connected to the main path)",
        status=ComponentStatus.NOT_CONNECTED,
        upstream_url="https://github.com/microsoft/EnvOpt",
    ),
}


def component_specs() -> tuple[ComponentSpec, ...]:
    """Return every component in stable design order."""
    return tuple(_COMPONENTS.values())


def get_component_spec(component: AgentOptComponent | str) -> ComponentSpec:
    """Look up a component by enum or CLI string."""
    try:
        resolved = AgentOptComponent(component)
    except ValueError as exc:
        raise AgentOptError(f"unknown AgentOpt component {component!r}") from exc
    return _COMPONENTS[resolved]


def require_connectable(component: AgentOptComponent | str) -> ComponentSpec:
    """Reject components intentionally left outside the main path."""
    spec = get_component_spec(component)
    if spec.status is ComponentStatus.NOT_CONNECTED:
        raise UnsupportedAgentOptComponentError(
            f"{spec.display_name} is not connected to the AgentOpt main path"
        )
    return spec
