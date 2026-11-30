"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY execution and rejection matrix."""
from dataclasses import FrozenInstanceError, replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pandas as pd
import pytest

from backtest.alpha import (
    CampaignSpec, CandidateRecord, DecisionPolicySpec, FeatureSetSpec,
    ModelArtifact, ModelSpec, SignalSpec, StrategySpec,
)
from backtest.api import CandidateExecutionContext, run_frozen_candidate, snapshot_candle_dataset
from backtest.alpha import bridge
from backtest.alpha.bridge import EVIDENCE_LIMIT, LABELS, PROFILE
from backtest.discovery import CodeIdentity, EnvironmentIdentity, EvaluationUniverse, FeatureInput, TrialRecord
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.research.artifacts import StudyResultIdentity, write_study_artifacts
from backtest.discovery.research.assumptions import AssumptionManifest
from backtest.discovery.research.execution_plan import StudyExecutionPlan
from backtest.discovery.research.features import FeatureImplementation
from backtest.discovery.research.outcomes import OutcomeSpec
from backtest.discovery.validation import DiscoveryValidationError
from backtest.engine.artifacts import ArtifactStore, DuplicateRunError, file_sha256
from backtest.engine.datasets import DatasetCatalog
from backtest.engine.registry import LoadedStrategy
from backtest.engine.runner import BacktestEngine
from backtest.validation.runner import initialize_ledger
from backtest.validation.standard import ValidationStandard
from backtest.tests.test_discovery_core import make_feature, make_hypothesis, make_snapshot, make_study


STRATEGY_SOURCE = '''"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY. No fitting."""
import json
from backtest.engine.contracts import Decision, Intent

class FrozenSynthetic:
    def __init__(self, context):
        self.context = context
        self.weights = json.loads(context.model_bytes)
        self.rules = context.candidate.strategy.policy.rules
        if context.candidate.strategy.model_artifact.artifact_format != "synthetic-json":
            raise ValueError("unsupported frozen synthetic model format")
        if context.candidate.strategy.signal.transformation != {"normalization": "identity"}:
            raise ValueError("unsupported frozen signal transformation")

    def describe(self):
        return {"strategy_id": self.context.strategy_id,
                "strategy_version": self.context.candidate.strategy.version,
                "labels": ["SYNTHETIC_ONLY", "EXAMPLE_ONLY", "NON_EVIDENTIARY"]}

    def reset(self, run_context=None):
        pass

    def on_frame(self, frame, portfolio):
        feature = frame.close / frame.open - 1
        score = self.weights["intercept"] + self.weights["coefficient"] * feature
        threshold = self.rules["entry_threshold"]
        intent = Intent.ENTER_LONG if score >= threshold and not portfolio.side else (
            Intent.EXIT if score < threshold and portfolio.side else None)
        if intent is None:
            return ()
        return (Decision(
            strategy_id=self.context.strategy_id,
            strategy_version=self.context.candidate.strategy.version,
            event_time=frame.event_time, symbol=frame.symbol, market_type=frame.market_type,
            intent=intent, reference_price=frame.close, source_frame_identity=frame.identity,
            input_maximum_time=frame.event_time,
            reason="SYNTHETIC_ONLY EXAMPLE_ONLY NON_EVIDENTIARY frozen threshold"),)

def create_candidate_strategy(context):
    return FrozenSynthetic(context)
'''
POLICY_SOURCE = b'''# SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY
# Internalized by the pinned strategy: enter at score >= frozen entry_threshold;
# exit below it. Sizing uses only frozen notional_per_trade. No separate loader.
'''


