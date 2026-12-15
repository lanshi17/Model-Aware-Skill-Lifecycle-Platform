"""CLI model registry import, list, show, and delete."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skill_lifecycle.cli import main


def _write_profile(path: Path, model_id: str = "claude-next") -> Path:
    path.write_text(
        json.dumps(
            {
                "model_id": model_id,
                "provider": "test",
                "display_name": "Claude Next",
                "context_window": 2000,
                "max_output_tokens": 200,
                "adapter_key": "claude-next",
            }
        ),
        encoding="utf-8",
    )
    return path


def test_model_import_list_show_and_delete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = _write_profile(tmp_path / "model.json")
    database = tmp_path / "registry.db"

    assert (
        main(["model", "import", str(profile), "--database", str(database)]) == 0
    )
    assert "saved: claude-next" in capsys.readouterr().out

    assert main(["model", "list", "--database", str(database)]) == 0
    listing = capsys.readouterr().out
    assert "claude-next" in listing
    assert "claude-next\t" in listing

    assert (
        main(
            ["model", "show", "claude-next", "--database", str(database)]
        )
        == 0
    )
    record = json.loads(capsys.readouterr().out)
    assert record["model_id"] == "claude-next"
    assert record["context_window"] == 2000

    assert (
        main(
            ["model", "delete", "claude-next", "--database", str(database)]
        )
        == 0
    )
    assert "deleted: claude-next" in capsys.readouterr().out
    assert main(["model", "list", "--database", str(database)]) == 0
    assert "no model profiles registered" in capsys.readouterr().out


def test_model_invalid_profile_and_missing_model_exit_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = tmp_path / "bad.json"
    profile.write_text('{"model_id": "claude-next"}', encoding="utf-8")
    database = tmp_path / "registry.db"

    assert (
        main(["model", "import", str(profile), "--database", str(database)]) == 1
    )
    assert "error:" in capsys.readouterr().err

    assert (
        main(["model", "show", "missing", "--database", str(database)]) == 1
    )
    assert "not registered" in capsys.readouterr().err

    assert (
        main(["model", "delete", "missing", "--database", str(database)]) == 1
    )
    assert "not registered" in capsys.readouterr().err
