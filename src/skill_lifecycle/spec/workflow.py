"""Parse and serialize workflow asset bundles."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.domain.types import validate_skill_name
from skill_lifecycle.domain.workflow import WorkflowDefinition

WorkflowFiles = Mapping[str, str | bytes]
_WORKFLOW_FILE = "workflow.json"


class WorkflowBundleError(LifecycleError):
    """A workflow bundle does not follow the expected layout or schema."""


def workflow_files(definition: WorkflowDefinition) -> dict[str, str]:
    """Return the canonical single-file bundle for a workflow."""
    path = f"workflows/{definition.name}/{_WORKFLOW_FILE}"
    payload = json.dumps(
        definition.model_dump(mode="json"), sort_keys=True, indent=2
    )
    return {path: payload + "\n"}


def load_workflow_path(path: Path | str) -> dict[str, bytes]:
    """Load ``workflow.json`` from a file or directory into a bundle mapping."""
    candidate = Path(path)
    file = candidate / _WORKFLOW_FILE if candidate.is_dir() else candidate
    if not file.is_file():
        raise WorkflowBundleError(f"workflow file {file} does not exist")
    data = file.read_bytes()
    definition = _parse_definition(data, str(file))
    if not definition.name:
        raise WorkflowBundleError(f"workflow {file} has no name")
    return {f"workflows/{definition.name}/{_WORKFLOW_FILE}": data}


def _require_workflow_path(raw_path: str) -> tuple[str, list[str]]:
    path = _normalize_path(raw_path)
    parts = path.split("/")
    if not parts or parts[0] != "workflows" or len(parts) < 2:
        raise WorkflowBundleError(
            f"file {raw_path!r} is outside a workflows/<name>/ bundle"
        )
    return path, parts


def _workflow_file_path(path: str, parts: list[str]) -> str | None:
    if len(parts) == 3 and parts[2] == _WORKFLOW_FILE:
        return path
    return None


def _workflow_bundle_entry(raw_path: str) -> tuple[str, str | None]:
    path, parts = _require_workflow_path(raw_path)
    return parts[1], _workflow_file_path(path, parts)


def _workflow_bundle_paths(
    files: WorkflowFiles,
) -> tuple[set[str], dict[str, str]]:
    roots: set[str] = set()
    workflow_paths: dict[str, str] = {}
    for raw_path in files:
        root, workflow_path = _workflow_bundle_entry(raw_path)
        roots.add(root)
        if workflow_path is not None:
            workflow_paths[root] = workflow_path
    return roots, workflow_paths


def _single_bundle_root(roots: set[str]) -> str:
    if not roots:
        raise WorkflowBundleError("expected workflows/<workflow-name>/workflow.json")
    if len(roots) > 1:
        raise WorkflowBundleError(
            "bundle must contain exactly one workflow, found: "
            + ", ".join(sorted(roots))
        )
    return next(iter(roots))


def _bundle_workflow_path(root: str, workflow_paths: dict[str, str]) -> str:
    try:
        validate_skill_name(root)
    except ValueError as exc:
        raise WorkflowBundleError(str(exc)) from exc
    workflow_path = workflow_paths.get(root)
    if workflow_path is None:
        raise WorkflowBundleError(f"expected workflows/{root}/{_WORKFLOW_FILE}")
    return workflow_path


def _parse_matching_definition(
    files: WorkflowFiles, root: str, workflow_path: str
) -> WorkflowDefinition:
    definition = _parse_definition(files[workflow_path], workflow_path)
    if definition.name != root:
        raise WorkflowBundleError(
            f"workflow name {definition.name!r} must match directory {root!r}"
        )
    return definition


def parse_workflow_bundle(files: WorkflowFiles) -> WorkflowDefinition:
    """Validate a workflow bundle rooted at ``workflows/<name>/workflow.json``."""
    roots, workflow_paths = _workflow_bundle_paths(files)
    root = _single_bundle_root(roots)
    workflow_path = _bundle_workflow_path(root, workflow_paths)
    return _parse_matching_definition(files, root, workflow_path)


def _decode_workflow_text(value: str | bytes, path: str) -> str:
    if isinstance(value, str):
        return value
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WorkflowBundleError(f"{path} is not valid UTF-8") from exc


def _load_workflow_json(text: str, path: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise WorkflowBundleError(f"{path} is not valid JSON: {exc}") from exc


def _validate_workflow_definition(
    payload: Any,
    path: str,
) -> WorkflowDefinition:
    try:
        return WorkflowDefinition.model_validate(payload)
    except ValidationError as exc:
        raise WorkflowBundleError(f"{path} is invalid: {exc}") from exc


def _parse_definition(value: str | bytes, path: str) -> WorkflowDefinition:
    text = _decode_workflow_text(value, path)
    payload = _load_workflow_json(text, path)
    if not isinstance(payload, dict):
        raise WorkflowBundleError(f"{path} must contain a JSON object")
    return _validate_workflow_definition(payload, path)


def _normalize_path(raw_path: str) -> str:
    normalized = raw_path.replace("\\", "/")
    parts = normalized.split("/")
    if (
        not normalized
        or normalized.startswith("/")
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise WorkflowBundleError(f"invalid bundle path {raw_path!r}")
    return normalized
