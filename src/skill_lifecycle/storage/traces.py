"""Filesystem-backed trace payload storage."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.ports import TraceStore


class TraceStoreError(LifecycleError):
    """A trace payload could not be persisted or read safely."""


def _blank_trace_ref(trace_ref: str) -> bool:
    return not trace_ref or not trace_ref.strip()


def _illegal_trace_ref_chars(trace_ref: str) -> bool:
    return "\x00" in trace_ref or "\\" in trace_ref or trace_ref.startswith("/")


def _invalid_trace_segment(parts: list[str]) -> bool:
    return any(part in ("", ".", "..") for part in parts)


def _require_valid_trace_ref(trace_ref: str, parts: list[str]) -> None:
    if _blank_trace_ref(trace_ref):
        raise TraceStoreError("trace_ref must not be blank")
    if _illegal_trace_ref_chars(trace_ref):
        raise TraceStoreError(f"invalid trace_ref {trace_ref!r}")
    if _invalid_trace_segment(parts):
        raise TraceStoreError(f"invalid trace_ref {trace_ref!r}")


def _trace_ref_parts(trace_ref: str) -> tuple[str, ...]:
    parts = trace_ref.split("/")
    _require_valid_trace_ref(trace_ref, parts)
    return tuple(parts)


class DirectoryTraceStore(TraceStore):
    """Stores one canonical JSON document per trace_ref under a directory.

    ``trace_ref`` is treated as a relative, ``/``-separated locator. Absolute
    paths, traversal segments, and backslashes are rejected so a harness cannot
    escape the configured trace root. Re-saving the same ref with different
    content is rejected instead of silently overwriting the first payload.
    """

    def __init__(self, root: Path | str) -> None:
        self._root = Path(root)

    @property
    def root(self) -> Path:
        return self._root

    @staticmethod
    def _existing_matches(
        target: Path,
        trace_ref: str,
        text: str,
    ) -> bool:
        if not target.exists():
            return False
        existing = target.read_text(encoding="utf-8")
        if existing != text:
            raise TraceStoreError(
                f"trace {trace_ref!r} already exists with different content"
            )
        return True

    @staticmethod
    def _write_atomic(target: Path, text: str) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(text, encoding="utf-8")
            os.replace(temporary, target)
        finally:
            if temporary.exists():
                temporary.unlink()

    def save(self, trace_ref: str, payload: Mapping[str, Any]) -> None:
        target = self._resolve(trace_ref)
        text = self._serialize(trace_ref, payload)
        try:
            if self._existing_matches(target, trace_ref, text):
                return
            self._write_atomic(target, text)
        except OSError as exc:
            raise TraceStoreError(
                f"could not store trace {trace_ref!r}: {exc}"
            ) from exc

    def load(self, trace_ref: str) -> Mapping[str, Any] | None:
        target = self._resolve(trace_ref)
        try:
            text = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise TraceStoreError(
                f"could not read trace {trace_ref!r}: {exc}"
            ) from exc
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TraceStoreError(
                f"trace {trace_ref!r} is not valid JSON: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise TraceStoreError(
                f"trace {trace_ref!r} must contain a JSON object"
            )
        return cast(Mapping[str, Any], payload)

    def _resolve(self, trace_ref: str) -> Path:
        parts = _trace_ref_parts(trace_ref)
        root = self._root.resolve()
        target = root.joinpath(*parts[:-1], f"{parts[-1]}.json").resolve()
        if not target.is_relative_to(root):
            raise TraceStoreError(f"trace_ref {trace_ref!r} escapes the trace root")
        return target

    @staticmethod
    def _serialize(trace_ref: str, payload: Mapping[str, Any]) -> str:
        try:
            return (
                json.dumps(dict(payload), sort_keys=True, indent=2, allow_nan=False)
                + "\n"
            )
        except (TypeError, ValueError) as exc:
            raise TraceStoreError(
                f"trace {trace_ref!r} is not JSON-serializable: {exc}"
            ) from exc
