"""Validation issues and reports for skill bundles."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from skill_lifecycle.domain.errors import LifecycleError


class Severity(StrEnum):
    """How a validation issue affects publication."""

    ERROR = "error"
    WARNING = "warning"


class IssueCode(StrEnum):
    """Stable identifiers for skill bundle validation findings."""

    MISSING_SKILL_MD = "missing-skill-md"
    MULTIPLE_SKILLS = "multiple-skills"
    INVALID_SKILL_DIRECTORY = "invalid-skill-directory"
    MISSING_FRONTMATTER = "missing-frontmatter"
    UNTERMINATED_FRONTMATTER = "unterminated-frontmatter"
    INVALID_FRONTMATTER_YAML = "invalid-frontmatter-yaml"
    FRONTMATTER_NOT_MAPPING = "frontmatter-not-mapping"
    INVALID_FRONTMATTER_FIELD = "invalid-frontmatter-field"
    INVALID_TEXT_ENCODING = "invalid-text-encoding"
    NAME_DIRECTORY_MISMATCH = "name-directory-mismatch"
    EMPTY_BODY = "empty-body"
    INVALID_ADAPTER_KEY = "invalid-adapter-key"
    INVALID_ADAPTER_LAYOUT = "invalid-adapter-layout"
    MISSING_ADAPTER_SKILL_MD = "missing-adapter-skill-md"
    ADAPTER_NAME_MISMATCH = "adapter-name-mismatch"


class ValidationIssue(BaseModel):
    """One finding tied to a specific file or directory."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    severity: Severity
    code: IssueCode
    message: str = Field(min_length=1)
    path: str = Field(min_length=1)


class ValidationReport(BaseModel):
    """Collected findings for one skill bundle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    issues: tuple[ValidationIssue, ...] = ()

    @property
    def errors(self) -> tuple[ValidationIssue, ...]:
        return tuple(
            issue for issue in self.issues if issue.severity is Severity.ERROR
        )

    @property
    def warnings(self) -> tuple[ValidationIssue, ...]:
        return tuple(
            issue for issue in self.issues if issue.severity is Severity.WARNING
        )

    @property
    def has_errors(self) -> bool:
        return any(issue.severity is Severity.ERROR for issue in self.issues)

    @property
    def is_valid(self) -> bool:
        return not self.has_errors

    def format(self) -> str:
        return "\n".join(
            f"{issue.severity.value}: {issue.path}: {issue.message} [{issue.code.value}]"
            for issue in self.issues
        )


class SkillValidationError(LifecycleError):
    """Raised when a caller requires a bundle that failed validation."""

    def __init__(self, report: ValidationReport) -> None:
        super().__init__("skill bundle is invalid:\n" + report.format())
        self.report = report
