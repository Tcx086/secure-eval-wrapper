"""M6 acceptance: causal values, complete attempts, frozen FIT/APPLY and lineage."""
import json
import math
import random
from dataclasses import replace
from itertools import groupby
from pathlib import Path

import backtest
import pytest

from backtest.alpha.architecture import SearchSpaceSpec
from backtest.alpha.search.contracts import (DataEligibilityPolicy, RegimeCondition, RegimeObservation,
    ResearchFactorObservation, SearchVariant, TransformArtifact)
from backtest.alpha.search.example import (AUDIT, CODE, ENV, base_components, campaign, events,
    register_bindings, search_registration, study_plan, transform, variant)
from backtest.alpha.search.governance import (SearchExecutor, SearchPlanner, fit_audit, record_exposure,
    search_audit, source_snapshot, write_search_artifacts, verify_search_artifacts)
from backtest.alpha.search.runtime import CompiledVariant, ResearchObserver, ResearchRuntime
from backtest.alpha.search.transforms import evaluate, fit_transform, training_snapshot, transform_binding
from backtest.discovery.identity import canonical_sha256
from backtest.discovery.models import InspectionRecord, InspectionType
from backtest.discovery.research.governance import GovernedStudySession
from backtest.discovery.research.multiple_testing import summarize_multiple_testing
from backtest.discovery.trial_ledger import TrialLedger, ContaminationLedger
from backtest.discovery.validation import DiscoveryValidationError
from backtest.factors.cache import FactorCache
from backtest.factors.contracts import FactorExecutionContext, FactorInput
from backtest.factors.engine import FactorDagEngine, FactorObserver
from backtest.factors.example import reference_graph
from backtest.factors.registry import FactorRegistry
from backtest.replay.contracts import TimerSpec
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from backtest.replay.example import at, instrument, observation
from backtest.replay.sources import EventReplaySource


@pytest.fixture(scope="module")
def machinery(tmp_path_factory):
    root = tmp_path_factory.mktemp("m6")
    registry = FactorRegistry(root / "r", Path(backtest.__file__).parent)
    v = variant()
    register_bindings(registry, v.bindings)
    return v, registry, CompiledVariant(v, registry)


def drive(compiled, rows=None, *, checkpoint=None, boundary=None, stop_after=None, cache=None):
    source = EventReplaySource.synthetic(events() if rows is None else rows)
    runtime = ResearchRuntime(compiled, replay_input_id=source.source_id, cache=cache)
    result = EventBacktestEngine(ReplayConfig(compiled.variant.anchor, compiled.variant.end)).run(
        sources=[source], strategies=[ResearchObserver(runtime, resume_boundary=boundary)],
        timers=[TimerSpec("end", compiled.variant.end, "synthetic-research-observer")],
        checkpoint=checkpoint, stop_after=stop_after)
    return runtime, result


def select(runtime, name, ms):
    fid = next(b.feature.feature_id for b in runtime.variant.bindings if b.feature.name == name)
    return next(o for o in runtime.observations if o.feature_id == fid and o.evaluation_time == at(ms))


def planner(root):
    return SearchPlanner(root / "g", trial_ledger=TrialLedger(root / "t"), contamination_ledger=ContaminationLedger(root / "i.jsonl"))


def registered(root, v, registry):
    p = planner(root)
    source = EventReplaySource.synthetic(events())
    space, registration = search_registration([v], source)
    p.register(space, **registration)
    executor = SearchExecutor(p, registry, code_identity=CODE, environment_identity=ENV)
    return p, source, space, registration, executor


@pytest.mark.parametrize("family,values,parameters,expected", [
    ("IDENTITY", [2], {}, 2), ("NEGATE", [2], {}, -2), ("ABS", [-2], {}, 2),
    ("LOG", [math.e], {}, 1), ("LOG1P", [0], {}, 0), ("CLIP_FIXED", [10], {"lower": 1, "upper": 4}, 4),
    ("FIXED_SCALE", [3], {"scale": 2}, 6), ("DIFFERENCE", [2, 3], {}, -1),
    ("RATIO", [2, 4], {}, .5), ("PRODUCT", [2, 4], {}, 8),
    ("RATIO", [2, 0], {}, None), ("LOG", [0], {}, None), ("LOG", [-1], {}, None), ("LOG1P", [-1], {}, None)])
