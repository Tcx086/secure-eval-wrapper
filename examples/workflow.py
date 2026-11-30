"""Data -> validation -> replay -> strategies -> metrics -> dashboard, offline.

Run: python -m examples.workflow --output ../offline-workflow
"""
import argparse
import json
import math
from pathlib import Path

from backtest.discovery.data import (LandingBatch, LandingCatalog, ParquetLandingLayer,
    SourceProvenance, TradePayload, freeze_dataset_snapshot, verify_dataset_snapshot)
from backtest.discovery.data.snapshot import verify_landed_file
from backtest.engine.artifacts import ArtifactStore, file_sha256
from backtest.engine.contracts import Intent
from backtest.replay.contracts import EventDecision, SimulationEvent
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from backtest.replay.example import at, observation
from backtest.replay.sources import EventReplaySource


class EducationalStrategy:
    def __init__(self, kind):
        self.kind = kind

    def describe(self):
        return dict(strategy_id=self.kind, strategy_version='1',
                    parameters=dict(window=5, labels=['SYNTHETIC_ONLY', 'EXAMPLE_ONLY', 'NON_EVIDENTIARY']))

    def reset(self, context):
        self.prices = []
        self.flow = []

    def on_cohort(self, cohort, market, portfolio):
        decisions = []
        for instrument, current in market.instruments.items():
            trade = current.values.get('TRADE')
            if not trade or trade.payload is None or trade.stale:
                continue
            # Timers and arrival cohorts must not count one observation twice.
            if not any(e.event_id in trade.event_ids for e in cohort.events):
                continue
            price = trade.payload.price
            self.prices.append(price)
            self.flow.append(trade.payload.size * (1 if trade.payload.aggressor_side == 'BUY' else -1))
            if len(self.prices) < 5:
                continue
            mean = sum(self.prices[-5:]) / 5
            signal = {'moving-average': price - mean, 'momentum': price - self.prices[-5],
                      'mean-reversion': mean - price, 'trade-imbalance': sum(self.flow[-5:])}[self.kind]
            intent = Intent.ENTER_LONG if signal > 0 else Intent.ENTER_SHORT
            decisions.append(EventDecision(self.kind, '1', cohort.simulation_time, instrument,
                intent, cohort.simulation_time, cohort.cohort_id, 'educational five-observation signal',
                tuple(sorted(trade.event_ids))))
        return tuple(decisions)


def run(output):
    root = Path(output).resolve()
    source_root = Path(__file__).resolve().parents[1]
    if root == source_root or source_root in root.parents:
        raise ValueError('Keep generated artifacts outside the source checkout')
    root.mkdir(parents=True, exist_ok=False)
    facts = [observation(i * 1000, payload=TradePayload(100 + 2 * math.sin(i / 4), 1,
             'BUY' if i % 3 else 'SELL', str(i))).fact for i in range(60)]
    catalog = LandingCatalog(root / 'catalog.duckdb')
    landing = ParquetLandingLayer(root / 'landing', catalog)
    batch = LandingBatch(facts, SourceProvenance('SYNTHETIC_TEST', 'workflow', '1', 'educational'), at(61000))
    result = landing.land(batch, landed_at_utc=at(61000))
    snapshot = freeze_dataset_snapshot(catalog, landing_root=landing.root, dataset_name='workflow',
        file_ids=[f.file_id for f in result.files], cataloged_at_utc=at(62000), created_at_utc=at(62000))
    verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=landing.root)
    replayed = sorted((SimulationEvent(f) for file in result.files
        for f in verify_landed_file(file, landing_root=landing.root)), key=lambda e:e.available_time)
    # This adapter rejects any non-synthetic provenance; it cannot upgrade real data.
    source = EventReplaySource.synthetic(replayed)
    strategies = [EducationalStrategy(k) for k in ('moving-average', 'momentum', 'mean-reversion', 'trade-imbalance')]
    run = EventBacktestEngine(ReplayConfig(at(0), at(60000), fee_bps=2, slippage_bps=1,
        notional_per_trade=100)).run(sources=[source], strategies=strategies,
        artifact_store=ArtifactStore(root / 'artifacts'))
    manifest = json.loads((run.run_path / 'manifest.json').read_text())
    entry = dict(kind='event-backtest', id=manifest['run_id'], path=run.run_path.relative_to(root).as_posix(),
        manifest_sha256=file_sha256(run.run_path / 'manifest.json'),
        metrics_sha256=file_sha256(run.run_path / 'baseline/metrics.json'))
    (root / 'dashboard-index.json').write_text(json.dumps(dict(schema_version='research-dashboard-index-v1', entries=[entry]), indent=2))
    report = dict(classification='SYNTHETIC_ONLY', snapshot_id=snapshot.dataset_snapshot_id,
        rows=len(replayed), fills=len(run.fills), strategies=list(run.accounting_audit),
        accounting=run.accounting_audit, metrics=run.metrics,
        execution='Delayed trade-price proxy; no volume, queue, impact or depth constraint',
        order_flow='Signed trade imbalance, not L2 Cont OFI', open_positions_at_end=True)
    (root / 'report.json').write_text(json.dumps(report, indent=2, allow_nan=False))
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    print(json.dumps(run(parser.parse_args().output), indent=2))
