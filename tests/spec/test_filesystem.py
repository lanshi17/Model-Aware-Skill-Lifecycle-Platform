"""Filesystem loading into the bundle file mapping."""

from __future__ import annotations

from pathlib import Path

import pytest

from skill_lifecycle.spec.bundle import parse_skill_bundle
from skill_lifecycle.spec.filesystem import load_skill_directory


def test_loads_directory_with_skill_prefix(tmp_path: Path) -> None:
    skill_dir = tmp_path / "medical-literature"
    (skill_dir / "references").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: medical-literature\ndescription: x\n---\nBody.\n",
        encoding="utf-8",
    )
    (skill_dir / "references" / "PROTOCOL.md").write_text(
        "# Protocol\n", encoding="utf-8"
    )

    files = load_skill_directory(skill_dir)
    assert set(files) == {
        "skills/medical-literature/SKILL.md",
        "skills/medical-literature/references/PROTOCOL.md",
    }

    result = parse_skill_bundle(files)
    assert result.report.is_valid
    skill = result.require_skill()
    assert skill.references == ("references/PROTOCOL.md",)


def test_missing_directory_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_skill_directory(tmp_path / "absent")