def test_fixed_math_and_undefined(machinery, family, values, parameters, expected):
    v, _, _ = machinery
    spec = transform(family, [b.feature.feature_id for b in v.bindings[:len(values)]], parameters=parameters)
    b = transform_binding("scalar", instrument("BINANCE"), spec, max_age_us=[100000] * len(values))
    result = evaluate(FactorExecutionContext(b.feature.feature_id, at(100), b.operation, 0,
        {f"input{n}": FactorInput(value=x) for n, x in enumerate(values)}))
    assert result.value == pytest.approx(expected) if expected is not None else result.value is None
    assert result.missing_reason == ("AVAILABLE" if expected is not None else "UNDEFINED")


def test_causal_cross_venue_asset_irregular_lag_and_warmup(machinery):
    v, _, compiled = machinery
    runtime, result = drive(compiled)
    assert not result.decisions and not result.fills
    assert select(runtime, "interaction-cross_venue", 100).value is None
    assert select(runtime, "interaction-cross_venue", 120).value == -1
    assert select(runtime, "interaction-cross_asset", 120).value == 70
    assert select(runtime, "interaction-lead_lag", 120).value is None  # cutoff=70, no nearest future venue
    lagged = select(runtime, "interaction-lead_lag", 190)
    assert lagged.value == 1  # Binance=103 minus OKX available at120=102; NOT at170=103.
    right = select(runtime, "okx-btc", 120)
    assert lagged.ordered_input_observation_ids[1] == (right.factor_observation_id,)
    assert lagged.input_available_times["input1"] <= at(140)
    assert select(runtime, "interaction-cross_venue", 310).missing_reason in {"UPSTREAM_MISSING", "STALE_INPUT"}
    assert select(runtime, "interaction-cross_venue", 190).quality == "DEGRADED"
    assert select(runtime, "m6-rolling_mean", 120).missing_reason == "INSUFFICIENT_HISTORY"
    assert select(runtime, "m6-rolling_mean", 170).value == 101
    assert select(runtime, "m6-rolling_std", 190).missing_reason == "INSUFFICIENT_HISTORY"
    assert select(runtime, "m6-ewma", 170).value == 101.25
    assert select(runtime, "m6-log", 120).value == pytest.approx(math.log(101))
    assert select(runtime, "m6-log", 120).feature_id in compiled.prefix
    for row in runtime.observations:
        assert all(t <= row.evaluation_time for t in row.input_available_times.values())
        assert row.available_time >= row.evaluation_time
        if isinstance(row, ResearchFactorObservation):
            assert ResearchFactorObservation.from_record(row.to_record()) == row


def test_restart_prefix_and_cohort_permutations(machinery):
    _, _, compiled = machinery
    continuous, _ = drive(compiled)
    stopped, partial = drive(compiled, stop_after=at(190))
    resumed, _ = drive(compiled, checkpoint=partial.checkpoint, boundary=stopped.checkpoint())
    assert continuous.observations == resumed.observations
    assert continuous.regime_observations == resumed.regime_observations
    assert continuous.checkpoint() == resumed.checkpoint()
    prefix = lambda rows: [o for o in rows if o.available_time <= at(190)]
    assert prefix(continuous.observations) == stopped.observations
    changed = [e for e in events() if e.available_time <= at(190)] + [observation(260, price=999)]
    altered, _ = drive(compiled, changed)
    assert prefix(altered.observations) == prefix(continuous.observations)
    assert prefix(altered.regime_observations) == prefix(continuous.regime_observations)
    altered_prefix, _ = drive(compiled, changed, stop_after=at(190))
    assert altered_prefix.checkpoint() == stopped.checkpoint()
    rows = []
    rng = random.Random(73)
    for _, grouped in groupby(events(), key=lambda e: e.available_time):
        group = list(grouped)
        rng.shuffle(group)
        rows.extend(group)
    reordered, _ = drive(compiled, rows)
    assert reordered.observations == continuous.observations
    assert reordered.regime_observations == continuous.regime_observations
    with pytest.raises(DiscoveryValidationError, match="checkpoint replay diverged"):
        drive(compiled, checkpoint=partial.checkpoint, boundary={**stopped.checkpoint(), "state_sha256": "0" * 64})


