from __future__ import annotations

import json
from itertools import groupby
from pathlib import Path
from typing import Any

from backtest import ENGINE_VERSION
from backtest.engine.artifacts import ArtifactStore, atomic_json, canonical_digest, file_sha256, utc_now
from backtest.engine.contracts import Decision, Intent, MarketFrame, stable_id
from backtest.engine.registry import LoadedStrategy
from backtest.engine.research_index import index_run
from backtest.execution.simulator import ArrivedOrder, ExecutionAssumptions, ExecutionSimulator
from backtest.metrics.standard import standardized_metrics
from backtest.portfolio.ledger import Ledger, Position


PACKAGE_ROOT = Path(__file__).resolve().parents[1]


class BacktestEngine:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        assumptions = config["execution"]
        self.execution = ExecutionSimulator(
            ExecutionAssumptions(
                fee_bps=float(assumptions["fee_bps"]),
                slippage_bps=float(assumptions["slippage_bps"]),
            )
        )
        self.initial_equity = float(config["portfolio"]["initial_equity"])
        self.notional_per_trade = float(config["portfolio"]["notional_per_trade"])
        self.strategy_scales = {
            str(key): float(value)
            for key, value in config["portfolio"].get("strategy_notional_scale", {}).items()
        }
        self.symbol_scales = {
            str(strategy_id): {str(symbol): float(scale) for symbol, scale in symbols.items()}
            for strategy_id, symbols in config["portfolio"].get("symbol_notional_scale", {}).items()
        }

    def run(
        self,
        *,
        strategies: list[LoadedStrategy],
        frames: list[MarketFrame],
        dataset_identities: list[dict[str, Any]],
        artifact_store: ArtifactStore | None = None,
        run_type: str = "backtest",
        validation_standard_version: str = "1.0",
        test_status: dict[str, dict[str, Any]] | None = None,
        verdict: str = "RESEARCH_ONLY",
        index_database: Path | None = None,
        candidate_binding: dict[str, Any] | None = None,
    ) -> tuple[Path, dict[str, Any]]:
        if not strategies:
            raise ValueError("at least one strategy is required")
        if test_status is None:
            raise ValueError("test_status must explicitly represent the validation standard")
        # Detached before strategy callbacks; verification belongs to the candidate bridge.
        if candidate_binding is not None:
            candidate_binding = json.loads(json.dumps(candidate_binding, allow_nan=False))
        strategy_ids = [loaded.strategy_id for loaded in strategies]
        strategy_intervals = {
            loaded.strategy_id: self._manifest_intervals(loaded.manifest)
            for loaded in strategies
        }
        strategy_symbols = {
            loaded.strategy_id: set(map(str, loaded.manifest["symbols"]))
            for loaded in strategies
        }
        context = {
            "engine_version": ENGINE_VERSION,
            "dataset_ids": [identity["dataset_id"] for identity in dataset_identities],
        }
        for loaded in strategies:
            loaded.instance.reset(context)

        ledger = Ledger(self.initial_equity)
        decisions: list[dict[str, Any]] = []
        last_frame_by_strategy_symbol: dict[tuple[str, str], MarketFrame] = {}

        for event_time, grouped in groupby(frames, key=lambda item: item.event_time):
            event_frames = list(grouped)
            visible_identities = {frame.identity for frame in event_frames}
            for frame in event_frames:
                active_for_frame = [
                    loaded.strategy_id
                    for loaded in strategies
                    if (
                        frame.symbol in strategy_symbols[loaded.strategy_id]
                        and frame.interval in strategy_intervals[loaded.strategy_id]
                    )
                ]
                ledger.mark(active_for_frame, frame.symbol, frame.close)
                for loaded in strategies:
                    if (
                        frame.symbol in strategy_symbols[loaded.strategy_id]
                        and frame.interval in strategy_intervals[loaded.strategy_id]
                    ):
                        last_frame_by_strategy_symbol[(loaded.strategy_id, frame.symbol)] = frame
            for frame in event_frames:
                for loaded in strategies:
                    view = ledger.view(loaded.strategy_id, frame.symbol)
                    emitted = tuple(loaded.instance.on_frame(frame, view))
                    for decision in emitted:
                        self._validate_decision(
                            decision, frame, loaded, visible_identities=visible_identities
                        )
                        decisions.append(decision.to_record())
                        self._execute(decision, loaded, ledger)
            active_strategy_ids = [
                loaded.strategy_id
                for loaded in strategies
                if any(
                    frame.symbol in strategy_symbols[loaded.strategy_id]
                    and frame.interval in strategy_intervals[loaded.strategy_id]
                    for frame in event_frames
                )
            ]
            ledger.record_equity(event_time, active_strategy_ids)

        if bool(self.config["run"].get("final_liquidation", True)):
            for key, position in sorted(list(ledger.positions.items())):
                frame = last_frame_by_strategy_symbol[(position.strategy_id, position.symbol)]
                loaded = next(item for item in strategies if item.strategy_id == position.strategy_id)
                decision = Decision(
                    strategy_id=position.strategy_id,
                    strategy_version=loaded.strategy_version,
                    event_time=frame.event_time,
                    symbol=position.symbol,
                    market_type=frame.market_type,
                    intent=Intent.EXIT,
                    reference_price=frame.close,
                    source_frame_identity=frame.identity,
                    input_maximum_time=frame.event_time,
                    reason="engine_final_liquidation",
                )
                decisions.append(decision.to_record())
                self._execute(decision, loaded, ledger)
            if frames:
                ledger.record_equity(frames[-1].event_time, strategy_ids)

        metrics: dict[str, Any] = {}
        for scope in ["combined", *strategy_ids]:
            scope_decisions = decisions if scope == "combined" else [
                row for row in decisions if row["strategy_id"] == scope
            ]
            scope_trades = ledger.trades if scope == "combined" else [
                row for row in ledger.trades if row["strategy_id"] == scope
            ]
            scope_fills = ledger.fills if scope == "combined" else [
                row for row in ledger.fills if row["strategy_id"] == scope
            ]
            scope_equity = [row for row in ledger.equity if row["strategy_id"] == scope]
            metrics[scope] = standardized_metrics(
                initial_equity=self.initial_equity,
                trades=scope_trades,
                fills=scope_fills,
                equity=scope_equity,
                signals=len(scope_decisions),
                accepted_signals=len(
                    {row["decision_id"] for row in scope_fills if row.get("decision_id")}
                ),
            )

        descriptions = [dict(loaded.instance.describe()) for loaded in strategies]
        config_digest = canonical_digest(self.config)
        source_hashes = {
            path: digest
            for loaded in strategies
            for path, digest in loaded.source_hashes.items()
        }
        parameter_hash = canonical_digest(
            {loaded.strategy_id: loaded.params for loaded in strategies}
        )
        evidence = self.config.get("dataset_evidence", {})
        dataset_records: list[dict[str, Any]] = []
        for identity in dataset_identities:
            dataset = dict(identity)
            status = evidence.get(str(identity["dataset_id"]))
            if status is None:
                raise ValueError(
                    f"dataset evidence status is required: {identity['dataset_id']}"
                )
            dataset["evidence_status"] = str(status)
            dataset_records.append(dataset)

        framework_files = [PACKAGE_ROOT / "run.py"]
        for directory in ("engine", "execution", "portfolio", "metrics", "validation"):
            framework_files.extend(sorted((PACKAGE_ROOT / directory).glob("*.py")))
        framework_hashes = {
            str(Path("backtest") / path.relative_to(PACKAGE_ROOT)).replace("\\", "/"): file_sha256(path)
            for path in framework_files
            if path.is_file()
        }
        engine_hash = canonical_digest(framework_hashes)
        if len(strategies) == 1:
            strategy_id = strategies[0].strategy_id
            strategy_version = strategies[0].strategy_version
        else:
            strategy_id = "combined"
            strategy_version = f"multi-{canonical_digest(descriptions)[:24]}"
        execution = {
            "fee_bps": self.execution.assumptions.fee_bps,
            "slippage_bps": self.execution.assumptions.slippage_bps,
            "fill_model": "decision reference price with deterministic adverse slippage",
            "timing": "decision is executable no earlier than its causal event_time",
            "intrabar_order": "strategy-declared conservative semantics; no hidden OHLC order",
        }
        run_identity = {
            "run_type": run_type,
            "engine_hash": engine_hash,
            "strategy_source_hashes": source_hashes,
            "parameter_hash": parameter_hash,
            "config_hash": config_digest,
            "datasets": [
                [identity["dataset_id"], identity["digest"]] for identity in dataset_records
            ],
            "execution": execution,
            "validation_standard_version": validation_standard_version,
        }
        if candidate_binding is not None:
            run_identity["candidate"] = candidate_binding["provenance"]
        store = artifact_store or ArtifactStore()
        run_id = store.derive_run_id(run_type, run_identity)
        requested = sorted(test_status)
        completed = sorted(
            name for name, value in test_status.items() if value["status"] in {"PASS", "FAIL"}
        )
        not_applicable = sorted(
            name for name, value in test_status.items() if value["status"] == "NOT_APPLICABLE"
        )
        not_run = sorted(
            name for name, value in test_status.items() if value["status"] == "NOT_RUN"
        )
        starts = [str(item["start"]) for item in dataset_records]
        ends = [str(item["end"]) for item in dataset_records]
        manifest = {
            "schema_version": 1,
            "run_id": run_id,
            "created_at": utc_now(),
            "run_type": run_type,
            "strategy": {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
            },
            "strategy_source_hashes": source_hashes,
            "parameter_hash": parameter_hash,
            "config_hash": config_digest,
            "datasets": dataset_records,
            "dataset_ids": [item["dataset_id"] for item in dataset_records],
            "dataset_digests": {
                item["dataset_id"]: item["digest"] for item in dataset_records
            },
            "symbols": sorted({str(item["symbol"]) for item in dataset_records}),
            "date_range": {
                "start": min(starts) if starts else None,
                "end": max(ends) if ends else None,
            },
            "engine": {
                "version": ENGINE_VERSION,
                "hash": engine_hash,
                "source_hashes": framework_hashes,
            },
            "execution_assumptions": execution,
            "fee_assumptions": {"fee_bps": self.execution.assumptions.fee_bps},
            "slippage_assumptions": {
                "slippage_bps": self.execution.assumptions.slippage_bps,
                "direction": "deterministic adverse",
            },
            "validation_standard_version": validation_standard_version,
            "tests_requested": requested,
            "tests_completed": completed,
            "tests_not_applicable": not_applicable,
            "tests_not_run": not_run,
            "final_run_status": "IN_PROGRESS",
            "engine_version": ENGINE_VERSION,
            "config_digest": config_digest,
            "strategies": descriptions,
            "execution": {
                "fee_bps": self.execution.assumptions.fee_bps,
                "slippage_bps": self.execution.assumptions.slippage_bps,
                "fill_model": execution["fill_model"],
            },
            "portfolio": self.config["portfolio"],
            "causal_boundary": (
                "a frame is visible only at event_time; each decision input_maximum_time "
                "must be no later than event_time"
            ),
        }
        if candidate_binding is not None:
            manifest["candidate"] = {
                **candidate_binding["provenance"],
                "record_reference": "inputs/candidate.json",
            }
        location = store.begin_run(manifest)
        run_dir = location.path
        if candidate_binding is not None:
            record_path = run_dir / "inputs" / "candidate.json"
            atomic_json(record_path, candidate_binding["record"])
            manifest["candidate"]["record_sha256"] = file_sha256(record_path)
        atomic_json(run_dir / "inputs" / "run-identity.json", run_identity)
        store.write_backtest_tables(
            run_dir,
            decisions=decisions,
            fills=ledger.fills,
            trades=ledger.trades,
            equity=ledger.equity,
        )
        status_lines = [
            f"- `{name}`: **{value['status']}**" for name, value in sorted(test_status.items())
        ]
        report = "\n".join(
            [
                f"# Final report: {run_id}",
                "",
                f"- Strategy: `{strategy_id}` / `{strategy_version}`",
                f"- Run type: `{run_type}`",
                f"- Verdict: **{verdict}**",
                "- This report interprets no performance beyond the recorded test gates.",
                "",
                "## Test status",
                "",
                *status_lines,
            ]
        )
        store.finalize_run(
            run_dir,
            manifest=manifest,
            test_status=test_status,
            metrics=metrics,
            verdict=verdict,
            report=report,
        )
        if index_database is not None:
            indexed_manifest = json.loads(
                (run_dir / "manifest.json").read_text(encoding="utf-8")
            )
            index_run(
                database_path=index_database,
                run_id=run_id,
                manifest=indexed_manifest,
                params_by_strategy={loaded.strategy_id: loaded.params for loaded in strategies},
                trades=ledger.trades,
                fills=ledger.fills,
                metrics=metrics,
                run_dir=run_dir,
            )
        return run_dir, metrics

    @staticmethod
    def _manifest_intervals(manifest: dict[str, Any]) -> set[str]:
        intervals = {str(manifest["primary_interval"]).lower()}
        for key in ("confirmation_interval", "supporting_exit_interval"):
            value = manifest.get(key)
            if value:
                intervals.add(str(value).lower().split()[0])
        for value in manifest.get("supporting_intervals", []) or []:
            intervals.add(str(value).lower().split()[0])
        return intervals

    @staticmethod
    def _validate_decision(
        decision: Decision,
        frame: MarketFrame,
        loaded: LoadedStrategy,
        *,
        visible_identities: set[str] | None = None,
    ) -> None:
        if decision.strategy_id != loaded.strategy_id or decision.strategy_version != loaded.strategy_version:
            raise ValueError("strategy emitted a mismatched identity")
        if decision.event_time != frame.event_time:
            raise ValueError("decision event time must equal the source frame event time")
        allowed = visible_identities or {frame.identity}
        if decision.source_frame_identity not in allowed:
            raise ValueError("decision source frame is not visible at this event time")
        if decision.market_type != frame.market_type:
            raise ValueError("decision market identity mismatch")

    def execute_arrival(self, order: ArrivedOrder, ledger: Ledger) -> None:
        """Reuse candle accounting after a separate scheduler resolves arrival price."""
        if not isinstance(order, ArrivedOrder):
            raise TypeError("execute_arrival requires a validated ArrivedOrder")
        self._execute(order, None, ledger)

    def _execute(self, decision: Decision | ArrivedOrder, loaded: LoadedStrategy | None, ledger: Ledger) -> None:
        key = (decision.strategy_id, decision.symbol)
        position = ledger.positions.get(key)
        target_side = {
            Intent.ENTER_LONG: 1,
            Intent.ENTER_SHORT: -1,
            Intent.REVERSE_LONG: 1,
            Intent.REVERSE_SHORT: -1,
        }.get(decision.intent)

        if decision.intent in {Intent.EXIT, Intent.REDUCE}:
            if position is not None:
                fraction = decision.quantity_fraction if decision.intent == Intent.REDUCE else 1.0
                self._close(decision, loaded, ledger, position, fraction)
            return

        if target_side is None:
            return
        if position is not None and position.side == target_side:
            return
        if position is not None:
            self._close(decision, loaded, ledger, position, 1.0)
        self._open(decision, loaded, ledger, target_side)

    def _open(
        self, decision: Decision | ArrivedOrder, loaded: LoadedStrategy | None, ledger: Ledger, target_side: int
    ) -> None:
        scale = (
            self.strategy_scales.get(decision.strategy_id, 1.0)
            * self.symbol_scales.get(decision.strategy_id, {}).get(decision.symbol, 1.0)
            * decision.notional_scale
        )
        desired_notional = self.notional_per_trade * scale
        quantity = desired_notional / decision.reference_price
        fill = self.execution.fill(
            order_side=target_side, quantity=quantity, reference_price=decision.reference_price
        )
        fill_id = stable_id("fill", {"decision_id": decision.decision_id, "effect": "open"})
        record = {
            "fill_id": fill_id,
            "decision_id": decision.decision_id,
            "event_time": decision.event_time,
            "strategy_id": decision.strategy_id,
            "strategy_version": decision.strategy_version,
            "symbol": decision.symbol,
            "order_side": "buy" if target_side > 0 else "sell",
            "position_effect": "open",
            "quantity": fill.quantity,
            "reference_price": float(decision.reference_price),
            "price": fill.price,
            "notional": fill.notional,
            "fee": fill.fee,
            "slippage": abs(fill.price - float(decision.reference_price)) * fill.quantity,
            "slippage_bps": self.execution.assumptions.slippage_bps,
        }
        ledger.fills.append(record)
        ledger.turnover_notional += fill.notional
        ledger.cash_pnl -= fill.fee
        ledger.cash_pnl_by_strategy[decision.strategy_id] -= fill.fee
        ledger.positions[(decision.strategy_id, decision.symbol)] = Position(
            strategy_id=decision.strategy_id,
            symbol=decision.symbol,
            side=target_side,
            quantity=fill.quantity,
            initial_quantity=fill.quantity,
            average_entry_price=fill.price,
            entry_time=decision.event_time,
            entry_decision_id=decision.decision_id,
            entry_fee_remaining=fill.fee,
        )

    def _close(
        self,
        decision: Decision | ArrivedOrder,
        loaded: LoadedStrategy | None,
        ledger: Ledger,
        position: Position,
        fraction: float,
    ) -> None:
        quantity = min(position.quantity, position.quantity * float(fraction))
        if quantity <= 0:
            return
        fill = self.execution.fill(
            order_side=-position.side, quantity=quantity, reference_price=decision.reference_price
        )
        effect = "close" if quantity >= position.quantity - 1e-12 else "reduce"
        fill_id = stable_id(
            "fill", {"decision_id": decision.decision_id, "effect": effect, "quantity": quantity}
        )
        ledger.fills.append(
            {
                "fill_id": fill_id,
                "decision_id": decision.decision_id,
                "event_time": decision.event_time,
                "strategy_id": decision.strategy_id,
                "strategy_version": decision.strategy_version,
                "symbol": decision.symbol,
                "order_side": "sell" if position.side > 0 else "buy",
                "position_effect": effect,
                "quantity": fill.quantity,
                "reference_price": float(decision.reference_price),
                "price": fill.price,
                "notional": fill.notional,
                "fee": fill.fee,
                "slippage": abs(fill.price - float(decision.reference_price)) * fill.quantity,
                "slippage_bps": self.execution.assumptions.slippage_bps,
            }
        )
        ledger.turnover_notional += fill.notional
        ratio = quantity / position.quantity
        allocated_entry_fee = position.entry_fee_remaining * ratio
        gross_pnl = position.side * (fill.price - position.average_entry_price) * quantity
        net_pnl = gross_pnl - allocated_entry_fee - fill.fee
        ledger.cash_pnl += gross_pnl - fill.fee
        ledger.cash_pnl_by_strategy[decision.strategy_id] += gross_pnl - fill.fee
        trade_id = stable_id(
            "trade",
            {
                "entry_decision_id": position.entry_decision_id,
                "exit_decision_id": decision.decision_id,
                "quantity": quantity,
            },
        )
        ledger.trades.append(
            {
                "trade_id": trade_id,
                "strategy_id": decision.strategy_id,
                "strategy_version": decision.strategy_version,
                "symbol": decision.symbol,
                "side": "long" if position.side > 0 else "short",
                "entry_time": position.entry_time,
                "exit_time": decision.event_time,
                "entry_price": position.average_entry_price,
                "exit_price": fill.price,
                "quantity": quantity,
                "gross_pnl": gross_pnl,
                "fees": allocated_entry_fee + fill.fee,
                "net_pnl": net_pnl,
                "exit_reason": decision.reason,
                "entry_decision_id": position.entry_decision_id,
                "exit_decision_id": decision.decision_id,
            }
        )
        position.quantity -= quantity
        position.entry_fee_remaining -= allocated_entry_fee
        if position.quantity <= 1e-12:
            del ledger.positions[(position.strategy_id, position.symbol)]
