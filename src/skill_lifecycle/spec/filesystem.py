"""Load a skill directory into the bundle file mapping."""

from __future__ import annotations

from pathlib import Path


def load_skill_directory(skill_dir: Path) -> dict[str, str | bytes]:
    """Read every file under skill_dir, keyed as skills/<dir-name>/<relative>."""
    base = skill_dir.resolve()
    if not base.is_dir():
        raise FileNotFoundError(f"skill directory not found: {skill_dir}")
    files: dict[str, str | bytes] = {}
    for path in sorted(base.rglob("*")):
        if path.is_file():
            relative = path.relative_to(base).as_posix()
            files[f"skills/{base.name}/{relative}"] = path.read_bytes()
    return files