def test_compiler_and_cache_do_not_confuse_pre_post_transform(machinery):
    v, registry, compiled = machinery
    assert CompiledVariant(v, registry).compiled_id == compiled.compiled_id
    assert SearchVariant.from_record(v.to_record()) == v
    reloaded = SearchVariant.from_record(json.loads(json.dumps(v.to_record(), sort_keys=True)))
    assert canonical_sha256(reloaded.choices()) == canonical_sha256(v.choices())
    cache = FactorCache(max_entries=1000)
    first, _ = drive(compiled, cache=cache)
    second, _ = drive(compiled, cache=cache)
    assert first.observations == second.observations
    raw, transformed = select(first, "binance-btc", 120), select(first, "m6-log", 120)
    assert raw.factor_observation_id != transformed.factor_observation_id and raw.value != transformed.value


def test_ex_post_hard_guards_and_regime_identity(machinery):
    v, registry, compiled = machinery
    ex_post = replace(v.regimes[0], causality_class="DESCRIPTIVE_EX_POST", regime_runtime_id="")
    bad = replace(v, regimes=(ex_post,), search_variant_id="")
    with pytest.raises(DiscoveryValidationError, match="ex-post"):
        CompiledVariant(bad, registry)
    runtime, _ = drive(compiled)
    causal = runtime.regime_observations[0]
    assert RegimeObservation.from_record(causal.to_record()) == causal
    descriptive = replace(causal, causality_class="DESCRIPTIVE_EX_POST", regime_observation_id="")
    with pytest.raises(DiscoveryValidationError, match="ex-post"):
        descriptive.require_online(at(400))
    with pytest.raises(DiscoveryValidationError, match="not yet available"):
        replace(causal, available_time=at(150), regime_observation_id="").require_online(at(120))
    assert select(runtime, "interaction-conditional", 120).value is None
    conditioned = select(runtime, "interaction-conditional", 190)
    assert conditioned.value == 103 and conditioned.research_lineage["regime_observation_id"] is not None
    assert replace(v.regimes[0], high_threshold=104, regime_runtime_id="").regime_runtime_id != v.regimes[0].regime_runtime_id


def test_policy_accounting_quality_age_spacing_regime_and_purge(machinery):
    v, registry, compiled = machinery
    permissive, _ = drive(compiled)
    strict_v = replace(v, data_policy=replace(v.data_policy, healthy_only=True, data_policy_id=""), search_variant_id="")
    strict, _ = drive(CompiledVariant(strict_v, registry))
    for runtime in (permissive, strict):
        a = runtime.filter_audit()
        assert a["before"] == a["accepted"] + a["rejected"] == len(runtime.decisions)
        assert a["reason_counts"]["SPACING"] > 0 and a["reason_counts"]["MAX_AGE"] > 0
        assert all(d["reasons"] or d["accepted"] for d in runtime.decisions)
    assert "QUALITY" in strict.filter_audit()["reason_counts"]
    conditioned = replace(v, regime_condition=RegimeCondition(regime_runtime_id=v.regimes[0].regime_runtime_id,
                          accepted_labels=("HIGH_STATE",)), search_variant_id="")
    r, _ = drive(CompiledVariant(conditioned, registry))
    assert r.filter_audit()["reason_counts"]["REGIME_CONDITION"] > 0
    training = replace(v, sample_policy=replace(v.sample_policy, split="TRAIN", boundary=at(200),
        horizon_seconds=.02, embargo_seconds=.01, minimum_history_us=30000, sample_policy_id=""), search_variant_id="")
    r, _ = drive(CompiledVariant(training, registry))
    assert r.filter_audit()["reason_counts"]["PURGE_EMBARGO"] > 0
    assert r.filter_audit()["reason_counts"]["MINIMUM_HISTORY"] > 0


