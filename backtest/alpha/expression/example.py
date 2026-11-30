"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY, including all M7 evidence.

python -m backtest.alpha.expression.example --output <new-explicit-directory>
"""
from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path

import backtest
from backtest.discovery.code_provenance import research_operation
from backtest.alpha.architecture import EvidenceGraphSpec
from backtest.alpha.contracts import ModelSpec
from backtest.alpha.evidence import (ComponentGraph, EvidenceScope, PromotionPolicySpec, SelectionPolicySpec,
    EvidenceResolver, record_selection, write_promotion_bundle)
from backtest.alpha.evidence.example import component_evidence, seal, audit_at
from backtest.alpha.evidence.search import compiled_identity
from backtest.alpha.search import CompiledVariant, ResearchRuntime
from backtest.alpha.search.example import (AUDIT, CODE, ENV, assumptions, hypothesis, register_bindings,
    search_registration, variant)
from backtest.alpha.search.governance import SearchPlanner, SearchExecutor, source_snapshot
from backtest.alpha.search.runtime import ResearchObserver
from backtest.discovery.models import StudyManifest, EvaluationUniverse
from backtest.discovery.research.execution_plan import StudyExecutionPlan
from backtest.discovery.research.features import FeaturePoint
from backtest.discovery.research.governance import GovernedStudySession
from backtest.discovery.research.outcomes import OutcomeSpec, evaluate_outcome
from backtest.discovery.trial_ledger import TrialLedger, ContaminationLedger
from backtest.factors.example import reference_graph
from backtest.factors.registry import FactorRegistry
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from backtest.replay.example import at, observation, instrument
from backtest.replay.sources import EventReplaySource
from .contracts import LABELS, ModelInputPolicy, RawAlphaSpec
from .model_runtime import bind_model
from .training import ModelFitPlan, _outcome_id, fit_model, model_training_snapshot
from .signal_graph import SignalNodeSpec, SignalGraphSpec
from .runtime import create_alpha_expression, AlphaExpressionRuntime
from .artifacts import write_expression_bundle, verify_expression_bundle


def synthetic_events(*, training=False, future_delta=0):
    rows = []
    times = (0, 1000, 2000, 3000) if training else (5000, 5020, 5040, 5060, 5200, 5300)
    for n, ms in enumerate(times):
        for venue, symbol, offset in (("BINANCE", "BTCUSDT", 0), ("OKX", "BTCUSDT", 1), ("BINANCE", "ETHUSDT", -70)):
            if not training and venue == "OKX" and ms in {5000, 5200, 5300}:
                continue
            row = observation(ms, venue, symbol, price=100 + n * n + offset + (future_delta if ms > 5060 else 0), ordinal=n)
            if not training and venue == "OKX" and ms == 5060:
                row = replace(row, quality="DEGRADED", quality_reasons=("SYNTHETIC_DEGRADED",))
            rows.append(row)
    return rows


def model_session(plan, planner):
    split = {"stage": "MODEL_FIT", "model_fit_plan_id": plan.model_fit_plan_id}
    s = plan.training_snapshot
    study = StudyManifest(1, hypothesis().hypothesis_id, plan.input_policy.ordered_feature_ids[0], s.dataset_snapshot_id,
        "M8_SYNTHETIC_MODEL_FIT", EvaluationUniverse(s.symbols, s.venues, s.start_time, s.end_time),
        split, (), (str(plan.model_spec.outcome.horizon_seconds),), {"method": "NONE"}, "EXPLICIT_NULL", AUDIT)
    execution = StudyExecutionPlan(1, study.study_id, study.hypothesis_id, study.feature_id, s.dataset_snapshot_id,
        assumptions().assumption_manifest_id, "AVAILABLE_TIME", [plan.model_spec.outcome.to_record()], split,
        {"model_fit_plan_id": plan.model_fit_plan_id}, {}, {}, {"minimum_samples": 2},
        {"model_input_policy_id": plan.input_policy.model_input_policy_id}, {}, "M8_MODEL_FIT_V1", plan.model_spec.random_seed)
    return GovernedStudySession(execution, study, planner.trials, planner.contamination, CODE, ENV)


@research_operation
def fixture(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    registry = FactorRegistry(root / "registry", Path(backtest.__file__).parent)
    planner = SearchPlanner(root / "governance", trial_ledger=TrialLedger(root / "trials"),
        contamination_ledger=ContaminationLedger(root / "inspections.jsonl"))
    broad = variant()
    cross = next(i for i in broad.graph.interactions if i.family == "CROSS_VENUE")
    bs = broad.bindings[:3] + tuple(b for b in broad.bindings if b.feature.feature_id == cross.feature.feature_id)
    graph = replace(reference_graph(bs, [broad.graph.input_bindings[b.feature.feature_id] for b in bs], broad.sources),
        interactions=(cross,), factor_graph_id="")
    selected = replace(broad, graph=graph, bindings=bs, transforms={}, regimes=(), artifacts=(),
        output_feature_id=cross.feature.feature_id, anchor=at(5000), end=at(5300),
        sample_policy=replace(broad.sample_policy, boundary=at(5000), horizon_seconds=1., sample_policy_id=""), search_variant_id="")
    register_bindings(registry, bs)
    _, graph_ids = compiled_identity(selected)
    policy = ModelInputPolicy(ordered_feature_ids=tuple(b.feature.feature_id for b in bs),
        inputs={b.feature.feature_id: dict(binding_id=b.binding_id, implementation_id=b.implementation.implementation_id,
            factor_graph_id=graph_ids[b.feature.feature_id], instrument=b.output_instrument.to_record(), max_age_us=100000) for b in bs},
        output_instrument=instrument("BINANCE"))
    train_variant = replace(selected, anchor=at(0), end=at(3000), search_variant_id="")
    train_source = EventReplaySource.synthetic(synthetic_events(training=True))
    training = ResearchRuntime(CompiledVariant(train_variant, registry), replay_input_id=train_source.source_id)
    EventBacktestEngine(ReplayConfig(at(0), at(3000))).run(sources=[train_source], strategies=[ResearchObserver(training)])
    rows = tuple(sorted((r for r in training.observations if r.evaluation_time <= at(2000)),
        key=lambda r: (r.evaluation_time, policy.ordered_feature_ids.index(r.feature_id))))
    outcome_spec = OutcomeSpec("FORWARD_SIMPLE_RETURN", "TRADE_PRICE", "AVAILABLE_TIME", 1., "FIRST_AT_OR_AFTER", .01)
    outcomes = []
    for row in rows:
        if row.feature_id != policy.ordered_feature_ids[0]:
            continue
        point = FeaturePoint(row.feature_id, row.instrument.symbol, row.instrument.venue, row.instrument.instrument_id,
            row.evaluation_time, row.available_time, row.value, row.source_factual_ids, row.source_time_start, row.source_time_end)
        outcomes.append(evaluate_outcome(point, [e.fact for e in synthetic_events(training=True)], outcome_spec))
    snapshot = model_training_snapshot(rows, outcomes)
    model_spec = ModelSpec(1, "M8_V1", graph.feature_set.feature_set_id, outcome_spec, "RIDGE_LINEAR",
        {"method": "M8_CENTERED_RIDGE_V1", "embargo_seconds": .01, "input_policy_id": policy.model_input_policy_id}, {"ridge_lambda": 1.}, 731)
    fit_plan = ModelFitPlan(model_spec=model_spec, feature_set=graph.feature_set, input_policy=policy, training_snapshot=snapshot,
        factor_observation_ids=tuple(r.factor_observation_id for r in rows), outcome_observation_ids=tuple(_outcome_id(o) for o in outcomes),
        training_start=at(0), training_end=at(2000), information_cutoff=at(4000), evaluation_start=at(5000))
    model = fit_model(fit_plan, rows, outcomes, planner=planner, session=model_session(fit_plan, planner), output_root=root / "model-fit", audit_time=AUDIT)
    payload = (root / "model-fit/model/model-bytes.json").read_bytes()
    with (root / "model.json").open("xb") as handle:
        handle.write(payload)
    source = EventReplaySource.synthetic(synthetic_events())
    space, registration = search_registration([selected], source, created=audit_at(1))
    planner.register(space, **registration)
    evaluation_snapshot, _, _ = source_snapshot(source)
    scope = EvidenceScope(snapshot=evaluation_snapshot,
        universe=EvaluationUniverse(evaluation_snapshot.symbols, evaluation_snapshot.venues, selected.anchor, selected.end),
        split=selected.sample_policy.to_record(), outcome=outcome_spec.to_record(), quality_policy_id=selected.data_policy.data_policy_id,
        sample_policy_id=selected.sample_policy.sample_policy_id, regime_ids=(), execution_profile="SYNTHETIC_RESEARCH_ONLY", contamination_class="PREVIOUSLY_SEEN")
    composition = ComponentGraph(hypothesis=hypothesis(), search_space=space, variant=selected, feature_set=graph.feature_set, model_artifact=model, scope=scope)
    selection_path = root / "selections.jsonl"
    selection = record_selection(planner, composition, SelectionPolicySpec(method="PREDECLARED_VARIANT_ID", component_graph_ids=(composition.component_graph_id,)),
        selected_at=audit_at(2), path=selection_path)
    executor = SearchExecutor(planner, registry, code_identity=CODE, environment_identity=ENV)
    result = executor.execute(space.search_space_id, next(iter(registration["plans"])), source=source, audit_time=audit_at(3))
    require_completed = result["status"] == "COMPLETED"
    assert require_completed, result
    context = dict(root=root, planner=planner, graph=composition, selection=selection, selection_path=selection_path,
        policy=PromotionPolicySpec(allowed_contamination=("PREVIOUSLY_SEEN",)), source=source)
    requests = [component_evidence(context, r["component_id"], context["policy"].role_requirements[r["role"]], "component-" + str(n))
        for n, r in enumerate(composition.components()) if r["role"] in {"PRIMITIVE", "INTERACTION", "MODEL"}]
    seal(context, requests)
    resolver = EvidenceResolver(context["index"], {"evidence": root})
    incomplete = replace(context["evidence"], links=tuple(l for l in context["evidence"].links if l.requirement.component_id != model.model_artifact_id), evidence_graph_id="")
    for name, evidence in (("incomplete", incomplete), ("promotion", context["evidence"])):
        run = resolver.resolve(composition, context["policy"], evidence, selection, search_artifact_id=context["search_artifact_id"])
        assert run.decision.payload["stage"] == ("EVIDENCE_INCOMPLETE" if name == "incomplete" else "MODEL_RESEARCH_ELIGIBLE"), run.decision
        write_promotion_bundle(run, root / name)
    binding = bind_model(model, policy)
    raw = RawAlphaSpec(model_spec_id=model_spec.model_spec_id, model_runtime_id=binding.model_runtime_id,
        instrument=policy.output_instrument, horizon_seconds=1., units="BPS", conversion="DECIMAL_TO_BPS")
    def node(name, op, source_name, **parameters):
        return SignalNodeSpec(name=name, operation=op, inputs=(source_name,), representation="EXPECTED_RETURN", units="BPS", parameters=parameters)
    signals = SignalGraphSpec(raw_alpha_specs=(raw,), nodes=(node("gross", "IDENTITY", raw.raw_alpha_spec_id),
        node("deadband", "DEADBAND", "gross", threshold=.01), node("persistent", "PERSISTENCE_GATE", "deadband", publications=2),
        node("confidence", "CONFIDENCE_GATE", "gross", threshold=.8)), output_names=("persistent", "confidence"))
    authority = dict(promotion_root=root / "promotion", artifact_roots={"evidence": root}, model_fit_root=root / "model-fit", planner=planner)
    expression = create_alpha_expression(**authority, binding=binding, signal_graph=signals)
    context.update(authority=authority, registry=registry, expression=expression, binding=binding, fit_plan=fit_plan,
        training_rows=rows, outcomes=outcomes, model=model, model_bytes=payload)
    return context


@research_operation
def campaign(root):
    context = fixture(root)
    runtime = AlphaExpressionRuntime(context["expression"], **context["authority"], registry=context["registry"])
    runtime.run(context["source"])
    manifest = write_expression_bundle(runtime, Path(root) / "expression")
    verify_expression_bundle(Path(root) / "expression", source=context["source"], registry=context["registry"], **context["authority"])
    return dict(labels=LABELS, stage=runtime.spec.stage, alpha_expression_id=runtime.spec.alpha_expression_id,
        expression_bundle_id=manifest["expression_bundle_id"], predictions=len(runtime.predictions), raw_alpha=len(runtime.raw_alphas),
        signals=len(runtime.signal.observations), missing_predictions=sum(p.value is None for p in runtime.predictions), orders=0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    print(json.dumps(campaign(parser.parse_args().output), indent=2))
