"""YAML frontmatter splitting."""

from __future__ import annotations

import pytest

from skill_lifecycle.spec.frontmatter import FrontmatterError, split_frontmatter
from skill_lifecycle.spec.report import IssueCode


def test_splits_mapping_and_body() -> None:
    block = split_frontmatter("---\nname: pdf-processing\n---\n# Steps\n")
    assert block.data == {"name": "pdf-processing"}
    assert block.body == "# Steps\n"


def test_handles_bom_and_crlf() -> None:
    block = split_frontmatter(
        "\ufeff---\r\nname: pdf-processing\r\n---\r\n# Steps\r\n"
    )
    assert block.data["name"] == "pdf-processing"
    assert block.body == "# Steps\n"


def test_empty_frontmatter_is_empty_mapping() -> None:
    block = split_frontmatter("---\n---\nbody")
    assert block.data == {}
    assert block.body == "body"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("name: x\n", IssueCode.MISSING_FRONTMATTER),
        ("---\nname: x\n", IssueCode.UNTERMINATED_FRONTMATTER),
        ("---\nname: [\n---\nbody", IssueCode.INVALID_FRONTMATTER_YAML),
        ("---\n- a\n- b\n---\nbody", IssueCode.FRONTMATTER_NOT_MAPPING),
    ],
)
def test_reports_structural_errors(text: str, code: IssueCode) -> None:
    with pytest.raises(FrontmatterError) as excinfo:
        split_frontmatter(text)
    assert excinfo.value.code is code


def test_non_string_keys_are_rejected() -> None:
    with pytest.raises(FrontmatterError) as excinfo:
        split_frontmatter("---\n1: value\n---\nbody")
    assert excinfo.value.code is IssueCode.FRONTMATTER_NOT_MAPPING
