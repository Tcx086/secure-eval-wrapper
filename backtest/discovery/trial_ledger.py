from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from backtest.discovery.models import (
    CodeIdentity,
    EnvironmentIdentity,
    InspectionRecord,
    StudyManifest,
    TrialRecord,
    TrialStatus,
    TrialStatusEvent,
)
from backtest.discovery.registry import AppendOnlyJournal, DEFAULT_DISCOVERY_ARTIFACT_ROOT
from backtest.discovery.validation import (
    DiscoveryValidationError,
    IdentityConflictError,
    utc_datetime,
    validate_semantic_id,
    validate_time_range,
)


TERMINAL_TRIAL_STATUSES = frozenset(
    {TrialStatus.COMPLETED, TrialStatus.ABORTED, TrialStatus.INVALID}
)
ALLOWED_TRIAL_TRANSITIONS = {
    TrialStatus.REGISTERED: frozenset(
        {
            TrialStatus.RUNNING,
            TrialStatus.COMPLETED,
            TrialStatus.ABORTED,
            TrialStatus.INVALID,
        }
    ),
    TrialStatus.RUNNING: TERMINAL_TRIAL_STATUSES,
    TrialStatus.COMPLETED: frozenset(),
    TrialStatus.ABORTED: frozenset(),
    TrialStatus.INVALID: frozenset(),
}


class TrialLedger:
    """Append-only trial registrations plus append-only lifecycle events."""

    def __init__(self, root: Path = DEFAULT_DISCOVERY_ARTIFACT_ROOT / "trials") -> None:
        self.root = Path(root).resolve()
        if self.root.exists() and not self.root.is_dir():
            raise DiscoveryValidationError(f"trial ledger root is not a directory: {self.root}")
        self.trials = AppendOnlyJournal(
            self.root / "trials.jsonl",
            record_type="trial",
            identity_field="trial_id",
            loader=TrialRecord.from_record,
        )
        self.events = AppendOnlyJournal(
            self.root / "status-events.jsonl",
            record_type="trial-status-event",
            identity_field="event_id",
            loader=TrialStatusEvent.from_record,
        )

    def append(self, record: TrialRecord) -> TrialRecord:
        if not isinstance(record, TrialRecord):
            raise DiscoveryValidationError("TrialLedger requires TrialRecord")
        existing = self.trials.records()
        for prior in existing:
            if prior.trial_sequence == record.trial_sequence and prior.trial_id != record.trial_id:
                raise IdentityConflictError(
                    f"trial_sequence={record.trial_sequence} is already assigned to {prior.trial_id}"
                )
        expected_sequence = max((trial.trial_sequence for trial in existing), default=0) + 1
        if not any(trial.trial_id == record.trial_id for trial in existing):
            if record.trial_sequence != expected_sequence:
                raise DiscoveryValidationError(
                    f"next trial_sequence must be {expected_sequence}, got {record.trial_sequence}"
                )
        return self.trials.append(record)

    def register_new(
        self,
        *,
        study: StudyManifest,
        code_identity: CodeIdentity,
        environment_identity: EnvironmentIdentity,
        registered_at_utc: str,
        status: TrialStatus | str = TrialStatus.REGISTERED,
        started_at_utc: str | None = None,
        completed_at_utc: str | None = None,
    ) -> TrialRecord:
        if not isinstance(study, StudyManifest):
            raise DiscoveryValidationError("study must be a validated StudyManifest")
        if not isinstance(code_identity, CodeIdentity):
            raise DiscoveryValidationError("code_identity must be a validated CodeIdentity")
        if not isinstance(environment_identity, EnvironmentIdentity):
            raise DiscoveryValidationError(
                "environment_identity must be a validated EnvironmentIdentity"
            )
        if (
            study.discovery_t0_id is not None
            and code_identity.discovery_t0_id != study.discovery_t0_id
        ):
            raise DiscoveryValidationError(
                "trial code_identity must reference the StudyManifest Discovery T0 identity"
            )
        next_sequence = max(
            (trial.trial_sequence for trial in self.trials.records()), default=0
        ) + 1
        return self.append(
            TrialRecord(
                schema_version=study.schema_version,
                trial_sequence=next_sequence,
                study_id=study.study_id,
                hypothesis_id=study.hypothesis_id,
                feature_id=study.feature_id,
                dataset_snapshot_id=study.dataset_snapshot_id,
                registered_at_utc=registered_at_utc,
                started_at_utc=started_at_utc,
                completed_at_utc=completed_at_utc,
                code_identity=code_identity,
                environment_identity=environment_identity,
                status=status,
            )
        )

    def base_records(self) -> list[TrialRecord]:
        return self.trials.records()

    def records(self) -> list[TrialRecord]:
        records = {trial.trial_id: trial for trial in self.trials.records()}
        last_event_time: dict[str, Any] = {
            trial.trial_id: utc_datetime(
                trial.completed_at_utc or trial.started_at_utc or trial.registered_at_utc,
                field="trial lifecycle time",
            )
            for trial in records.values()
        }
        for event in self.events.records():
            trial = records.get(event.trial_id)
            if trial is None:
                raise DiscoveryValidationError(
                    f"trial status event references unknown trial_id={event.trial_id}"
                )
            if event.from_status is not trial.status:
                raise DiscoveryValidationError(
                    f"trial status history mismatch for trial_id={event.trial_id}"
                )
            if event.to_status not in ALLOWED_TRIAL_TRANSITIONS[trial.status]:
                raise DiscoveryValidationError(
                    f"invalid trial transition {trial.status.value}->{event.to_status.value}"
                )
            occurred = utc_datetime(event.occurred_at_utc, field="occurred_at_utc")
            if occurred < last_event_time[event.trial_id]:
                raise DiscoveryValidationError(
                    f"trial status event time regresses for trial_id={event.trial_id}"
                )
            started = trial.started_at_utc
            completed = trial.completed_at_utc
            if event.to_status is TrialStatus.RUNNING:
                started = event.occurred_at_utc
            elif event.to_status in TERMINAL_TRIAL_STATUSES:
                started = started or event.occurred_at_utc
                completed = event.occurred_at_utc
            records[event.trial_id] = replace(
                trial,
                status=event.to_status,
                started_at_utc=started,
                completed_at_utc=completed,
            )
            last_event_time[event.trial_id] = occurred
        return sorted(records.values(), key=lambda trial: trial.trial_sequence)

    def get(self, trial_id: str) -> TrialRecord:
        normalized = validate_semantic_id(trial_id, prefix="trial", field="trial_id")
        for record in self.records():
            if record.trial_id == normalized:
                return record
        raise KeyError(normalized)

    def transition(
        self,
        trial_id: str,
        *,
        to_status: TrialStatus | str,
        occurred_at_utc: str,
    ) -> TrialRecord:
        current = self.get(trial_id)
        try:
            target = TrialStatus(to_status)
        except (TypeError, ValueError) as exc:
            raise DiscoveryValidationError(f"unknown trial status={to_status!r}") from exc
        if target not in ALLOWED_TRIAL_TRANSITIONS[current.status]:
            raise DiscoveryValidationError(
                f"invalid trial transition {current.status.value}->{target.value}"
            )
        event = TrialStatusEvent(
            schema_version=current.schema_version,
            trial_id=current.trial_id,
            from_status=current.status,
            to_status=target,
            occurred_at_utc=occurred_at_utc,
        )
        lower_bound = utc_datetime(
            current.completed_at_utc or current.started_at_utc or current.registered_at_utc,
            field="trial lifecycle time",
        )
        if utc_datetime(event.occurred_at_utc, field="occurred_at_utc") < lower_bound:
            raise DiscoveryValidationError("trial transition time must not regress")
        self.events.append(event)
        return self.get(current.trial_id)


