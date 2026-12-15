"""Parse one skill bundle from its files and validate the platform layout."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import ValidationError

from skill_lifecycle.domain.skill import ModelAdapter, SkillCore, SkillDefinition
from skill_lifecycle.domain.types import validate_adapter_key, validate_skill_name
from skill_lifecycle.spec.frontmatter import FrontmatterError
from skill_lifecycle.spec.report import (
    IssueCode,
    Severity,
    SkillValidationError,
    ValidationIssue,
    ValidationReport,
)
from skill_lifecycle.spec.skill_md import SkillDocument, parse_skill_markdown

SkillFiles = Mapping[str, str | bytes]


@dataclass(frozen=True)
class ParsedAdapter:
    """One adapter overlay parsed from adapters/<key>/SKILL.md."""

    adapter_key: str
    document: SkillDocument


@dataclass(frozen=True)
class ParsedSkill:
    """A skill bundle that passed format and layout validation."""

    directory: str
    document: SkillDocument
    references: tuple[str, ...]
    scripts: tuple[str, ...]
    assets: tuple[str, ...]
    adapters: tuple[ParsedAdapter, ...]

    @property
    def name(self) -> str:
        return self.document.frontmatter.name


@dataclass(frozen=True)
class SkillBundleResult:
    """A parsed bundle when valid, plus the full validation report."""

    skill: ParsedSkill | None
    report: ValidationReport

    def require_skill(self) -> ParsedSkill:
        if self.skill is None:
            raise SkillValidationError(self.report)
        return self.skill


def _single_skill_root(
    files: SkillFiles, issues: list[ValidationIssue]
) -> str | None:
    roots = sorted(_skill_roots(files))
    if not roots:
        stray = sorted(
            path for path in files if path.rsplit("/", 1)[-1] == "SKILL.md"
        )
        message = "expected skills/<skill-name>/SKILL.md"
        if stray:
            message += f"; found {', '.join(stray)}"
        issues.append(_error(IssueCode.MISSING_SKILL_MD, message, "skills"))
        return None
    if len(roots) > 1:
        issues.append(
            _error(
                IssueCode.MULTIPLE_SKILLS,
                f"bundle must contain exactly one skill, found: {', '.join(roots)}",
                "skills",
            )
        )
        return None
    return roots[0]


def _validate_skill_directory(
    directory_name: str,
    root: str,
    issues: list[ValidationIssue],
) -> bool:
    try:
        validate_skill_name(directory_name)
    except ValueError as exc:
        issues.append(_error(IssueCode.INVALID_SKILL_DIRECTORY, str(exc), root))
        return False
    return True


def _parse_bundle_document(
    files: SkillFiles,
    skill_md_path: str,
    issues: list[ValidationIssue],
    *,
    allow_extensions: bool,
) -> SkillDocument | None:
    try:
        return parse_skill_markdown(
            _read_text(files, skill_md_path),
            path=skill_md_path,
            allow_extensions=allow_extensions,
        )
    except FrontmatterError as exc:
        issues.append(_error(exc.code, str(exc), skill_md_path))
        return None
    except ValidationError as exc:
        issues.append(
            _error(
                IssueCode.INVALID_FRONTMATTER_FIELD,
                _describe_validation_error(exc),
                skill_md_path,
            )
        )
        return None


def _validate_bundle_document(
    document: SkillDocument,
    directory_name: str,
    skill_md_path: str,
    issues: list[ValidationIssue],
) -> None:
    if document.frontmatter.name != directory_name:
        issues.append(
            _error(
                IssueCode.NAME_DIRECTORY_MISMATCH,
                f"frontmatter name {document.frontmatter.name!r} must match "
                f"directory {directory_name!r}",
                skill_md_path,
            )
        )
    if not document.body.strip():
        issues.append(
            _error(
                IssueCode.EMPTY_BODY,
                "SKILL.md body must contain instructions",
                skill_md_path,
            )
        )


def parse_skill_bundle(
    files: SkillFiles, *, allow_extensions: bool = False
) -> SkillBundleResult:
    """Validate one skill bundle rooted at skills/<name>/."""
    issues: list[ValidationIssue] = []
    directory_name = _single_skill_root(files, issues)
    if directory_name is None:
        return _result(issues, None)
    root = f"skills/{directory_name}"
    if not _validate_skill_directory(directory_name, root, issues):
        return _result(issues, None)
    skill_md_path = f"{root}/SKILL.md"
    document = _parse_bundle_document(
        files,
        skill_md_path,
        issues,
        allow_extensions=allow_extensions,
    )
    if document is None:
        return _result(issues, None)
    _validate_bundle_document(document, directory_name, skill_md_path, issues)
    adapters = _parse_adapters(
        files, root, issues, allow_extensions=allow_extensions
    )
    report = ValidationReport(issues=tuple(issues))
    if report.has_errors:
        return SkillBundleResult(skill=None, report=report)
    parsed = ParsedSkill(
        directory=root,
        document=document,
        references=_files_under(files, root, "references"),
        scripts=_files_under(files, root, "scripts"),
        assets=_files_under(files, root, "assets"),
        adapters=adapters,
    )
    return SkillBundleResult(skill=parsed, report=report)


def build_skill_definition(skill: ParsedSkill) -> SkillDefinition:
    """Translate a validated bundle into the domain skill definition."""
    adapters = {
        adapter.adapter_key: ModelAdapter(
            adapter_key=adapter.adapter_key,
            instructions=adapter.document.body,
        )
        for adapter in skill.adapters
    }
    return SkillDefinition(
        name=skill.document.frontmatter.name,
        core=SkillCore(
            instructions=skill.document.body,
            references=skill.references,
            scripts=skill.scripts,
        ),
        adapters=adapters,
    )


def _skill_roots(files: SkillFiles) -> set[str]:
    roots: set[str] = set()
    for path in files:
        parts = path.split("/")
        if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md":
            roots.add(parts[1])
    return roots


def _adapter_groups(
    files: SkillFiles,
    prefix: str,
    issues: list[ValidationIssue],
) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for path in files:
        if not path.startswith(prefix):
            continue
        remainder = path[len(prefix) :]
        parts = remainder.split("/")
        if len(parts) == 1:
            issues.append(
                _error(
                    IssueCode.INVALID_ADAPTER_LAYOUT,
                    "adapters/ must contain one directory per adapter key",
                    path,
                )
            )
            continue
        groups.setdefault(parts[0], []).append(path)
    return groups


def _parse_adapter_document(
    files: SkillFiles,
    adapter_md: str,
    issues: list[ValidationIssue],
    *,
    allow_extensions: bool,
) -> SkillDocument | None:
    try:
        return parse_skill_markdown(
            _read_text(files, adapter_md),
            path=adapter_md,
            allow_extensions=allow_extensions,
        )
    except FrontmatterError as exc:
        issues.append(_error(exc.code, str(exc), adapter_md))
        return None
    except ValidationError as exc:
        issues.append(
            _error(
                IssueCode.INVALID_FRONTMATTER_FIELD,
                _describe_validation_error(exc),
                adapter_md,
            )
        )
        return None


def _validate_adapter_document(
    document: SkillDocument,
    *,
    adapter_key: str,
    adapter_md: str,
    issues: list[ValidationIssue],
) -> None:
    if document.frontmatter.name != adapter_key:
        issues.append(
            _error(
                IssueCode.ADAPTER_NAME_MISMATCH,
                f"adapter name {document.frontmatter.name!r} must match "
                f"directory {adapter_key!r}",
                adapter_md,
            )
        )
    if not document.body.strip():
        issues.append(
            _error(
                IssueCode.EMPTY_BODY,
                "adapter SKILL.md body must contain instructions",
                adapter_md,
            )
        )


def _parse_adapter(
    files: SkillFiles,
    *,
    adapter_key: str,
    prefix: str,
    issues: list[ValidationIssue],
    allow_extensions: bool,
) -> ParsedAdapter | None:
    adapter_dir = f"{prefix}{adapter_key}"
    try:
        validate_adapter_key(adapter_key)
    except ValueError as exc:
        issues.append(
            _error(IssueCode.INVALID_ADAPTER_KEY, str(exc), adapter_dir)
        )
        return None
    adapter_md = f"{adapter_dir}/SKILL.md"
    if adapter_md not in files:
        issues.append(
            _error(
                IssueCode.MISSING_ADAPTER_SKILL_MD,
                f"adapter {adapter_key!r} requires SKILL.md",
                adapter_dir,
            )
        )
        return None
    issues_before = len(issues)
    document = _parse_adapter_document(
        files, adapter_md, issues, allow_extensions=allow_extensions
    )
    if document is None:
        return None
    _validate_adapter_document(
        document,
        adapter_key=adapter_key,
        adapter_md=adapter_md,
        issues=issues,
    )
    if len(issues) != issues_before:
        return None
    return ParsedAdapter(adapter_key=adapter_key, document=document)


def _parse_adapters(
    files: SkillFiles,
    root: str,
    issues: list[ValidationIssue],
    *,
    allow_extensions: bool,
) -> tuple[ParsedAdapter, ...]:
    prefix = f"{root}/adapters/"
    groups = _adapter_groups(files, prefix, issues)
    parsed: list[ParsedAdapter] = []
    for adapter_key in sorted(groups):
        adapter = _parse_adapter(
            files,
            adapter_key=adapter_key,
            prefix=prefix,
            issues=issues,
            allow_extensions=allow_extensions,
        )
        if adapter is not None:
            parsed.append(adapter)
    return tuple(parsed)


def _files_under(
    files: SkillFiles, root: str, directory: str
) -> tuple[str, ...]:
    prefix = f"{root}/{directory}/"
    return tuple(
        sorted(path[len(root) + 1 :] for path in files if path.startswith(prefix))
    )


def _read_text(files: SkillFiles, path: str) -> str:
    value = files[path]
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FrontmatterError(
                IssueCode.INVALID_TEXT_ENCODING,
                f"{path} is not valid UTF-8",
            ) from exc
    return value


def _describe_validation_error(error: ValidationError) -> str:
    details: list[str] = []
    items = error.errors(include_url=False, include_context=False, include_input=False)
    for item in items:
        location = ".".join(str(part) for part in item["loc"]) or "frontmatter"
        details.append(f"{location}: {item['msg']}")
    return "invalid frontmatter: " + "; ".join(details)


def _error(code: IssueCode, message: str, path: str) -> ValidationIssue:
    return ValidationIssue(
        severity=Severity.ERROR,
        code=code,
        message=message,
        path=path,
    )


def _result(
    issues: list[ValidationIssue], skill: ParsedSkill | None
) -> SkillBundleResult:
    return SkillBundleResult(skill=skill, report=ValidationReport(issues=tuple(issues)))
