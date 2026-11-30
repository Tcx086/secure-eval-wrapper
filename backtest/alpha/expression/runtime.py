"""Authenticated M7 entry and no-order M3/M6 companion integration."""
from __future__ import annotations

from dataclasses import dataclass

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.contracts import _Record, _as, ModelArtifact, FeatureSetSpec
from backtest.alpha.evidence.component_graph import ComponentGraph
from backtest.alpha.evidence.artifacts import verify_promotion_bundle
from backtest.alpha.evidence.search import compiled_identity
from backtest.alpha.evidence.storage import json_record
from backtest.alpha.search.contracts import require
from backtest.alpha.search.governance import source_snapshot
from backtest.alpha.search.runtime import CompiledVariant, ResearchRuntime
from backtest.discovery.identity import canonical_sha256
from backtest.replay.contracts import timestamp
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from .contracts import LABELS, STAGE, ModelRuntimeBinding, sid
from .model_runtime import FrozenModelRuntime
from .raw_alpha import interpret_prediction
from .signal_graph import SignalGraphSpec, SignalRuntime
from .training import verify_model_fit


@dataclass(frozen=True, kw_only=True)
class AlphaExpressionSpec(_Record):
    candidate_v2_id: str
    promotion_decision_id: str
    resolved_evidence_graph_id: str
    promotion_bundle_id: str
    model_fit_bundle_id: str
    model_fit_plan_id: str
    model_fit_trial_id: str
    model_runtime: ModelRuntimeBinding
    signal_graph: SignalGraphSpec
    stage: str = STAGE
    labels: tuple[str, ...] = LABELS
    schema_version: int = 1
    version: str = "1"
    alpha_expression_id: str = ""
    _id_field = "alpha_expression_id"
    _prefix = "alpha-expression"
    # Transport bundles include audit bytes. Semantic fit/candidate references below
    # bind the authority independently; exact bundle equality is still authenticated.
    _audit = ("promotion_bundle_id", "model_fit_bundle_id")
    _references = {"model_runtime": "model_runtime_id", "signal_graph": "signal_graph_id"}

    def __post_init__(self):
        for name, prefix in (("candidate_v2_id", "candidate-v2"), ("promotion_decision_id", "promotion-decision"),
            ("resolved_evidence_graph_id", "resolved-evidence-graph"), ("promotion_bundle_id", "promotion-bundle"), ("model_fit_bundle_id", "model-fit-bundle"),
            ("model_fit_plan_id", "model-fit-plan"), ("model_fit_trial_id", "trial")):
            sid(getattr(self, name), prefix)
        object.__setattr__(self, "model_runtime", _as(self.model_runtime, ModelRuntimeBinding, "model runtime"))
        object.__setattr__(self, "signal_graph", _as(self.signal_graph, SignalGraphSpec, "signal graph"))
        object.__setattr__(self, "labels", tuple(self.labels))
        require(self.stage == STAGE and self.labels == LABELS, "M8 research ceiling/labels required")
        require(all(a.model_runtime_id == self.model_runtime.model_runtime_id and
            a.horizon_seconds == self.model_runtime.horizon_seconds and a.instrument == self.model_runtime.input_policy.output_instrument
            for a in self.signal_graph.raw_alpha_specs), "alpha/model runtime or horizon substitution")
        self._finish()


