"""Execution runtime profiles reused by SkillRegistry's Layer 3 boundary."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class RuntimeProfile(BaseModel):
    """One compatible agent runtime and where it reads installed skills."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    runtime_id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    skills_root: str = Field(min_length=1)
    symlink_managed: bool = True
    execution: str = "external-harness"

    def root_path(self) -> Path:
        return Path(self.skills_root).expanduser()


_RUNTIME_DEFINITIONS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("claude", "Claude Code", (".claude", "skills")),
    ("codex", "Codex", (".codex", "skills")),
    ("opencode", "OpenCode", (".config", "opencode", "skills")),
    ("agentscope", "AgentScope", (".agentscope", "skills")),
)


def builtin_runtimes(home: Path | None = None) -> tuple[RuntimeProfile, ...]:
    """Return built-in runtime profiles using ``home`` or the current user."""
    base = Path.home() if home is None else home
    return tuple(
        RuntimeProfile(
            runtime_id=runtime_id,
            display_name=display_name,
            skills_root=str(base.joinpath(*parts)),
            symlink_managed=True,
            execution="external-harness",
        )
        for runtime_id, display_name, parts in _RUNTIME_DEFINITIONS
    )


def runtime_by_id(
    runtime_id: str, *, home: Path | None = None
) -> RuntimeProfile:
    """Resolve one built-in runtime profile by its stable identifier."""
    for profile in builtin_runtimes(home):
        if profile.runtime_id == runtime_id:
            return profile
    raise ValueError(f"unknown runtime {runtime_id!r}")
