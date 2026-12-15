"""Directory trace store safety and fidelity."""

from __future__ import annotations

from pathlib import Path

import pytest

from skill_lifecycle.storage.traces import DirectoryTraceStore, TraceStoreError


def test_round_trip_uses_canonical_json(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "traces")
    payload = {"model": "claude-next", "events": [{"step": 1}, {"step": 2}]}

    store.save("runs/c1", payload)

    assert store.load("runs/c1") == payload
    path = tmp_path / "traces" / "runs" / "c1.json"
    assert path.exists()
    assert path.read_text(encoding="utf-8") == (
        '{\n'
        '  "events": [\n'
        '    {\n'
        '      "step": 1\n'
        '    },\n'
        '    {\n'
        '      "step": 2\n'
        '    }\n'
        '  ],\n'
        '  "model": "claude-next"\n'
        '}\n'
    )


def test_saving_identical_content_is_idempotent(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "traces")
    store.save("trace/c1", {"b": 1, "a": 2})
    store.save("trace/c1", {"a": 2, "b": 1})

    assert store.load("trace/c1") == {"a": 2, "b": 1}


def test_conflicting_content_for_same_ref_is_rejected(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "traces")
    store.save("trace/c1", {"value": 1})

    with pytest.raises(TraceStoreError, match="different content"):
        store.save("trace/c1", {"value": 2})

    assert store.load("trace/c1") == {"value": 1}


def test_missing_trace_returns_none(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "traces")
    assert store.load("trace/missing") is None


@pytest.mark.parametrize(
    "ref",
    ["", "   ", "/absolute", "../escape", "a/../b", "a//b", "a\\b"],
)
def test_unsafe_trace_refs_are_rejected(tmp_path: Path, ref: str) -> None:
    store = DirectoryTraceStore(tmp_path / "traces")

    with pytest.raises(TraceStoreError):
        store.save(ref, {"ok": True})
    with pytest.raises(TraceStoreError):
        store.load(ref)

    assert not list(tmp_path.glob("*.json"))


def test_non_json_payload_is_rejected(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "traces")

    with pytest.raises(TraceStoreError, match="JSON-serializable"):
        store.save("trace/nan", {"value": float("nan")})
    with pytest.raises(TraceStoreError, match="JSON-serializable"):
        store.save("trace/object", {"value": object()})


def test_non_object_stored_file_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    root.mkdir()
    (root / "broken.json").write_text("[]", encoding="utf-8")
    store = DirectoryTraceStore(root)

    with pytest.raises(TraceStoreError, match="JSON object"):
        store.load("broken")
