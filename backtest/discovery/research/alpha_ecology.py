"""F3A structural research evidence. No promotion, portfolio or trading authority."""
from dataclasses import dataclass
from typing import Mapping

from backtest.alpha.contracts import _Record, _as, _mapping
from backtest.alpha.architecture import FactorGraphSpec
from backtest.alpha.evidence.contracts import CandidateRecordV2, _Document
from backtest.alpha.expression.runtime import AlphaExpressionSpec
from backtest.alpha.search.contracts import SearchVariant, require
from backtest.discovery.validation import require_text, utc_datetime
from backtest.factors.contracts import FactSourceSpec, integer
from .diagnostics_common import DiagnosticStatus
from .market_crowding import EvidenceTaxonomy


def metric(value, taxonomy, *, evidence=(), rule=None, **detail):
    return dict(value=value, evidence_taxonomy=EvidenceTaxonomy(taxonomy).value,
                evidence=list(evidence), rule=rule, **detail)


@dataclass(frozen=True, kw_only=True)
class EcologyRules(_Record):
    source_access: Mapping
    public_visibility: str = "UNKNOWN"
    latency_sensitivity: str = "UNKNOWN"
    capital_intensity: str = "UNKNOWN"
    assessment_evidence: tuple[str, ...] = ()
    simple_factor_limit: int = 2
    simple_depth_limit: int = 2
    high_barrier_depth: int = 4
    short_ttc_months: tuple[int, int] = (3, 12)
    long_ttc_months: tuple[int, int] = (12, 36)
    ttc_model_version: str = "STRUCTURAL_TTC_HEURISTIC_V1_UNCALIBRATED"
    schema_version: int = 1
    version: str = "1"
    ecology_rules_id: str = ""
    _id_field = "ecology_rules_id"
    _prefix = "ecology-rules"

    def __post_init__(self):
        for source, row in self.source_access.items():
            require(set(row) == {"category", "evidence"}, "source access schema")
            require(row["category"] in {"PUBLIC_UBIQUITOUS", "PUBLIC_SPECIALIZED", "VENUE_SPECIFIC",
                    "HARD_TO_RECONSTRUCT", "PROPRIETARY_REQUIRED", "UNKNOWN"}, "source category")
            require_text(source, field="fact source")
            require_text(row["evidence"], field="source assessment evidence")
        object.__setattr__(self, "source_access", _mapping(self.source_access, "source access", empty=True))
        object.__setattr__(self, "assessment_evidence", tuple(self.assessment_evidence))
        for value in self.assessment_evidence:
            require_text(value, field="assessment evidence")
        for name in ("public_visibility", "latency_sensitivity", "capital_intensity"):
            require(getattr(self, name) in {"LOW", "MODERATE", "HIGH", "UNKNOWN"}, name)
            require(getattr(self, name) == "UNKNOWN" or self.assessment_evidence, "assessment needs evidence")
        for name in ("simple_factor_limit", "simple_depth_limit", "high_barrier_depth"):
            integer(getattr(self, name), name, 1)
        require(self.high_barrier_depth > self.simple_depth_limit, "barrier depth ordering")
        for name in ("short_ttc_months", "long_ttc_months"):
            values = tuple(getattr(self, name))
            require(len(values) == 2, "TTC range")
            for v in values:
                integer(v, "TTC month", 1)
            require(values[0] < values[1], "TTC range order")
            object.__setattr__(self, name, values)
        require(self.ttc_model_version == "STRUCTURAL_TTC_HEURISTIC_V1_UNCALIBRATED", "unknown TTC model")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class TimeToCrowdEstimate(_Record):
    lower_bound: int | None
    upper_bound: int | None
    drivers: Mapping
    evidence: tuple[str, ...]
    model_version: str
    unit: str = "MONTHS"
    confidence: str = "UNKNOWN"
    evidence_taxonomy: str = "MODEL_INFERENCE"
    schema_version: int = 1
    version: str = "1"
    ttc_id: str = ""
    _id_field = "ttc_id"
    _prefix = "time-to-crowd"

    def __post_init__(self):
        require((self.lower_bound is None) == (self.upper_bound is None), "partial TTC range")
        require(self.unit == "MONTHS" and self.evidence_taxonomy == "MODEL_INFERENCE", "TTC semantics")
        require(self.confidence == ("UNKNOWN" if self.lower_bound is None else "LOW"), "uncalibrated TTC confidence")
        if self.lower_bound is not None:
            integer(self.lower_bound, "TTC lower", 1)
            integer(self.upper_bound, "TTC upper", 1)
            require(self.lower_bound < self.upper_bound and self.evidence, "TTC bounds/evidence")
        object.__setattr__(self, "drivers", _mapping(self.drivers, "TTC drivers"))
        object.__setattr__(self, "evidence", tuple(self.evidence))
        require_text(self.model_version, field="TTC model")
        self._finish()


@dataclass(frozen=True, kw_only=True)
class AlphaEcologyEvidence(_Document):
    evidence_id: str = ""
    _id_field = "evidence_id"
    _prefix = "alpha-ecology-evidence"