@pytest.fixture
def specimen(tmp_path_factory):
    # Short roots also exercise the existing Windows artifact path contract.
    root = tmp_path_factory.mktemp("c")
    source_root, data_root = root / "src", root / "data"
    source_root.mkdir()
    data_root.mkdir()
    (source_root / "strategy.py").write_bytes(STRATEGY_SOURCE.encode())
    (source_root / "policy.py").write_bytes(POLICY_SOURCE)
    data = pd.DataFrame({
        "open_time": pd.date_range("2026-01-04", periods=3, freq="min", tz="UTC"),
        "event_time": pd.date_range("2026-01-04T00:01:00Z", periods=3, freq="min"),
        "open": [100., 102., 101.], "close": [102., 101., 103.],
        "high": [103., 103., 104.], "low": [99., 100., 100.], "volume": [10., 11., 12.],
    })
    data.to_parquet(data_root / "candles.parquet", index=False)
    database = data_root / "catalog.duckdb"
    with duckdb.connect(str(database)) as connection:
        connection.execute("""CREATE TABLE datasets (
          dataset_id VARCHAR, venue VARCHAR, symbol VARCHAR, market_type VARCHAR,
          interval VARCHAR, start_ts TIMESTAMPTZ, end_ts TIMESTAMPTZ, row_count BIGINT,
          source VARCHAR, digest VARCHAR, schema_version INTEGER, path VARCHAR,
          format VARCHAR, native_interval BOOLEAN)""")
        connection.execute("INSERT INTO datasets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            "synthetic", "SYNTHETIC_ONLY", "SYNTH-USD", "synthetic", "1m",
            "2026-01-04T00:00:00Z", "2026-01-04T00:03:00Z", 3, "SYNTHETIC_ONLY",
            file_sha256(data_root / "candles.parquet"), 1, "candles.parquet", "parquet", True,
        ])
    catalog = DatasetCatalog(database, data_root)
    evaluation = snapshot_candle_dataset(catalog, "synthetic", cataloged_at_utc="2026-01-05T00:00:00Z")
    label = " ".join(LABELS)
    feature = make_feature(name=label, family="synthetic-candle-return", description=label,
                           inputs=[FeatureInput("SYNTHETIC_ONLY", ["open", "close"])],
                           calculation="close / open - 1", lookback="one closed candle")
    implementation = FeatureImplementation(label, "v1", "strategy.py:FrozenSynthetic.on_frame")
    feature_set = FeatureSetSpec(1, label, "v1", [feature], [implementation])
    outcome = OutcomeSpec("FORWARD_SIMPLE_RETURN", "TRADE_PRICE", "AVAILABLE_TIME", 60, "FIRST_AT_OR_AFTER", 5)
    model = ModelSpec(1, "v1", feature_set.feature_set_id, outcome, "rule-based-predictor",
                      {"declaration": label, "fit": "none; frozen hand-authored coefficients"}, {}, 7)
    training = make_snapshot(dataset_name=label, dataset_kind="synthetic", market_type="synthetic")
    code = CodeIdentity("a" * 40, False)
    environment = EnvironmentIdentity("3.11", "SYNTHETIC_ONLY", {})
    model_bytes = canonical_json_bytes({"labels": list(LABELS), "coefficient": 10., "intercept": .5})
    artifact = ModelArtifact(1, "v1", model, training, training.start_time, training.end_time,
                             "2026-01-02T00:01:00Z", code, environment, "synthetic-json",
                             hashlib.sha256(model_bytes).hexdigest(), len(model_bytes), "2026-01-03T00:00:00Z")
    signal = SignalSpec(1, "v1", model.model_spec_id, "SCORE", 60, {"normalization": "identity"})
    policy = DecisionPolicySpec(1, "v1", [signal.signal_id], "policy.py", file_sha256(source_root / "policy.py"),
                                {"entry_threshold": .7, "notional_per_trade": 1000.})
    strategy = StrategySpec(1, "v1", feature_set, artifact, signal, policy,
                            "strategy.py", file_sha256(source_root / "strategy.py"), code, code)
    hypothesis = make_hypothesis(title=label, mechanism=label, feature_family="synthetic-candle-return",
                                 directional_expectation=label, economic_rationale=label,
                                 expected_observation=label, falsification_criteria=label, known_confounders=[label])
    study = make_study(hypothesis, feature, training, study_type=label, discovery_t0_id=None)
    assumptions = AssumptionManifest(1, "AVAILABLE_TIME", "simple", "closed candle", "exclude",
                                      {}, {}, {}, {}, {}, {"label": label}, {}, [label], "v1", "2026-01-01T00:00:00Z")
    plan = StudyExecutionPlan(1, study.study_id, hypothesis.hypothesis_id, feature.feature_id,
                              training.dataset_snapshot_id, assumptions.assumption_manifest_id,
                              "AVAILABLE_TIME", [outcome.to_record()], {}, {}, {}, {}, {}, {}, {}, label, 7)
    campaign = CampaignSpec(1, label, label, [plan.execution_plan_id],
                            {"method": "predeclared", "registered_dimensions": [label]},
                            "2025-12-01T00:00:00Z", "REGISTERED")
    trial = TrialRecord(1, 1, study.study_id, hypothesis.hypothesis_id, feature.feature_id,
                        training.dataset_snapshot_id, "2025-12-01T00:00:00Z", code, environment,
                        "COMPLETED", "2026-01-02T00:00:00Z", "2026-01-02T01:00:00Z")
    result = StudyResultIdentity(plan.execution_plan_id, trial.trial_id, training.dataset_snapshot_id,
                                 implementation.implementation_id, assumptions.assumption_manifest_id, code.to_record(), 7)
    bundle = write_study_artifacts(
        root=root / "e", study_id=study.study_id, trial_id=trial.trial_id, result_identity=result,
        execution_plan=plan.to_record(), assumptions=assumptions.to_record(), input_snapshot=training.to_record(),
        feature_rows=[{"labels": label, "value": .02}], outcome_rows=[{"labels": label, "value": -.01}],
        summary={"labels": list(LABELS)}, stability={"labels": list(LABELS)}, falsification={"labels": list(LABELS)},
        verdict={"verdict": "FAIL", "labels": list(LABELS)}, report_markdown=label + "\nNo alpha evidence.",
    )
    candidate = CandidateRecord(
        1, "v1", hypothesis, strategy, campaign, study, plan, trial, result.result_id,
        bundle.hashes["result-manifest.json"], evaluation,
        EvaluationUniverse(evaluation.symbols, evaluation.venues, evaluation.start_time, evaluation.end_time),
        "L0", {"profile": PROFILE,
               "execution": {"fee_bps": 1., "slippage_bps": 2., "intrabar_semantics": "completed_candle_close_only"},
               "portfolio": {"initial_equity": 10000.}, "run": {"final_liquidation": True}},
        "1.0", "2026-01-03T00:00:00Z", 7,
    )
    return SimpleNamespace(root=root, candidate=candidate, args={
        "model_bytes": model_bytes, "implementation_root": source_root, "evidence_dir": bundle.path,
        "catalog": catalog, "dataset_id": "synthetic", "artifact_root": root / "out",
    })


