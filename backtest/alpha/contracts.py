"""Frozen research compositions. Construction validates metadata; it never executes code."""
from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from typing import Any, ClassVar

from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.models import (
    CodeIdentity, DatasetSnapshot, EnvironmentIdentity, EvaluationUniverse,
    FeatureSpec, HypothesisRecord, StudyManifest, TrialRecord, TrialStatus,
)
from backtest.discovery.research.artifacts import StudyResultIdentity
from backtest.discovery.research.execution_plan import CampaignManifest, StudyExecutionPlan
from backtest.discovery.research.features import FeatureImplementation
from backtest.discovery.research.outcomes import OutcomeSpec
from backtest.discovery.validation import (
    DiscoveryValidationError, require_mapping, require_text, thaw_json,
    unique_text_tuple, utc_datetime, utc_text, validate_schema_version,
    validate_semantic_id, validate_sha256, validate_time_range,
)

# The existing campaign already owns plan membership and multiplicity. Keep its IDs.
CampaignSpec = CampaignManifest

_POLICY_KEYS = frozenset({
    "entry_threshold", "exit_condition", "cooldown", "position_size", "position_sizing",
    "sizing_rule", "stop_loss", "take_profit", "pnl", "pnl_parameters", "sharpe",
    "best_threshold", "trade_direction_threshold", "inventory_constraint",
})
_ROUTING_KEYS = frozenset({"order_routing", "account", "credentials", "api_key", "oms"})


def _mapping(value: Any, name: str, forbidden: frozenset[str] = frozenset(), *, empty=False):
    result = require_mapping(value, field=name, allow_empty=empty)

    def check(item):
        if isinstance(item, Mapping):
            if any(key.casefold() in forbidden for key in item):
                raise DiscoveryValidationError(f"{name} contains fields owned by another layer")
            for child in item.values():
                check(child)
        elif isinstance(item, tuple):
            for child in item:
                check(child)

    check(result)
    return result


def _as(value, cls, name):
    if isinstance(value, cls):
        return value
    if not isinstance(value, Mapping):
        raise DiscoveryValidationError(f"{name} requires {cls.__name__} or its record")
    try:
        return cls.from_record(value)
    except (TypeError, KeyError) as exc:
        raise DiscoveryValidationError(f"malformed {name}") from exc


def _sequence(value, cls, name):
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence) or not value:
        raise DiscoveryValidationError(f"{name} must be a non-empty sequence")
    return tuple(_as(item, cls, name) for item in value)


def _record_value(value):
    if hasattr(value, "to_record"):
        return value.to_record()
    if isinstance(value, (tuple, list)):
        return [_record_value(item) for item in value]
    return thaw_json(value)


def _positive(value, name):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise DiscoveryValidationError(f"{name} must be positive and finite")
    return float(value)


def _seed(value):
    if value is not None and (type(value) is not int or value < 0):
        raise DiscoveryValidationError("random_seed must be a non-negative integer or null")


class _Record:
    """Shared record plumbing; all identities still use Discovery canonical JSON."""
    _id_field: ClassVar[str]
    _prefix: ClassVar[str]
    _audit: ClassVar[tuple[str, ...]] = ()
    _references: ClassVar[Mapping[str, str]] = {}

    def to_record(self) -> dict[str, Any]:
        return {item.name: _record_value(getattr(self, item.name)) for item in fields(self)}

    def semantic_payload(self) -> dict[str, Any]:
        result = self.to_record()
        for name in (self._id_field, *self._audit):
            result.pop(name)
        for name, identity_field in self._references.items():
            result[name] = getattr(getattr(self, name), identity_field)
        return result

    def _finish(self):
        if getattr(self, "_schema_version", 1) == 1:
            validate_schema_version(self.schema_version)
        elif type(self.schema_version) is not int or self.schema_version != self._schema_version:
            raise DiscoveryValidationError("incompatible research schema; V1 requires its legacy verifier")
        require_text(self.version, field="version")
        expected = semantic_id(self._prefix, self.semantic_payload())
        supplied = getattr(self, self._id_field)
        if supplied != "":
            supplied = validate_semantic_id(supplied, prefix=self._prefix, field=self._id_field)
            if supplied != expected:
                raise DiscoveryValidationError(f"{self._id_field} does not match canonical semantics")
        object.__setattr__(self, self._id_field, expected)

    @classmethod
    def from_record(cls, record):
        if not isinstance(record, Mapping) or not record.get(cls._id_field):
            raise DiscoveryValidationError(f"loaded {cls.__name__} requires {cls._id_field}")
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError(f"malformed {cls.__name__} fields") from exc


