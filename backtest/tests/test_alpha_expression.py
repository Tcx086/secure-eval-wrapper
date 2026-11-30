"""M8 SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY acceptance tests."""
import hashlib
import json
import shutil
from dataclasses import replace

import pytest

from backtest.alpha.contracts import FeatureSetSpec
from backtest.alpha.expression import *
from backtest.alpha.expression.artifacts import _documents
from backtest.alpha.expression.example import fixture, model_session, synthetic_events
from backtest.alpha.expression.training import _outcome_id
from backtest.alpha.search import CompiledVariant, ResearchRuntime
from backtest.alpha.search.contracts import RegimeObservation
from backtest.alpha.search.example import AUDIT, variant
from backtest.alpha.search.governance import SearchPlanner
from backtest.alpha.search.runtime import ResearchObserver
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.trial_ledger import TrialLedger, ContaminationLedger
from backtest.discovery.validation import DiscoveryValidationError
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from backtest.replay.example import at, instrument
from backtest.replay.sources import EventReplaySource

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")
ERROR = (DiscoveryValidationError, ValueError)


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    c = fixture(tmp_path_factory.mktemp("m8") / "campaign")
    c["runtime"] = AlphaExpressionRuntime(c["expression"], **c["authority"], registry=c["registry"])
    c["replay"] = c["runtime"].run(c["source"])
    return c


def model(c, binding=None, artifact=None, payload=None):
    return FrozenModelRuntime(artifact or c["model"], c["fit_plan"].feature_set,
        binding or c["binding"], c["model_bytes"] if payload is None else payload)


def vector(c):
    return [r for r in c["runtime"].factor.observations if r.evaluation_time == at(5020)]


def raw(c, value=2., when=5020, spec=None, confidence=None):
    spec = spec or c["expression"].signal_graph.raw_alpha_specs[0]
    p = model(c).predict(vector(c), evaluation_time=at(5020))
    row = interpret_prediction(spec, p)
    return replace(row, value=value, evaluation_time=at(when), available_time=at(when), confidence=confidence, raw_alpha_observation_id="")


def node(name, operation, source, *, representation="EXPECTED_RETURN", units="BPS", **parameters):
    return SignalNodeSpec(name=name, operation=operation, inputs=(source,), representation=representation, units=units, parameters=parameters)


def single(c, operation, **parameters):
    spec = c["expression"].signal_graph.raw_alpha_specs[0]
    direction = operation == "SIGN"
    n = node("out", operation, spec.raw_alpha_spec_id,
        representation="DIRECTION" if direction else "EXPECTED_RETURN", units="DIRECTION" if direction else "BPS", **parameters)
    return SignalGraphSpec(raw_alpha_specs=(spec,), nodes=(n,), output_names=("out",))


def planner(root):
    return SearchPlanner(root / "governance", trial_ledger=TrialLedger(root / "trials"), contamination_ledger=ContaminationLedger(root / "inspections.jsonl"))


def test_authenticated_campaign_publication_and_lineage(base, tmp_path):
    r = base["runtime"]
    assert r.spec.stage == "ALPHA_EXPRESSION_RESEARCH_READY"
    assert (len(r.predictions), len(r.raw_alphas), len(r.signal.observations)) == (6, 6, 24)
    assert [p.missing_reason for p in r.predictions] == ["UPSTREAM_MISSING", "AVAILABLE", "AVAILABLE", "QUALITY_REJECTED", "UPSTREAM_MISSING", "UPSTREAM_MISSING"]
    assert not base["replay"].decisions and not base["replay"].fills
    assert all(p.confidence is p.uncertainty is p.calibrated_probability is None for p in r.predictions)
    assert any(s.missing_reason == "CONFIDENCE_UNAVAILABLE" for s in r.signal.observations)
    assert {x.instrument.symbol for x in vector(base)} == {"BTCUSDT", "ETHUSDT"}
    assert {x.instrument.venue for x in vector(base)} == {"BINANCE", "OKX"}
    factors = {o.factor_observation_id: o for o in r.factor.observations}
    predictions = {o.prediction_observation_id: o for o in r.predictions}
    alphas = {o.raw_alpha_observation_id: o for o in r.raw_alphas}
    signals = {o.signal_observation_id: o for o in r.signal.observations}
    for p in predictions.values():
        assert all(i is None or factors[i].available_time <= p.evaluation_time <= p.available_time for i in p.feature_observation_ids)
    for a in alphas.values():
        assert predictions[a.source_prediction_id].available_time <= a.available_time
    for s in signals.values():
        assert all(alphas[i].available_time <= s.available_time for i in s.source_raw_alpha_ids)
        assert all(signals[i].available_time <= s.available_time for i in s.source_signal_ids)
    manifest = write_expression_bundle(r, tmp_path / "publication")
    assert verify_expression_bundle(tmp_path / "publication", source=base["source"], registry=base["registry"], **base["authority"]) == manifest
    with pytest.raises(FileExistsError):
        write_expression_bundle(r, tmp_path / "publication")


