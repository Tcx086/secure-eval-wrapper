from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import duckdb

from backtest.discovery.data.landing import LandedFile
from backtest.discovery.data.models import ObservationEnvelope
from backtest.discovery.data.quality import (
    LaneQualitySummary,
    QualityStatus,
    QualitySummary,
    parse_quality_report,
)
from backtest.discovery.data.snapshot import (
    DatasetSnapshotEvidence,
    build_snapshot_evidence,
    verify_dataset_snapshot,
    verify_landed_file,
)
from backtest.discovery.models import DatasetSnapshot
from backtest.discovery.validation import DiscoveryValidationError, validate_semantic_id

from .assumptions import QualityEligibilityPolicy, ResearchClock


class ReadOnlySnapshotCatalog:
    """Minimal D2 catalog view that never initializes or mutates the catalog."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).resolve()
        if not self.path.is_file():
            raise FileNotFoundError(self.path)

    def _connect(self) -> duckdb.DuckDBPyConnection:
        return duckdb.connect(str(self.path), read_only=True)

    def load_snapshot(self, dataset_snapshot_id: str) -> DatasetSnapshot:
        normalized = validate_semantic_id(dataset_snapshot_id, prefix="dataset-snapshot", field="dataset_snapshot_id")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT snapshot_record_json FROM dataset_snapshots WHERE dataset_snapshot_id = ?",
                [normalized],
            ).fetchone()
        if row is None:
            raise KeyError(normalized)
        return DatasetSnapshot.from_record(json.loads(row[0]))

    def snapshot_files(self, dataset_snapshot_id: str) -> tuple[LandedFile, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT f.file_record_json FROM snapshot_files sf
                JOIN dataset_files f ON f.file_id = sf.file_id
                WHERE sf.dataset_snapshot_id = ? ORDER BY sf.file_ordinal
                """,
                [dataset_snapshot_id],
            ).fetchall()
        if not rows:
            raise KeyError(dataset_snapshot_id)
        return tuple(LandedFile.from_record(json.loads(row[0])) for row in rows)

    def quality_for_files(
        self,
        files: tuple[LandedFile, ...],
        observations: tuple[ObservationEnvelope, ...] | None = None,
        observations_by_batch: Mapping[str, Sequence[ObservationEnvelope]] | None = None,
    ) -> tuple[QualitySummary, ...]:
        reports: list[QualitySummary] = []
        with self._connect() as connection:
            for landing_batch_id in sorted({file.landing_batch_id for file in files}):
                relevant_observations = (
                    observations_by_batch.get(landing_batch_id, ())
                    if observations_by_batch is not None
                    else (observations or ())
                )
                relevant_lanes = {
                    (value.venue.value, value.instrument_identity, value.source_channel)
                    for value in relevant_observations
                }
                row = connection.execute(
                    "SELECT report_json FROM quality_reports WHERE landing_batch_id = ?",
                    [landing_batch_id],
                ).fetchone()
                if row is None:
                    raise DiscoveryValidationError("snapshot input is missing its quality report")
                report = parse_quality_report(json.loads(row[0]))
                selected = [
                    lane.summary for lane in report.lanes if lane.lane_key in relevant_lanes
                ] if observations is not None or observations_by_batch is not None else []
                # Historical v1 reports have no lane scope and remain explicitly batch-scoped.
                reports.extend(selected or [report.transport])
        return tuple(reports)

    def quality_evidence_ids_for_files(
        self,
        files: tuple[LandedFile, ...],
        observations_by_batch: Mapping[str, Sequence[ObservationEnvelope]],
    ) -> tuple[str, ...]:
        identities: set[str] = set()
        with self._connect() as connection:
            for landing_batch_id in sorted({file.landing_batch_id for file in files}):
                relevant_lanes = {
                    (value.venue.value, value.instrument_identity, value.source_channel)
                    for value in observations_by_batch.get(landing_batch_id, ())
                }
                row = connection.execute(
                    "SELECT quality_report_id, report_json FROM quality_reports WHERE landing_batch_id = ?",
                    [landing_batch_id],
                ).fetchone()
                if row is None:
                    raise DiscoveryValidationError("snapshot input is missing its quality report")
                report = parse_quality_report(json.loads(row[1]))
                lane_ids = {
                    lane.quality_report_id
                    for lane in report.lanes
                    if lane.lane_key in relevant_lanes
                }
                identities.update(lane_ids or {row[0]})
        return tuple(sorted(identities))


@dataclass(frozen=True)
class QualityEligibility:
    input_quality_state: QualityStatus
    inference_eligible: bool
    descriptive_eligible: bool
    accepted_quality_reasons: tuple[str, ...]
    rejected_quality_reasons: tuple[str, ...]

    def to_record(self) -> dict[str, Any]:
        return {
            "input_quality_state": self.input_quality_state.value,
            "inference_eligible": self.inference_eligible,
            "descriptive_eligible": self.descriptive_eligible,
            "accepted_quality_reasons": list(self.accepted_quality_reasons),
            "rejected_quality_reasons": list(self.rejected_quality_reasons),
        }