@research_operation
def admit_alpha_expression(*, promotion_root, artifact_roots, model_fit_root, planner, binding, signal_graph):
    """Only this authenticated gate constructs official M8 research authority."""
    promotion = verify_promotion_bundle(promotion_root, artifact_roots=artifact_roots)
    require(promotion.decision.payload["stage"] == "MODEL_RESEARCH_ELIGIBLE", "M8 requires MODEL_RESEARCH_ELIGIBLE; incomplete candidate prohibited")
    artifact, plan, payload, manifest = verify_model_fit(model_fit_root, planner=planner)
    refs = promotion.candidate.payload["references"]
    require(refs["model_artifact"] == artifact.model_artifact_id == binding.model_artifact_id and
        refs["feature_set"] == plan.feature_set.feature_set_id and binding.input_policy == plan.input_policy,
        "candidate model/feature/input-policy substitution")
    require(timestamp(promotion.graph.scope.universe.start_time) >= plan.evaluation_start, "formal inference precedes registered evaluation period")
    require(promotion.graph.variant.anchor == timestamp(promotion.graph.scope.universe.start_time) and
        promotion.graph.variant.end == timestamp(promotion.graph.scope.universe.end_time), "V1 inference replay must match authenticated M7 evaluation range")
    FrozenModelRuntime(artifact, plan.feature_set, binding, payload)
    _, graph_ids = compiled_identity(promotion.graph.variant)
    bindings = {b.feature.feature_id: b for b in promotion.graph.variant.bindings}
    for fid, rule in binding.input_policy.inputs.items():
        b = bindings[fid]
        require(rule["binding_id"] == b.binding_id and rule["factor_graph_id"] == graph_ids[fid] and
            dict(rule["instrument"]) == b.output_instrument.to_record(), "candidate input composition substitution")
    require(all(a.model_spec_id == artifact.model_spec.model_spec_id for a in signal_graph.raw_alpha_specs), "raw alpha model substitution")
    available_regimes = {r.regime_runtime_id for r in promotion.graph.variant.regimes}
    require({r.regime_runtime_id for r in signal_graph.regimes} <= available_regimes, "regime outside M7 candidate governance")
    spec = AlphaExpressionSpec(candidate_v2_id=promotion.candidate.candidate_v2_id,
        promotion_decision_id=promotion.decision.promotion_decision_id,
        resolved_evidence_graph_id=promotion.resolved.resolved_graph_id,
        promotion_bundle_id=json_record(promotion_root, "manifest.json")["promotion_bundle_id"],
        model_fit_bundle_id=manifest["model_fit_bundle_id"], model_fit_plan_id=plan.model_fit_plan_id,
        model_fit_trial_id=json_record(model_fit_root, "audit/trial.json")["trial_id"], model_runtime=binding, signal_graph=signal_graph)
    return AdmittedAlphaExpression(spec=spec, graph=promotion.graph, artifact=artifact,
        feature_set=plan.feature_set, model_payload=payload.decode("utf-8"))