def test_m7_incomplete_and_candidate_substitution(base):
    authority = {**base["authority"], "promotion_root": base["root"] / "incomplete"}
    with pytest.raises(ERROR, match="MODEL_RESEARCH_ELIGIBLE"):
        create_alpha_expression(**authority, binding=base["binding"], signal_graph=base["expression"].signal_graph)
    altered = replace(base["model"], artifact_sha256="a" * 64, model_artifact_id="")
    with pytest.raises(ERROR, match="substitution"):
        create_alpha_expression(**base["authority"], binding=replace(base["binding"], model_artifact_id=altered.model_artifact_id, model_runtime_id=""), signal_graph=base["expression"].signal_graph)


@pytest.mark.parametrize("change", ["sha", "size", "weight", "feature", "format", "implementation", "environment"])
def test_model_tampering(base, change):
    artifact, binding, payload = base["model"], base["binding"], base["model_bytes"]
    if change == "sha": artifact = replace(artifact, artifact_sha256="a" * 64, model_artifact_id="")
    if change == "size": artifact = replace(artifact, artifact_byte_size=artifact.artifact_byte_size + 1, model_artifact_id="")
    if change in {"weight", "feature"}:
        data = json.loads(payload)
        if change == "weight": data["weights"][0] += 1
        else: data["ordered_feature_ids"] = list(reversed(data["ordered_feature_ids"]))
        payload = canonical_json_bytes(data)
    if change == "format": artifact = replace(artifact, artifact_format="PICKLE", model_artifact_id="")
    if change == "implementation": binding = replace(binding, implementation_sha256="a" * 64, model_runtime_id="")
    if change == "environment": binding = replace(binding, environment_identity={**dict(binding.environment_identity), "platform": "other"}, model_runtime_id="")
    with pytest.raises(ERROR): model(base, binding=binding, artifact=artifact, payload=payload)


def test_order_and_feature_composition_scope(base):
    m, rows = model(base), vector(base)
    p = m.predict(rows, evaluation_time=at(5020))
    assert p == m.predict(list(reversed(rows)), evaluation_time=at(5020))
    assert p.ordered_feature_ids == tuple(f.feature_id for f in m.feature_set.features)
    altered_set = FeatureSetSpec(1, "reordered", "1", tuple(reversed(m.feature_set.features)), tuple(reversed(m.feature_set.implementations)))
    assert altered_set.feature_set_id != m.feature_set.feature_set_id
    with pytest.raises(ERROR): FrozenModelRuntime(base["model"], altered_set, base["binding"], base["model_bytes"])
    foreign = replace(rows[0], feature_id="feature:" + "a" * 64, factor_observation_id="")
    with pytest.raises(ERROR, match="hidden"): m.predict(rows + [foreign], evaluation_time=at(5020))
    with pytest.raises(ERROR, match="hidden"): m.predict([foreign, *rows[1:]], evaluation_time=at(5020))
    with pytest.raises(ERROR, match="scope"):
        other = instrument("BINANCE", "ETHUSDT" if rows[0].instrument.symbol == "BTCUSDT" else "BTCUSDT")
        m.predict([replace(rows[0], instrument=other, factor_observation_id=""), *rows[1:]], evaluation_time=at(5020))


