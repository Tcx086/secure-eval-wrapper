from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Sequence

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import (
    DiscoveryValidationError, require_mapping, require_text, thaw_json, utc_text,
    validate_schema_version, validate_semantic_id,
)

from .assumptions import ResearchClock, enum_value
from .assumptions import AssumptionManifest
from backtest.discovery.models import StudyManifest


def _sid(value: str, prefix: str, field: str) -> str:
    return validate_semantic_id(value, prefix=prefix, field=field)


@dataclass(frozen=True)
class StudyExecutionPlan:
    schema_version: int
    study_id: str
    hypothesis_id: str
    feature_id: str
    dataset_snapshot_id: str
    assumption_manifest_id: str
    research_clock: ResearchClock | str
    outcome_specs: Sequence[Mapping[str, Any]]
    split_spec: Mapping[str, Any]
    binning_spec: Mapping[str, Any]
    stability_spec: Mapping[str, Any]
    falsification_spec: Mapping[str, Any]
    minimum_sample_policy: Mapping[str, Any]
    quality_eligibility: Mapping[str, Any]
    overlap_policy: Mapping[str, Any]
    result_policy_version: str
    random_seed: int | None = None
    execution_plan_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        for name, prefix in (("study_id", "study"), ("hypothesis_id", "hypothesis"), ("feature_id", "feature"), ("dataset_snapshot_id", "dataset-snapshot"), ("assumption_manifest_id", "assumption-manifest")):
            object.__setattr__(self, name, _sid(getattr(self, name), prefix, name))
        object.__setattr__(self, "research_clock", enum_value(self.research_clock, ResearchClock, "research_clock"))
        if isinstance(self.outcome_specs, (str, bytes)) or not self.outcome_specs:
            raise DiscoveryValidationError("outcome_specs must be a non-empty sequence")
        object.__setattr__(self, "outcome_specs", tuple(require_mapping(value, field="outcome_specs[]") for value in self.outcome_specs))
        for name in ("split_spec", "binning_spec", "stability_spec", "falsification_spec", "minimum_sample_policy", "quality_eligibility", "overlap_policy"):
            object.__setattr__(self, name, require_mapping(getattr(self, name), field=name, allow_empty=True))
        if self.random_seed is not None and (type(self.random_seed) is not int or self.random_seed < 0):
            raise DiscoveryValidationError("random_seed must be a non-negative integer or null")
        object.__setattr__(self, "result_policy_version", require_text(self.result_policy_version, field="result_policy_version"))
        expected = semantic_id("execution-plan", self.semantic_payload())
        if self.execution_plan_id:
            supplied = _sid(self.execution_plan_id, "execution-plan", "execution_plan_id")
            if supplied != expected:
                raise DiscoveryValidationError("execution_plan_id does not match canonical plan")
        object.__setattr__(self, "execution_plan_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version, "study_id": self.study_id,
            "hypothesis_id": self.hypothesis_id, "feature_id": self.feature_id,
            "dataset_snapshot_id": self.dataset_snapshot_id,
            "assumption_manifest_id": self.assumption_manifest_id,
            "research_clock": self.research_clock.value,
            "outcome_specs": [thaw_json(value) for value in self.outcome_specs],
            "split_spec": thaw_json(self.split_spec), "binning_spec": thaw_json(self.binning_spec),
            "stability_spec": thaw_json(self.stability_spec), "falsification_spec": thaw_json(self.falsification_spec),
            "minimum_sample_policy": thaw_json(self.minimum_sample_policy),
            "quality_eligibility": thaw_json(self.quality_eligibility),
            "overlap_policy": thaw_json(self.overlap_policy), "random_seed": self.random_seed,
            "result_policy_version": self.result_policy_version,
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "execution_plan_id": self.execution_plan_id}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "StudyExecutionPlan":
        forbidden = {"results", "observed_results", "verdict", "mean", "mean_return", "median",
                     "effect", "effect_size", "p_value", "t_stat", "sample_count", "best_threshold",
                     "best_horizon", "best_bin"}
        if forbidden.intersection(record):
            raise DiscoveryValidationError("StudyExecutionPlan contains observed result fields")
        if not record.get("execution_plan_id"):
            raise DiscoveryValidationError("loaded StudyExecutionPlan is missing execution_plan_id")
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed StudyExecutionPlan") from exc


class CampaignStatus(str, Enum):
    REGISTERED = "REGISTERED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    ABORTED = "ABORTED"
    INVALID = "INVALID"


@dataclass(frozen=True)
class CampaignManifest:
    schema_version: int
    title: str
    family: str
    study_execution_plan_ids: Sequence[str]
    multiple_testing_policy: Mapping[str, Any]
    created_at_utc: str
    status: CampaignStatus | str
    campaign_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        object.__setattr__(self, "title", require_text(self.title, field="title"))
        object.__setattr__(self, "family", require_text(self.family, field="family"))
        if isinstance(self.study_execution_plan_ids, (str, bytes)) or not self.study_execution_plan_ids:
            raise DiscoveryValidationError("study_execution_plan_ids must not be empty")
        plan_ids = tuple(_sid(value, "execution-plan", "study_execution_plan_ids[]") for value in self.study_execution_plan_ids)
        if len(plan_ids) != len(set(plan_ids)):
            raise DiscoveryValidationError("campaign cannot repeat an execution plan")
        object.__setattr__(self, "study_execution_plan_ids", plan_ids)
        object.__setattr__(self, "multiple_testing_policy", require_mapping(self.multiple_testing_policy, field="multiple_testing_policy"))
        object.__setattr__(self, "created_at_utc", utc_text(self.created_at_utc, field="created_at_utc"))
        object.__setattr__(self, "status", enum_value(self.status, CampaignStatus, "campaign status"))
        expected = semantic_id("campaign", self.semantic_payload())
        if self.campaign_id and _sid(self.campaign_id, "campaign", "campaign_id") != expected:
            raise DiscoveryValidationError("campaign_id does not match planned campaign")
        object.__setattr__(self, "campaign_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {"schema_version": self.schema_version, "title": self.title, "family": self.family,
                "study_execution_plan_ids": list(self.study_execution_plan_ids),
                "multiple_testing_policy": thaw_json(self.multiple_testing_policy)}

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "campaign_id": self.campaign_id,
                "created_at_utc": self.created_at_utc, "status": self.status.value}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "CampaignManifest":
        if not record.get("campaign_id"):
            raise DiscoveryValidationError("loaded CampaignManifest is missing campaign_id")
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed CampaignManifest") from exc


def validate_execution_plan_bindings(
    plan: StudyExecutionPlan, *, study: StudyManifest, assumptions: AssumptionManifest
) -> None:
    if not isinstance(plan, StudyExecutionPlan) or not isinstance(study, StudyManifest) or not isinstance(assumptions, AssumptionManifest):
        raise DiscoveryValidationError("execution binding requires validated plan, study, and assumptions")
    if (plan.study_id, plan.hypothesis_id, plan.feature_id, plan.dataset_snapshot_id) != (
        study.study_id, study.hypothesis_id, study.feature_id, study.dataset_snapshot_id
    ):
        raise DiscoveryValidationError("execution plan does not bind the supplied frozen StudyManifest")
    if plan.assumption_manifest_id != assumptions.assumption_manifest_id:
        raise DiscoveryValidationError("execution plan does not bind the supplied AssumptionManifest")
    if plan.research_clock is not assumptions.research_clock:
        raise DiscoveryValidationError("execution plan and assumptions disagree on research_clock")
