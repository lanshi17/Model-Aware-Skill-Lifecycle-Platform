"""Tests for the platform-managed skill library bootstrap launcher."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.library_bootstrap import (
    LibraryBootstrapError,
    default_library_bootstrap_destination,
    install_library_bootstrap,
    library_bootstrap_source,
)


def test_install_library_bootstrap_uses_skills_root_and_sets_mode(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"

    target = install_library_bootstrap(skills_root=root)

    assert target == root / "bootstrap.sh"
    assert default_library_bootstrap_destination(root) == target
    assert target.read_bytes() == library_bootstrap_source().read_bytes()
    assert target.stat().st_mode & stat.S_IXUSR
    text = target.read_text(encoding="utf-8")
    assert "SKILL_LIFECYCLE_PLATFORM_DIR" in text
    assert "scripts/bootstrap.sh" in text


def test_default_library_bootstrap_destination_uses_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "managed"
    monkeypatch.setenv("SKILL_LIFECYCLE_SKILLS_ROOT", str(root))

    assert default_library_bootstrap_destination() == root / "bootstrap.sh"


def test_install_library_bootstrap_refreshes_stale_script_and_is_idempotent(
    tmp_path: Path,
) -> None:
    target = tmp_path / "bootstrap.sh"
    target.write_text("stale\n", encoding="utf-8")
    target.chmod(0o644)

    assert install_library_bootstrap(destination=target) == target
    assert target.read_bytes() == library_bootstrap_source().read_bytes()
    assert target.stat().st_mode & stat.S_IXUSR

    inode = target.stat().st_ino
    assert install_library_bootstrap(destination=target) == target
    assert target.stat().st_ino == inode


def test_install_library_bootstrap_missing_template(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = tmp_path / "missing.sh"
    with monkeypatch.context() as scoped:
        scoped.setattr(
            "skill_lifecycle.library_bootstrap.library_bootstrap_source",
            lambda: missing,
        )
        with pytest.raises(LibraryBootstrapError, match="template"):
            install_library_bootstrap(destination=tmp_path / "bootstrap.sh")


def test_install_library_bootstrap_rejects_directory_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "bootstrap.sh"
    target.mkdir()

    with pytest.raises(LibraryBootstrapError, match="could not install"):
        install_library_bootstrap(destination=target)

    assert not list(tmp_path.glob(".bootstrap.sh.*.tmp"))


def test_library_install_bootstrap_cli_json_and_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"

    assert (
        main(
            [
                "library",
                "install-bootstrap",
                "--skills-root",
                str(root),
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    destination = root / "bootstrap.sh"
    assert payload == {"bootstrap": str(destination)}
    assert destination.is_file()

    custom = tmp_path / "custom" / "launcher.sh"
    assert (
        main(
            [
                "library",
                "install-bootstrap",
                "--destination",
                str(custom),
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == f"bootstrap installed: {custom}"
    assert custom.is_file()
