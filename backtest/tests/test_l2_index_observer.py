import contextlib
from backtest.discovery.data import l2_index_observer as observer
from backtest.discovery.data.active_part_index import ActivePartIndex, notify
from backtest.discovery.data.l2_persistence import _compaction_lock
from backtest.tests.test_active_part_index import land


def test_observer_incremental_noop_busy_and_failure(tmp_path, monkeypatch):
    root = tmp_path / "dataset"
    initial = observer.observe(root)
    assert initial["health"] == "HEALTHY"
    assert initial["index_mode"] == "COLD_REBUILD"
    assert initial["last_incremental_update"] is None
    assert initial["active_part_count"] == 0
    land(root, 1)
    snapshot = observer.observe(root)
    assert snapshot["indexed_landing_marker_count"] == 1
    assert snapshot["active_part_count"] == 1
    assert snapshot["last_incremental_update"]
    monkeypatch.setattr(ActivePartIndex, "_enumerate", lambda _: (_ for _ in ()).throw(AssertionError("warm scan")))
    notify(root, next((root / "commits").glob("*.json")))
    assert observer.observe(root)["last_incremental_update"] == snapshot["last_incremental_update"]
    land(root, 2)
    advanced = observer.observe(root)
    assert advanced["indexed_landing_marker_count"] == 2
    assert advanced["last_incremental_update"] != snapshot["last_incremental_update"]
    land(root, 3)
    with contextlib.closing(ActivePartIndex(root)):
        pass  # Another maintenance owner consumed these hints.
    assert observer.observe(root)["last_incremental_update"] == advanced["last_incremental_update"]
    with _compaction_lock(root):
        assert observer.observe(root) == {"lifecycle": "SKIPPED_BUSY"}
    monkeypatch.setattr(observer, "ActivePartIndex", lambda *_, **__: (_ for _ in ()).throw(ValueError("broken index")))
    import pytest
    with pytest.raises(ValueError, match="broken index"):
        observer.observe(root)
    assert land(root, 4)["rows_written"] == 1
