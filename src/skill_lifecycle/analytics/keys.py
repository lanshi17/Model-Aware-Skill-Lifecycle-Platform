"""Stable natural keys and deterministic identifiers for analytics rows."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def stable_id(prefix: str, *parts: Any) -> str:
    digest = sha256_text(canonical_json(list(parts)))
    return f"{prefix}_{digest[:16]}"


def nullable_text(value: str | None) -> str:
    return value or ""


def case_natural_key(
    *,
    task_set_id: str,
    evaluator_id: str,
    model_id: str,
    config: str,
    asset_version: str | None,
    workflow_version: str | None,
    case_id: str,
) -> str:
    return stable_id(
        "case",
        task_set_id,
        evaluator_id,
        model_id,
        config,
        nullable_text(asset_version),
        nullable_text(workflow_version),
        case_id,
    )


def summary_natural_key(
    *,
    task_set_id: str,
    evaluator_id: str,
    model_id: str,
    config: str,
    asset_version: str | None,
    workflow_version: str | None,
) -> str:
    return stable_id(
        "run",
        task_set_id,
        evaluator_id,
        model_id,
        config,
        nullable_text(asset_version),
        nullable_text(workflow_version),
    )
