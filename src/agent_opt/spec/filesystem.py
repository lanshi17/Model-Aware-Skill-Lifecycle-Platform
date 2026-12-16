"""Load a skill directory into the bundle file mapping."""

from __future__ import annotations

from pathlib import Path

_IGNORED_DIRECTORIES = frozenset({"__pycache__", ".git", ".dsh-pi"})
_IGNORED_FILES = frozenset({".DS_Store", "Thumbs.db"})


def _is_ignored_file(path: Path, relative: str) -> bool:
    parts = relative.split("/")
    return (
        any(part in _IGNORED_DIRECTORIES for part in parts[:-1])
        or parts[-1] in _IGNORED_FILES
        or path.suffix == ".pyc"
    )


def _read_skill_files(base: Path) -> dict[str, str | bytes]:
    files: dict[str, str | bytes] = {}
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(base).as_posix()
        if _is_ignored_file(path, relative):
            continue
        files[f"skills/{base.name}/{relative}"] = path.read_bytes()
    return files


def load_skill_directory(skill_dir: Path) -> dict[str, str | bytes]:
    """Read every file under skill_dir, keyed as skills/<dir-name>/<relative>.

    Cache and OS noise directories/files are skipped so installed-skill hashes
    stay stable when Python or the filesystem writes them.
    """
    base = skill_dir.resolve()
    if not base.is_dir():
        raise FileNotFoundError(f"skill directory not found: {skill_dir}")
    return _read_skill_files(base)
