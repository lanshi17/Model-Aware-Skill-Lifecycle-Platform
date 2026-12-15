"""Install the portable self-bootstrap launcher into the managed skills root."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.events import default_skills_root


class LibraryBootstrapError(LifecycleError):
    """The library bootstrap script could not be located or installed."""


def library_bootstrap_source() -> Path:
    return Path(__file__).resolve().parent / "assets" / "library-bootstrap.sh"


def default_library_bootstrap_destination(
    skills_root: Path | str | None = None,
) -> Path:
    root = (
        default_skills_root()
        if skills_root is None
        else Path(skills_root).expanduser()
    )
    return root / "bootstrap.sh"


def install_library_bootstrap(
    skills_root: Path | str | None = None,
    destination: Path | str | None = None,
) -> Path:
    """Install or refresh the bootstrap launcher as an executable script."""
    source = library_bootstrap_source()
    if not source.is_file():
        raise LibraryBootstrapError(
            f"library bootstrap template {source} is missing"
        )
    target = (
        Path(destination).expanduser()
        if destination is not None
        else default_library_bootstrap_destination(skills_root)
    )
    temp: Path | None = None
    try:
        if (
            target.is_file()
            and target.read_bytes() == source.read_bytes()
            and target.stat().st_mode & stat.S_IXUSR
        ):
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        shutil.copyfile(source, temp)
        temp.chmod(0o755)
        os.replace(temp, target)
        temp = None
    except OSError as exc:
        if temp is not None:
            temp.unlink(missing_ok=True)
        raise LibraryBootstrapError(
            f"could not install library bootstrap {target}: {exc}"
        ) from exc
    return target