@pytest.mark.parametrize("field,value", [("max_history", 1), ("max_observations", 1)])
def test_runtime_limits_fail_closed(machinery, field, value):
    v, registry, _ = machinery
    limited = replace(v, **{field: value}, search_variant_id="")
    with pytest.raises(DiscoveryValidationError, match="capacity"):
        drive(CompiledVariant(limited, registry))


@pytest.mark.parametrize("field,value", [("lag_us", (-1,)), ("parameters", {"best_threshold": 1}),
    ("parameters", {"nested": {"position_sizing": 2}}), ("window_kind", "CENTERED"), ("max_events", 10001)])
def test_transform_contract_rejections(machinery, field, value):
    v, _, _ = machinery
    spec = transform("IDENTITY", [v.bindings[0].feature.feature_id])
    with pytest.raises(DiscoveryValidationError):
        replace(spec, **{field: value}, transform_spec_id="")


def test_order_lag_and_parameters_change_identity(machinery):
    v, _, _ = machinery
    a, b = [x.feature.feature_id for x in v.bindings[:2]]
    first = transform("DIFFERENCE", [a, b])
    assert first.transform_spec_id != transform("DIFFERENCE", [b, a]).transform_spec_id
    assert first.transform_spec_id != transform("DIFFERENCE", [a, b], lag_us=[0, 1]).transform_spec_id
    square = transform("PRODUCT", [a, a])
    binding = transform_binding("square", instrument("BINANCE"), square, max_age_us=[100000, 100000])
    assert evaluate(FactorExecutionContext(binding.feature.feature_id, at(100), binding.operation, 0,
        {"input0": FactorInput(value=3), "input1": FactorInput(value=3)})).value == 9
    audit_graph = replace(v.graph, created_at_utc=AUDIT, factor_graph_id="")
    assert replace(v, graph=audit_graph, search_variant_id="").search_variant_id == v.search_variant_id
    with pytest.raises(TypeError): first.parameters["new"] = 1
    with pytest.raises(DiscoveryValidationError):
        SearchVariant.from_record({**v.to_record(), "max_history": 65})


def fit_fixture(tmp_path, registry, *, family="STANDARD_SCALER", bad_cutoff=False):
    bindings, ports, sources = base_components()
    register_bindings(registry, bindings)
    source = EventReplaySource.synthetic(events(training=True))
    engine = FactorDagEngine(reference_graph(bindings, ports, sources), registry, sources, anchor=at(0), replay_input_id=source.source_id)
    EventBacktestEngine(ReplayConfig(at(0), at(40))).run(sources=[source], strategies=[FactorObserver(engine)])
    rows = [r for r in engine.observations if r.feature_id == bindings[0].feature.feature_id]
    snapshot = training_snapshot(rows)
    spec = transform(family, [rows[0].feature_id], mode="TRAIN_FITTED", parameters={"quantile_count": 2} if family == "QUANTILE_EDGES" else {})
    cutoff = at(30) if bad_cutoff else at(50)
    request = dict(transform_spec_id=spec.transform_spec_id, training_start=at(0), training_end=at(40), information_cutoff=cutoff)
    study, plan, _ = study_plan(None, snapshot, fit_request=request, feature_id=rows[0].feature_id)
    p = planner(tmp_path)
    session = GovernedStudySession(plan, study, p.trials, p.contamination, CODE, ENV)
    if bad_cutoff:
        with pytest.raises(DiscoveryValidationError):
            fit_transform(spec, rows, snapshot, planner=p, session=session, training_start=at(0), training_end=at(40), information_cutoff=cutoff, audit_time=AUDIT)
        assert fit_audit(p)[0]["status"] == "INVALID"
        return
    artifact = fit_transform(spec, rows, snapshot, planner=p, session=session, training_start=at(0), training_end=at(40), information_cutoff=cutoff, audit_time=AUDIT)
    assert fit_audit(p)[0]["status"] == "COMPLETED"
    return artifact, p, rows


