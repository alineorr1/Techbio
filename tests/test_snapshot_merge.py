"""Weekly snapshot export upserts by asset id and refuses a >5% shrink."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.db import dump_json
from src.serve import export


def test_upsert_newer_wins_and_drops_nothing() -> None:
    existing = [
        {"nct_id": "NCT00000001", "brief_title": "kept", "score": {"score": 10}},
        {"nct_id": "NCT00000002", "brief_title": "old", "score": {"score": 20}},
        {"programme_id": "p_only", "brief_title": "eu", "score": {"score": 3}},
    ]
    incoming = [
        {"nct_id": "NCT00000002", "brief_title": "newer", "score": {"score": 21}},
        {"nct_id": "NCT07874646", "brief_title": "added", "score": {"score": 8}},
    ]
    merged = export.merge_snapshot_assets(existing, incoming)
    by_id = {export._asset_key(a): a for a in merged}
    assert [export._asset_key(a) for a in merged] == [
        "NCT00000001",
        "NCT00000002",
        "p_only",
        "NCT07874646",
    ]
    assert by_id["NCT00000001"]["brief_title"] == "kept"
    assert by_id["NCT00000002"]["brief_title"] == "newer"
    assert by_id["p_only"]["brief_title"] == "eu"
    assert by_id["NCT07874646"]["brief_title"] == "added"
    assert export.merge_snapshot_assets(existing, []) == existing


def test_shrink_guard_allows_five_percent_and_rejects_more() -> None:
    export.assert_snapshot_not_shrunk(100, 95)
    export.assert_snapshot_not_shrunk(100, 100)
    export.assert_snapshot_not_shrunk(100, 120)
    export.assert_snapshot_not_shrunk(0, 0)
    export.assert_snapshot_not_shrunk(578, 550)
    with pytest.raises(export.SnapshotShrinkError):
        export.assert_snapshot_not_shrunk(100, 94)
    with pytest.raises(export.SnapshotShrinkError):
        export.assert_snapshot_not_shrunk(578, 33)


class _FakeConn:
    def execute(self, *args, **kwargs):
        return None

    def commit(self) -> None:
        return None

    def close(self) -> None:
        return None


def _patch_export_io(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, incoming: list[dict]) -> None:
    monkeypatch.setattr(export, "_assets_from_scores", lambda: (incoming, 0, 0))
    monkeypatch.setattr(export, "SNAPSHOT_DIR", tmp_path / "snapshots")
    monkeypatch.setattr(export, "CHANGE_REPORT_DIR", tmp_path / "reports")
    monkeypatch.setattr(export, "connect", lambda: _FakeConn())


def test_export_upserts_into_existing_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dashboard = tmp_path / "snapshot.json"
    dump_json(
        dashboard,
        {
            "snapshot_id": "base",
            "assets": [
                {"nct_id": "NCT00000001", "brief_title": "kept", "score": {"score": 10}},
                {"nct_id": "NCT00000002", "brief_title": "old", "score": {"score": 40}},
            ],
        },
    )
    _patch_export_io(
        monkeypatch,
        tmp_path,
        [
            {"nct_id": "NCT00000002", "brief_title": "newer", "score": {"score": 50}},
            {"nct_id": "NCT07874646", "brief_title": "added", "score": {"score": 1}},
        ],
    )
    export.export_snapshot(dest=tmp_path / "snapshots" / "out.json", dashboard_path=dashboard)
    written = json.loads(dashboard.read_text())
    assert [a["nct_id"] for a in written["assets"]] == [
        "NCT00000002",
        "NCT00000001",
        "NCT07874646",
    ]
    assert written["assets"][0]["brief_title"] == "newer"
    assert written["assets"][1]["brief_title"] == "kept"
    assert written["counts"]["n_assets"] == 3
    assert written["counts"]["n_assets"] >= 2


def test_export_shrink_guard_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dashboard = tmp_path / "snapshot.json"
    assets = [{"nct_id": f"NCT{i:08d}", "score": {"score": 1}} for i in range(20)]
    dump_json(dashboard, {"snapshot_id": "full", "assets": assets})
    original = dashboard.read_text()
    _patch_export_io(
        monkeypatch,
        tmp_path,
        [{"nct_id": "NCT99999999", "score": {"score": 9}}],
    )
    # Simulate a regression that replaces the corpus with only this run's assets.
    monkeypatch.setattr(export, "merge_snapshot_assets", lambda existing, incoming: list(incoming))
    writes: list[Path] = []
    monkeypatch.setattr(export, "dump_json", lambda path, payload: writes.append(Path(path)))
    with pytest.raises(export.SnapshotShrinkError):
        export.export_snapshot(dest=tmp_path / "out.json", dashboard_path=dashboard)
    assert writes == []
    assert dashboard.read_text() == original