def test_future_publication_missing_stale_degraded_no_imputation(base):
    m, rows = model(base), vector(base)
    delayed = replace(rows[0], available_time=at(5025), factor_observation_id="")
    for changed in ([delayed, *rows[1:]], rows[1:]):
        p = m.predict(changed, evaluation_time=at(5020))
        assert p.value is None and p.missing_reason == "UPSTREAM_MISSING"
        alpha = interpret_prediction(base["expression"].signal_graph.raw_alpha_specs[0], p)
        s = SignalRuntime(single(base, "IDENTITY")).evaluate(evaluation_time=at(5020), raw_alphas=[alpha])[0]
        assert alpha.value is s.value is None
    assert m.predict(rows, evaluation_time=at(5121)).missing_reason == "STALE_INPUT"
    degraded = [replace(rows[0], quality="DEGRADED", factor_observation_id=""), *rows[1:]]
    assert m.predict(degraded, evaluation_time=at(5020)).missing_reason == "QUALITY_REJECTED"
    policy = replace(m.binding.input_policy, quality_policy="CONSERVATIVE", model_input_policy_id="")
    permissive = model(base, binding=replace(m.binding, input_policy=policy, model_runtime_id=""))
    p = permissive.predict(degraded, evaluation_time=at(5020))
    assert p.value is not None and p.quality == "DEGRADED"
    with pytest.raises(ERROR, match="simultaneous"):
        m.predict([*rows, replace(rows[0], value=999., factor_observation_id="")], evaluation_time=at(5020))


def test_no_refit_cutoff_and_publication_delay(base):
    binding = replace(base["binding"], delay_us=5000, model_runtime_id="")
    m = model(base, binding=binding)
    before = (m.model_bytes, m.weights, m.artifact.to_record())
    for value in (1, 100, 1e308):
        rows = [replace(r, value=value, factor_observation_id="") for r in vector(base)]
        p = m.predict(rows, evaluation_time=at(5020))
        assert p.available_time == at(5025)
    assert before == (m.model_bytes, m.weights, m.artifact.to_record())
    assert not any(hasattr(m, n) for n in ("fit", "partial_fit", "train", "recalibrate"))
    with pytest.raises(ERROR, match="cutoff"): m.predict([], evaluation_time=at(4000))


def test_training_maturity_invalid_and_repeated_attempts(base, tmp_path):
    p = planner(tmp_path)
    plan, rows, outcomes = base["fit_plan"], base["training_rows"], base["outcomes"]
    bad = replace(plan, information_cutoff=at(2500), model_fit_plan_id="")
    with pytest.raises(ERROR, match="immature"):
        fit_model(bad, rows, outcomes, planner=p, session=model_session(bad, p), output_root=tmp_path / "invalid", audit_time=AUDIT)
    assert p.trials.records()[-1].status.value == "INVALID"
    artifacts = []
    for n in (1, 2):
        artifacts.append(fit_model(plan, rows, outcomes, planner=p, session=model_session(plan, p), output_root=tmp_path / str(n), audit_time=AUDIT))
        verify_model_fit(tmp_path / str(n), planner=p)
    assert artifacts[0].model_artifact_id == artifacts[1].model_artifact_id
    assert [t.trial_sequence for t in p.trials.records()] == [1, 2, 3]
    assert [t.status.value for t in p.trials.records()] == ["INVALID", "COMPLETED", "COMPLETED"]
    assert all(t.status.value == "REGISTERED" for t in p.trials.base_records())
    assert [e.to_status.value for e in p.trials.events.records()] == ["RUNNING", "INVALID", "RUNNING", "COMPLETED", "RUNNING", "COMPLETED"]
    assert json.loads((tmp_path / "2/audit/training-lineage.json").read_bytes())["contamination_class"] == "PREVIOUSLY_SEEN"
    assert (tmp_path / "1/model/model-bytes.json").read_bytes() == (tmp_path / "2/model/model-bytes.json").read_bytes()


def test_fit_environment_failure_aborted(base, tmp_path, monkeypatch):
    import backtest.alpha.expression.training as training
    def fail(*args): raise OSError("synthetic interruption")
    monkeypatch.setattr(training, "_model_bytes", fail)
    p, plan = planner(tmp_path), base["fit_plan"]
    with pytest.raises(OSError):
        fit_model(plan, base["training_rows"], base["outcomes"], planner=p, session=model_session(plan, p), output_root=tmp_path / "failed", audit_time=AUDIT)
    assert p.trials.records()[0].status.value == "ABORTED"