def run(specimen, candidate=None, **overrides):
    return run_frozen_candidate(candidate or specimen.candidate, **{**specimen.args, **overrides})


def read(path):
    return json.loads(path.read_bytes())


def refreeze_strategy(candidate, **changes):
    strategy = replace(candidate.strategy, **changes, strategy_spec_id="")
    return replace(candidate, strategy=strategy, candidate_id="")


def refreeze_evidence(specimen, change):
    path = specimen.args["evidence_dir"] / "result-manifest.json"
    manifest = read(path)
    change(manifest)
    path.write_bytes(canonical_json_bytes(manifest))
    return replace(specimen.candidate, evidence_manifest_sha256=file_sha256(path), candidate_id="")


def test_full_path_determinism_and_immutable_artifacts(specimen):
    before = canonical_json_bytes(specimen.candidate.to_record())
    path, metrics = run(specimen)
    manifest = read(path / "manifest.json")
    provenance = manifest["candidate"]
    assert manifest["final_run_status"] == "COMPLETE"
    assert manifest["final_verdict"] == "INVALID"  # correctness gates remain NOT_RUN, no promotion
    assert provenance["labels"] == list(LABELS)
    assert provenance["evidence_limitations"] == [EVIDENCE_LIMIT]
    assert provenance["candidate_id"] == specimen.candidate.candidate_id
    assert provenance["record_sha256"] == file_sha256(path / provenance["record_reference"])
    assert read(path / provenance["record_reference"]) == specimen.candidate.to_record()
    assert provenance["model_sha256"] == hashlib.sha256(specimen.args["model_bytes"]).hexdigest()
    assert provenance["policy_implementation"]["sha256"] == specimen.candidate.strategy.policy.implementation_sha256
    assert read(path / "inputs/run-identity.json")["candidate"]["candidate_id"] == specimen.candidate.candidate_id
    assert metrics["combined"]["trades"] == 1
    assert not list(path.rglob("*.py"))
    assert not list(path.rglob("*.duckdb"))
    assert canonical_json_bytes(specimen.candidate.to_record()) == before
    with pytest.raises(DuplicateRunError):
        run(specimen)
    changed = replace(specimen.candidate, frozen_at_utc="2026-06-01T00:00:00Z",
                       evaluation_dataset=replace(specimen.candidate.evaluation_dataset, cataloged_at_utc="2026-06-01T00:00:00Z"),
                       strategy=replace(specimen.candidate.strategy, model_artifact=replace(
                           specimen.candidate.strategy.model_artifact, trained_at_utc="2026-06-01T00:00:00Z")))
    again, other_metrics = run(specimen, changed, artifact_root=specimen.root / "again")
    assert path.name == again.name
    assert metrics == other_metrics
    assert provenance["record_sha256"] != read(again / "manifest.json")["candidate"]["record_sha256"]
    for table in ("decisions", "fills", "trades", "equity"):
        pd.testing.assert_frame_equal(pd.read_parquet(path / "baseline" / f"{table}.parquet"),
                                      pd.read_parquet(again / "baseline" / f"{table}.parquet"))


