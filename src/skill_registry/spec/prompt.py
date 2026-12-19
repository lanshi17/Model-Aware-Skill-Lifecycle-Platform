"""Parse prompt asset bundles rooted at ``prompts/<name>/PROMPT.md``."""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import ValidationError

from skill_registry.domain.errors import LifecycleError
from skill_registry.domain.prompt import PromptDefinition
from skill_registry.domain.types import validate_skill_name

PromptFiles = Mapping[str, str | bytes]
_PROMPT_FILE = "PROMPT.md"


class PromptBundleError(LifecycleError):
    """A prompt bundle does not follow the expected layout or schema."""


def prompt_files(definition: PromptDefinition) -> dict[str, str]:
    """Return the canonical single-file bundle for a prompt asset."""
    return {f"prompts/{definition.name}/{_PROMPT_FILE}": definition.instructions}


def _require_prompt_path(raw_path: str) -> tuple[str, str]:
    normalized = raw_path.replace("\\", "/")
    parts = normalized.split("/")
    if (
        not normalized
        or normalized.startswith("/")
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise PromptBundleError(f"invalid bundle path {raw_path!r}")
    if len(parts) < 3 or parts[0] != "prompts":
        raise PromptBundleError(
            f"file {raw_path!r} is outside a prompts/<name>/ bundle"
        )
    return parts[1], normalized


def _single_prompt_root(files: PromptFiles) -> tuple[str, dict[str, str]]:
    roots: set[str] = set()
    normalized_paths: dict[str, str] = {}
    for raw_path in files:
        root, path = _require_prompt_path(raw_path)
        roots.add(root)
        normalized_paths[raw_path] = path
    if not roots:
        raise PromptBundleError("expected prompts/<prompt-name>/PROMPT.md")
    if len(roots) > 1:
        raise PromptBundleError(
            "bundle must contain exactly one prompt, found: "
            + ", ".join(sorted(roots))
        )
    root = next(iter(roots))
    try:
        validate_skill_name(root)
    except ValueError as exc:
        raise PromptBundleError(str(exc)) from exc
    return root, normalized_paths


def _decode_prompt_text(files: PromptFiles, raw_path: str, path: str) -> str:
    value = files[raw_path]
    if isinstance(value, str):
        return value
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PromptBundleError(f"{path} is not valid UTF-8") from exc


def parse_prompt_bundle(files: PromptFiles) -> PromptDefinition:
    """Validate one prompt bundle rooted at ``prompts/<name>/``."""
    root, normalized_paths = _single_prompt_root(files)
    required = f"prompts/{root}/{_PROMPT_FILE}"
    match = next(
        (raw for raw, path in normalized_paths.items() if path == required), None
    )
    if match is None:
        raise PromptBundleError(f"expected prompts/{root}/{_PROMPT_FILE}")
    instructions = _decode_prompt_text(files, match, required)
    try:
        return PromptDefinition(name=root, instructions=instructions)
    except ValidationError as exc:
        raise PromptBundleError(f"{required} is invalid: {exc}") from exc