@pytest.mark.parametrize("change", ["alignment", "target_scope", "observation_order"])
def test_training_target_and_exact_input_guards(base, tmp_path, change):
    from backtest.alpha.expression.training import _validate
    plan, rows, outcomes = base["fit_plan"], base["training_rows"], list(base["outcomes"])
    if change == "alignment":
        outcomes[0] = replace(outcomes[0], target_observation_time=at(500))
        snapshot = model_training_snapshot(rows, outcomes)
        plan = replace(plan, training_snapshot=snapshot, outcome_observation_ids=tuple(_outcome_id(o) for o in outcomes), model_fit_plan_id="")
    elif change == "target_scope":
        policy = replace(plan.input_policy, output_instrument=instrument("BINANCE", "ETHUSDT"), model_input_policy_id="")
        spec = replace(plan.model_spec, training_policy={**plan.model_spec.training_policy, "input_policy_id": policy.model_input_policy_id}, model_spec_id="")
        plan = replace(plan, model_spec=spec, input_policy=policy, model_fit_plan_id="")
    else:
        rows = tuple(reversed(rows))
    with pytest.raises(ERROR): _validate(plan, rows, outcomes)


def test_weak_zero_fit_is_completed(base, tmp_path):
    outcomes = [replace(o, value=0.) for o in base["outcomes"]]
    rows = base["training_rows"]
    plan = replace(base["fit_plan"], training_snapshot=model_training_snapshot(rows, outcomes),
        outcome_observation_ids=tuple(_outcome_id(o) for o in outcomes), model_fit_plan_id="")
    p = planner(tmp_path)
    fit_model(plan, rows, outcomes, planner=p, session=model_session(plan, p), output_root=tmp_path / "fit", audit_time=AUDIT)
    assert p.trials.records()[0].status.value == "COMPLETED"
    data = json.loads((tmp_path / "fit/model/model-bytes.json").read_bytes())
    assert data["intercept"] == 0 and all(w == 0 for w in data["weights"])


def test_raw_alpha_economic_units_and_horizon(base):
    p = model(base).predict(vector(base), evaluation_time=at(5020))
    spec = base["expression"].signal_graph.raw_alpha_specs[0]
    a = interpret_prediction(spec, p)
    assert a.value == p.value * 10000 and a.units == "BPS" and spec.cost_semantics == "GROSS"
    assert a.horizon_seconds == p.horizon_seconds == 1
    delayed = interpret_prediction(replace(spec, delay_us=5000, raw_alpha_spec_id=""), p)
    assert delayed.available_time == at(5025)
    with pytest.raises(ERROR): replace(spec, source_semantics="DIRECTIONAL_PROBABILITY", raw_alpha_spec_id="")
    with pytest.raises(ERROR): replace(spec, units="BPS", conversion="IDENTITY", raw_alpha_spec_id="")
    with pytest.raises(ERROR): interpret_prediction(replace(spec, horizon_seconds=5, raw_alpha_spec_id=""), p)


@pytest.mark.parametrize("operation,params,expected", [("IDENTITY", {}, 2), ("FIXED_SCALE", {"scale": 3}, 6),
    ("CLIP", {"lower": -1, "upper": 1}, 1), ("DEADBAND", {"threshold": 3}, 0), ("SIGN", {}, 1)])
def test_signal_transforms(base, operation, params, expected):
    runtime = SignalRuntime(single(base, operation, **params))
    s = runtime.evaluate(evaluation_time=at(5020), raw_alphas=[raw(base)])[0]
    assert s.value == expected
    assert s.representation == ("DIRECTION" if operation == "SIGN" else "EXPECTED_RETURN")


@pytest.mark.parametrize("confidence,reason", [(None, "CONFIDENCE_UNAVAILABLE"), (.6, "GATED"), (.9, "AVAILABLE")])
def test_confidence_gate_does_not_invent_confidence(base, confidence, reason):
    runtime = SignalRuntime(single(base, "CONFIDENCE_GATE", threshold=.8))
    s = runtime.evaluate(evaluation_time=at(5020), raw_alphas=[raw(base, confidence=confidence)])[0]
    assert s.missing_reason == reason and s.confidence == confidence


