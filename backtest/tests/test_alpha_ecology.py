"""Deterministic synthetic metadata, not certified crowding evidence."""
from datetime import datetime, timedelta, timezone
import json

import numpy as np
import pytest

from backtest.alpha.evidence.contracts import CandidateRecordV2, LABELS, CEILING
from backtest.alpha.expression.contracts import ModelInputPolicy, ModelRuntimeBinding, RawAlphaSpec
from backtest.alpha.expression.runtime import AlphaExpressionSpec
from backtest.alpha.expression.signal_graph import SignalGraphSpec, SignalNodeSpec
from backtest.alpha.search.example import CODE, ENV
from backtest.discovery.code_provenance import runtime_code
from backtest.discovery.identity import semantic_id
from backtest.discovery.research.alpha_ecology import EcologyRules, AlphaEcologyEvidence, evaluate_alpha_ecology
from backtest.discovery.research.market_crowding import MarketCrowdingConfig, MarketDerivedCrowdingProxyEngine, MarketProxyObservation
from backtest.discovery.validation import DiscoveryValidationError
from backtest.factors.contracts import FactSourceSpec
from backtest.factors.example import reference_binding, reference_graph
from backtest.replay.example import instrument


AT = "2030-01-01T00:00:00Z"
def identity(prefix):
    return semantic_id(prefix, {"synthetic":prefix})


def candidate_inputs(depth=1, category="PUBLIC_UBIQUITOUS"):
    owner = instrument("BINANCE")
    source = FactSourceSpec(1, "1", owner, "TRADE", "price")
    bindings = tuple(reference_binding("factor-"+str(i), owner) for i in range(depth))
    ports = [{"input":source.fact_source_id if i == 0 else bindings[i-1].feature.feature_id} for i in range(depth)]
    graph = reference_graph(bindings, ports, (source,))
    refs = {name:identity(name.replace("_", "-")) for name in ("hypothesis", "factor_graph", "feature_set", "model_artifact", "campaign", "search_space", "search_variant", "selection_record", "component_graph", "requirement_closure", "evidence_graph", "resolved_evidence_graph", "promotion_policy", "promotion_decision")}
    refs.update(strategy=None, factor_graph=graph.factor_graph_id, feature_set=graph.feature_set.feature_set_id,
                evaluation_dataset=identity("dataset-snapshot"), scope=identity("evidence-scope"), universe=identity("evaluation-universe"))
    candidate = CandidateRecordV2(payload=dict(references=refs, code_identities=dict(model=CODE.to_record(),
        factor_runtime_code=[runtime_code()], resolver_runtime_code=runtime_code()), contamination_class="PREVIOUSLY_SEEN", labels=LABELS, ceiling=CEILING))
    b = bindings[-1]
    policy = ModelInputPolicy(ordered_feature_ids=(b.feature.feature_id,), inputs={b.feature.feature_id:dict(binding_id=b.binding_id,
        implementation_id=b.implementation.implementation_id, factor_graph_id=graph.factor_graph_id,
        instrument=owner.to_record(), max_age_us=100000)}, output_instrument=owner)
    runtime = ModelRuntimeBinding(model_artifact_id=refs["model_artifact"], model_family="RIDGE_LINEAR", artifact_format="M8_LINEAR_JSON_V1",
        implementation_reference="alpha/expression/model_runtime.py", implementation_sha256="a"*64, runtime_code=runtime_code(),
        code_identity=CODE.to_record(), environment_identity=ENV.to_record(), input_policy=policy, horizon_seconds=60.)
    raw = RawAlphaSpec(model_spec_id=identity("model-spec"), model_runtime_id=runtime.model_runtime_id, instrument=owner, horizon_seconds=60.)
    signals = SignalGraphSpec(raw_alpha_specs=(raw,), nodes=(SignalNodeSpec(name="gross", operation="IDENTITY", inputs=(raw.raw_alpha_spec_id,),
        representation="EXPECTED_RETURN", units="DECIMAL_RETURN"),), output_names=("gross",))
    expression = AlphaExpressionSpec(candidate_v2_id=candidate.candidate_v2_id, promotion_decision_id=refs["promotion_decision"],
        resolved_evidence_graph_id=refs["resolved_evidence_graph"], promotion_bundle_id=identity("promotion-bundle"), model_fit_bundle_id=identity("model-fit-bundle"),
        model_fit_plan_id=identity("model-fit-plan"), model_fit_trial_id=identity("trial"), model_runtime=runtime, signal_graph=signals)
    rules = EcologyRules(source_access={source.fact_source_id:dict(category=category, evidence="SYNTHETIC_ASSUMPTION")},
        public_visibility="HIGH", latency_sensitivity="LOW", capital_intensity="LOW", assessment_evidence=("SYNTHETIC_METADATA",))
    return dict(candidate=candidate, expression=expression, graph=graph, sources=(source,), rules=rules)