@pytest.mark.parametrize("family", ["STANDARD_SCALER", "QUANTILE_EDGES"])
def test_train_fit_freeze_apply_future_and_artifact_tampering(tmp_path, machinery, family):
    _, registry, _ = machinery
    artifact, _, rows = fit_fixture(tmp_path, registry, family=family)
    assert TransformArtifact.from_record(artifact.to_record()) == artifact
    changed_audit = replace(artifact, training_snapshot=replace(artifact.training_snapshot, cataloged_at_utc=AUDIT), transform_artifact_id="")
    assert changed_audit.transform_artifact_id == artifact.transform_artifact_id
    assert changed_audit.apply_record() == artifact.apply_record()
    with pytest.raises(DiscoveryValidationError, match="digest"):
        replace(artifact, fitted_parameters={"mean": 999}, transform_artifact_id="")
    b = transform_binding("frozen-" + family, instrument("BINANCE"), artifact.spec, max_age_us=[100000], artifact=artifact)
    context = FactorExecutionContext(b.feature.feature_id, at(100), b.operation, 0, {"input0": FactorInput(value=101)})
    first = evaluate(context)
    assert first.value == 0 if family == "STANDARD_SCALER" else first.value == 1
    saved = artifact.to_record()
    evaluate(replace(context, evaluation_time=at(200), inputs={"input0": FactorInput(value=999)}))
    assert artifact.to_record() == saved and evaluate(context) == first
    with pytest.raises(DiscoveryValidationError, match="later than training cutoff"):
        evaluate(replace(context, evaluation_time=at(40)))
    no_artifact = transform_binding("missing-fit", instrument("BINANCE"), artifact.spec, max_age_us=[100000])
    with pytest.raises(DiscoveryValidationError, match="frozen transform artifact"):
        evaluate(replace(context, operation=no_artifact.operation))
    assert artifact.input_observation_ids == tuple(r.factor_observation_id for r in rows)


def test_fit_future_information_is_invalid_and_accounted(tmp_path, machinery):
    fit_fixture(tmp_path, machinery[1], bad_cutoff=True)


def test_fitted_runtime_prefix_and_missing_fit_registration(tmp_path, machinery):
    _, registry, _ = machinery
    artifact, p, _ = fit_fixture(tmp_path / "fit", registry)
    v = variant(artifact=artifact)
    register_bindings(registry, v.bindings)
    compiled = CompiledVariant(v, registry)
    continuous, _ = drive(compiled)
    changed, _ = drive(compiled, [e for e in events() if e.available_time <= at(190)] + [observation(260, price=900)])
    assert [o for o in continuous.observations if o.available_time <= at(190)] == [o for o in changed.observations if o.available_time <= at(190)]
    assert select(continuous, "m6-frozen-scaler", 120).value == 0
    before = replace(v, anchor=at(40), search_variant_id="")
    with pytest.raises(DiscoveryValidationError, match="cutoff"):
        CompiledVariant(before, registry)
    source = EventReplaySource.synthetic(events())
    space, reg = search_registration([v], source)
    with pytest.raises(DiscoveryValidationError, match="fit provenance"):
        planner(tmp_path / "unregistered-fit").register(space, **reg)
    p.register(space, **reg)


def test_hysteresis_minimum_duration_and_delayed_regime(machinery):
    v, registry, _ = machinery
    rows = []
    for ms, price in ((100, 104), (120, 99), (170, 99), (190, 102), (260, 105)):
        rows += [observation(ms, price=price), observation(ms, "OKX", price=100), observation(ms, symbol="ETHUSDT", price=30)]
    runtime, _ = drive(CompiledVariant(v, registry), rows)
    labels = {r.evaluation_time: r.label for r in runtime.regime_observations}
    assert [labels[at(t)] for t in (100, 120, 170, 190, 260)] == ["HIGH_STATE", "HIGH_STATE", "NORMAL", "NORMAL", "HIGH_STATE"]
    # A policy can consume a delayed regime only once its publication is due.
    delayed = replace(v.regimes[0], delay_us=30000, regime_runtime_id="")
    from backtest.alpha.search.contracts import RegimeCondition
    # Retain the original dependency needed by the existing conditional interaction.
    vv = replace(v, regimes=(v.regimes[0], delayed), regime_condition=RegimeCondition(regime_runtime_id=delayed.regime_runtime_id,
        accepted_labels=("HIGH_STATE",)), search_variant_id="")
    runtime, _ = drive(CompiledVariant(vv, registry), rows)
    assert "REGIME_CONDITION" in runtime.decisions[0]["reasons"]
    assert all(r.available_time >= r.evaluation_time for r in runtime.regime_observations)


