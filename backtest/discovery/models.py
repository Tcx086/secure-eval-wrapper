from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import (
    DiscoveryValidationError,
    require_mapping,
    require_optional_text,
    require_text,
    thaw_json,
    unique_text_tuple,
    utc_datetime,
    utc_text,
    optional_utc_text,
    validate_schema_version,
    validate_git_object_id,
    validate_semantic_id,
    validate_sha256,
    validate_time_range,
)


def _enum_value(value: Any, enum_type: type[Enum], *, field_name: str) -> Enum:
    try:
        return enum_type(value)
    except (TypeError, ValueError) as exc:
        allowed = ", ".join(item.value for item in enum_type)
        raise DiscoveryValidationError(
            f"unknown {field_name}={value!r}; allowed values: {allowed}"
        ) from exc


def _identity_or_expected(value: Any, *, prefix: str, expected: str, field_name: str) -> str:
    if value in (None, ""):
        return expected
    normalized = validate_semantic_id(value, prefix=prefix, field=field_name)
    if normalized != expected:
        raise DiscoveryValidationError(
            f"{field_name} does not match the record's canonical semantic identity"
        )
    return normalized


def _require_record_id(record: Mapping[str, Any], field_name: str) -> None:
    if field_name not in record or not record[field_name]:
        raise DiscoveryValidationError(f"loaded record is missing {field_name}")


class HypothesisStatus(str, Enum):
    PROPOSED = "PROPOSED"
    REJECTED_PRE_STUDY = "REJECTED_PRE_STUDY"
    READY_FOR_STUDY = "READY_FOR_STUDY"


class TrialStatus(str, Enum):
    REGISTERED = "REGISTERED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    ABORTED = "ABORTED"
    INVALID = "INVALID"


class InspectionType(str, Enum):
    SUMMARY_STATISTICS = "SUMMARY_STATISTICS"
    FORWARD_RETURN_RESULTS = "FORWARD_RETURN_RESULTS"
    BINNING_RESULTS = "BINNING_RESULTS"
    REGIME_RESULTS = "REGIME_RESULTS"
    STRATEGY_RESULTS = "STRATEGY_RESULTS"
    MANUAL_CHART_REVIEW = "MANUAL_CHART_REVIEW"


