"""Edge cases for skill document loading, tokenization, and routing."""

from __future__ import annotations

from pathlib import Path

from skill_lifecycle.routing import (
    VisibilityMode,
    load_documents,
    search_skills,
    stem,
    tokenize,
)
from skill_lifecycle.usage import SkillUsageStats


def _write_doc(root: Path, name: str, text: str) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(text, encoding="utf-8")
    return skill_dir


def test_load_documents_parses_block_scalars_fallbacks_and_skips_noise(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    _write_doc(
        root,
        "block",
        "---\n"
        "name: block-skill\n"
        "description: |\n"
        "  First line\n"
        "\n"
        "  Second line\n"
        "hide: true\n"
        "---\n"
        "Body.\n",
    )
    _write_doc(
        root,
        "fallback",
        "---\n"
        'description: "Quoted \\"value\\""\n'
        "---\n"
        "Body.\n",
    )
    _write_doc(
        root,
        "nodesc",
        "---\n"
        "name: nodesc-skill\n"
        "disableModelInvocation: true\n"
        "---\n"
        "Body.\n",
    )
    _write_doc(root, "plain", "no frontmatter here\n")
    _write_doc(root, ".hidden", "---\nname: hidden\n---\nBody.\n")
    _write_doc(root, "_private", "---\nname: private\n---\nBody.\n")
    _write_doc(root, "skill-router", "---\nname: router\n---\nBody.\n")
    (root / "directory-md" / "SKILL.md").mkdir(parents=True)

    docs = {doc.name: doc for doc in load_documents(root)}
    assert set(docs) == {"block-skill", "fallback", "nodesc-skill"}
    assert docs["block-skill"].description == "First line Second line"
    assert docs["block-skill"].hidden is True
    assert docs["fallback"].directory == "fallback"
    assert docs["fallback"].description == 'Quoted "value"'
    assert docs["nodesc-skill"].description == ""
    assert docs["nodesc-skill"].hidden is True


def test_tokenize_and_stem_cover_short_and_non_ascii_tokens() -> None:
    assert stem("中文") == "中文"
    assert tokenize("中") == []
    tokens = tokenize("Alpha Beta gamma-delta")
    assert "alpha" in tokens
    assert "beta" in tokens
    assert "gamma" in tokens
    assert "delta" in tokens


def test_search_handles_missing_root_blank_terms_visibility_and_zero_usage(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing"
    assert load_documents(missing) == ()
    assert search_skills(missing, "alpha") == ()

    root = tmp_path / "skills"
    _write_doc(
        root,
        "visible",
        "---\n"
        "name: ab\n"
        "description: alpha visible skill\n"
        "---\n"
        "Body.\n",
    )
    _write_doc(
        root,
        "hidden",
        "---\n"
        "name: hidden\n"
        "description: alpha hidden skill\n"
        "hide: true\n"
        "---\n"
        "Body.\n",
    )
    assert search_skills(root, "!!!") == ()
    assert search_skills(root, "alpha", top=0) == ()
    visible_only = search_skills(root, "alpha", mode=VisibilityMode.VISIBLE)
    assert [hit.name for hit in visible_only] == ["ab"]
    hidden_only = search_skills(root, "alpha", mode="hidden")
    assert [hit.name for hit in hidden_only] == ["hidden"]

    zero_usage = {
        "ab": SkillUsageStats(skill="ab", calls=0, usage_score=0.0),
    }
    boosted = search_skills(
        root,
        "alpha",
        usage=zero_usage,
        usage_weight=0.5,
    )
    assert boosted
    assert boosted[0].usage_score == 0.0

    empty_root = tmp_path / "only-hidden"
    _write_doc(
        empty_root,
        "hidden",
        "---\nname: hidden\ndescription: alpha\nhide: true\n---\nBody.\n",
    )
    assert search_skills(empty_root, "alpha", mode=VisibilityMode.VISIBLE) == ()