def effect_decay(ic, candidate_id, snapshot_id):
    """Chronological rolling IC change; no crowding attribution or fitted half-life."""
    if ic is None:
        return metric(None, "UNOBSERVABLE", rule="NO_CANDIDATE_IC_EVIDENCE")
    require(ic.candidate_id == candidate_id and snapshot_id in ic.dataset_snapshot_ids, "IC candidate/snapshot substitution")
    rows = sorted(ic.rolling_estimates, key=lambda r: utc_datetime(r.window_end, field="IC end"))
    valid = [r for r in rows if r.status is DiagnosticStatus.MEASURED and r.estimate is not None]
    change = None
    if ic.status is DiagnosticStatus.MEASURED and len(valid) >= 2:
        require(valid[0].window_end != valid[-1].window_end, "duplicate IC chronology")
        change = valid[-1].estimate - valid[0].estimate
    return metric(change, "MARKET_DERIVED_PROXY", evidence=(ic.evidence_id,), rule="LAST_MINUS_FIRST_ROLLING_IC",
                  interpretation="OBSERVED_EFFECT_DECAY" if change is not None and change < 0 else "NO_DECAY_CLAIM",
                  rolling_ic=[r.to_record() for r in rows], edge_half_life=None,
                  crowding_interpretation="UNKNOWN_REGIME_CHANGE_IS_A_CONFOUNDER")


