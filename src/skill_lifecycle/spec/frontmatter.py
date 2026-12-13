"""Split YAML frontmatter from the Markdown body of a SKILL.md file."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

import yaml

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.spec.report import IssueCode

_BOM = "\ufeff"


@dataclass(frozen=True)
class FrontmatterBlock:
    """The raw YAML mapping and the Markdown body that follows it."""

    data: Mapping[str, object]
    body: str


class FrontmatterError(LifecycleError):
    """A SKILL.md frontmatter block is structurally invalid."""

    def __init__(self, code: IssueCode, message: str) -> None:
        super().__init__(message)
        self.code = code


def split_frontmatter(text: str) -> FrontmatterBlock:
    """Return the parsed YAML mapping and the Markdown body.

    Raises FrontmatterError with a reportable code when the block is missing,
    unterminated, not valid YAML, or not a string-keyed mapping.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.startswith(_BOM):
        normalized = normalized[1:]
    lines = normalized.split("\n")
    if not lines or lines[0].rstrip() != "---":
        raise FrontmatterError(
            IssueCode.MISSING_FRONTMATTER,
            "SKILL.md must start with a '---' frontmatter block",
        )

    closing: int | None = None
    for index in range(1, len(lines)):
        if lines[index].rstrip() == "---":
            closing = index
            break
    if closing is None:
        raise FrontmatterError(
            IssueCode.UNTERMINATED_FRONTMATTER,
            "frontmatter block is not closed by a '---' line",
        )

    try:
        parsed: object = yaml.safe_load("\n".join(lines[1:closing]))
    except yaml.YAMLError as exc:
        raise FrontmatterError(
            IssueCode.INVALID_FRONTMATTER_YAML,
            f"frontmatter is not valid YAML: {exc}",
        ) from exc

    if parsed is None:
        data: Mapping[str, object] = {}
    elif isinstance(parsed, dict):
        for key in parsed:
            if not isinstance(key, str):
                raise FrontmatterError(
                    IssueCode.FRONTMATTER_NOT_MAPPING,
                    "frontmatter keys must be strings",
                )
        data = cast("Mapping[str, object]", parsed)
    else:
        raise FrontmatterError(
            IssueCode.FRONTMATTER_NOT_MAPPING,
            "frontmatter must be a YAML mapping",
        )

    body = "\n".join(lines[closing + 1 :])
    if body.startswith("\n"):
        body = body[1:]
    return FrontmatterBlock(data=data, body=body)
