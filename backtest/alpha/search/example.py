"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY; no winner or alpha claim.

python -m backtest.alpha.search.example --output <new diagnostic directory>
"""
from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path

import backtest
from backtest.discovery.code_provenance import research_operation
from backtest.alpha.architecture import InteractionSpec, SearchSpaceSpec
from backtest.discovery.models import CodeIdentity, EnvironmentIdentity, EvaluationUniverse, HypothesisRecord, StudyManifest
from backtest.discovery.research.assumptions import AssumptionManifest
from backtest.discovery.research.execution_plan import CampaignManifest, StudyExecutionPlan
from backtest.discovery.research.features import FeatureImplementation
from backtest.discovery.research.governance import GovernedStudySession
from backtest.discovery.research.information_coefficient import RegimeSpec
from backtest.discovery.trial_ledger import TrialLedger, ContaminationLedger
from backtest.factors.contracts import FactSourceSpec
from backtest.factors.engine import FactorDagEngine, FactorObserver
from backtest.factors.example import reference_binding, reference_graph
from backtest.factors.registry import FactorRegistry
from backtest.replay.example import at, instrument, observation
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from backtest.replay.sources import EventReplaySource
from .contracts import DataEligibilityPolicy, RegimeCondition, RegimeRuntimeSpec, ResearchSamplePolicy, SearchVariant, TransformSpec
from .governance import SearchPlanner, SearchExecutor, source_snapshot, write_search_artifacts
from .transforms import fit_transform, research_binding, training_snapshot, transform_binding


AUDIT = "2026-01-01T00:00:00.000000Z"
CODE = CodeIdentity("f" * 40, False)  # Fixture identity, never presented as a production Git attestation.
ENV = EnvironmentIdentity("3.11", "synthetic-fixture", {})


def hypothesis():
    return HypothesisRecord(1, "M6 causal machinery fixture", "deliberately constructed facts", "synthetic", "none",
        "engine validation only", "causal invariants", "causal invariants fail", ("not market evidence",), AUDIT, "READY_FOR_STUDY")


def assumptions():
    return AssumptionManifest(1, "AVAILABLE_TIME", "NO_RETURN_TARGET", "BACKWARD_ONLY", "EXPLICIT_NULL",
        {}, {}, {}, {}, {"method": "DESCRIPTIVE_ONLY"}, {}, {"environment": "SYNTHETIC_ONLY"},
        ("not market evidence",), "1", AUDIT, "NONE")


def base_components():
    owners = (instrument("BINANCE"), instrument("OKX"), instrument("BINANCE", "ETHUSDT"))
    sources = tuple(FactSourceSpec(1, "1", i, "TRADE", "price") for i in owners)
    bindings = []
    for name, owner in zip(("binance-btc", "okx-btc", "binance-eth"), owners):
        b = reference_binding(name, owner, max_age_us={"input": 100000})
        bindings.append(replace(b, implementation=FeatureImplementation("synthetic-reference", "1", "factors/reference.py"), binding_id=""))
    ports = [{"input": s.fact_source_id} for s in sources]
    return bindings, ports, sources


def transform(family, inputs, *, mode="FIXED", parameters=None, window_kind="NONE", window_size=0, lag_us=None):
    return TransformSpec(family=family, fitting_mode=mode, input_feature_ids=tuple(inputs), parameters=parameters or {},
        window_kind=window_kind, window_size=window_size, min_events=2 if mode == "CAUSAL_STATEFUL" else 1,
        max_events=64, lag_us=tuple(lag_us or [0] * len(inputs)), output_semantics="REGISTERED_SCALAR",
        quality_policy="CONSERVATIVE")


def variant(*, artifact=None, unsupported=False):
    bindings, ports, sources = base_components()
    ids = [b.feature.feature_id for b in bindings]
    transforms, interactions = {}, []
    for family, inputs, kwargs in (
        ("UNSUPPORTED" if unsupported else "LOG", (ids[0],), {}),
        ("RATIO", (ids[0], ids[1]), {}),
        ("PRODUCT", (ids[0], ids[2]), {}),
        ("CLIP_FIXED", (ids[0],), {"parameters": {"lower": 99, "upper": 104}}),
        ("ROLLING_MEAN", (ids[0],), {"mode": "CAUSAL_STATEFUL", "window_kind": "COUNT", "window_size": 3}),
        ("ROLLING_STD", (ids[0],), {"mode": "CAUSAL_STATEFUL", "window_kind": "TIME", "window_size": 100000}),
        ("EWMA", (ids[0],), {"mode": "CAUSAL_STATEFUL", "window_kind": "COUNT", "window_size": 3, "parameters": {"alpha": .5}})):
        spec = transform(family, inputs, **kwargs)
        b = transform_binding("m6-" + family.lower(), instrument("BINANCE"), spec, max_age_us=[200000] * len(inputs))
        bindings.append(b)
        ports.append({f"input{n}": fid for n, fid in enumerate(inputs)})
        transforms[b.feature.feature_id] = spec
    if artifact:
        b = transform_binding("m6-frozen-scaler", instrument("BINANCE"), artifact.spec, max_age_us=[100000], artifact=artifact)
        bindings.append(b)
        ports.append({"input0": ids[0]})
        transforms[b.feature.feature_id] = artifact.spec
    regime = RegimeRuntimeSpec(regime=RegimeSpec("synthetic-price-state", ("NORMAL", "HIGH_STATE")),
        family="EVENT_CONTEXT", causality_class="CAUSAL_ONLINE", input_feature_id=ids[0], scope=instrument("BINANCE"),
        low_threshold=101, high_threshold=103, minimum_duration_us=50000, delay_us=0, max_age_us=100000, quality_policy="CONSERVATIVE")
    for family, inputs, lag in (("CROSS_VENUE", (ids[0], ids[1]), (0, 0)), ("CROSS_ASSET", (ids[0], ids[2]), (0, 0)),
        ("LEAD_LAG", (ids[0], ids[1]), (0, 50000)), ("DIFFERENCE", (ids[0], ids[1]), (0, 0)),
        ("RATIO", (ids[0], ids[1]), (0, 0)), ("MULTIPLICATIVE", (ids[0], ids[1]), (0, 0)),
        ("CONDITIONAL", (ids[0], ids[1]), (0, 0))):
        params = dict(lag_us=lag, regime_runtime_id=regime.regime_runtime_id if family == "CONDITIONAL" else None,
                      accepted_labels=("HIGH_STATE",) if family == "CONDITIONAL" else None)
        b = research_binding("interaction-" + family.lower(), instrument("BINANCE"),
            dict(kind="INTERACTION", family=family, input_feature_ids=inputs, parameters=params), max_age_us=[100000, 100000])
        bindings.append(b)
        ports.append({"input0": inputs[0], "input1": inputs[1]})
        interactions.append(InteractionSpec(1, "1", b.feature, hypothesis().hypothesis_id, family, ("input0", "input1"), params))
    graph = replace(reference_graph(bindings, ports, sources), interactions=tuple(interactions), factor_graph_id="")
    return SearchVariant(graph=graph, bindings=tuple(bindings), sources=sources, transforms=transforms,
        artifacts=(artifact,) if artifact else (), regimes=(regime,), data_policy=DataEligibilityPolicy(healthy_only=False, max_age_us=100000),
        sample_policy=ResearchSamplePolicy(minimum_history_us=0, minimum_spacing_us=30000, split="EVALUATION", boundary=at(100),
            horizon_seconds=.01, embargo_seconds=.01, minimum_samples=3),
        regime_condition=None, output_feature_id=interactions[0].feature.feature_id,
        anchor=at(100), end=at(400), max_history=64, max_observations=4096)


def events(*, training=False):
    result = []
    for n, ms in enumerate((0, 20, 40) if training else (100, 120, 170, 190, 260, 310)):
        for venue, symbol, delta in (("BINANCE", "BTCUSDT", 0), ("OKX", "BTCUSDT", 1), ("BINANCE", "ETHUSDT", -70)):
            if not training and venue == "OKX" and ms in {100, 260, 310}: continue
            event = observation(ms, venue, symbol, price=100 + n + delta, ordinal=n)
            if not training and venue == "OKX" and ms == 190:
                event = replace(event, quality="DEGRADED", quality_reasons=("SYNTHETIC_DEGRADED",))
            result.append(event)
    return result


def register_bindings(registry, bindings):
    known = {b.binding_id for b in registry.bindings.records()}
    for binding in bindings:
        if binding.binding_id not in known:
            registry.register(binding, recorded_at=at(0))
            known.add(binding.binding_id)


def study_plan(v, snapshot, *, fit_request=None, feature_id=None):
    split = {"search_variant_id": v.search_variant_id} if v else {"stage": "TRANSFORM_FIT"}
    start, end = (v.anchor, v.end) if v else (snapshot.start_time, snapshot.end_time)
    binning = {"transform_fit": fit_request} if fit_request else {"method": "NONE"}
    study = StudyManifest(1, hypothesis().hypothesis_id, v.output_feature_id if v else feature_id,
        snapshot.dataset_snapshot_id, "M6_SYNTHETIC", EvaluationUniverse(snapshot.symbols, snapshot.venues, start, end),
        split, (), ("NOT_APPLICABLE",), binning, "EXPLICIT_NULL", AUDIT)
    a = assumptions()
    plan = StudyExecutionPlan(1, study.study_id, study.hypothesis_id, study.feature_id, study.dataset_snapshot_id,
        a.assumption_manifest_id, "AVAILABLE_TIME", [{"kind": "TRANSFORM_FIT" if fit_request else "FACTOR_DISTRIBUTION_NO_FORWARD_OUTCOME"}],
        split, binning, {}, {}, {}, {}, {}, "M6_DESCRIPTIVE_DISTRIBUTION_V1", 731)
    return study, plan, a


def search_registration(variants, source, *, parent=None, prior=(), reason=None, created=AUDIT):
    snapshot, _, _ = source_snapshot(source)
    plans, studies, variant_map, assumption_map = {}, {}, {}, {}
    for v in variants:
        s, p, a = study_plan(v, snapshot)
        plans[p.execution_plan_id], studies[p.execution_plan_id] = p, s
        variant_map[p.execution_plan_id], assumption_map[p.execution_plan_id] = v, a
    vectors = {pid: v.choices() for pid, v in variant_map.items()}
    from backtest.discovery.identity import canonical_json_bytes
    dimensions = {d: [json.loads(b) for b in sorted({canonical_json_bytes(vec[d]) for vec in vectors.values()})] for d in next(iter(vectors.values()))}
    # A catalogue item is deliberately never expanded into a variant.
    dimensions["windows"].append({"catalogue_only_window_us": 500000})
    campaign = CampaignManifest(1, "M6 bounded machinery demonstration", "M6_SYNTHETIC_FAMILY", tuple(plans),
        {"method": "DESCRIPTIVE_ONLY", "attempts_per_variant": 3}, created, "REGISTERED")
    space = SearchSpaceSpec(1, "1", campaign, dimensions, vectors, created, parent, prior, reason)
    return space, dict(variants=variant_map, plans=plans, studies=studies, assumptions=assumption_map, sources=[source])


@research_operation
def campaign(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    registry = FactorRegistry(root / "registry", Path(backtest.__file__).parent)
    ledger = TrialLedger(root / "trials")
    planner = SearchPlanner(root / "governance", trial_ledger=ledger, contamination_ledger=ContaminationLedger(root / "inspections.jsonl"))
    bindings, ports, sources = base_components()
    register_bindings(registry, bindings)
    training_source = EventReplaySource.synthetic(events(training=True))
    base = FactorDagEngine(reference_graph(bindings, ports, sources), registry, sources, anchor=at(0), replay_input_id=training_source.source_id)
    EventBacktestEngine(ReplayConfig(at(0), at(40))).run(sources=[training_source], strategies=[FactorObserver(base)])
    rows = [o for o in base.observations if o.feature_id == bindings[0].feature.feature_id]
    spec = transform("STANDARD_SCALER", [bindings[0].feature.feature_id], mode="TRAIN_FITTED")
    snapshot = training_snapshot(rows)
    fit_request = dict(transform_spec_id=spec.transform_spec_id, training_start=at(0), training_end=at(40), information_cutoff=at(50))
    study, plan, _ = study_plan(None, snapshot, fit_request=fit_request, feature_id=bindings[0].feature.feature_id)
    artifact = fit_transform(spec, rows, snapshot, planner=planner, session=GovernedStudySession(plan, study, ledger, planner.contamination, CODE, ENV),
        training_start=at(0), training_end=at(40), information_cutoff=at(50), audit_time=AUDIT)
    main = variant(artifact=artifact)
    healthy = replace(main, data_policy=DataEligibilityPolicy(healthy_only=True, max_age_us=100000), search_variant_id="")
    invalid = variant(unsupported=True)
    aborted = replace(main, sample_policy=replace(main.sample_policy, minimum_spacing_us=40000, sample_policy_id=""), search_variant_id="")
    unexecuted = replace(main, regime_condition=RegimeCondition(regime_runtime_id=main.regimes[0].regime_runtime_id, accepted_labels=("HIGH_STATE",)), search_variant_id="")
    all_variants = [main, healthy, invalid, aborted, unexecuted]
    for v in all_variants: register_bindings(registry, v.bindings)
    source = EventReplaySource.synthetic(events())
    space, registration = search_registration(all_variants, source)
    planner.register(space, **registration)
    executor = SearchExecutor(planner, registry, code_identity=CODE, environment_identity=ENV)
    pids = list(registration["plans"])
    results = [executor.execute(space.search_space_id, pid, source=source, audit_time=AUDIT) for pid in (pids[0], pids[0], pids[1], pids[2])]
    def interrupted():
        raise OSError("synthetic environment interruption")
    broken = EventReplaySource(interrupted, source.provenance, True)
    results.append(executor.execute(space.search_space_id, pids[3], source=broken, audit_time=AUDIT))
    audit = write_search_artifacts(planner, space.search_space_id, root / "artifacts")
    assert [r["status"] for r in results] == ["COMPLETED", "COMPLETED", "COMPLETED", "INVALID", "ABORTED"], results
    assert audit["counts"]["unexecuted"] == 1
    return dict(search_space_id=space.search_space_id, counts=audit["counts"], labels=audit["labels"], selected_ids=[])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    print(json.dumps(campaign(parser.parse_args().output), indent=2))