@dataclass(frozen=True)
class LoadedSnapshot:
    snapshot: DatasetSnapshot
    files: tuple[LandedFile, ...]
    observations: tuple[ObservationEnvelope, ...]
    quality_reports: tuple[QualitySummary, ...]
    eligibility: QualityEligibility
    snapshot_evidence: DatasetSnapshotEvidence
    causal_availability_violations: int = 0
    verified: bool = True


def quality_reasons(reports: tuple[QualitySummary, ...]) -> tuple[str, ...]:
    names: set[str] = set()
    for report in reports:
        for name, value in report.to_record(include_status=False).items():
            if name != "rows" and value:
                names.add(name)
    return tuple(sorted(names))


def assess_quality(
    reports: tuple[QualitySummary, ...],
    *,
    policy: QualityEligibilityPolicy | str,
    allowed_degraded_reasons: tuple[str, ...] | list[str] = (),
    research_clock: ResearchClock | str = ResearchClock.AVAILABLE_TIME,
    latency_sensitive: bool = True,
    explicit_non_latency_assumption: bool = False,
) -> QualityEligibility:
    selected = QualityEligibilityPolicy(policy)
    statuses = {report.status for report in reports}
    state = QualityStatus.INVALID if QualityStatus.INVALID in statuses else (
        QualityStatus.DEGRADED if QualityStatus.DEGRADED in statuses else QualityStatus.HEALTHY
    )
    reasons = set(quality_reasons(reports))
    accepted: set[str] = set()
    rejected: set[str] = set()
    if state is QualityStatus.HEALTHY:
        inference = selected is not QualityEligibilityPolicy.DESCRIPTIVE_ONLY
    elif state is QualityStatus.INVALID:
        inference = False
        rejected.update(reasons or {"invalid_quality_state"})
    elif selected is QualityEligibilityPolicy.HEALTHY_OR_DEGRADED_WITH_ALLOWED_REASONS:
        allowed = set(allowed_degraded_reasons)
        accepted = reasons.intersection(allowed)
        rejected = reasons.difference(allowed)
        inference = not rejected
    else:
        inference = False
        rejected.update(reasons)
    if selected is QualityEligibilityPolicy.DESCRIPTIVE_ONLY:
        inference = False
        accepted.update(reasons)
        rejected.clear()
    if ResearchClock(research_clock) is ResearchClock.EXCHANGE_EVENT_TIME and latency_sensitive and "time_order_violations" in reasons and not explicit_non_latency_assumption:
        inference = False
        accepted.discard("time_order_violations")
        rejected.add("exchange_local_clock_order_diagnostics")
    return QualityEligibility(state, inference, state is not QualityStatus.INVALID, tuple(sorted(accepted)), tuple(sorted(rejected)))


def load_verified_snapshot(
    *,
    catalog_path: Path,
    landing_root: Path,
    dataset_snapshot_id: str,
    quality_policy: QualityEligibilityPolicy | str,
    allowed_degraded_reasons: tuple[str, ...] | list[str] = (),
    research_clock: ResearchClock | str = ResearchClock.AVAILABLE_TIME,
    latency_sensitive: bool = True,
    explicit_non_latency_assumption: bool = False,
) -> LoadedSnapshot:
    catalog = ReadOnlySnapshotCatalog(catalog_path)
    snapshot = catalog.load_snapshot(dataset_snapshot_id)
    # Verification precedes observation exposure and is bound to the explicit snapshot file set.
    verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=landing_root)  # type: ignore[arg-type]
    files = catalog.snapshot_files(snapshot.dataset_snapshot_id)
    observations: list[ObservationEnvelope] = []
    observations_by_batch: dict[str, list[ObservationEnvelope]] = {}
    for file in files:
        verified_file = verify_landed_file(file, landing_root=landing_root)
        observations.extend(verified_file)
        observations_by_batch.setdefault(file.landing_batch_id, []).extend(verified_file)
    reports = catalog.quality_for_files(
        files, observations_by_batch=observations_by_batch
    )
    snapshot_evidence = build_snapshot_evidence(
        snapshot,
        quality_evidence_ids=catalog.quality_evidence_ids_for_files(
            files, observations_by_batch
        ),
    )
    eligibility = assess_quality(
        reports, policy=quality_policy, allowed_degraded_reasons=allowed_degraded_reasons,
        research_clock=research_clock, latency_sensitive=latency_sensitive,
        explicit_non_latency_assumption=explicit_non_latency_assumption,
    )
    ordered = tuple(sorted(observations, key=lambda value: (value.available_time, value.observation_id)))
    violations = sum(
        value.received_time is not None and value.available_time < value.received_time
        for value in ordered
    )
    return LoadedSnapshot(
        snapshot, files, ordered, reports, eligibility, snapshot_evidence, violations
    )