@pytest.mark.parametrize("payload", [None, b"", b"wrong-size", "not-bytes", "same-size"])
def test_exact_model_bytes_required(specimen, payload):
    if payload == "same-size":
        payload = b"x" * len(specimen.args["model_bytes"])
    with pytest.raises(DiscoveryValidationError):
        run(specimen, model_bytes=payload)
    assert not specimen.args["artifact_root"].exists()


@pytest.mark.parametrize("level", ["L1", "L2", "L3", "L4"])
def test_unsupported_fidelity_precedes_source_loading(specimen, level):
    (specimen.args["implementation_root"] / "strategy.py").unlink()
    with pytest.raises(DiscoveryValidationError, match="unsupported execution fidelity"):
        run(specimen, replace(specimen.candidate, execution_fidelity=level, candidate_id=""))


@pytest.mark.parametrize("reference", ["../strategy.py", "/strategy.py", "nested/../strategy.py", "nested\\strategy.py", "./strategy.py"])
def test_source_path_traversal(specimen, reference):
    with pytest.raises(DiscoveryValidationError, match="unsafe relative reference"):
        run(specimen, refreeze_strategy(specimen.candidate, implementation_reference=reference))


@pytest.mark.parametrize("which", ["strategy", "policy"])
@pytest.mark.parametrize("mutation", ["missing", "changed", "digest"])
def test_sources_verified_before_import(specimen, which, mutation):
    candidate = specimen.candidate
    path = specimen.args["implementation_root"] / f"{which}.py"
    if mutation == "missing":
        path.unlink()
    elif mutation == "changed":
        path.write_text("raise AssertionError('must never execute unverified source')")
    elif which == "strategy":
        candidate = refreeze_strategy(candidate, implementation_sha256="f" * 64)
    else:
        candidate = refreeze_strategy(candidate, policy=replace(candidate.strategy.policy, implementation_sha256="f" * 64, policy_id=""))
    with pytest.raises(DiscoveryValidationError):
        run(specimen, candidate)
    assert not specimen.args["artifact_root"].exists()


@pytest.mark.parametrize("field", ["candidate", "strategy", "model", "evaluation", "threshold"])
def test_complete_graph_revalidated_at_entry(specimen, field):
    record = specimen.candidate.to_record()
    target, key, value = {
        "candidate": (record, "candidate_id", semantic_id("candidate", {})),
        "strategy": (record["strategy"], "strategy_spec_id", semantic_id("strategy-spec", {})),
        "model": (record["strategy"]["model_artifact"], "artifact_sha256", "f" * 64),
        "evaluation": (record["evaluation_dataset"], "dataset_name", "different"),
        "threshold": (record["strategy"]["policy"]["rules"], "entry_threshold", .65),
    }[field]
    target[key] = value
    with pytest.raises(DiscoveryValidationError):
        run(specimen, record)


def test_frozen_objects_are_revalidated_too(specimen):
    object.__setattr__(specimen.candidate.strategy.model_artifact, "artifact_sha256", "f" * 64)
    with pytest.raises(DiscoveryValidationError):
        run(specimen)