def test_unknown_inspection_ancestry_fails_closed(tmp_path, machinery):
    v, _, _ = machinery
    p = planner(tmp_path)
    source = EventReplaySource.synthetic(events())
    space, reg = search_registration([v], source)
    p.contamination.record(InspectionRecord(1, "dataset-snapshot:" + "a" * 64, at(100), at(400),
        "OTHER_FAMILY", "MANUAL_CHART_REVIEW", AUDIT))
    with pytest.raises(DiscoveryValidationError, match="unknown inspected dataset ancestry"):
        p.register(space, **reg)


def test_attempt_limits_and_explicit_crash_recovery(tmp_path, machinery):
    v, registry, _ = machinery
    p, source, space, reg, executor = registered(tmp_path, v, registry)
    pid = next(iter(reg["plans"]))
    def interrupted(): raise OSError("test interruption")
    broken = EventReplaySource(interrupted, source.provenance, True)
    first = executor.execute(space.search_space_id, pid, source=broken, audit_time=AUDIT)
    assert first["status"] == "ABORTED"
    # Simulate an abrupt process stop after the persisted join, before a result.
    from backtest.alpha.search.governance import _Entry
    s = GovernedStudySession(reg["plans"][pid], reg["studies"][pid], p.trials, p.contamination, CODE, ENV)
    s.register_and_start(registered_at_utc=AUDIT, started_at_utc=AUDIT)
    join = {k: first[k] for k in ("search_space_id", "search_variant_id", "execution_plan_id", "study_id")}
    join.update(trial_id=s.trial.trial_id, trial_sequence=s.trial.trial_sequence, session_id=s.trial.trial_id)
    p.bindings.append(_Entry(kind="ATTEMPT_BINDING", payload=join))
    assert search_audit(p, space.search_space_id)["counts"]["running"] == 1
    executor.abort_incomplete(s.trial.trial_id, audit_time=AUDIT, reason="explicit restart recovery")
    executor.execute(space.search_space_id, pid, source=broken, audit_time=AUDIT)
    with pytest.raises(DiscoveryValidationError, match="slots exhausted"):
        executor.execute(space.search_space_id, pid, source=source, audit_time=AUDIT)
    assert search_audit(p, space.search_space_id)["counts"]["aborted"] == 3


@pytest.mark.parametrize("fault", ["lag", "family", "scope", "regime"])
def test_registered_bad_interaction_is_invalid_with_reason(tmp_path, machinery, fault):
    v, registry, _ = machinery
    if fault == "regime":
        bad = replace(v, regimes=(), search_variant_id="")
    else:
        from backtest.alpha.architecture import InteractionSpec
        from backtest.alpha.search.transforms import research_binding
        selected = next(i for i in v.graph.interactions if i.family == "LEAD_LAG")
        old = next(b for b in v.bindings if b.feature.feature_id == selected.feature.feature_id)
        operation = json.loads(old.operation)
        if fault == "lag": operation["parameters"]["lag_us"] = [0, -1]
        if fault == "family": operation["family"] = "RESIDUAL"
        if fault == "scope":
            operation["family"] = "CROSS_ASSET"
            operation["parameters"]["lag_us"] = [0, 0]
        new = research_binding(old.feature.name, old.output_instrument, operation, max_age_us=[100000, 100000])
        bindings = tuple(new if b == old else b for b in v.bindings)
        ports = [v.graph.input_bindings[b.feature.feature_id] for b in v.bindings]
        interactions = tuple(InteractionSpec(1, "1", new.feature, selected.hypothesis_id, operation["family"],
            selected.input_sources, operation["parameters"]) if i == selected else i for i in v.graph.interactions)
        graph = replace(reference_graph(bindings, ports, v.sources), interactions=interactions, factor_graph_id="")
        bad = replace(v, graph=graph, bindings=bindings, search_variant_id="")
        register_bindings(registry, [new])
    p, source, space, reg, executor = registered(tmp_path, bad, registry)
    result = executor.execute(space.search_space_id, next(iter(reg["plans"])), source=source, audit_time=AUDIT)
    assert result["status"] == "INVALID" and result["reason"]
    assert search_audit(p, space.search_space_id)["counts"]["invalid"] == 1