@dataclass(frozen=True, kw_only=True)
class AdmittedAlphaExpression(_Record):
    """Immutable admission receipt. Mutable replay state never belongs here."""
    spec: AlphaExpressionSpec
    graph: ComponentGraph
    artifact: ModelArtifact
    feature_set: FeatureSetSpec
    model_payload: str
    schema_version: int = 2
    version: str = "2"
    admission_id: str = ""
    _schema_version = 2
    _id_field = "admission_id"
    _prefix = "admitted-alpha-expression"

    def __post_init__(self):
        for name, cls in (("spec", AlphaExpressionSpec), ("graph", ComponentGraph),
                          ("artifact", ModelArtifact), ("feature_set", FeatureSetSpec)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        require(isinstance(self.model_payload, str), "admitted model bytes required")
        self.artifact.verify_bytes(self.model_payload.encode("utf-8"))
        require(self.spec.model_runtime.model_artifact_id == self.artifact.model_artifact_id == self.graph.model_artifact.model_artifact_id,
            "admitted model substitution")
        require(self.feature_set.feature_set_id == self.artifact.model_spec.feature_set_id,
            "admitted feature set substitution")
        self._finish()


def create_alpha_expression(**kwargs):
    return admit_alpha_expression(**kwargs).spec


class AlphaExpressionRuntime:
    @research_operation
    def __init__(self, spec, *, promotion_root, artifact_roots, model_fit_root, planner, registry):
        self.authorities = dict(promotion_root=promotion_root, artifact_roots=artifact_roots, model_fit_root=model_fit_root, planner=planner)
        admitted = admit_alpha_expression(**self.authorities, binding=spec.model_runtime, signal_graph=spec.signal_graph)
        require(admitted.spec == spec, "alpha expression candidate/authority substitution")
        self._initialize(admitted, registry)

    @classmethod
    def from_admitted(cls, admitted, registry):
        runtime = cls.__new__(cls)
        runtime.authorities = None  # A Shadow receipt cannot publish a new M8 promotion.
        runtime._initialize(admitted, registry)
        return runtime

    def _initialize(self, admitted, registry):
        self.spec, self.registry, self.graph = admitted.spec, registry, admitted.graph
        self.model = FrozenModelRuntime(admitted.artifact, admitted.feature_set,
            self.spec.model_runtime, admitted.model_payload.encode("utf-8"))
        self.signal = SignalRuntime(self.spec.signal_graph)
        self.factor = None
        self.reset()

    def reset(self, context=None):
        if self.factor is not None:
            self.factor.reset()
        self.signal.reset()
        self.predictions, self.raw_alphas, self.pending_predictions, self.pending_alpha = [], [], [], []
        self.evaluation_times, self.current_time, self.source_id = [], None, None
        self._regime_count, self._verified_boundary = 0, False

    def describe(self):
        return dict(strategy_id="synthetic-alpha-expression-observer", strategy_version="1",
            parameters={"alpha_expression_id": self.spec.alpha_expression_id})

    def checkpoint(self):
        require(self.current_time is not None, "no expression checkpoint boundary")
        state = dict(factor=self.factor.checkpoint(),
            predictions=[p.prediction_observation_id for p in self.predictions],
            raw_alphas=[a.raw_alpha_observation_id for a in self.raw_alphas],
            signals=[s.signal_observation_id for s in self.signal.observations],
            pending_predictions=[p.prediction_observation_id for p in self.pending_predictions],
            pending_alpha=[a.raw_alpha_observation_id for a in self.pending_alpha],
            pending_signals=[s.signal_observation_id for _, s in self.signal.pending],
            histories={key: [getattr(r, r._id_field) for r in rows] for key, rows in self.signal.history.items()},
            regime_latest={key: r.regime_observation_id for key, r in self.signal.regime_latest.items()},
            evaluations=self.signal.evaluations, evaluation_times=self.evaluation_times)
        return dict(alpha_expression_id=self.spec.alpha_expression_id, simulation_time=self.current_time, state_sha256=canonical_sha256(state))

    def on_cohort(self, cohort, market, portfolio):
        self.factor.evaluate(cohort, market)
        at = self.current_time = timestamp(cohort.simulation_time)
        require(len(self.evaluation_times) < 1000, "expression cohort capacity")
        self.evaluation_times.append(at)
        ids = set(self.model.binding.input_policy.ordered_feature_ids)
        rows = [r for r in self.factor.observations if r.feature_id in ids]
        self.pending_predictions.append(self.model.predict(rows, evaluation_time=at))
        due = [p for p in self.pending_predictions if p.available_time <= at]
        self.pending_predictions = [p for p in self.pending_predictions if p.available_time > at]
        for prediction in due:
            self.predictions.append(prediction)
            self.pending_alpha.extend(interpret_prediction(spec, prediction) for spec in self.spec.signal_graph.raw_alpha_specs)
        require(len(self.pending_predictions) + len(self.pending_alpha) <= 10000, "expression pending publication capacity")
        due_alpha = [a for a in self.pending_alpha if a.available_time <= at]
        self.pending_alpha = [a for a in self.pending_alpha if a.available_time > at]
        self.raw_alphas.extend(due_alpha)
        regimes = self.factor.regime_observations[self._regime_count:]
        self._regime_count = len(self.factor.regime_observations)
        wanted = {r.regime_runtime_id for r in self.spec.signal_graph.regimes}
        self.signal.evaluate(evaluation_time=at, raw_alphas=due_alpha, regimes=[r for r in regimes if r.regime_runtime_id in wanted])
        if self.resume_boundary and at >= self.resume_boundary["simulation_time"] and not self._verified_boundary:
            require(self.checkpoint() == self.resume_boundary, "expression restart diverged")
            self._verified_boundary = True
        return ()

    def run(self, source, *, stop_after=None, resume_boundary=None, replay_checkpoint=None):
        snapshot, _, source = source_snapshot(source)
        graph = self.graph
        require(snapshot.dataset_snapshot_id == graph.scope.snapshot.dataset_snapshot_id, "formal source outside authenticated M7 snapshot")
        self.factor = ResearchRuntime(CompiledVariant(graph.variant, self.registry), replay_input_id=source.source_id)
        self.resume_boundary = resume_boundary
        result = EventBacktestEngine(ReplayConfig(graph.variant.anchor, graph.variant.end)).run(sources=[source],
            strategies=[self], stop_after=stop_after, checkpoint=replay_checkpoint)
        require(resume_boundary is None or self._verified_boundary, "restart boundary not reached")
        self.source_id = source.source_id
        self._source = source
        require(not result.decisions and not result.fills and not result.trades, "M8 must end before trading decisions")
        return result