def test_different_frozen_model_requires_its_own_exact_bytes(specimen):
    payload = b"x" * len(specimen.args["model_bytes"])
    artifact = replace(specimen.candidate.strategy.model_artifact,
                       artifact_sha256=hashlib.sha256(payload).hexdigest(), model_artifact_id="")
    candidate = refreeze_strategy(specimen.candidate, model_artifact=artifact)
    with pytest.raises(DiscoveryValidationError, match="fitted model bytes do not match frozen artifact"):
        run(specimen, candidate)


def test_policy_path_traversal_and_semantic_config_override(specimen):
    policy = replace(specimen.candidate.strategy.policy, implementation_reference="../policy.py", policy_id="")
    with pytest.raises(DiscoveryValidationError, match="unsafe relative reference"):
        run(specimen, refreeze_strategy(specimen.candidate, policy=policy))
    with pytest.raises(TypeError, match="unexpected keyword"):
        run(specimen, engine_config={"portfolio": {"notional_per_trade": 2000}})


@pytest.mark.parametrize("source", [
    "def create_candidate_strategy(context):\n    return object()\n",
    STRATEGY_SOURCE.replace('"strategy_version": self.context.candidate.strategy.version', '"strategy_version": "other"'),
])
def test_runtime_protocol_and_identity_are_checked(specimen, source):
    path = specimen.args["implementation_root"] / "strategy.py"
    path.write_text(source)
    candidate = refreeze_strategy(specimen.candidate, implementation_sha256=file_sha256(path))
    with pytest.raises(DiscoveryValidationError):
        run(specimen, candidate)
    assert not specimen.args["artifact_root"].exists()


def test_mapping_cannot_smuggle_preconstructed_nested_objects(specimen):
    record = specimen.candidate.to_record()
    object.__setattr__(specimen.candidate.strategy.model_artifact, "artifact_sha256", "f" * 64)
    record["strategy"] = specimen.candidate.strategy
    with pytest.raises(ValueError):
        run(specimen, record)


@pytest.mark.parametrize("change", [{"entry_threshold": .65, "notional_per_trade": 1000.},
                                     {"entry_threshold": .7, "notional_per_trade": 2000.}, {"random_seed": 4}])
def test_external_semantic_override_fails(specimen, change):
    with pytest.raises(DiscoveryValidationError, match="external parameters"):
        run(specimen, parameters=change)


def test_context_has_no_fitting_interface(specimen):
    context = CandidateExecutionContext(specimen.candidate, specimen.args["model_bytes"])
    for method in ("fit", "train", "partial_fit", "optimizer", "calibrate", "normalize_fit"):
        assert not hasattr(context, method)
    with pytest.raises(FrozenInstanceError):
        context.model_bytes = b"refitted"
    path = specimen.args["implementation_root"] / "strategy.py"
    path.write_text("def create_candidate_strategy(context):\n    return context.fit()\n")
    candidate = refreeze_strategy(specimen.candidate, implementation_sha256=file_sha256(path))
    with pytest.raises(AttributeError, match="fit"):
        run(specimen, candidate)
    assert not specimen.args["artifact_root"].exists()


@pytest.mark.parametrize("mutation", ["missing", "hash", "result", "trial", "member", "incomplete", "escape"])
def test_evidence_fail_closed(specimen, mutation):
    candidate = specimen.candidate
    directory = specimen.args["evidence_dir"]
    if mutation == "missing":
        (directory / "result-manifest.json").unlink()
    elif mutation == "hash":
        (directory / "result-manifest.json").write_text("{}")
    elif mutation == "member":
        (directory / "verdict.json").write_text('{"verdict":"ROBUST_EFFECT_CANDIDATE"}')
    else:
        def change(manifest):
            if mutation == "result":
                manifest["result_id"] = semantic_id("study-result", {})
            elif mutation == "trial":
                manifest["trial_id"] = semantic_id("trial", {})
            elif mutation == "incomplete":
                manifest["artifact_hashes"].pop("verdict.json")
            else:
                manifest["artifact_hashes"]["../verdict.json"] = "a" * 64
        candidate = refreeze_evidence(specimen, change)
    with pytest.raises(DiscoveryValidationError):
        run(specimen, candidate)
    assert not specimen.args["artifact_root"].exists()


