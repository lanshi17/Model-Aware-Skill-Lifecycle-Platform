"""Read-only A2A Agent Card and MCP Registry metadata tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from skill_registry import __version__
from skill_registry.cli import main
from skill_registry.interop.agent_card import (
    A2AAgentCard,
    AgentCardError,
    McpServerMetadata,
    agent_card_json,
    build_a2a_agent_card,
    build_mcp_server_metadata,
    server_metadata_json,
)


def _write_skill(root: Path, name: str, *, malformed: bool = False) -> Path:
    skill = root / name
    skill.mkdir(parents=True, exist_ok=True)
    if malformed:
        (skill / "SKILL.md").write_text("not frontmatter", encoding="utf-8")
    else:
        (skill / "SKILL.md").write_text(
            "---\n"
            f"name: {name}\n"
            f"description: {name} sample skill.\n"
            "---\n"
            f"# {name}\n",
            encoding="utf-8",
        )
    return skill


def _seed(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "skills"
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    for name, approve, version in (
        ("beta", True, "1.0.0"),
        ("alpha", True, "1.0.0"),
        ("pending", False, "0.1.0"),
        ("retired", True, "1.0.0"),
        ("gone", True, "1.0.0"),
        ("broken", True, "1.0.0"),
    ):
        skill = _write_skill(root, name)
        args = [
            "import",
            str(skill),
            "--version",
            version,
            "--repo",
            str(repo),
            "--database",
            str(database),
        ]
        if approve:
            args += ["--approve", "--reviewer", "tester"]
        assert main(args) == 0
    assert (
        main(
            [
                "retire",
                "retired",
                "--reviewer",
                "tester",
                "--repo",
                str(repo),
                "--database",
                str(database),
                "--event-log",
                str(tmp_path / "events.jsonl"),
            ]
        )
        == 0
    )
    for name in ("gone",):
        path = root / name
        for item in path.iterdir():
            item.unlink()
        path.rmdir()
    (root / "broken" / "SKILL.md").write_text("broken", encoding="utf-8")
    return root, database


def test_agent_card_lists_only_active_released_central_skills(
    tmp_path: Path,
) -> None:
    root, database = _seed(tmp_path)
    card = build_a2a_agent_card(
        skills_root=root,
        database=database,
        url="local://custom",
    )
    assert card.protocol_version == "1.0"
    assert card.name == "skill-registry"
    assert card.url == "local://custom"
    assert card.version == __version__
    assert card.capabilities.streaming is False
    assert card.capabilities.push_notifications is False
    assert card.capabilities.state_transition_history is False
    assert [skill.id for skill in card.skills] == ["alpha", "beta"]
    assert card.skills[0].description == "alpha sample skill."
    assert card.skills[0].tags == ("agent-skills",)
    payload = json.loads(agent_card_json(card))
    assert payload["protocolVersion"] == "1.0"
    assert payload["defaultInputModes"] == ["text/plain"]
    assert payload["defaultOutputModes"] == ["text/plain"]
    assert payload["capabilities"] == {
        "streaming": False,
        "pushNotifications": False,
        "stateTransitionHistory": False,
    }
    assert payload["url"] == "local://custom"
    assert [item["id"] for item in payload["skills"]] == ["alpha", "beta"]

    # Missing registry/root are read-only discovery: empty skills, no DB creation.
    missing_db = tmp_path / "missing.db"
    empty = build_a2a_agent_card(
        skills_root=tmp_path / "missing-root",
        database=missing_db,
    )
    assert empty.skills == ()
    assert not missing_db.exists()
    assert build_a2a_agent_card(skills_root=root, database=None).skills == ()


def test_agent_card_reports_corrupt_database(tmp_path: Path) -> None:
    database = tmp_path / "corrupt.db"
    database.write_bytes(b"not a sqlite database")
    with pytest.raises(AgentCardError, match="could not read registry"):
        build_a2a_agent_card(
            skills_root=tmp_path / "skills",
            database=database,
        )


def test_mcp_server_metadata_contract() -> None:
    metadata = build_mcp_server_metadata()
    assert metadata.schema_version == "2025-09-29"
    assert metadata.name == "io.github.lanshi17/skill-registry"
    assert metadata.version == __version__
    assert len(metadata.packages) == 1
    package = metadata.packages[0]
    assert package.registry_type == "pypi"
    assert package.identifier == "skill-registry"
    assert package.version == __version__
    assert package.transport.type == "stdio"
    payload = json.loads(server_metadata_json(metadata))
    assert payload["schemaVersion"] == "2025-09-29"
    assert payload["packages"][0]["registryType"] == "pypi"
    assert payload["packages"][0]["transport"] == {"type": "stdio"}
    assert build_mcp_server_metadata(version="9.9.9").version == "9.9.9"


def test_a2a_and_server_json_conformance_fields(tmp_path: Path) -> None:
    root, database = _seed(tmp_path)
    card_payload = json.loads(
        agent_card_json(
            build_a2a_agent_card(skills_root=root, database=database)
        )
    )
    assert set(card_payload) == {
        "protocolVersion",
        "name",
        "description",
        "url",
        "version",
        "capabilities",
        "defaultInputModes",
        "defaultOutputModes",
        "skills",
    }
    assert card_payload["protocolVersion"] == "1.0"
    assert card_payload["url"].startswith("local://")
    assert set(card_payload["capabilities"]) == {
        "streaming",
        "pushNotifications",
        "stateTransitionHistory",
    }
    assert all(
        isinstance(value, bool)
        for value in card_payload["capabilities"].values()
    )
    assert card_payload["defaultInputModes"] == ["text/plain"]
    assert card_payload["defaultOutputModes"] == ["text/plain"]
    assert card_payload["skills"]
    assert set(card_payload["skills"][0]) == {
        "id",
        "name",
        "description",
        "tags",
        "examples",
    }
    server_payload = json.loads(server_metadata_json(build_mcp_server_metadata()))
    assert set(server_payload) == {
        "schemaVersion",
        "name",
        "description",
        "version",
        "packages",
    }
    assert "/" in server_payload["name"]
    explicit = McpServerMetadata.model_validate(
        {
            "schemaVersion": "2025-09-29",
            "name": "com.example/skill-registry",
            "description": "x",
            "version": "0.1.0",
            "packages": [
                {
                    "registryType": "pypi",
                    "identifier": "skill-registry",
                    "version": "0.1.0",
                    "transport": {"type": "stdio"},
                }
            ],
        }
    )
    assert explicit.name == "com.example/skill-registry"
    assert set(server_payload["packages"][0]) == {
        "registryType",
        "identifier",
        "version",
        "transport",
    }
    assert server_payload["packages"][0]["transport"] == {"type": "stdio"}


def test_metadata_boundary_validates_urls_names_and_versions() -> None:
    for bad_url in ("", "   ", "not-a-url", "http://", "local://a b"):
        with pytest.raises(ValidationError):
            A2AAgentCard(url=bad_url)
    assert A2AAgentCard(url="https://example.com/agent").url == (
        "https://example.com/agent"
    )
    with pytest.raises(ValidationError):
        build_mcp_server_metadata(version="not-semver")
    with pytest.raises(ValidationError):
        McpServerMetadata.model_validate(
            {
                "schemaVersion": "2025-09-29",
                "name": "invalid-name",
                "description": "x",
                "version": "0.1.0",
                "packages": [
                    {
                        "registryType": "pypi",
                        "identifier": "skill-registry",
                        "version": "0.1.0",
                        "transport": {"type": "stdio"},
                    }
                ],
            }
        )
    with pytest.raises(ValidationError):
        McpServerMetadata.model_validate({"unexpected": 1})


def test_cli_agent_card_and_server_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, database = _seed(tmp_path)
    capsys.readouterr()
    assert (
        main(
            [
                "mcp",
                "agent-card",
                "--skills-root",
                str(root),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    stdout = capsys.readouterr().out
    payload = json.loads(stdout)
    assert [item["id"] for item in payload["skills"]] == ["alpha", "beta"]

    output = tmp_path / "metadata" / "agent-card.json"
    assert (
        main(
            [
                "mcp",
                "agent-card",
                "--skills-root",
                str(root),
                "--database",
                str(database),
                "--url",
                "local://test",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    written = capsys.readouterr().out
    assert "written:" in written
    file_payload = json.loads(output.read_text(encoding="utf-8"))
    assert file_payload["url"] == "local://test"

    assert (
        main(
            [
                "mcp",
                "agent-card",
                "--skills-root",
                str(root),
                "--database",
                str(database),
                "--output",
                "-",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["name"] == "skill-registry"

    assert main(["mcp", "server-json"]) == 0
    server_payload = json.loads(capsys.readouterr().out)
    assert server_payload["schemaVersion"] == "2025-09-29"
    assert server_payload["packages"][0]["transport"]["type"] == "stdio"

    server_output = tmp_path / "server.json"
    assert (
        main(
            [
                "mcp",
                "server.json",
                "--output",
                str(server_output),
            ]
        )
        == 0
    )
    assert "written:" in capsys.readouterr().out
    assert json.loads(server_output.read_text(encoding="utf-8"))["name"] == (
        "io.github.lanshi17/skill-registry"
    )

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"broken")
    assert (
        main(
            [
                "mcp",
                "agent-card",
                "--skills-root",
                str(root),
                "--database",
                str(corrupt),
            ]
        )
        == 1
    )
    assert "could not read registry" in capsys.readouterr().err
    assert (
        main(
            [
                "mcp",
                "agent-card",
                "--skills-root",
                str(root),
                "--database",
                str(database),
                "--url",
                "not-a-url",
            ]
        )
        == 1
    )
    assert "url" in capsys.readouterr().err