def test_governed_attempts_unexecuted_failure_repetition_and_artifacts(tmp_path):
    report = campaign(tmp_path / "c")
    assert report["counts"] == dict(registered=5, executed=4, attempts=5, fit_attempts=1, attempts_including_fits=6, unexecuted=1, inspections=4,
        attempt_registered=0, running=0, completed=3, aborted=1, invalid=1)
    p = SearchPlanner(tmp_path / "c" / "governance", trial_ledger=TrialLedger(tmp_path / "c" / "trials"),
                      contamination_ledger=ContaminationLedger(tmp_path / "c" / "inspections.jsonl"))
    audit = search_audit(p, report["search_space_id"])
    assert audit["attempts"][0]["search_variant_id"] == audit["attempts"][1]["search_variant_id"]
    assert audit["attempts"][0]["trial_id"] != audit["attempts"][1]["trial_id"]
    assert all(len(a["status_history"]) == 2 for a in audit["attempts"])
    assert audit["multiplicity"]["raw_p_values"] == [None] * 5
    assert audit["multiplicity"]["registered_studies"] == 15
    assert audit["dimensions"]["windows"]["counts"]["catalogued"] > audit["dimensions"]["windows"]["counts"]["registered"]
    assert audit["selected_ids"] == [] and len(audit["transform_fits"]) == 1
    assert verify_search_artifacts(tmp_path / "c" / "artifacts")["search_space_id"] == report["search_space_id"]
    with pytest.raises(FileExistsError): write_search_artifacts(p, report["search_space_id"], tmp_path / "c" / "artifacts")
    result = audit["attempts"][0]["result"]
    file = p.root / result["companion"]
    file.write_bytes(file.read_bytes() + b" ")
    with pytest.raises(DiscoveryValidationError, match="SHA256"):
        search_audit(p, report["search_space_id"])


def test_trial_ids_status_history_replay_equal_across_fresh_ledgers(tmp_path, machinery):
    v, registry, _ = machinery
    reports = []
    for name in ("a", "b"):
        p, source, space, reg, executor = registered(tmp_path / name, v, registry)
        executor.execute(space.search_space_id, next(iter(reg["plans"])), source=source, audit_time=AUDIT)
        reports.append(search_audit(p, space.search_space_id)["attempts"])
    assert reports[0] == reports[1]


@pytest.mark.parametrize("kind", list(InspectionType))
def test_existing_exposure_vocabulary_is_reused(tmp_path, machinery, kind):
    v, _, _ = machinery
    p = planner(tmp_path)
    snapshot, _, _ = source_snapshot(EventReplaySource.synthetic(events()))
    study, plan, _ = study_plan(v, snapshot)
    session = GovernedStudySession(plan, study, p.trials, p.contamination, CODE, ENV)
    with pytest.raises(DiscoveryValidationError): record_exposure(session, kind, AUDIT)
    session.register_and_start(registered_at_utc=AUDIT, started_at_utc=AUDIT)
    record = record_exposure(session, kind, AUDIT)
    assert p.contamination.records() == [record]


