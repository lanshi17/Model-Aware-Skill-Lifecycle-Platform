"""Read-only discovery metadata: A2A Agent Card and MCP Registry server.json.

These exports advertise what SkillRegistry is and which active released skills
it currently serves. They are metadata only: no A2A task endpoint, no remote
approval, and no mutation of the registry or the skills root are provided.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from skill_registry import __version__
from skill_registry.domain.errors import LifecycleError
from skill_registry.domain.types import SemVer
from skill_registry.events import default_skills_root
from skill_registry.interop.limits import FileBoundaryError, read_utf8_bounded
from skill_registry.spec.skill_md import parse_skill_markdown
from skill_registry.storage.records import RecordStatus, SkillRecord
from skill_registry.storage.sqlite import SqliteMetadataRegistry

AGENT_CARD_PROTOCOL_VERSION = "1.0"
MCP_REGISTRY_SCHEMA_VERSION = "2025-09-29"
_MCP_SERVER_NAME = "io.github.lanshi17/skill-registry"
_DESCRIPTION = (
    "Local-first versioned Agent Skills and Workflows registry with "
    "approval-gated releases, evaluation, and read-only MCP tools."
)


class AgentCardError(LifecycleError):
    """Agent Card or server metadata could not be built from local state."""


class A2ACardCapabilities(BaseModel):
    """A2A capabilities advertised by the read-only metadata card."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    streaming: bool = False
    push_notifications: bool = Field(default=False, alias="pushNotifications")
    state_transition_history: bool = Field(
        default=False, alias="stateTransitionHistory"
    )


class A2ASkill(BaseModel):
    """One active released skill exposed on an A2A Agent Card."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    tags: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()


class A2AAgentCard(BaseModel):
    """A2A v1.0 Agent Card metadata (discovery only, no task endpoint)."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    protocol_version: str = Field(
        default=AGENT_CARD_PROTOCOL_VERSION, alias="protocolVersion"
    )
    name: str = Field(default="skill-registry", min_length=1)
    description: str = Field(default=_DESCRIPTION, min_length=1)
    url: str = "local://skill-registry"
    version: str = Field(default=__version__, min_length=1)
    capabilities: A2ACardCapabilities = Field(
        default_factory=A2ACardCapabilities
    )
    default_input_modes: tuple[str, ...] = Field(
        default=("text/plain",), alias="defaultInputModes"
    )
    default_output_modes: tuple[str, ...] = Field(
        default=("text/plain",), alias="defaultOutputModes"
    )
    skills: tuple[A2ASkill, ...] = ()

    @field_validator("url")
    @classmethod
    def _valid_url(cls, value: str) -> str:
        if not value.strip() or any(char.isspace() for char in value):
            raise ValueError("url must be a non-blank URI without whitespace")
        parsed = urlsplit(value)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError("url must include a scheme and authority")
        return value


class McpTransportMetadata(BaseModel):
    """MCP Registry package transport entry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["stdio"] = "stdio"


class McpPackageMetadata(BaseModel):
    """MCP Registry style package metadata for this distribution."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    registry_type: Literal["pypi"] = Field(
        default="pypi", alias="registryType"
    )
    identifier: str = Field(default="skill-registry", min_length=1)
    version: SemVer = __version__
    transport: McpTransportMetadata = Field(
        default_factory=McpTransportMetadata
    )


class McpServerMetadata(BaseModel):
    """MCP Registry ``server.json`` style metadata reference."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    schema_version: str = Field(
        default=MCP_REGISTRY_SCHEMA_VERSION, alias="schemaVersion"
    )
    name: str = Field(default=_MCP_SERVER_NAME, min_length=1)
    description: str = Field(default=_DESCRIPTION, min_length=1)
    version: SemVer = __version__
    packages: tuple[McpPackageMetadata, ...] = Field(
        default_factory=lambda: (McpPackageMetadata(),), min_length=1
    )

    @field_validator("name")
    @classmethod
    def _registry_name(cls, value: str) -> str:
        if (
            "/" not in value
            or any(char.isspace() for char in value)
            or value.startswith("/")
            or value.endswith("/")
        ):
            raise ValueError("registry name must be a non-blank namespace/name")
        return value


def _registry_records(database: Path | str | None) -> tuple[SkillRecord, ...]:
    if database is None:
        return ()
    path = Path(database).expanduser()
    if not path.is_file():
        return ()
    try:
        with SqliteMetadataRegistry(path) as registry:
            return registry.list_skills()
    except sqlite3.Error as exc:
        raise AgentCardError(
            f"could not read registry database {path}: {exc}"
        ) from exc


def _skill_card(skills_root: Path, record: SkillRecord) -> A2ASkill | None:
    name = record.name
    if record.status is not RecordStatus.ACTIVE:
        return None
    if record.release.current is None:
        return None
    skill_md = skills_root / name / "SKILL.md"
    if not skill_md.is_file():
        return None
    try:
        document = parse_skill_markdown(
            read_utf8_bounded(
                skill_md,
                label=f"skill {name}/SKILL.md",
            ),
            allow_extensions=True,
        )
    except (FileBoundaryError, LifecycleError, ValidationError):
        return None
    return A2ASkill(
        id=name,
        name=name,
        description=document.frontmatter.description,
        tags=("agent-skills",),
    )


def build_a2a_agent_card(
    *,
    skills_root: Path | str | None = None,
    database: Path | str | None = None,
    url: str = "local://skill-registry",
    version: str = __version__,
) -> A2AAgentCard:
    """Build a read-only Agent Card from active released local skills."""
    root = (
        default_skills_root()
        if skills_root is None
        else Path(skills_root).expanduser()
    )
    skills: list[A2ASkill] = []
    records = _registry_records(database)
    for record in records:
        skill = _skill_card(root, record)
        if skill is not None:
            skills.append(skill)
    skills.sort(key=lambda item: item.id)
    return A2AAgentCard(url=url, version=version, skills=tuple(skills))


def build_mcp_server_metadata(
    *, version: SemVer = __version__
) -> McpServerMetadata:
    """Build MCP Registry ``server.json`` style metadata for stdio serving."""
    package = McpPackageMetadata(version=version)
    return McpServerMetadata(
        version=version,
        packages=(package,),
    )


def agent_card_json(card: A2AAgentCard) -> str:
    """Serialize an Agent Card with the A2A camelCase field aliases."""
    return card.model_dump_json(by_alias=True, indent=2) + "\n"


def server_metadata_json(metadata: McpServerMetadata) -> str:
    """Serialize MCP Registry metadata with camelCase field aliases."""
    return metadata.model_dump_json(by_alias=True, indent=2) + "\n"
