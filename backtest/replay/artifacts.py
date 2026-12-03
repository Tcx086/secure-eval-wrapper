"""Additive event tables inside the existing immutable ArtifactStore lifecycle."""
from backtest.engine.artifacts import atomic_json, canonical_digest, utc_now
from backtest.validation.standard import ValidationStandard
from .contracts import CHECKPOINT_POLICY, COHORT_POLICY, EXECUTION_PROFILE, REPLAY_VERSION
from backtest.execution.liquidity import STRICT_L2_PROFILE


def write_event_run(store, result, *, verified):
    identity = result.identity
    if any(not s.get("dataset_snapshot_id") or not s.get("source_digest") for s in identity["sources"]):
        raise ValueError("formal replay artifacts require frozen snapshot identities and source digests")
    config = identity["config"]
    standard = ValidationStandard()
    status = standard.new_ledger()
    if verified:
        status.record("dataset_integrity", "PASS", detail="Pinned source bytes or content-addressed synthetic facts; bounded readers and typed validation.", artifacts=["inputs/replay-sources.json"])
    status.record("explicit_data_availability", "PASS", detail="Strict aware clocks; complete availability cohorts; native receipt/latency provenance retained.", artifacts=["audit/causal-ordering.json"])
    status.record("accounting_reconciliation", "PASS", detail="Independent signed-fill inventory/cash-flow/equity reconciliation, trade gross PnL and fee allocation checks; shared metric implementation.", artifacts=["correctness/accounting-reconciliation.json", "baseline/fills.parquet", "baseline/trades.parquet", "baseline/equity.parquet"])
    # Runtime invariants are evidence, not proof of arbitrary strategy Python.
    # Adversarial software tests do not automatically certify a research run.
    statuses = status.as_dict()
    verdict = status.verdict()
    strategies = identity["strategies"]
    strategy = {"strategy_id": strategies[0]["strategy_id"] if len(strategies) == 1 else "combined",
                "strategy_version": strategies[0]["strategy_version"] if len(strategies) == 1 else "event-v1"}
    datasets = [{"dataset_id": s["source_id"], "digest": s["source_digest"],
                 "dataset_snapshot_id": s.get("dataset_snapshot_id"), "evidence_status": "PREVIOUSLY_SEEN"}
                for s in identity["sources"]]
    execution = {"profile": EXECUTION_PROFILE, "fidelity": "L0_ARITHMETIC_WITH_SYNTHETIC_ARRIVAL",
                 "fee_bps": config["fee_bps"], "slippage_bps": config["slippage_bps"],
                 "delay_microseconds": config["delay_microseconds"], "final_liquidation": False,
                 "price_policy": "fresh healthy unambiguous latest trade at arrival; otherwise reject",
                 "mark_policy": "last usable trade; staleness remains explicit in state"}
    if identity["execution_profile"] == STRICT_L2_PROFILE:
        execution.update(profile=STRICT_L2_PROFILE, fidelity="CONSERVATIVE_NATIVE_L2_IOC",
                         economics_complete=False, cost_scope="EXECUTION_FEES_ONLY",
                         quantity_policy="explicit native units and linear base multiplier",
                         price_policy="trusted visible depth with one shared consumed-capacity overlay",
                         mark_policy="fresh trusted midpoint; absent/stale marks unavailable",
                         capital_policy="shared unlevered gross-exposure cap; not margin/custody solvency",
                         unsupported=["CANDLES", "RESTING_QUEUE", "GTC", "STOPS", "IMPACT", "COMPLETE_INSTRUMENT_ECONOMICS"])
    source_hashes = {s["strategy_id"]: s["source_hashes"] for s in strategies}
    manifest = {
        "schema_version": 1, "run_id": store.derive_run_id("event-backtest", identity),
        "created_at": utc_now(), "run_type": "event-backtest", "strategy": strategy,
        "strategy_source_hashes": source_hashes,
        "parameter_hash": canonical_digest([s["parameters"] for s in strategies]),
        "config_hash": canonical_digest(config), "datasets": datasets,
        "dataset_ids": [d["dataset_id"] for d in datasets],
        "dataset_digests": {d["dataset_id"]: d["digest"] for d in datasets},
        "symbols": sorted({d["instrument"]["symbol"] for d in result.decisions}),
        "date_range": {"start": config["start_time"], "end": identity["stop_after"]},
        "engine": {"version": REPLAY_VERSION, "hash": identity["code_hash"], "source_hashes": identity["code_hashes"]},
        "execution_assumptions": execution, "fee_assumptions": {"fee_bps": config["fee_bps"]},
        "slippage_assumptions": {"slippage_bps": config["slippage_bps"]},
        "validation_standard_version": standard.version,
        "tests_requested": sorted(statuses),
        "tests_completed": sorted(k for k, v in statuses.items() if v["status"] in {"PASS", "FAIL"}),
        "tests_not_applicable": sorted(k for k, v in statuses.items() if v["status"] == "NOT_APPLICABLE"),
        "tests_not_run": sorted(k for k, v in statuses.items() if v["status"] == "NOT_RUN"),
        "final_run_status": "IN_PROGRESS", "checkpoint_id": identity["checkpoint_id"],
        "labels": ["SYNTHETIC_EXECUTION_ONLY", "EXAMPLE_ONLY", "NON_EVIDENTIARY"] +
            (["SYNTHETIC_ONLY"] if all(s["kind"] == "SYNTHETIC_ONLY" or s.get("timing_provenance") == "SYNTHETIC_TEST" for s in identity["sources"]) else []),
        "instrument_accounting": "baseline symbol columns contain full instrument identity; see inputs/instruments.json",
    }
    location = store.begin_run(manifest)
    path = location.path
    atomic_json(path / "inputs" / "run-identity.json", identity)
    atomic_json(path / "inputs" / "replay-sources.json", identity["sources"])
    atomic_json(path / "inputs" / "replay-contract.json", {
        "version": REPLAY_VERSION, "cohort_policy": COHORT_POLICY, "execution": execution,
        "checkpoint_policy": CHECKPOINT_POLICY, "timers": identity["timers"],
        "strategy_checkpoint": "reset and bounded replay from anchor; no pickle or arbitrary state restoration"})
    from .contracts import Instrument
    instruments = {Instrument(**d["instrument"]).identity: d["instrument"] for d in result.decisions}
    atomic_json(path / "inputs" / "instruments.json", instruments)
    atomic_json(path / "audit" / "causal-ordering.json", result.causal_audit)
    atomic_json(path / "audit" / "replay-quality.json", result.quality_audit)
    if "liquidity" in result.quality_audit:
        atomic_json(path / "audit" / "liquidity.json", result.quality_audit["liquidity"])
    atomic_json(path / "correctness" / "accounting-reconciliation.json", result.accounting_audit)
    atomic_json(path / "events" / "decision-events.json", result.decisions)
    atomic_json(path / "events" / "execution-arrivals.json", result.arrivals)
    atomic_json(path / "checkpoints" / "boundary.json", result.checkpoint.to_record())
    # Candle decisions stay empty; event provenance is never forged into a frame ID.
    store.write_backtest_tables(path, decisions=[], fills=result.fills, trades=result.trades, equity=result.equity)
    store.finalize_run(path, manifest=manifest, test_status=statuses, metrics=result.metrics, verdict=verdict,
        report="Event replay completed. EXAMPLE_ONLY / NON_EVIDENTIARY. Execution is synthetic. "
               "Required research gates remain NOT_RUN unless this run supplied their evidence; "
               "the validation verdict is therefore INVALID, independently of software test results.")
    return path