@dataclass(frozen=True)
class HypothesisRecord:
    schema_version: int
    title: str
    mechanism: str
    feature_family: str
    directional_expectation: str
    economic_rationale: str
    expected_observation: str
    falsification_criteria: str
    known_confounders: tuple[str, ...] | list[str]
    proposed_at_utc: str
    status: HypothesisStatus | str
    hypothesis_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        for name in (
            "title",
            "mechanism",
            "feature_family",
            "directional_expectation",
            "economic_rationale",
            "expected_observation",
            "falsification_criteria",
        ):
            object.__setattr__(self, name, require_text(getattr(self, name), field=name))
        object.__setattr__(
            self,
            "known_confounders",
            unique_text_tuple(self.known_confounders, field="known_confounders", allow_empty=True),
        )
        object.__setattr__(
            self, "proposed_at_utc", utc_text(self.proposed_at_utc, field="proposed_at_utc")
        )
        object.__setattr__(
            self, "status", _enum_value(self.status, HypothesisStatus, field_name="hypothesis status")
        )
        expected = semantic_id("hypothesis", self.semantic_payload())
        object.__setattr__(
            self,
            "hypothesis_id",
            _identity_or_expected(
                self.hypothesis_id,
                prefix="hypothesis",
                expected=expected,
                field_name="hypothesis_id",
            ),
        )

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "title": self.title,
            "mechanism": self.mechanism,
            "feature_family": self.feature_family,
            "directional_expectation": self.directional_expectation,
            "economic_rationale": self.economic_rationale,
            "expected_observation": self.expected_observation,
            "falsification_criteria": self.falsification_criteria,
            "known_confounders": list(self.known_confounders),
        }

    def to_record(self) -> dict[str, Any]:
        return {
            **self.semantic_payload(),
            "hypothesis_id": self.hypothesis_id,
            "proposed_at_utc": self.proposed_at_utc,
            "status": self.status.value,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "HypothesisRecord":
        _require_record_id(record, "hypothesis_id")
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed hypothesis record fields") from exc


@dataclass(frozen=True)
class FeatureInput:
    source: str
    fields: tuple[str, ...] | list[str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", require_text(self.source, field="inputs[].source"))
        object.__setattr__(
            self, "fields", unique_text_tuple(self.fields, field="inputs[].fields")
        )

    def to_record(self) -> dict[str, Any]:
        return {"source": self.source, "fields": list(self.fields)}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "FeatureInput":
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed feature input fields") from exc


@dataclass(frozen=True)
class FeatureSpec:
    schema_version: int
    name: str
    family: str
    description: str
    inputs: tuple[FeatureInput, ...] | list[FeatureInput | Mapping[str, Any]]
    calculation: str
    lookback: str
    availability_rule: str
    missing_data_policy: str
    normalization_policy: str
    version: str
    feature_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        for name in (
            "name",
            "family",
            "description",
            "calculation",
            "lookback",
            "availability_rule",
            "missing_data_policy",
            "normalization_policy",
            "version",
        ):
            object.__setattr__(self, name, require_text(getattr(self, name), field=name))
        if isinstance(self.inputs, (str, bytes)) or not self.inputs:
            raise DiscoveryValidationError("inputs must contain at least one feature input")
        inputs = tuple(
            value if isinstance(value, FeatureInput) else FeatureInput.from_record(value)
            for value in self.inputs
        )
        sources = [value.source for value in inputs]
        if len(sources) != len(set(sources)):
            raise DiscoveryValidationError("inputs must not repeat a source")
        object.__setattr__(self, "inputs", tuple(sorted(inputs, key=lambda value: value.source)))
        expected = semantic_id("feature", self.semantic_payload())
        object.__setattr__(
            self,
            "feature_id",
            _identity_or_expected(
                self.feature_id,
                prefix="feature",
                expected=expected,
                field_name="feature_id",
            ),
        )

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "name": self.name,
            "family": self.family,
            "description": self.description,
            "inputs": [value.to_record() for value in self.inputs],
            "calculation": self.calculation,
            "lookback": self.lookback,
            "availability_rule": self.availability_rule,
            "missing_data_policy": self.missing_data_policy,
            "normalization_policy": self.normalization_policy,
            "version": self.version,
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "feature_id": self.feature_id}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "FeatureSpec":
        _require_record_id(record, "feature_id")
        forbidden = {
            "best_threshold",
            "trade_direction_threshold",
            "position_size",
            "stop_loss",
            "take_profit",
            "pnl_parameters",
        }
        present = forbidden.intersection(record)
        if present:
            raise DiscoveryValidationError(
                f"FeatureSpec contains prohibited strategy/result fields: {sorted(present)}"
            )
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed feature specification fields") from exc


@dataclass(frozen=True)
class DatasetSourceFile:
    reference: str
    byte_size: int
    sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "reference", require_text(self.reference, field="source_files[].reference"))
        if type(self.byte_size) is not int or self.byte_size < 0:
            raise DiscoveryValidationError("source_files[].byte_size must be a non-negative integer")
        object.__setattr__(
            self, "sha256", validate_sha256(self.sha256, field="source_files[].sha256")
        )

    def to_record(self) -> dict[str, Any]:
        return {"reference": self.reference, "byte_size": self.byte_size, "sha256": self.sha256}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "DatasetSourceFile":
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed dataset source file fields") from exc

    @classmethod
    def from_path(cls, path: Path, *, reference: str | None = None) -> "DatasetSourceFile":
        resolved = Path(path).resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"dataset source file does not exist: {resolved}")
        digest = hashlib.sha256()
        with resolved.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return cls(
            reference=resolved.name if reference is None else reference,
            byte_size=resolved.stat().st_size,
            sha256=digest.hexdigest(),
        )


