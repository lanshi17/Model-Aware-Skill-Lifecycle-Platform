"""Git-backed content store implementation."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.domain.revision import AssetKind
from skill_lifecycle.domain.types import (
    ContentRef,
    SemVer,
    SkillName,
    validate_semver,
    validate_skill_name,
    version_key,
)
from skill_lifecycle.ports import ContentStore


class GitStoreError(LifecycleError):
    """The Git content store could not complete an operation."""


class VersionAlreadyExistsError(GitStoreError):
    """A tag for this asset version already exists."""


class NothingToCommitError(GitStoreError):
    """The requested revision matches the current tree."""


class RevisionNotFoundError(GitStoreError):
    """A commit or version tag does not exist."""


def _is_under_prefix(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith(f"{prefix}/")


class GitContentStore(ContentStore):
    """Stores asset revisions as commits in a local Git repository.

    Each revision is committed under ``<kind>/<name>/`` and tagged
    ``<kind>/<name>/v<version>``. Only the requested paths are committed, so
    unrelated working-tree changes are left untouched.
    """

    def __init__(
        self,
        repo_path: Path | str,
        *,
        author_name: str = "skill-lifecycle",
        author_email: str = "skill-lifecycle@localhost",
    ) -> None:
        if not author_name.strip() or not author_email.strip():
            raise ValueError("author name and email must not be blank")
        self._repo = Path(repo_path).resolve()
        self._author_name = author_name
        self._author_email = author_email

    @property
    def repo_path(self) -> Path:
        return self._repo

    def init(self) -> None:
        self._repo.mkdir(parents=True, exist_ok=True)
        self._run_text("init", "-q")

    def _validate_commit_request(
        self,
        *,
        asset_name: SkillName,
        version: SemVer,
        files: Mapping[str, str | bytes],
        message: str,
    ) -> None:
        validate_skill_name(asset_name)
        validate_semver(version)
        if not message.strip():
            raise GitStoreError("commit message must not be blank")
        if not files:
            raise GitStoreError("a revision must contain at least one file")

    def _version_tag_for(
        self,
        *,
        asset_kind: AssetKind,
        asset_name: SkillName,
        version: SemVer,
    ) -> str:
        tag = self._version_tag(asset_kind, asset_name, version)
        self._require_valid_tag(tag)
        if self._tag_exists(tag):
            raise VersionAlreadyExistsError(
                f"version {version!r} already exists for "
                f"{asset_kind.value}/{asset_name}"
            )
        return tag

    def _commit_failure(
        self,
        *,
        asset_kind: AssetKind,
        asset_name: SkillName,
        version: SemVer,
        commit: subprocess.CompletedProcess[str],
    ) -> GitStoreError:
        output = f"{commit.stdout}\n{commit.stderr}".lower()
        if "nothing to commit" in output or "no changes added" in output:
            return NothingToCommitError(
                f"revision {version!r} has no changes for "
                f"{asset_kind.value}/{asset_name}"
            )
        return GitStoreError(
            self._failure(("commit",), commit.stdout + commit.stderr)
        )

    def _stage_and_commit(
        self,
        *,
        asset_kind: AssetKind,
        asset_name: SkillName,
        version: SemVer,
        files: Mapping[str, str | bytes],
        message: str,
    ) -> None:
        written = self._write_files(asset_kind, asset_name, files)
        removed = self._remove_stale_files(
            asset_kind, asset_name, set(written)
        )
        paths = tuple(sorted(set(written) | set(removed)))
        self._run_text("add", "-A", "--", *paths)
        commit = self._run_text(
            "-c",
            f"user.name={self._author_name}",
            "-c",
            f"user.email={self._author_email}",
            "commit",
            "-q",
            "-m",
            message,
            "--",
            *paths,
            check=False,
        )
        if commit.returncode != 0:
            raise self._commit_failure(
                asset_kind=asset_kind,
                asset_name=asset_name,
                version=version,
                commit=commit,
            )

    def commit_revision(
        self,
        *,
        asset_kind: AssetKind,
        asset_name: SkillName,
        version: SemVer,
        files: Mapping[str, str | bytes],
        message: str,
    ) -> ContentRef:
        self._validate_commit_request(
            asset_name=asset_name,
            version=version,
            files=files,
            message=message,
        )
        tag = self._version_tag_for(
            asset_kind=asset_kind,
            asset_name=asset_name,
            version=version,
        )
        self._stage_and_commit(
            asset_kind=asset_kind,
            asset_name=asset_name,
            version=version,
            files=files,
            message=message,
        )
        self._run_text("-c", "tag.gpgSign=false", "tag", tag)
        sha = self._run_text("rev-parse", "HEAD").stdout.strip()
        return ContentRef(
            commit_sha=sha, path=f"{asset_kind.directory}/{asset_name}"
        )

    def _validate_ref_store(self, ref: ContentRef) -> None:
        if ref.store != "git":
            raise GitStoreError(f"unsupported content store {ref.store!r}")

    def _require_commit_exists(self, ref: ContentRef) -> None:
        verify = self._run_text(
            "rev-parse", "--verify", "--quiet", f"{ref.commit_sha}^{{commit}}", check=False
        )
        if verify.returncode != 0:
            raise RevisionNotFoundError(f"commit {ref.commit_sha!r} does not exist")

    def _revision_names(self, ref: ContentRef) -> list[str]:
        listing = self._run_text(
            "ls-tree", "-r", "--name-only", "-z", ref.commit_sha, "--", ref.path,
            check=False,
        )
        if listing.returncode != 0:
            raise GitStoreError(self._failure(("ls-tree",), listing.stdout + listing.stderr))
        names = [name for name in listing.stdout.split("\0") if name]
        if not names:
            raise RevisionNotFoundError(
                f"commit {ref.commit_sha!r} has no files under {ref.path!r}"
            )
        return names

    def _read_revision_files(
        self, ref: ContentRef, names: list[str]
    ) -> dict[str, bytes]:
        return {
            name: self._run_bytes("show", f"{ref.commit_sha}:{name}").stdout
            for name in names
        }

    def read_revision(self, ref: ContentRef) -> Mapping[str, bytes]:
        self._validate_ref_store(ref)
        self._require_commit_exists(ref)
        names = self._revision_names(ref)
        return self._read_revision_files(ref, names)

    def list_versions(
        self, asset_kind: AssetKind, asset_name: SkillName
    ) -> tuple[SemVer, ...]:
        validate_skill_name(asset_name)
        prefix = f"{asset_kind.directory}/{asset_name}/v"
        listing = self._run_text("tag", "--list", f"{prefix}*").stdout
        versions: list[str] = []
        for tag in listing.split():
            candidate = tag[len(prefix) :]
            try:
                validate_semver(candidate)
            except ValueError as exc:
                raise GitStoreError(
                    f"tag {tag!r} does not name a semantic version"
                ) from exc
            versions.append(candidate)
        return tuple(sorted(versions, key=version_key))

    def resolve_version(
        self, asset_kind: AssetKind, asset_name: SkillName, version: SemVer
    ) -> ContentRef:
        validate_skill_name(asset_name)
        validate_semver(version)
        tag = self._version_tag(asset_kind, asset_name, version)
        resolved = self._run_text(
            "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}", check=False
        )
        if resolved.returncode != 0:
            raise RevisionNotFoundError(
                f"version {version!r} does not exist for {asset_kind.value}/{asset_name}"
            )
        return ContentRef(
            commit_sha=resolved.stdout.strip(),
            path=f"{asset_kind.directory}/{asset_name}",
        )

    def _version_tag(
        self, asset_kind: AssetKind, asset_name: str, version: str
    ) -> str:
        return f"{asset_kind.directory}/{asset_name}/v{version}"

    def _require_valid_tag(self, tag: str) -> None:
        result = self._run_text("check-ref-format", f"refs/tags/{tag}", check=False)
        if result.returncode != 0:
            raise GitStoreError(f"version tag {tag!r} is not a valid git ref")

    def _tag_exists(self, tag: str) -> bool:
        result = self._run_text(
            "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}", check=False
        )
        return result.returncode == 0

    def _asset_file_target(
        self,
        prefix: str,
        raw_path: str,
    ) -> tuple[str, Path]:
        relative = self._normalize_path(raw_path)
        if relative != prefix and not relative.startswith(f"{prefix}/"):
            raise GitStoreError(
                f"file {raw_path!r} is outside the asset directory {prefix!r}"
            )
        target = (self._repo / relative).resolve()
        if not target.is_relative_to(self._repo):
            raise GitStoreError(f"file {raw_path!r} escapes the repository")
        return relative, target

    @staticmethod
    def _write_content(target: Path, content: str | bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")

    def _write_files(
        self,
        asset_kind: AssetKind,
        asset_name: str,
        files: Mapping[str, str | bytes],
    ) -> tuple[str, ...]:
        prefix = f"{asset_kind.directory}/{asset_name}"
        written: set[str] = set()
        for raw_path, content in files.items():
            relative, target = self._asset_file_target(prefix, raw_path)
            self._write_content(target, content)
            written.add(relative)
        return tuple(sorted(written))

    def _tracked_asset_names(self, prefix: str) -> tuple[str, ...]:
        listing = self._run_text(
            "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", prefix, check=False
        )
        if listing.returncode != 0:
            return ()
        return tuple(
            entry for entry in listing.stdout.split("\0") if entry
        )

    def _unlink_tracked_file(self, name: str) -> None:
        target = (self._repo / name).resolve()
        if not target.is_relative_to(self._repo):
            raise GitStoreError(f"tracked file {name!r} escapes the repository")
        with suppress(FileNotFoundError):
            target.unlink()

    def _remove_stale_files(
        self,
        asset_kind: AssetKind,
        asset_name: str,
        keep: set[str],
    ) -> tuple[str, ...]:
        prefix = f"{asset_kind.directory}/{asset_name}"
        removed: list[str] = []
        for name in self._tracked_asset_names(prefix):
            if name in keep or not _is_under_prefix(name, prefix):
                continue
            self._unlink_tracked_file(name)
            removed.append(name)
        return tuple(removed)

    def _normalize_path(self, raw_path: str) -> str:
        normalized = raw_path.replace("\\", "/")
        while normalized.startswith("./"):
            normalized = normalized[2:]
        parts = normalized.split("/")
        if (
            not normalized
            or normalized.startswith("/")
            or any(part in ("", ".", "..") for part in parts)
        ):
            raise GitStoreError(f"invalid file path {raw_path!r}")
        return normalized

    def _command(self, args: tuple[str, ...]) -> list[str]:
        return ["git", "-C", str(self._repo), *args]

    @staticmethod
    def _environment() -> dict[str, str]:
        # Git translates status messages; C locale keeps "nothing to commit"
        # detection stable regardless of the operator's language settings.
        return {**os.environ, "LC_ALL": "C", "LANGUAGE": "C"}

    def _run_text(
        self, *args: str, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                self._command(args),
                capture_output=True,
                text=True,
                env=self._environment(),
            )
        except FileNotFoundError as exc:
            raise GitStoreError("git executable was not found") from exc
        if check and result.returncode != 0:
            raise GitStoreError(
                self._failure(args, result.stdout + result.stderr)
            )
        return result

    def _run_bytes(
        self, *args: str, check: bool = True
    ) -> subprocess.CompletedProcess[bytes]:
        try:
            result = subprocess.run(
                self._command(args),
                capture_output=True,
                env=self._environment(),
            )
        except FileNotFoundError as exc:
            raise GitStoreError("git executable was not found") from exc
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout).decode("utf-8", "replace")
            raise GitStoreError(self._failure(args, detail))
        return result

    def _failure(self, args: tuple[str, ...], detail: str) -> str:
        message = detail.strip() or "unknown error"
        return f"git {' '.join(args)} failed: {message}"