def test_expansion_disclosure_family_and_repackaged_ancestry(tmp_path, machinery):
    v, registry, _ = machinery
    p, source, space, reg, executor = registered(tmp_path, v, registry)
    executor.execute(space.search_space_id, next(iter(reg["plans"])), source=source, audit_time=AUDIT)
    changed = replace(v, data_policy=DataEligibilityPolicy(healthy_only=True, max_age_us=99999), search_variant_id="")
    expanded, registration = search_registration([changed], source)
    with pytest.raises(DiscoveryValidationError, match="inspections"):
        p.register(expanded, **registration)
    prior = tuple(r.inspection_id for r in p.contamination.records())
    expanded, registration = search_registration([changed], source, prior=prior)
    with pytest.raises(DiscoveryValidationError, match="parent"):
        p.register(expanded, **registration)
    renamed_family = replace(expanded.campaign, family="WINNING_SUBFAMILY", campaign_id="")
    with pytest.raises(DiscoveryValidationError, match="family reset"):
        p.register(replace(expanded, campaign=renamed_family, search_space_id=""), **registration)
    expanded, registration = search_registration([changed], source, parent=space.search_space_id, prior=prior, reason="declared example expansion")
    p.register(expanded, **registration)
    audit = search_audit(p, expanded.search_space_id)
    assert audit["counts"]["registered"] == 2 and audit["counts"]["unexecuted"] == 1
    assert audit["multiplicity"]["registered_studies"] == 6
    snapshot, rows, _ = source_snapshot(source)
    renamed = replace(snapshot, dataset_name="repackaged-same-facts", dataset_snapshot_id="")
    p._lineage(renamed, [e.factual_id for e in rows])
    assert p.relevant_inspections([renamed.dataset_snapshot_id]) == p.contamination.records()
    assert p.program(space.search_space_id).payload["space"]["prior_inspection_ids"] == ()


def test_negative_registration_unknown_plan_duplicate_vector_undeclared_attempt(tmp_path, machinery):
    v, registry, _ = machinery
    p, source, space, reg, executor = registered(tmp_path, v, registry)
    with pytest.raises(DiscoveryValidationError, match="undeclared"):
        executor.execute(space.search_space_id, "execution-plan:" + "0" * 64, source=source, audit_time=AUDIT)
    assert p.trials.records() == []
    with pytest.raises(DiscoveryValidationError, match="unknown or omitted"):
        p.register(space, **{**reg, "plans": {}})
    record = space.to_record()
    pid = next(iter(record["variants"]))
    record["variants"][pid]["models"] = "unregistered"
    record["search_space_id"] = ""
    with pytest.raises(DiscoveryValidationError, match="outside"):
        SearchSpaceSpec(**record)
    second = "execution-plan:" + "1" * 64
    campaign_record = space.campaign.to_record()
    campaign_record.update(study_execution_plan_ids=[pid, second], campaign_id="")
    from backtest.discovery.research.execution_plan import CampaignManifest
    with pytest.raises(DiscoveryValidationError, match="duplicate variant"):
        replace(space, campaign=CampaignManifest(**campaign_record), variants={pid: v.choices(), second: v.choices()}, search_space_id="")


def test_missing_implementation_invalid_and_insufficient_completed(tmp_path, machinery):
    v, registry, _ = machinery
    empty = FactorRegistry(tmp_path / "empty", Path(backtest.__file__).parent)
    p, source, space, reg, executor = registered(tmp_path / "invalid", v, empty)
    result = executor.execute(space.search_space_id, next(iter(reg["plans"])), source=source, audit_time=AUDIT)
    assert result["status"] == "INVALID" and len(p.trials.records()) == 1
    insufficient = replace(v, sample_policy=replace(v.sample_policy, minimum_samples=100, sample_policy_id=""), search_variant_id="")
    p, source, space, reg, executor = registered(tmp_path / "insufficient", insufficient, registry)
    result = executor.execute(space.search_space_id, next(iter(reg["plans"])), source=source, audit_time=AUDIT)
    assert result["status"] == "COMPLETED" and result["result_status"] == "INSUFFICIENT_DATA"
    p.bindings.path.unlink()
    with pytest.raises(DiscoveryValidationError, match="incomplete"):
        search_audit(p, space.search_space_id)


def test_bh_existing_implementation_retains_missing_and_full_family():
    summary = summarize_multiple_testing(registered_studies=8, p_values=[.01, None, .04])
    assert summary.raw_p_values == (.01, None, .04)
    assert summary.bh_adjusted_p_values == (.08, None, .16)
    assert summary.missing_or_insufficient_tests == 6