@pytest.mark.parametrize("mutation", ["snapshot", "metadata", "bounds", "bytes", "uncataloged", "duplicate", "real"])
def test_evaluation_catalog_binding(specimen, mutation):
    candidate = specimen.candidate
    catalog = specimen.args["catalog"]
    if mutation == "snapshot":
        candidate = replace(candidate, evaluation_dataset=replace(candidate.evaluation_dataset, dataset_name="other", dataset_snapshot_id=""), candidate_id="")
    elif mutation == "bytes":
        with (catalog.data_root / "candles.parquet").open("ab") as handle:
            handle.write(b"changed")
    else:
        query = {
            "metadata": "UPDATE datasets SET schema_version = 2",
            "bounds": "UPDATE datasets SET end_ts = '2026-01-05T00:00:00Z'",
            "uncataloged": "DELETE FROM datasets",
            "duplicate": "INSERT INTO datasets SELECT * FROM datasets",
            "real": "UPDATE datasets SET market_type = 'perpetual'",
        }[mutation]
        with duckdb.connect(str(catalog.catalog_path)) as connection:
            connection.execute(query)
    with pytest.raises(DiscoveryValidationError):
        run(specimen, candidate)
    assert not specimen.args["artifact_root"].exists()


def test_multi_feature_evidence_is_explicitly_deferred(specimen):
    strategy = specimen.candidate.strategy
    fs = strategy.feature_set
    other = replace(fs.features[0], name="SYNTHETIC_ONLY unstudied second feature", feature_id="")
    fs = replace(fs, features=[*fs.features, other], implementations=fs.implementations * 2, feature_set_id="")
    model = replace(strategy.model_artifact.model_spec, feature_set_id=fs.feature_set_id, model_spec_id="")
    artifact = replace(strategy.model_artifact, model_spec=model, model_artifact_id="")
    signal = replace(strategy.signal, model_spec_id=model.model_spec_id, signal_id="")
    policy = replace(strategy.policy, signal_ids=[signal.signal_id], policy_id="")
    candidate = refreeze_strategy(specimen.candidate, feature_set=fs, model_artifact=artifact, signal=signal, policy=policy)
    path, _ = run(specimen, candidate)
    assert read(path / "manifest.json")["candidate"]["evidence_limitations"] == [EVIDENCE_LIMIT]
    assert candidate.evidence_result_id == specimen.candidate.evidence_result_id


@pytest.mark.parametrize("name", ["execution-plan.json", "input-snapshot.json", "assumptions.json"])
def test_evidence_member_identities_not_only_hashes(specimen, name):
    path = specimen.args["evidence_dir"] / name
    record = read(path)
    if name == "execution-plan.json":
        changed = replace(specimen.candidate.evidence_plan, result_policy_version="other", execution_plan_id="")
    elif name == "input-snapshot.json":
        changed = replace(specimen.candidate.strategy.model_artifact.dataset_snapshot, dataset_name="other", dataset_snapshot_id="")
    else:
        changed = replace(AssumptionManifest.from_record(record), version="other", assumption_manifest_id="")
    path.write_bytes(canonical_json_bytes(changed.to_record()))
    candidate = refreeze_evidence(specimen, lambda manifest: manifest["artifact_hashes"].update({name: file_sha256(path)}))
    with pytest.raises(DiscoveryValidationError, match="evidence study/plan/snapshot/assumptions"):
        run(specimen, candidate)


@pytest.mark.parametrize("failure", ["model", "policy", "evidence", "data"])
def test_no_source_execution_until_all_inputs_verified(specimen, failure):
    path = specimen.args["implementation_root"] / "strategy.py"
    path.write_text("raise AssertionError('strategy code executed before verification finished')")
    candidate = refreeze_strategy(specimen.candidate, implementation_sha256=file_sha256(path))
    overrides = {}
    if failure == "model":
        overrides["model_bytes"] = b"wrong"
    elif failure == "policy":
        (path.parent / "policy.py").unlink()
    elif failure == "evidence":
        (specimen.args["evidence_dir"] / "result-manifest.json").unlink()
    else:
        with duckdb.connect(str(specimen.args["catalog"].catalog_path)) as connection:
            connection.execute("DELETE FROM datasets")
    with pytest.raises(DiscoveryValidationError):
        run(specimen, candidate, **overrides)


def test_executes_verified_source_buffer_not_later_path_bytes(specimen, monkeypatch):
    original = bridge._verify_evidence

    def verify_then_change_file(candidate, evidence_dir):
        original(candidate, evidence_dir)
        (specimen.args["implementation_root"] / "strategy.py").write_text("raise AssertionError('re-read changed source')")

    monkeypatch.setattr(bridge, "_verify_evidence", verify_then_change_file)
    _, metrics = run(specimen)
    assert metrics["combined"]["trades"] == 1


