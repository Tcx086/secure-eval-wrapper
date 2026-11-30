from __future__ import annotations

from pathlib import Path

from backtest.engine.artifacts import ArtifactStore
from backtest.engine.contracts import Decision, Intent, MarketFrame
from backtest.engine.registry import LoadedStrategy
from backtest.engine.runner import BacktestEngine
from backtest.validation.runner import initialize_ledger
from backtest.validation.standard import ValidationStandard


class SyntheticStrategy:
    def describe(self) -> dict[str, object]:
        return {
            "strategy_id": "synthetic",
            "strategy_version": "v1",
            "simulation_eligible": True,
        }

    def reset(self, run_context=None) -> None:
        self.seen = 0

    def on_frame(self, frame: MarketFrame, portfolio):
        self.seen += 1
        if self.seen == 1:
            intent = Intent.ENTER_LONG
        elif self.seen == 2:
            intent = Intent.EXIT
        else:
            return ()
        return (
            Decision(
                strategy_id="synthetic",
                strategy_version="v1",
                event_time=frame.event_time,
                symbol=frame.symbol,
                market_type=frame.market_type,
                intent=intent,
                reference_price=frame.close,
                source_frame_identity=frame.identity,
                input_maximum_time=frame.event_time,
                reason="bounded synthetic decision",
            ),
        )


def _frame(row: int, open_time: str, event_time: str, close: float) -> MarketFrame:
    return MarketFrame(
        dataset_id="synthetic-dataset",
        row_number=row,
        open_time=open_time,
        event_time=event_time,
        symbol="SYNTH-USD",
        market_type="synthetic",
        interval="1m",
        open=close,
        high=close + 1.0,
        low=close - 1.0,
        close=close,
        volume=100.0,
        source="generated-test-fixture",
        native_interval=True,
    )


def test_synthetic_baseline_produces_contained_artifact(tmp_path: Path) -> None:
    frames = [
        _frame(0, "2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z", 100.0),
        _frame(1, "2026-01-01T00:01:00Z", "2026-01-01T00:02:00Z", 102.0),
    ]
    config = {
        "run": {"final_liquidation": True},
        "execution": {
            "fee_bps": 1.0,
            "slippage_bps": 1.0,
            "intrabar_semantics": "ambiguous events use a conservative declared order",
        },
        "portfolio": {
            "initial_equity": 10_000.0,
            "notional_per_trade": 1_000.0,
            "strategy_notional_scale": {},
            "symbol_notional_scale": {},
        },
        "dataset_evidence": {"synthetic-dataset": "PREVIOUSLY_SEEN"},
        "validation": {"applicability": {}},
    }
    loaded = LoadedStrategy(
        strategy_id="synthetic",
        strategy_version="v1",
        instance=SyntheticStrategy(),
        manifest={
            "strategy_version": "v1",
            "symbols": ["SYNTH-USD"],
            "primary_interval": "1m",
        },
        params={},
        module_path=tmp_path / "strategy.py",
        manifest_path=tmp_path / "manifest.yaml",
        params_path=tmp_path / "params.yaml",
        source_hashes={"synthetic/strategy.py": "a" * 64},
    )
    identity = {
        "dataset_id": "synthetic-dataset",
        "venue": "fixture",
        "symbol": "SYNTH-USD",
        "market_type": "synthetic",
        "interval": "1m",
        "start": frames[0].open_time,
        "end": frames[-1].event_time,
        "row_count": len(frames),
        "source": "generated-test-fixture",
        "digest": "b" * 64,
        "schema_version": 1,
        "path": "generated-in-test",
        "format": "parquet",
        "native_interval": True,
    }
    standard = ValidationStandard()
    status = initialize_ledger(
        standard=standard,
        frames=frames,
        config=config,
        mode="backtest",
    ).as_dict()
    artifact_root = tmp_path / "artifacts"
    run_dir, metrics = BacktestEngine(config).run(
        strategies=[loaded],
        frames=frames,
        dataset_identities=[identity],
        artifact_store=ArtifactStore(artifact_root),
        test_status=status,
        index_database=None,
    )

    assert artifact_root.resolve() in run_dir.resolve().parents
    assert (run_dir / "manifest.json").is_file()
    assert (run_dir / "baseline" / "metrics.json").is_file()
    assert metrics["combined"]["trades"] == 1