@pytest.mark.parametrize("operation", ["PERSISTENCE_GATE", "SMOOTH_CAUSAL"])
def test_bounded_state_causal_warmup_and_replay(base, operation):
    graph = single(base, operation, publications=2)
    def run():
        runtime = SignalRuntime(graph)
        first = runtime.evaluate(evaluation_time=at(5020), raw_alphas=[raw(base)])[0]
        waiting = runtime.evaluate(evaluation_time=at(5030))[0]
        second = runtime.evaluate(evaluation_time=at(5040), raw_alphas=[raw(base, 4., 5040)])[0]
        assert first.missing_reason == waiting.missing_reason == "WARMUP"
        assert second.value == (4 if operation == "PERSISTENCE_GATE" else 3)
        assert max(len(rows) for rows in runtime.history.values()) <= 2
        return runtime.observations
    assert run() == run()


def test_regime_gate_causal_only(base):
    raw_spec = base["expression"].signal_graph.raw_alpha_specs[0]
    regime = variant().regimes[0]
    n = node("out", "REGIME_GATE", raw_spec.raw_alpha_spec_id, regime_runtime_id=regime.regime_runtime_id, accepted_labels=("HIGH_STATE",))
    graph = SignalGraphSpec(raw_alpha_specs=(raw_spec,), nodes=(n,), output_names=("out",), regimes=(regime,))
    row = RegimeObservation(regime_spec_id=regime.regime["regime_spec_id"], regime_runtime_id=regime.regime_runtime_id,
        causality_class="CAUSAL_ONLINE", evaluation_time=at(5020), available_time=at(5020), scope=regime.scope,
        label="HIGH_STATE", score=104., source_factor_observation_ids=(vector(base)[0].factor_observation_id,),
        source_age_time=at(5020), previous_regime_observation_id=None, quality="HEALTHY", missing_reason="AVAILABLE")
    assert SignalRuntime(graph).evaluate(evaluation_time=at(5020), raw_alphas=[raw(base)], regimes=[row])[0].value == 2
    assert SignalRuntime(graph).evaluate(evaluation_time=at(5020), raw_alphas=[raw(base)])[0].value is None
    with pytest.raises(ERROR, match="ex-post"):
        SignalRuntime(graph).evaluate(evaluation_time=at(5020), raw_alphas=[raw(base)], regimes=[replace(row, causality_class="DESCRIPTIVE_EX_POST", regime_observation_id="")])
    with pytest.raises(ERROR):
        replace(graph, regimes=(replace(regime, causality_class="DESCRIPTIVE_EX_POST", regime_runtime_id=""),), signal_graph_id="")


def test_conflict_is_symmetric_and_channels_retained(base):
    a = base["expression"].signal_graph.raw_alpha_specs[0]
    b = replace(a, version="second-channel", raw_alpha_spec_id="")
    nodes = (node("a", "SIGN", a.raw_alpha_spec_id, representation="DIRECTION", units="DIRECTION"),
        node("b", "SIGN", b.raw_alpha_spec_id, representation="DIRECTION", units="DIRECTION"),
        SignalNodeSpec(name="conflict", operation="CONFLICT", inputs=("a", "b"), representation="DIRECTION", units="DIRECTION"))
    graph = SignalGraphSpec(raw_alpha_specs=(a, b), nodes=nodes, output_names=("a", "b", "conflict"), conflict_policy=ConflictPolicySpec(mode="ABSTAIN_ON_CONFLICT"))
    values = [raw(base, 2, spec=a), raw(base, -2, spec=b)]
    one = SignalRuntime(graph).evaluate(evaluation_time=at(5020), raw_alphas=values)
    assert one == SignalRuntime(graph).evaluate(evaluation_time=at(5020), raw_alphas=list(reversed(values)))
    assert [s.value for s in one] == [1, -1, None] and one[-1].missing_reason == "CONFLICT"
    b5 = replace(b, horizon_seconds=5, raw_alpha_spec_id="")
    nodes5 = (nodes[0], replace(nodes[1], inputs=(b5.raw_alpha_spec_id,), signal_node_id=""), nodes[2])
    with pytest.raises(ERROR, match="horizon"):
        replace(graph, raw_alpha_specs=(a, b5), nodes=nodes5, signal_graph_id="")
    separate = SignalGraphSpec(raw_alpha_specs=(a, b5), nodes=nodes5[:2], output_names=("a", "b"))
    assert {m[2] for m in separate.semantics().values()} == {1., 5}