@dataclass(frozen=True)
class FeatureSetSpec(_Record):
    schema_version: int
    name: str
    version: str
    features: tuple[FeatureSpec, ...]
    implementations: tuple[FeatureImplementation, ...]
    normalization_policy: str = "AS_REGISTERED"
    feature_set_id: str = ""
    _id_field = "feature_set_id"
    _prefix = "feature-set"

    def __post_init__(self):
        require_text(self.name, field="name")
        object.__setattr__(self, "features", _sequence(self.features, FeatureSpec, "features"))
        object.__setattr__(self, "implementations", _sequence(
            self.implementations, FeatureImplementation, "implementations"))
        if len(self.features) != len(self.implementations):
            raise DiscoveryValidationError("each ordered feature requires one implementation")
        unique_text_tuple([item.feature_id for item in self.features], field="features")
        unique_text_tuple([item.name.casefold() for item in self.features], field="feature names")
        if self.normalization_policy != "AS_REGISTERED":
            raise DiscoveryValidationError("normalization and transforms must be governed FeatureSpecs")
        self._finish()


@dataclass(frozen=True)
class ModelSpec(_Record):
    schema_version: int
    version: str
    feature_set_id: str
    outcome: OutcomeSpec
    family: str
    training_policy: Mapping[str, Any]
    hyperparameters: Mapping[str, Any]
    random_seed: int | None = None
    model_spec_id: str = ""
    _id_field = "model_spec_id"
    _prefix = "model-spec"

    def __post_init__(self):
        object.__setattr__(self, "feature_set_id", validate_semantic_id(
            self.feature_set_id, prefix="feature-set", field="feature_set_id"))
        object.__setattr__(self, "outcome", _as(self.outcome, OutcomeSpec, "outcome"))
        require_text(self.family, field="family")
        for name in ("training_policy", "hyperparameters"):
            object.__setattr__(self, name, _mapping(getattr(self, name), name,
                _POLICY_KEYS | _ROUTING_KEYS, empty=name == "hyperparameters"))
        _seed(self.random_seed)
        self._finish()