@pytest.mark.parametrize("change", ["threshold", "seed", "fees"])
def test_semantic_changes_change_run_identity(specimen, change):
    first, _ = run(specimen)
    candidate = specimen.candidate
    if change == "threshold":
        candidate = refreeze_strategy(candidate, policy=replace(
            candidate.strategy.policy, rules={"entry_threshold": .99, "notional_per_trade": 1000.}, policy_id=""))
    elif change == "seed":
        candidate = replace(candidate, random_seed=8, candidate_id="")
    else:
        assumptions = candidate.to_record()["execution_assumptions"]
        assumptions["execution"]["fee_bps"] = 3.
        candidate = replace(candidate, execution_assumptions=assumptions, candidate_id="")
    second, _ = run(specimen, candidate)
    assert first.name != second.name


@pytest.mark.parametrize("change", ["unknown", "bad_number", "standard", "partial_universe", "output_root"])
def test_unsupported_semantics_fail_closed(specimen, change):
    candidate = specimen.candidate
    overrides = {}
    if change in {"unknown", "bad_number"}:
        assumptions = candidate.to_record()["execution_assumptions"]
        if change == "unknown":
            assumptions["execution"]["latency_ms"] = 1
        else:
            assumptions["execution"]["slippage_bps"] = -1
        candidate = replace(candidate, execution_assumptions=assumptions, candidate_id="")
    elif change == "standard":
        candidate = replace(candidate, validation_standard_version="other", candidate_id="")
    elif change == "partial_universe":
        candidate = replace(candidate, universe=replace(candidate.universe, start_time="2026-01-04T00:01:00Z"), candidate_id="")
    else:
        overrides["artifact_root"] = specimen.args["catalog"].data_root / "outputs"
    with pytest.raises(DiscoveryValidationError):
        run(specimen, candidate, **overrides)


def test_bridge_decisions_and_accounting_equal_direct_engine(specimen):
    candidate = specimen.candidate
    path, metrics = run(specimen, parameters=candidate.strategy.policy.rules)
    context = CandidateExecutionContext(candidate, specimen.args["model_bytes"])
    namespace = {}
    exec(STRATEGY_SOURCE, namespace)
    config = {
        "execution": {"fee_bps": 1., "slippage_bps": 2., "intrabar_semantics": "completed_candle_close_only"},
        "portfolio": {"initial_equity": 10000., "notional_per_trade": 1000.},
        "run": {"final_liquidation": True}, "dataset_evidence": {"synthetic": "PREVIOUSLY_SEEN"},
    }
    frames, identities = specimen.args["catalog"].load_frames(["synthetic"])
    standard = ValidationStandard()
    ledger = initialize_ledger(standard=standard, frames=frames, config=config, mode="backtest")
    module_path = specimen.args["implementation_root"] / "strategy.py"
    loaded = LoadedStrategy(context.strategy_id, "v1", namespace["create_candidate_strategy"](context),
                             {"symbols": ["SYNTH-USD"], "primary_interval": "1m"}, dict(candidate.strategy.policy.rules),
                             module_path, module_path, module_path, {"strategy.py": file_sha256(module_path)})
    direct, direct_metrics = BacktestEngine(config).run(
        strategies=[loaded], frames=frames, dataset_identities=identities,
        artifact_store=ArtifactStore(specimen.root / "direct"), test_status=ledger.as_dict(), verdict=ledger.verdict(),
    )
    assert "candidate" not in read(direct / "manifest.json")
    assert "candidate" not in read(direct / "inputs/run-identity.json")
    assert metrics == direct_metrics
    for table in ("decisions", "fills", "trades", "equity"):
        pd.testing.assert_frame_equal(pd.read_parquet(path / "baseline" / f"{table}.parquet"),
                                      pd.read_parquet(direct / "baseline" / f"{table}.parquet"))
    fills = pd.read_parquet(path / "baseline/fills.parquet")
    assert fills["price"].tolist() == pytest.approx([102 * 1.0002, 101 * .9998])
    assert fills["quantity"].tolist() == pytest.approx([1000 / 102, 1000 / 102])