@dataclass(frozen=True)
class DatasetSnapshot:
    schema_version: int
    dataset_name: str
    dataset_kind: str
    symbols: tuple[str, ...] | list[str]
    venues: tuple[str, ...] | list[str]
    market_type: str
    start_time: str
    end_time: str
    source_files: tuple[DatasetSourceFile, ...] | list[DatasetSourceFile | Mapping[str, Any]]
    schema_identity: str
    row_count: int | None
    created_at_utc: str | None
    cataloged_at_utc: str
    data_quality_reference: str | None = None
    dataset_snapshot_id: str = ""
    identity_contract_version: str = "DATASET_SNAPSHOT_V1"

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        for name in ("dataset_name", "dataset_kind", "market_type", "schema_identity"):
            object.__setattr__(self, name, require_text(getattr(self, name), field=name))
        object.__setattr__(self, "symbols", unique_text_tuple(self.symbols, field="symbols"))
        object.__setattr__(self, "venues", unique_text_tuple(self.venues, field="venues"))
        start, end = validate_time_range(self.start_time, self.end_time, prefix="dataset")
        object.__setattr__(self, "start_time", start)
        object.__setattr__(self, "end_time", end)
        if isinstance(self.source_files, (str, bytes)) or not self.source_files:
            raise DiscoveryValidationError("source_files must contain at least one file identity")
        files = tuple(
            value if isinstance(value, DatasetSourceFile) else DatasetSourceFile.from_record(value)
            for value in self.source_files
        )
        references: dict[str, DatasetSourceFile] = {}
        for source in files:
            previous = references.get(source.reference)
            if previous is not None:
                detail = "conflicting " if previous != source else "duplicate "
                raise DiscoveryValidationError(
                    f"{detail}source file reference: {source.reference}"
                )
            references[source.reference] = source
        object.__setattr__(
            self, "source_files", tuple(sorted(files, key=lambda value: value.reference))
        )
        if self.row_count is not None and (type(self.row_count) is not int or self.row_count < 0):
            raise DiscoveryValidationError("row_count must be a non-negative integer or null")
        object.__setattr__(
            self, "created_at_utc", optional_utc_text(self.created_at_utc, field="created_at_utc")
        )
        object.__setattr__(
            self, "cataloged_at_utc", utc_text(self.cataloged_at_utc, field="cataloged_at_utc")
        )
        object.__setattr__(
            self,
            "data_quality_reference",
            require_optional_text(self.data_quality_reference, field="data_quality_reference"),
        )
        if self.identity_contract_version not in {
            "DATASET_SNAPSHOT_V1",
            "DATASET_SNAPSHOT_QUALITY_BOUND_V2",
        }:
            raise DiscoveryValidationError("unsupported DatasetSnapshot identity contract")
        if (
            self.identity_contract_version == "DATASET_SNAPSHOT_QUALITY_BOUND_V2"
            and self.data_quality_reference is None
        ):
            raise DiscoveryValidationError("v2 DatasetSnapshot identity requires quality evidence")
        expected = semantic_id("dataset-snapshot", self.semantic_payload())
        object.__setattr__(
            self,
            "dataset_snapshot_id",
            _identity_or_expected(
                self.dataset_snapshot_id,
                prefix="dataset-snapshot",
                expected=expected,
                field_name="dataset_snapshot_id",
            ),
        )

    def semantic_payload(self) -> dict[str, Any]:
        payload = {
            "schema_version": self.schema_version,
            "dataset_name": self.dataset_name,
            "dataset_kind": self.dataset_kind,
            "symbols": list(self.symbols),
            "venues": list(self.venues),
            "market_type": self.market_type,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "source_files": [value.to_record() for value in self.source_files],
            "schema_identity": self.schema_identity,
            "row_count": self.row_count,
        }
        if self.identity_contract_version == "DATASET_SNAPSHOT_QUALITY_BOUND_V2":
            payload["identity_contract_version"] = self.identity_contract_version
            payload["data_quality_reference"] = self.data_quality_reference
        return payload

    def to_record(self) -> dict[str, Any]:
        return {
            **self.semantic_payload(),
            "dataset_snapshot_id": self.dataset_snapshot_id,
            "created_at_utc": self.created_at_utc,
            "cataloged_at_utc": self.cataloged_at_utc,
            "data_quality_reference": self.data_quality_reference,
            "identity_contract_version": self.identity_contract_version,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "DatasetSnapshot":
        _require_record_id(record, "dataset_snapshot_id")
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed dataset snapshot fields") from exc


@dataclass(frozen=True)
class EvaluationUniverse:
    symbols: tuple[str, ...] | list[str]
    venues: tuple[str, ...] | list[str]
    start_time: str
    end_time: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbols", unique_text_tuple(self.symbols, field="evaluation_universe.symbols"))
        object.__setattr__(self, "venues", unique_text_tuple(self.venues, field="evaluation_universe.venues"))
        start, end = validate_time_range(
            self.start_time, self.end_time, prefix="evaluation_universe"
        )
        object.__setattr__(self, "start_time", start)
        object.__setattr__(self, "end_time", end)

    def to_record(self) -> dict[str, Any]:
        return {
            "symbols": list(self.symbols),
            "venues": list(self.venues),
            "start_time": self.start_time,
            "end_time": self.end_time,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "EvaluationUniverse":
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed evaluation universe fields") from exc


@dataclass(frozen=True)
class StudyManifest:
    schema_version: int
    hypothesis_id: str
    feature_id: str
    dataset_snapshot_id: str
    study_type: str
    evaluation_universe: EvaluationUniverse | Mapping[str, Any]
    planned_split_policy: Mapping[str, Any]
    planned_regime_dimensions: tuple[str, ...] | list[str]
    planned_forward_horizons: tuple[str, ...] | list[str]
    planned_binning_policy: Mapping[str, Any]
    planned_missing_data_policy: str
    created_at_utc: str
    planned_cost_reference: str | None = None
    discovery_t0_id: str | None = None
    study_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        object.__setattr__(
            self, "hypothesis_id", validate_semantic_id(self.hypothesis_id, prefix="hypothesis", field="hypothesis_id")
        )
        object.__setattr__(
            self, "feature_id", validate_semantic_id(self.feature_id, prefix="feature", field="feature_id")
        )
        object.__setattr__(
            self,
            "dataset_snapshot_id",
            validate_semantic_id(
                self.dataset_snapshot_id, prefix="dataset-snapshot", field="dataset_snapshot_id"
            ),
        )
        object.__setattr__(self, "study_type", require_text(self.study_type, field="study_type"))
        universe = (
            self.evaluation_universe
            if isinstance(self.evaluation_universe, EvaluationUniverse)
            else EvaluationUniverse.from_record(self.evaluation_universe)
        )
        object.__setattr__(self, "evaluation_universe", universe)
        object.__setattr__(
            self,
            "planned_split_policy",
            require_mapping(self.planned_split_policy, field="planned_split_policy"),
        )
        object.__setattr__(
            self,
            "planned_regime_dimensions",
            unique_text_tuple(
                self.planned_regime_dimensions,
                field="planned_regime_dimensions",
                allow_empty=True,
            ),
        )
        object.__setattr__(
            self,
            "planned_forward_horizons",
            unique_text_tuple(self.planned_forward_horizons, field="planned_forward_horizons"),
        )
        object.__setattr__(
            self,
            "planned_binning_policy",
            require_mapping(self.planned_binning_policy, field="planned_binning_policy"),
        )
        object.__setattr__(
            self,
            "planned_missing_data_policy",
            require_text(self.planned_missing_data_policy, field="planned_missing_data_policy"),
        )
        object.__setattr__(
            self,
            "planned_cost_reference",
            require_optional_text(self.planned_cost_reference, field="planned_cost_reference"),
        )
        object.__setattr__(
            self, "created_at_utc", utc_text(self.created_at_utc, field="created_at_utc")
        )
        if self.discovery_t0_id is not None:
            object.__setattr__(
                self,
                "discovery_t0_id",
                validate_semantic_id(self.discovery_t0_id, prefix="t0", field="discovery_t0_id"),
            )
        expected = semantic_id("study", self.semantic_payload())
        object.__setattr__(
            self,
            "study_id",
            _identity_or_expected(
                self.study_id, prefix="study", expected=expected, field_name="study_id"
            ),
        )

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "hypothesis_id": self.hypothesis_id,
            "feature_id": self.feature_id,
            "dataset_snapshot_id": self.dataset_snapshot_id,
            "study_type": self.study_type,
            "evaluation_universe": self.evaluation_universe.to_record(),
            "planned_split_policy": thaw_json(self.planned_split_policy),
            "planned_regime_dimensions": list(self.planned_regime_dimensions),
            "planned_forward_horizons": list(self.planned_forward_horizons),
            "planned_binning_policy": thaw_json(self.planned_binning_policy),
            "planned_missing_data_policy": self.planned_missing_data_policy,
            "planned_cost_reference": self.planned_cost_reference,
            "discovery_t0_id": self.discovery_t0_id,
        }

    def to_record(self) -> dict[str, Any]:
        return {
            **self.semantic_payload(),
            "study_id": self.study_id,
            "created_at_utc": self.created_at_utc,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "StudyManifest":
        _require_record_id(record, "study_id")
        forbidden = {
            "mean_return",
            "t_stat",
            "sharpe",
            "pnl",
            "best_bin",
            "best_horizon",
            "verdict",
            "results",
        }
        present = forbidden.intersection(record)
        if present:
            raise DiscoveryValidationError(
                f"StudyManifest contains observed-result fields: {sorted(present)}"
            )
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed study manifest fields") from exc


@dataclass(frozen=True)
class T0Reference:
    schema_version: int
    workstation_upstream_head: str
    protected_patch_sha256: str
    protected_tracked_store_sha256: str
    protected_multi_symbol_test_sha256: str
    backtest_head: str
    canonical_node_version: str
    accepted_platform_exception: str
    audit_reference: str
    audit_sha256: str
    t0_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        for name in ("workstation_upstream_head", "backtest_head"):
            object.__setattr__(
                self, name, validate_git_object_id(getattr(self, name), field=name)
            )
        for name in (
            "protected_patch_sha256",
            "protected_tracked_store_sha256",
            "protected_multi_symbol_test_sha256",
            "audit_sha256",
        ):
            object.__setattr__(self, name, validate_sha256(getattr(self, name), field=name))
        object.__setattr__(
            self,
            "canonical_node_version",
            require_text(self.canonical_node_version, field="canonical_node_version"),
        )
        object.__setattr__(
            self,
            "accepted_platform_exception",
            require_text(self.accepted_platform_exception, field="accepted_platform_exception"),
        )
        object.__setattr__(
            self, "audit_reference", require_text(self.audit_reference, field="audit_reference")
        )
        expected = semantic_id("t0", self.semantic_payload())
        object.__setattr__(
            self,
            "t0_id",
            _identity_or_expected(self.t0_id, prefix="t0", expected=expected, field_name="t0_id"),
        )

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "workstation_upstream_head": self.workstation_upstream_head,
            "protected_patch_sha256": self.protected_patch_sha256,
            "protected_tracked_store_sha256": self.protected_tracked_store_sha256,
            "protected_multi_symbol_test_sha256": self.protected_multi_symbol_test_sha256,
            "backtest_head": self.backtest_head,
            "canonical_node_version": self.canonical_node_version,
            "accepted_platform_exception": self.accepted_platform_exception,
            "audit_reference": self.audit_reference,
            "audit_sha256": self.audit_sha256,
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "t0_id": self.t0_id}

    def pointer(self) -> dict[str, str]:
        return {
            "t0_id": self.t0_id,
            "audit_reference": self.audit_reference,
            "audit_sha256": self.audit_sha256,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "T0Reference":
        _require_record_id(record, "t0_id")
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed T0 reference fields") from exc


@dataclass(frozen=True)
class CodeIdentity:
    backtest_git_head: str
    dirty_state: bool
    dirty_state_sha256: str | None = None
    discovery_t0_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "backtest_git_head",
            validate_git_object_id(self.backtest_git_head, field="backtest_git_head"),
        )
        if type(self.dirty_state) is not bool:
            raise DiscoveryValidationError("dirty_state must be a boolean")
        if self.dirty_state:
            if self.dirty_state_sha256 is None:
                raise DiscoveryValidationError("dirty_state_sha256 is required when dirty_state is true")
            object.__setattr__(
                self,
                "dirty_state_sha256",
                validate_sha256(self.dirty_state_sha256, field="dirty_state_sha256"),
            )
        elif self.dirty_state_sha256 is not None:
            raise DiscoveryValidationError("dirty_state_sha256 must be null when dirty_state is false")
        if self.discovery_t0_id is not None:
            object.__setattr__(
                self,
                "discovery_t0_id",
                validate_semantic_id(self.discovery_t0_id, prefix="t0", field="discovery_t0_id"),
            )

    def to_record(self) -> dict[str, Any]:
        return {
            "backtest_git_head": self.backtest_git_head,
            "dirty_state": self.dirty_state,
            "dirty_state_sha256": self.dirty_state_sha256,
            "discovery_t0_id": self.discovery_t0_id,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "CodeIdentity":
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed code identity fields") from exc


@dataclass(frozen=True)
class EnvironmentIdentity:
    python_version: str
    platform: str
    packages: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "python_version", require_text(self.python_version, field="python_version")
        )
        object.__setattr__(self, "platform", require_text(self.platform, field="platform"))
        package_values = require_mapping(self.packages, field="packages", allow_empty=True)
        for name, value in package_values.items():
            require_text(name, field="packages key")
            require_text(value, field=f"packages.{name}")
        object.__setattr__(self, "packages", package_values)

    def to_record(self) -> dict[str, Any]:
        return {
            "python_version": self.python_version,
            "platform": self.platform,
            "packages": thaw_json(self.packages),
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "EnvironmentIdentity":
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed environment identity fields") from exc


@dataclass(frozen=True)
class TrialRecord:
    schema_version: int
    trial_sequence: int
    study_id: str
    hypothesis_id: str
    feature_id: str
    dataset_snapshot_id: str
    registered_at_utc: str
    code_identity: CodeIdentity | Mapping[str, Any]
    environment_identity: EnvironmentIdentity | Mapping[str, Any]
    status: TrialStatus | str
    started_at_utc: str | None = None
    completed_at_utc: str | None = None
    trial_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        if type(self.trial_sequence) is not int or self.trial_sequence <= 0:
            raise DiscoveryValidationError("trial_sequence must be a positive integer")
        for name, prefix in (
            ("study_id", "study"),
            ("hypothesis_id", "hypothesis"),
            ("feature_id", "feature"),
            ("dataset_snapshot_id", "dataset-snapshot"),
        ):
            object.__setattr__(
                self, name, validate_semantic_id(getattr(self, name), prefix=prefix, field=name)
            )
        registered = utc_text(self.registered_at_utc, field="registered_at_utc")
        started = optional_utc_text(self.started_at_utc, field="started_at_utc")
        completed = optional_utc_text(self.completed_at_utc, field="completed_at_utc")
        object.__setattr__(self, "registered_at_utc", registered)
        object.__setattr__(self, "started_at_utc", started)
        object.__setattr__(self, "completed_at_utc", completed)
        if started is not None and utc_datetime(started, field="started_at_utc") < utc_datetime(
            registered, field="registered_at_utc"
        ):
            raise DiscoveryValidationError("started_at_utc must not precede registered_at_utc")
        lower_bound = started or registered
        if completed is not None and utc_datetime(completed, field="completed_at_utc") < utc_datetime(
            lower_bound, field="trial lower bound"
        ):
            raise DiscoveryValidationError("completed_at_utc precedes trial registration/start")
        status = _enum_value(self.status, TrialStatus, field_name="trial status")
        object.__setattr__(self, "status", status)
        if status is TrialStatus.REGISTERED and (started is not None or completed is not None):
            raise DiscoveryValidationError("REGISTERED trial cannot have start/completion timestamps")
        if status is TrialStatus.RUNNING and started is None:
            raise DiscoveryValidationError("RUNNING trial requires started_at_utc")
        if status in {TrialStatus.COMPLETED, TrialStatus.ABORTED, TrialStatus.INVALID} and completed is None:
            raise DiscoveryValidationError(f"{status.value} trial requires completed_at_utc")
        code = self.code_identity if isinstance(self.code_identity, CodeIdentity) else CodeIdentity.from_record(self.code_identity)
        environment = (
            self.environment_identity
            if isinstance(self.environment_identity, EnvironmentIdentity)
            else EnvironmentIdentity.from_record(self.environment_identity)
        )
        object.__setattr__(self, "code_identity", code)
        object.__setattr__(self, "environment_identity", environment)
        expected = semantic_id("trial", self.semantic_payload())
        object.__setattr__(
            self,
            "trial_id",
            _identity_or_expected(
                self.trial_id, prefix="trial", expected=expected, field_name="trial_id"
            ),
        )

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "trial_sequence": self.trial_sequence,
            "study_id": self.study_id,
            "hypothesis_id": self.hypothesis_id,
            "feature_id": self.feature_id,
            "dataset_snapshot_id": self.dataset_snapshot_id,
            "code_identity": self.code_identity.to_record(),
            "environment_identity": self.environment_identity.to_record(),
        }

    def to_record(self) -> dict[str, Any]:
        return {
            **self.semantic_payload(),
            "trial_id": self.trial_id,
            "registered_at_utc": self.registered_at_utc,
            "started_at_utc": self.started_at_utc,
            "completed_at_utc": self.completed_at_utc,
            "status": self.status.value,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "TrialRecord":
        _require_record_id(record, "trial_id")
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed trial record fields") from exc


@dataclass(frozen=True)
class TrialStatusEvent:
    schema_version: int
    trial_id: str
    from_status: TrialStatus | str
    to_status: TrialStatus | str
    occurred_at_utc: str
    event_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        object.__setattr__(
            self, "trial_id", validate_semantic_id(self.trial_id, prefix="trial", field="trial_id")
        )
        object.__setattr__(
            self, "from_status", _enum_value(self.from_status, TrialStatus, field_name="from_status")
        )
        object.__setattr__(
            self, "to_status", _enum_value(self.to_status, TrialStatus, field_name="to_status")
        )
        object.__setattr__(
            self, "occurred_at_utc", utc_text(self.occurred_at_utc, field="occurred_at_utc")
        )
        expected = semantic_id("trial-event", self.semantic_payload())
        object.__setattr__(
            self,
            "event_id",
            _identity_or_expected(
                self.event_id, prefix="trial-event", expected=expected, field_name="event_id"
            ),
        )

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "trial_id": self.trial_id,
            "from_status": self.from_status.value,
            "to_status": self.to_status.value,
            "occurred_at_utc": self.occurred_at_utc,
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "event_id": self.event_id}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "TrialStatusEvent":
        _require_record_id(record, "event_id")
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed trial status event fields") from exc


@dataclass(frozen=True)
class InspectionRecord:
    schema_version: int
    dataset_snapshot_id: str
    start_time: str
    end_time: str
    scope_family: str
    inspection_type: InspectionType | str
    inspected_at_utc: str
    hypothesis_id: str | None = None
    feature_id: str | None = None
    study_id: str | None = None
    inspection_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        object.__setattr__(
            self,
            "dataset_snapshot_id",
            validate_semantic_id(
                self.dataset_snapshot_id, prefix="dataset-snapshot", field="dataset_snapshot_id"
            ),
        )
        start, end = validate_time_range(self.start_time, self.end_time, prefix="inspection")
        object.__setattr__(self, "start_time", start)
        object.__setattr__(self, "end_time", end)
        object.__setattr__(
            self, "scope_family", require_text(self.scope_family, field="scope_family")
        )
        object.__setattr__(
            self,
            "inspection_type",
            _enum_value(self.inspection_type, InspectionType, field_name="inspection_type"),
        )
        object.__setattr__(
            self, "inspected_at_utc", utc_text(self.inspected_at_utc, field="inspected_at_utc")
        )
        for name, prefix in (
            ("hypothesis_id", "hypothesis"),
            ("feature_id", "feature"),
            ("study_id", "study"),
        ):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(
                    self, name, validate_semantic_id(value, prefix=prefix, field=name)
                )
        expected = semantic_id("inspection", self.semantic_payload())
        object.__setattr__(
            self,
            "inspection_id",
            _identity_or_expected(
                self.inspection_id,
                prefix="inspection",
                expected=expected,
                field_name="inspection_id",
            ),
        )

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "dataset_snapshot_id": self.dataset_snapshot_id,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "scope_family": self.scope_family,
            "inspection_type": self.inspection_type.value,
            "inspected_at_utc": self.inspected_at_utc,
            "hypothesis_id": self.hypothesis_id,
            "feature_id": self.feature_id,
            "study_id": self.study_id,
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "inspection_id": self.inspection_id}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "InspectionRecord":
        _require_record_id(record, "inspection_id")
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed inspection record fields") from exc