@dataclass(frozen=True)
class ModelArtifact(_Record):
    schema_version: int
    version: str
    model_spec: ModelSpec
    dataset_snapshot: DatasetSnapshot
    training_start: str
    training_end: str
    training_information_cutoff: str
    code_identity: CodeIdentity
    environment_identity: EnvironmentIdentity
    artifact_format: str
    artifact_sha256: str
    artifact_byte_size: int
    trained_at_utc: str
    model_artifact_id: str = ""
    _id_field = "model_artifact_id"
    _prefix = "model-artifact"
    _audit = ("trained_at_utc",)
    _references = {"model_spec": "model_spec_id", "dataset_snapshot": "dataset_snapshot_id"}

    def __post_init__(self):
        for name, cls in (("model_spec", ModelSpec), ("dataset_snapshot", DatasetSnapshot),
                          ("code_identity", CodeIdentity), ("environment_identity", EnvironmentIdentity)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        start, end = validate_time_range(self.training_start, self.training_end, prefix="training")
        object.__setattr__(self, "training_start", start)
        object.__setattr__(self, "training_end", end)
        cutoff = utc_text(self.training_information_cutoff, field="training_information_cutoff")
        if utc_datetime(cutoff, field="training_information_cutoff") < utc_datetime(end, field="training_end"):
            raise DiscoveryValidationError("training information cutoff cannot predate training end")
        object.__setattr__(self, "training_information_cutoff", cutoff)
        if (utc_datetime(start, field="training_start") < utc_datetime(self.dataset_snapshot.start_time, field="dataset.start")
                or utc_datetime(end, field="training_end") > utc_datetime(self.dataset_snapshot.end_time, field="dataset.end")):
            raise DiscoveryValidationError("training range must be contained in the frozen dataset")
        require_text(self.artifact_format, field="artifact_format")
        object.__setattr__(self, "artifact_sha256", validate_sha256(self.artifact_sha256, field="artifact_sha256"))
        if type(self.artifact_byte_size) is not int or self.artifact_byte_size <= 0:
            raise DiscoveryValidationError("artifact_byte_size must be a positive integer")
        object.__setattr__(self, "trained_at_utc", utc_text(self.trained_at_utc, field="trained_at_utc"))
        self._finish()

    def verify_bytes(self, payload: bytes) -> None:
        """Verify caller-supplied bytes without deserializing or fitting anything."""
        if (not isinstance(payload, bytes) or len(payload) != self.artifact_byte_size
                or hashlib.sha256(payload).hexdigest() != self.artifact_sha256):
            raise DiscoveryValidationError("fitted model bytes do not match frozen artifact")


@dataclass(frozen=True)
class SignalSpec(_Record):
    schema_version: int
    version: str
    model_spec_id: str
    representation: str
    horizon_seconds: float
    transformation: Mapping[str, Any]
    signal_id: str = ""
    _id_field = "signal_id"
    _prefix = "signal"

    def __post_init__(self):
        object.__setattr__(self, "model_spec_id", validate_semantic_id(
            self.model_spec_id, prefix="model-spec", field="model_spec_id"))
        if self.representation not in {"DIRECTION", "SCORE", "CONFIDENCE"}:
            raise DiscoveryValidationError("unsupported signal representation")
        object.__setattr__(self, "horizon_seconds", _positive(self.horizon_seconds, "horizon_seconds"))
        object.__setattr__(self, "transformation", _mapping(
            self.transformation, "transformation", _POLICY_KEYS | _ROUTING_KEYS))
        self._finish()


@dataclass(frozen=True)
class DecisionPolicySpec(_Record):
    schema_version: int
    version: str
    signal_ids: tuple[str, ...]
    implementation_reference: str
    implementation_sha256: str
    rules: Mapping[str, Any]
    policy_id: str = ""
    _id_field = "policy_id"
    _prefix = "decision-policy"

    def __post_init__(self):
        values = unique_text_tuple(self.signal_ids, field="signal_ids")
        values = [validate_semantic_id(value, prefix="signal", field="signal_ids[]") for value in values]
        object.__setattr__(self, "signal_ids", unique_text_tuple(values, field="signal_ids"))
        require_text(self.implementation_reference, field="implementation_reference")
        object.__setattr__(self, "implementation_sha256", validate_sha256(
            self.implementation_sha256, field="implementation_sha256"))
        object.__setattr__(self, "rules", _mapping(self.rules, "rules", _ROUTING_KEYS))
        self._finish()


@dataclass(frozen=True)
class StrategySpec(_Record):
    schema_version: int
    version: str
    feature_set: FeatureSetSpec
    model_artifact: ModelArtifact
    signal: SignalSpec
    policy: DecisionPolicySpec
    implementation_reference: str
    implementation_sha256: str
    factory_code_identity: CodeIdentity
    research_code_identity: CodeIdentity
    strategy_spec_id: str = ""
    _id_field = "strategy_spec_id"
    _prefix = "strategy-spec"
    _references = {"feature_set": "feature_set_id", "model_artifact": "model_artifact_id",
                   "signal": "signal_id", "policy": "policy_id"}

    def __post_init__(self):
        for name, cls in (("feature_set", FeatureSetSpec), ("model_artifact", ModelArtifact),
                          ("signal", SignalSpec), ("policy", DecisionPolicySpec),
                          ("factory_code_identity", CodeIdentity), ("research_code_identity", CodeIdentity)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        model = self.model_artifact.model_spec
        if model.feature_set_id != self.feature_set.feature_set_id:
            raise DiscoveryValidationError("model does not bind the supplied feature set")
        if self.signal.model_spec_id != model.model_spec_id:
            raise DiscoveryValidationError("signal does not bind the frozen model specification")
        if self.signal.horizon_seconds != model.outcome.horizon_seconds:
            raise DiscoveryValidationError("signal horizon disagrees with model outcome")
        # ponytail: one model/signal per strategy in V1; add an explicit graph when ensembles are needed.
        if self.policy.signal_ids != (self.signal.signal_id,):
            raise DiscoveryValidationError("policy must bind exactly the supplied signal")
        require_text(self.implementation_reference, field="implementation_reference")
        object.__setattr__(self, "implementation_sha256", validate_sha256(
            self.implementation_sha256, field="implementation_sha256"))
        self._finish()


@dataclass(frozen=True)
class CandidateRecord(_Record):
    schema_version: int
    version: str
    hypothesis: HypothesisRecord
    strategy: StrategySpec
    campaign: CampaignSpec
    evidence_study: StudyManifest
    evidence_plan: StudyExecutionPlan
    evidence_trial: TrialRecord
    evidence_result_id: str
    evidence_manifest_sha256: str
    evaluation_dataset: DatasetSnapshot
    universe: EvaluationUniverse
    execution_fidelity: str
    execution_assumptions: Mapping[str, Any]
    validation_standard_version: str
    frozen_at_utc: str
    random_seed: int | None = None
    candidate_id: str = ""
    _id_field = "candidate_id"
    _prefix = "candidate"
    _audit = ("frozen_at_utc",)
    _references = {
        "hypothesis": "hypothesis_id", "strategy": "strategy_spec_id", "campaign": "campaign_id",
        "evidence_study": "study_id", "evidence_plan": "execution_plan_id",
        "evidence_trial": "trial_id", "evaluation_dataset": "dataset_snapshot_id",
    }

    def __post_init__(self):
        for name, cls in (("hypothesis", HypothesisRecord), ("strategy", StrategySpec),
                          ("campaign", CampaignSpec), ("evidence_study", StudyManifest),
                          ("evidence_plan", StudyExecutionPlan), ("evidence_trial", TrialRecord),
                          ("evaluation_dataset", DatasetSnapshot), ("universe", EvaluationUniverse)):
            object.__setattr__(self, name, _as(getattr(self, name), cls, name))
        study, plan, trial = self.evidence_study, self.evidence_plan, self.evidence_trial
        if study.hypothesis_id != self.hypothesis.hypothesis_id:
            raise DiscoveryValidationError("candidate hypothesis disagrees with evidence study")
        for name in ("study_id", "hypothesis_id", "feature_id", "dataset_snapshot_id"):
            if getattr(plan, name) != getattr(study, name) or getattr(trial, name) != getattr(study, name):
                raise DiscoveryValidationError(f"candidate evidence disagrees on {name}")
        if study.discovery_t0_id is not None and trial.code_identity.discovery_t0_id != study.discovery_t0_id:
            raise DiscoveryValidationError("candidate evidence has mismatched Discovery T0")
        if plan.execution_plan_id not in self.campaign.study_execution_plan_ids:
            raise DiscoveryValidationError("evidence plan is not registered in the campaign")
        model_outcome = self.strategy.model_artifact.model_spec.outcome.to_record()
        if canonical_json_bytes(model_outcome) not in {
                canonical_json_bytes(item) for item in plan.outcome_specs}:
            raise DiscoveryValidationError("model outcome is not registered in the evidence plan")
        if trial.status is not TrialStatus.COMPLETED:
            raise DiscoveryValidationError("candidate evidence trial must be completed")
        feature_ids = [item.feature_id for item in self.strategy.feature_set.features]
        if study.feature_id not in feature_ids:
            raise DiscoveryValidationError("evidence feature is absent from the strategy feature set")
        implementation = self.strategy.feature_set.implementations[feature_ids.index(study.feature_id)]
        result = StudyResultIdentity(
            execution_plan_id=plan.execution_plan_id, trial_id=trial.trial_id,
            dataset_snapshot_id=study.dataset_snapshot_id,
            feature_implementation_id=implementation.implementation_id,
            assumption_manifest_id=plan.assumption_manifest_id,
            code_identity=trial.code_identity.to_record(), random_seed=plan.random_seed,
        )
        supplied = validate_semantic_id(self.evidence_result_id, prefix="study-result", field="evidence_result_id")
        if supplied != result.result_id:
            raise DiscoveryValidationError("evidence result does not bind candidate provenance")
        object.__setattr__(self, "evidence_result_id", supplied)
        object.__setattr__(self, "evidence_manifest_sha256", validate_sha256(
            self.evidence_manifest_sha256, field="evidence_manifest_sha256"))
        dataset, universe = self.evaluation_dataset, self.universe
        if (not set(universe.symbols) <= set(dataset.symbols)
                or not set(universe.venues) <= set(dataset.venues)
                or utc_datetime(universe.start_time, field="universe.start") < utc_datetime(dataset.start_time, field="dataset.start")
                or utc_datetime(universe.end_time, field="universe.end") > utc_datetime(dataset.end_time, field="dataset.end")):
            raise DiscoveryValidationError("candidate universe is outside the evaluation snapshot")
        if utc_datetime(universe.start_time, field="universe.start") <= utc_datetime(
                self.strategy.model_artifact.training_information_cutoff, field="training_information_cutoff"):
            raise DiscoveryValidationError("candidate evaluation must follow all frozen training information")
        if self.execution_fidelity not in {"L0", "L1", "L2", "L3", "L4"}:
            raise DiscoveryValidationError("unknown execution fidelity declaration")
        object.__setattr__(self, "execution_assumptions", _mapping(
            self.execution_assumptions, "execution_assumptions", _ROUTING_KEYS))
        require_text(self.validation_standard_version, field="validation_standard_version")
        object.__setattr__(self, "frozen_at_utc", utc_text(self.frozen_at_utc, field="frozen_at_utc"))
        _seed(self.random_seed)
        self._finish()
