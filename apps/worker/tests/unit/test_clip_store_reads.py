"""A pass over many clips reads past one it cannot read (2026-12-11).

Three stick-figure clips saved before dialogue (``scenes[].line``, no
``cast``) stopped every tidy pass: ``ClipStore.settled`` raised on the first
of them, and nothing was collected for months. Each test here is about the
pass going on, and about the skipped clip costing nothing but disk.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from clipforge.config import Settings
from clipforge.media.trash import Trash
from clipforge.scheduler.tidy import tidy_reviewed_clips
from clipforge.store import firestore as store_module
from clipforge.store.firestore import ClipStore, _to_document
from clipforge_contracts import Clip, ClipLocation, ReviewState

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
LEGACY_COMPOSE = {  # the shape before dialogue, as three clips still carry it
    "style": "STICK",
    "voice": "af_heart",
    "scenes": [{"line": "He claims it was never said.", "startSec": 2.0, "endSec": 4.7}],
}


def document(clip_id: str, **values: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "id": clip_id,
        "uid": "u",
        "candidate_id": "c",
        "location": ClipLocation.LOCAL,
        "local_path": "nowhere.mp4",
        "review": ReviewState.PENDING,
        "created_at": NOW,
    }
    fields.update(values)
    return _to_document(Clip(**fields))


def legacy(clip_id: str, **values: Any) -> dict[str, Any]:
    data = document(clip_id, **values)
    data["compose"] = LEGACY_COMPOSE
    return data


class Snapshot:
    def __init__(self, doc_id: str, data: dict[str, Any] | None) -> None:
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self) -> dict[str, Any] | None:
        return self._data


class Query:
    def __init__(self, snapshots: list[Snapshot]) -> None:
        self._snapshots = snapshots

    def stream(self) -> Any:
        return iter(self._snapshots)


class Ref:
    def __init__(self, snapshot: Snapshot) -> None:
        self._snapshot = snapshot

    def get(self) -> Snapshot:
        return self._snapshot


class Clips:
    """The ``clips`` collection, answering the two queries tidy makes."""

    def __init__(self, documents: dict[str, dict[str, Any]]) -> None:
        self.documents = documents

    def where(self, *, filter: Any) -> Query:  # noqa: A002 - Firestore's own keyword
        def matches(data: dict[str, Any]) -> bool:
            value = data.get(filter.field_path)
            if filter.op_string == "==":
                return bool(value == filter.value)
            return value is not None  # "!=" None: the field is set

        return Query([Snapshot(i, d) for i, d in self.documents.items() if matches(d)])

    def document(self, doc_id: str) -> Ref:
        return Ref(Snapshot(doc_id, self.documents.get(doc_id)))


class Client:
    def __init__(self, documents: dict[str, dict[str, Any]]) -> None:
        self.clips = Clips(documents)

    def collection(self, name: str) -> Clips:
        assert name == "clips"
        return self.clips


class Log:
    def __init__(self) -> None:
        self.warnings: list[tuple[str, dict[str, Any]]] = []

    def warning(self, event: str, **values: Any) -> None:
        self.warnings.append((event, values))

    def info(self, *_a: Any, **_k: Any) -> None:
        pass


def recorded(monkeypatch: pytest.MonkeyPatch) -> Log:
    log = Log()
    monkeypatch.setattr(store_module, "log", log)
    return log


def test_settled_reads_past_a_clip_it_cannot_read_and_names_it_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documents = {
        "old-stick": legacy("old-stick", review=ReviewState.REJECTED),
        "turned-down": document("turned-down", review=ReviewState.REJECTED),
        "passed-over": document("passed-over", superseded_at=NOW - timedelta(days=9)),
        "pending": document("pending"),
    }
    log = recorded(monkeypatch)
    store = ClipStore(Client(documents), Settings(use_emulators=True))  # type: ignore[arg-type]

    assert sorted(c.id for c in store.settled()) == ["passed-over", "turned-down"]
    assert sorted(c.id for c in store.settled()) == ["passed-over", "turned-down"]
    unreadable = [v for e, v in log.warnings if e == "store.unreadable_clip"]
    assert [v["clip"] for v in unreadable] == ["old-stick"]  # once, not once a pass
    assert "compose.cast" in unreadable[0]["errors"]


def test_an_unreadable_newest_version_keeps_the_older_one_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skipping errs towards keeping: v1 looks newest, and the newest is never collected."""
    video = tmp_path / "v1.mp4"
    video.write_bytes(b"x")
    documents = {
        "v1": document(
            "v1",
            review=ReviewState.REJECTED,
            lineage_id="L",
            version=1,
            local_path=str(video),
        ),
        "v2": legacy("v2", review=ReviewState.REJECTED, lineage_id="L", version=2),
    }
    recorded(monkeypatch)
    store = ClipStore(Client(documents), Settings(use_emulators=True))  # type: ignore[arg-type]
    forgotten: list[str] = []

    report = tidy_reviewed_clips(
        store.lineage_peers(store.settled()),
        trash=Trash(tmp_path / "bin"),
        delete_record=forgotten.append,
        now=NOW,
    )
    assert forgotten == [] and report.rejected == 0 and video.is_file()


def test_a_readable_old_version_is_still_collected_beside_an_unreadable_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "v1.mp4"
    video.write_bytes(b"x")
    documents = {
        "v1": document(
            "v1", superseded_at=NOW - timedelta(days=9), lineage_id="L", local_path=str(video)
        ),
        "v2": document("v2", review=ReviewState.APPROVED, lineage_id="L", version=2),
        "old-stick": legacy("old-stick", review=ReviewState.REJECTED),
    }
    recorded(monkeypatch)
    store = ClipStore(Client(documents), Settings(use_emulators=True))  # type: ignore[arg-type]
    forgotten: list[str] = []

    report = tidy_reviewed_clips(
        store.lineage_peers(store.settled()),
        trash=Trash(tmp_path / "bin"),
        delete_record=forgotten.append,
        now=NOW,
    )
    assert forgotten == ["v1"] and report.superseded == 1 and not video.exists()


def test_a_root_written_before_lineages_is_skipped_too_when_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documents = {"old-stick": legacy("old-stick", review=ReviewState.REJECTED)}
    recorded(monkeypatch)
    store = ClipStore(Client(documents), Settings(use_emulators=True))  # type: ignore[arg-type]
    rejected = Clip(
        id="old-stick",
        uid="u",
        candidate_id="c",
        location=ClipLocation.LOCAL,
        local_path="nowhere.mp4",
        review=ReviewState.REJECTED,
        created_at=NOW,
    )
    assert store.lineage_peers([rejected]) == []