class ContaminationLedger:
    def __init__(
        self,
        path: Path = DEFAULT_DISCOVERY_ARTIFACT_ROOT / "inspections.jsonl",
    ) -> None:
        self.journal = AppendOnlyJournal(
            path,
            record_type="inspection",
            identity_field="inspection_id",
            loader=InspectionRecord.from_record,
        )

    def record(self, inspection: InspectionRecord) -> InspectionRecord:
        if not isinstance(inspection, InspectionRecord):
            raise DiscoveryValidationError("ContaminationLedger requires InspectionRecord")
        return self.journal.append(inspection)

    def records(self) -> list[InspectionRecord]:
        return self.journal.records()

    def prior_inspections(
        self,
        *,
        dataset_snapshot_id: str,
        start_time: str,
        end_time: str,
        scope_family: str | None = None,
        hypothesis_id: str | None = None,
        feature_id: str | None = None,
        study_id: str | None = None,
        as_of_utc: str | None = None,
    ) -> list[InspectionRecord]:
        dataset_id = validate_semantic_id(
            dataset_snapshot_id, prefix="dataset-snapshot", field="dataset_snapshot_id"
        )
        start, end = validate_time_range(start_time, end_time, prefix="inspection_query")
        start_dt = utc_datetime(start, field="inspection_query.start")
        end_dt = utc_datetime(end, field="inspection_query.end")
        filters = {
            "hypothesis_id": (hypothesis_id, "hypothesis"),
            "feature_id": (feature_id, "feature"),
            "study_id": (study_id, "study"),
        }
        normalized_filters: dict[str, str | None] = {}
        for name, (value, prefix) in filters.items():
            normalized_filters[name] = (
                None
                if value is None
                else validate_semantic_id(value, prefix=prefix, field=name)
            )
        as_of = None if as_of_utc is None else utc_datetime(as_of_utc, field="as_of_utc")
        matches: list[InspectionRecord] = []
        for record in self.records():
            if record.dataset_snapshot_id != dataset_id:
                continue
            if utc_datetime(record.start_time, field="inspection.start") > end_dt:
                continue
            if utc_datetime(record.end_time, field="inspection.end") < start_dt:
                continue
            if scope_family is not None and record.scope_family != scope_family:
                continue
            if any(
                value is not None and getattr(record, name) != value
                for name, value in normalized_filters.items()
            ):
                continue
            if as_of is not None and utc_datetime(
                record.inspected_at_utc, field="inspected_at_utc"
            ) > as_of:
                continue
            matches.append(record)
        return matches

    def has_prior_inspection(self, **query: Any) -> bool:
        return bool(self.prior_inspections(**query))