def test_graph_cycles_hidden_dependencies_bounds_and_identity(base):
    graph = single(base, "IDENTITY")
    with pytest.raises(ERROR, match="cycle"):
        replace(graph, nodes=(replace(graph.nodes[0], inputs=("out",), signal_node_id=""),), signal_graph_id="")
    with pytest.raises(ERROR, match="unknown"):
        replace(graph, nodes=(replace(graph.nodes[0], inputs=("unknown",), signal_node_id=""),), signal_graph_id="")
    for operation, parameters in (("PYTHON", {}), ("IDENTITY", {"position_size": 1}), ("FIXED_SCALE", {"scale": float("nan")}), ("PERSISTENCE_GATE", {"publications": 257})):
        with pytest.raises(ERROR): single(base, operation, **parameters)
    for op, p in (("CONFIDENCE_GATE", "threshold"), ("DEADBAND", "threshold"), ("PERSISTENCE_GATE", "publications"), ("SMOOTH_CAUSAL", "publications")):
        one, two = (.1, .2) if p == "threshold" else (2, 3)
        assert single(base, op, **{p: one}).signal_graph_id != single(base, op, **{p: two}).signal_graph_id
    with pytest.raises(ERROR, match="capacity"):
        runtime = SignalRuntime(replace(graph, max_observations=1, signal_graph_id=""))
        runtime.evaluate(evaluation_time=at(5020), raw_alphas=[raw(base)])
        runtime.evaluate(evaluation_time=at(5040))


def test_nonfinite_math_explicit_missing(base):
    runtime = SignalRuntime(single(base, "FIXED_SCALE", scale=1e308))
    row = runtime.evaluate(evaluation_time=at(5020), raw_alphas=[raw(base, 1e308)])[0]
    assert row.value is None and row.missing_reason == "UNDEFINED"


def test_restart_from_anchor_with_exact_replay_checkpoint(base):
    def runtime(): return AlphaExpressionRuntime(base["expression"], **base["authority"], registry=base["registry"])
    partial = runtime()
    replay = partial.run(base["source"], stop_after=at(5040))
    restarted = runtime()
    restarted.run(base["source"], resume_boundary=partial.checkpoint(), replay_checkpoint=replay.checkpoint)
    assert _documents(restarted) == _documents(base["runtime"])


def test_prefix_future_facts_and_same_time_permutation(base):
    # Low-level replay helpers cannot publish official M8 evidence for changed snapshots.
    def outputs(events):
        source = EventReplaySource.synthetic(events)
        factor = ResearchRuntime(CompiledVariant(base["graph"].variant, base["registry"]), replay_input_id=source.source_id)
        EventBacktestEngine(ReplayConfig(at(5000), at(5300))).run(sources=[source], strategies=[ResearchObserver(factor)])
        m, signal = model(base), SignalRuntime(base["expression"].signal_graph)
        predictions, alphas = [], []
        for at_time in sorted({r.evaluation_time for r in factor.observations}):
            p = m.predict([r for r in factor.observations if r.available_time <= at_time], evaluation_time=at_time)
            predictions.append(p)
            a = interpret_prediction(base["expression"].signal_graph.raw_alpha_specs[0], p)
            alphas.append(a)
            signal.evaluate(evaluation_time=at_time, raw_alphas=[a])
        return predictions, alphas, signal.observations
    original = outputs(synthetic_events())
    changed = outputs(synthetic_events(future_delta=1000))
    for one, two in zip(original, changed):
        assert [r for r in one if r.available_time <= at(5060)] == [r for r in two if r.available_time <= at(5060)]
    permuted = sorted(synthetic_events(), key=lambda e: (e.available_time, e.event_id), reverse=False)
    assert outputs(permuted) == original


@pytest.mark.parametrize("target", ["model.json", "model-fit/model/model-bytes.json", "model-fit/inputs/training-observations.json", "expression/outputs/signals.json"])
def test_publication_rechecks_external_and_output_authority(base, tmp_path_factory, target):
    destination = tmp_path_factory.mktemp("copy") / "c"
    shutil.copytree(base["root"], destination)
    authority = dict(promotion_root=destination / "promotion", artifact_roots={"evidence": destination}, model_fit_root=destination / "model-fit", planner=planner(destination))
    # Publish before tampering, then verify against the relocated independent roots.
    runtime = AlphaExpressionRuntime(base["expression"], **authority, registry=base["registry"])
    runtime.run(base["source"])
    write_expression_bundle(runtime, destination / "expression")
    path = destination / target
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ERROR):
        verify_expression_bundle(destination / "expression", source=base["source"], registry=base["registry"], **authority)