def evaluate_alpha_ecology(*, candidate, expression, graph, sources, rules, market=None, ic=None, variant=None):
    """Inspect frozen metadata; this does not authenticate or promote an M7/M8 bundle."""
    candidate = _as(candidate, CandidateRecordV2, "candidate")
    expression = _as(expression, AlphaExpressionSpec, "expression")
    graph = _as(graph, FactorGraphSpec, "factor graph")
    rules = _as(rules, EcologyRules, "ecology rules")
    refs = candidate.payload["references"]
    require(expression.candidate_v2_id == candidate.candidate_v2_id and
            expression.promotion_decision_id == refs["promotion_decision"] and
            expression.resolved_evidence_graph_id == refs["resolved_evidence_graph"] and
            expression.model_runtime.model_artifact_id == refs["model_artifact"] and
            graph.factor_graph_id == refs["factor_graph"], "candidate/expression/graph substitution")
    sources = tuple(_as(s, FactSourceSpec, "factual source") for s in sources)
    facts = {s.fact_source_id: s for s in sources}
    require(len(facts) == len(sources) and set(facts) == set(graph.factual_source_ids), "exact factual source inventory required")
    roots = expression.model_runtime.input_policy.ordered_feature_ids
    require(set(roots) <= set(graph.input_bindings), "model inputs absent from factor graph")
    implementations = {f.feature_id:i.implementation_id for f,i in zip(graph.feature_set.features, graph.feature_set.implementations)}
    require(all(expression.model_runtime.input_policy.inputs[f]["implementation_id"] == implementations[f] for f in roots),
            "model input implementation substitution")
    require(set(rules.source_access) <= set(facts), "source access references unknown facts")
    regimes = {r.regime_runtime_id:r for r in expression.signal_graph.regimes}
    if variant is not None:
        from backtest.alpha.evidence.search import compiled_identity
        variant = _as(variant, SearchVariant, "search variant")
        require(variant.search_variant_id == refs["search_variant"] and variant.graph == graph and
                {s.fact_source_id for s in variant.sources} == set(facts), "variant substitution")
        _, graph_ids = compiled_identity(variant)
        bindings = {b.feature.feature_id:b for b in variant.bindings}
        require(all(expression.model_runtime.input_policy.inputs[f]["binding_id"] == bindings[f].binding_id and
                    expression.model_runtime.input_policy.inputs[f]["factor_graph_id"] == graph_ids[f] for f in roots),
                "model input binding substitution")
        regimes.update({r.regime_runtime_id:r for r in variant.regimes})
    used, depths, interactions = set(), {}, set()
    def visit(fid):
        if fid in used:
            return depths.get(fid, 0)
        used.add(fid)
        if fid in facts:
            return 0
        targets = tuple(graph.input_bindings[fid].values())
        depths[fid] = 1 + max((visit(t) for t in targets), default=0)
        if len(set(targets)) > 1:
            interactions.add(fid)
        return depths[fid]
    regime_roots = {r.input_feature_id for r in expression.signal_graph.regimes}
    require(regime_roots <= set(graph.input_bindings), "regime dependency absent from graph")
    depth = max(visit(fid) for fid in (*roots, *sorted(regime_roots)))
    factor_regimes = set()
    for _ in graph.input_bindings:
        selected = {i.parameters["regime_runtime_id"] for i in graph.interactions
                    if i.feature.feature_id in used and i.parameters.get("regime_runtime_id")}
        if selected <= factor_regimes:
            break
        factor_regimes |= selected
        for rid in selected & regimes.keys():
            depth = max(depth, visit(regimes[rid].input_feature_id))
    unresolved_regimes = sorted(factor_regimes - regimes.keys())
    signal_depths = dict.fromkeys((a.raw_alpha_spec_id for a in expression.signal_graph.raw_alpha_specs), 0)
    nodes = {n.name: n for n in expression.signal_graph.nodes}
    for name in expression.signal_graph.topological_order():
        signal_depths[name] = 1 + max(signal_depths[i] for i in nodes[name].inputs)
    signal_depth = max(signal_depths[n] for n in expression.signal_graph.output_names)
    access = {fid: dict(rules.source_access.get(fid, {"category": "UNKNOWN", "evidence": "MISSING_ASSESSMENT"})) for fid in sorted(used & facts.keys())}
    categories = {r["category"] for r in access.values()}
    if unresolved_regimes:
        categories.add("UNKNOWN")
    known = "UNKNOWN" not in categories
    simple = len(roots) <= rules.simple_factor_limit and depth <= rules.simple_depth_limit and signal_depth <= rules.simple_depth_limit and not interactions and not regime_roots and not factor_regimes
    barrier = ("HIGH" if depth >= rules.high_barrier_depth or categories & {"HARD_TO_RECONSTRUCT", "PROPRIETARY_REQUIRED"}
               or rules.latency_sensitivity == "HIGH" else "LOW" if known and simple and rules.latency_sensitivity == "LOW" else "UNKNOWN")
    copyability = "HIGH" if categories == {"PUBLIC_UBIQUITOUS"} and simple and barrier == "LOW" else "LOW" if barrier == "HIGH" else "UNKNOWN"
    provenance = (candidate.candidate_v2_id, expression.alpha_expression_id, graph.factor_graph_id, rules.ecology_rules_id)
    structural = lambda value, **kw: metric(value, "STRUCTURAL_INFERENCE", evidence=provenance, rule=rules.ecology_rules_id, **kw)
    decay = effect_decay(ic, candidate.candidate_v2_id, refs["evaluation_dataset"])
    if market is not None:
        require(refs["evaluation_dataset"] in market.dataset_snapshot_ids, "market snapshot substitution")
    drivers = dict(copyability=copyability, data_ubiquity=sorted(categories), implementation_barrier=barrier,
                   signal_simplicity="HIGH" if simple else "LOW", public_visibility=rules.public_visibility,
                   effect_decay=decay["value"], market_synchronization=None if market is None else market.pairwise_summary.mean)
    bounds = (None, None)
    # ponytail: broad uncalibrated structural prior; replace with a preregistered empirical model after certified studies.
    if known and rules.public_visibility != "UNKNOWN":
        if copyability == "HIGH" and rules.public_visibility == "HIGH":
            bounds = rules.short_ttc_months
        elif barrier == "HIGH":
            bounds = rules.long_ttc_months
    ttc = TimeToCrowdEstimate(lower_bound=bounds[0], upper_bound=bounds[1], drivers=drivers,
        evidence=provenance, model_version=rules.ttc_model_version, confidence="UNKNOWN" if bounds[0] is None else "LOW")
    metrics = dict(copyability=structural(copyability), data_ubiquity=structural(sorted(categories), sources=access),
        data_access_barrier=structural("HIGH" if categories & {"HARD_TO_RECONSTRUCT", "PROPRIETARY_REQUIRED"} else "LOW" if known else "UNKNOWN"),
        signal_simplicity=structural("HIGH" if simple else "LOW", model_input_count=len(roots), independence_assessed=False,
            factor_depth=depth, transform_depth=signal_depth, interaction_nodes=len(interactions),
            model_family=expression.model_runtime.model_family, feature_concentration=None),
        implementation_barrier=structural(barrier, source_kinds=sorted({facts[f].kind for f in access}),
            venues=sorted({facts[f].instrument.venue for f in access}), l3="DEFERRED"),
        effect_decay=decay, regime_dependence=structural(bool(regime_roots or factor_regimes),
            regime_ids=sorted(factor_regimes | {r.regime_runtime_id for r in expression.signal_graph.regimes}),
            unresolved_regime_ids=unresolved_regimes),
        market_synchronization=metric(None if market is None else market.pairwise_summary.mean,
            "MARKET_DERIVED_PROXY", evidence=() if market is None else (market.evidence_id,)),
        cross_venue_observability=structural(len({facts[f].instrument.venue for f in access}) > 1))
    for name in ("public_visibility", "latency_sensitivity", "capital_intensity"):
        metrics[name] = structural(getattr(rules, name), assessment_evidence=list(rules.assessment_evidence))
    return AlphaEcologyEvidence(payload=dict(candidate_id=candidate.candidate_v2_id, expression_id=expression.alpha_expression_id,
        dataset_snapshot_id=refs["evaluation_dataset"], instrument=expression.model_runtime.input_policy.output_instrument.to_record(),
        horizon_seconds=expression.model_runtime.horizon_seconds, source_ids=sorted(access), feature_ids=sorted(used - facts.keys()),
        rules=rules.to_record(), metrics=metrics, ttc=ttc.to_record(),
        market_evidence=None if market is None else market.to_record(), contamination_class=candidate.payload["contamination_class"],
        competitor_positions_observed=False, competitor_capital=None, authority="RESEARCH_ONLY_METADATA_DIAGNOSTIC"))
