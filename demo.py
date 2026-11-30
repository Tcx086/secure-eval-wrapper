"""Offline synthetic trade ingestion, immutable landing and verified replay."""
import argparse
import json
from pathlib import Path

from backtest.discovery.data import (
    ObservationEnvelope, TradePayload, SourceProvenance, LandingBatch,
    LandingCatalog, ParquetLandingLayer, freeze_dataset_snapshot, verify_dataset_snapshot,
)
from backtest.discovery.data.snapshot import verify_landed_file


def run(output):
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    facts = []
    for i in range(20):
        at = f"2026-01-01T00:00:{i:02d}Z"
        facts.append(ObservationEnvelope(
            schema_version=1, observation_kind="TRADE", venue="FIXTURE",
            market_type="PERPETUAL", symbol="BTC/USDT", instrument_id="BTC-USDT-SWAP",
            source_channel="synthetic-demo", source_event_key=f"demo-{i}",
            source_sequence=i, source_ordinal=i, exchange_event_time=at,
            received_time=at, available_time=at, timing_provenance="SYNTHETIC_TEST",
            latency_sensitive_eligible=True, availability_rule="synthetic immediate availability",
            payload=TradePayload(price=100 + i / 10, size=1, aggressor_side="BUY" if i % 2 else "SELL", trade_id=f"demo-{i}"),
        ))
    catalog = LandingCatalog(root / "catalog.duckdb")
    layer = ParquetLandingLayer(root / "landing", catalog)
    batch = LandingBatch(facts, SourceProvenance("SYNTHETIC_TEST", "offline-demo", "1", "synthetic-only"), "2026-01-01T00:01:00Z")
    landed = layer.land(batch, landed_at_utc="2026-01-01T00:01:00Z")
    repeated = layer.land(batch, landed_at_utc="2026-01-01T00:01:00Z")
    assert [f.file_id for f in repeated.files] == [f.file_id for f in landed.files]
    snapshot = freeze_dataset_snapshot(catalog, landing_root=layer.root, dataset_name="synthetic-demo", file_ids=[f.file_id for f in landed.files], cataloged_at_utc="2026-01-01T00:02:00Z", created_at_utc="2026-01-01T00:02:00Z")
    verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=layer.root)
    replay = sorted((fact for file in landed.files for fact in verify_landed_file(file, landing_root=layer.root)), key=lambda fact: fact.available_time)
    assert [f.observation_id for f in replay] == [f.observation_id for f in facts]
    cutoff = facts[9].available_time
    visible = [f for f in replay if f.available_time <= cutoff]
    assert len(visible) == 10
    report = dict(classification="SYNTHETIC_ONLY", rows=len(replay), files=len(landed.files), idempotent_retry=True, snapshot_verified=True, visible_at_cutoff=len(visible), snapshot_id=snapshot.dataset_snapshot_id)
    (root / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, help="New directory for synthetic artifacts; existing directories are rejected")
    print(json.dumps(run(parser.parse_args().output), indent=2))