def test_api_identity_and_frozen_upstream(base):
    from backtest import api
    from backtest.alpha.contracts import ModelSpec, ModelArtifact
    assert api.ModelSpec is ModelSpec and api.ModelArtifact is ModelArtifact
    assert api.PredictionObservation is PredictionObservation and api.SignalGraphSpec is SignalGraphSpec
    assert base["model"].model_spec.family == "RIDGE_LINEAR"


def test_audit_metadata_does_not_change_semantic_identity(base):
    artifact = replace(base["model"], trained_at_utc="2026-02-01T00:00:00Z")
    assert artifact.model_artifact_id == base["model"].model_artifact_id
    assert model(base, artifact=artifact).predict(vector(base), evaluation_time=at(5020)) == model(base).predict(vector(base), evaluation_time=at(5020))
    expression = base["expression"]
    relocated_bytes = replace(expression, promotion_bundle_id="promotion-bundle:" + "a" * 64,
        model_fit_bundle_id="model-fit-bundle:" + "b" * 64)
    assert relocated_bytes.alpha_expression_id == expression.alpha_expression_id
    with pytest.raises(ERROR, match="substitution"):
        AlphaExpressionRuntime(relocated_bytes, **base["authority"], registry=base["registry"])


def test_delayed_signal_does_not_publish_or_feed_downstream_early(base):
    spec = base["expression"].signal_graph.raw_alpha_specs[0]
    delayed = replace(node("delayed", "IDENTITY", spec.raw_alpha_spec_id), delay_us=5000, signal_node_id="")
    graph = SignalGraphSpec(raw_alpha_specs=(spec,), nodes=(delayed, node("consumer", "IDENTITY", "delayed")), output_names=("consumer",))
    runtime = SignalRuntime(graph)
    first = runtime.evaluate(evaluation_time=at(5020), raw_alphas=[raw(base)])
    assert len(first) == 1 and first[0].value is None and len(runtime.pending) == 1
    second = runtime.evaluate(evaluation_time=at(5025))
    assert len(second) == 2 and all(s.value == 2 for s in second)
    assert all(s.available_time >= at(5025) for s in second)
    with pytest.raises(ERROR, match="strictly"):
        runtime.evaluate(evaluation_time=at(5025))


@pytest.mark.parametrize("reference", ["../outside.json", "C:" + "/outside.json", "..\\outside.json"])
def test_publication_containment(base, tmp_path, reference):
    from backtest.alpha.evidence.storage import write_json
    manifest = {"labels": list(base["expression"].labels), "alpha_expression_id": base["expression"].alpha_expression_id,
        "source_id": base["source"].source_id, "end_time": at(5300), "files": {reference: "a" * 64}}
    manifest["expression_bundle_id"] = semantic_id("expression-bundle", manifest)
    write_json(tmp_path / "manifest.json", manifest)
    with pytest.raises(ERROR):
        verify_expression_bundle(tmp_path, source=base["source"], registry=base["registry"], **base["authority"])


def test_rehashed_forged_signal_still_fails_replay(base, tmp_path):
    destination = tmp_path / "pub"
    manifest = write_expression_bundle(base["runtime"], destination)
    path = destination / "outputs/signals.json"
    outputs = json.loads(path.read_bytes())
    index = next(i for i, r in enumerate(outputs) if r["value"] is not None)
    outputs[index] = replace(SignalObservation.from_record(outputs[index]), value=999, signal_observation_id="").to_record()
    payload = canonical_json_bytes(outputs)
    path.write_bytes(payload)
    manifest["files"]["outputs/signals.json"] = hashlib.sha256(payload).hexdigest()
    manifest["expression_bundle_id"] = semantic_id("expression-bundle", {k: v for k, v in manifest.items() if k != "expression_bundle_id"})
    (destination / "manifest.json").write_bytes(canonical_json_bytes(manifest))
    with pytest.raises(ERROR, match="replay verification"):
        verify_expression_bundle(destination, source=base["source"], registry=base["registry"], **base["authority"])