def market_evidence(independent=True):
    rng = np.random.default_rng(731)
    data = rng.normal(size=(256, 4))
    if not independent:
        data[:] = data[:, :1]
    start = datetime(2030, 1, 1, tzinfo=timezone.utc)
    labels = ("a", "b", "c", "d")
    rows = [MarketProxyObservation((start+timedelta(minutes=i)).isoformat(), (start+timedelta(minutes=i)).isoformat(),
            dict(zip(labels, map(float, row)))) for i,row in enumerate(data)]
    config = MarketCrowdingConfig(series_ids=labels, dataset_snapshot_ids=(identity("dataset-snapshot"),),
        diagnostic_family_id="ecology-synthetic", comparison_count=1, registered_dimensions=("series",), code_identity=CODE.to_record())
    return MarketDerivedCrowdingProxyEngine().evaluate(rows, config=config, created_at=AT)


def test_copyable_alpha_and_ttc_case_b():
    inputs = candidate_inputs()
    evidence = evaluate_alpha_ecology(**inputs)
    assert evidence.payload["metrics"]["copyability"]["value"] == "HIGH"
    assert evidence.payload["metrics"]["data_ubiquity"]["value"] == ("PUBLIC_UBIQUITOUS",)
    assert (evidence.payload["ttc"]["lower_bound"], evidence.payload["ttc"]["upper_bound"]) == (3, 12)
    assert evidence.payload["ttc"]["confidence"] == "LOW"
    assert AlphaEcologyEvidence.from_record(json.loads(json.dumps(evidence.to_record()))) == evidence


def test_low_crowding_structural_case_a_and_f2r0_preservation():
    market = market_evidence()
    before = market.to_record()
    evidence = evaluate_alpha_ecology(**candidate_inputs(depth=4), market=market)
    assert evidence.payload["metrics"]["implementation_barrier"]["value"] == "HIGH"
    assert evidence.payload["metrics"]["copyability"]["value"] == "LOW"
    assert evidence.payload["metrics"]["signal_simplicity"]["value"] == "LOW"
    assert market.correlation_concentration.effective_rank > 3.8
    assert market.to_record() == before
    assert before["ttc"] is None and before["competitor_positions_observed"] is False
    assert "crowding_score" not in evidence.payload


def test_unknown_ttc_with_market_only_or_missing_source_assessment():
    inputs = candidate_inputs()
    inputs["rules"] = EcologyRules(source_access={})
    evidence = evaluate_alpha_ecology(**inputs, market=market_evidence(False))
    assert evidence.payload["ttc"]["lower_bound"] is None
    assert evidence.payload["ttc"]["confidence"] == "UNKNOWN"
    assert evidence.payload["competitor_capital"] is None
    assert evidence.payload["metrics"]["effect_decay"]["value"] is None


def test_candidate_and_graph_substitution_rejected():
    inputs = candidate_inputs()
    inputs["graph"] = candidate_inputs(2)["graph"]
    with pytest.raises(DiscoveryValidationError, match="substitution"):
        evaluate_alpha_ecology(**inputs)


def test_source_inventory_and_identity_tampering_rejected():
    inputs = candidate_inputs()
    with pytest.raises(DiscoveryValidationError, match="inventory"):
        evaluate_alpha_ecology(**{**inputs, "sources":()})
    record = inputs["rules"].to_record()
    record["simple_factor_limit"] = 3
    with pytest.raises(DiscoveryValidationError):
        EcologyRules.from_record(record)
    with pytest.raises(TypeError):
        inputs["rules"].source_access["new"] = {}


def test_existing_m7_m8_admission_metadata_consumes_without_new_authority(tmp_path_factory):
    from backtest.alpha.expression.example import fixture
    from backtest.alpha.evidence.artifacts import verify_promotion_bundle
    c = fixture(tmp_path_factory.mktemp("m8") / "c")
    promotion = verify_promotion_bundle(c["authority"]["promotion_root"], artifact_roots=c["authority"]["artifact_roots"])
    variant = c["graph"].variant
    evidence = evaluate_alpha_ecology(candidate=promotion.candidate, expression=c["expression"], graph=variant.graph,
        sources=variant.sources, variant=variant, rules=EcologyRules(source_access={}))
    assert evidence.payload["candidate_id"] == promotion.candidate.candidate_v2_id
    assert evidence.payload["ttc"]["lower_bound"] is None
    assert evidence.payload["authority"] == "RESEARCH_ONLY_METADATA_DIAGNOSTIC"


def test_effect_decay_consumes_existing_rolling_ic_and_rejects_foreign_candidate():
    from backtest.discovery.research.information_coefficient import InformationCoefficientEngine, FixedWindowPolicy
    from backtest.tests.test_f2r0_information_coefficient import config, rows
    from backtest.discovery.research.alpha_ecology import effect_decay
    ic = InformationCoefficientEngine().evaluate(rows([1,2,3,4]*3, [1,2,3,4, 1,3,2,4, 4,3,2,1], spacing=60.),
        config=config(candidate_id=identity("candidate-v2"), dataset_snapshot_ids=(identity("dataset-snapshot"),),
                      rolling_policy=FixedWindowPolicy(240., minimum_samples=3)), created_at=AT)
    evidence = effect_decay(ic, ic.candidate_id, identity("dataset-snapshot"))
    assert evidence["value"] == pytest.approx(-2.)
    assert evidence["interpretation"] == "OBSERVED_EFFECT_DECAY"
    assert "REGIME_CHANGE" in evidence["crowding_interpretation"]
    with pytest.raises(DiscoveryValidationError):
        effect_decay(ic, "wrong-candidate", identity("dataset-snapshot"))
