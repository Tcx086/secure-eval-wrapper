from __future__ import annotations

from dataclasses import dataclass

from backtest.discovery.models import (
    CodeIdentity, EnvironmentIdentity, InspectionRecord, InspectionType,
    StudyManifest, TrialRecord, TrialStatus,
)
from backtest.discovery.trial_ledger import ContaminationLedger, TrialLedger
from backtest.discovery.validation import DiscoveryValidationError

from .execution_plan import StudyExecutionPlan


@dataclass
class GovernedStudySession:
    plan: StudyExecutionPlan
    study: StudyManifest
    trial_ledger: TrialLedger
    contamination_ledger: ContaminationLedger
    code_identity: CodeIdentity
    environment_identity: EnvironmentIdentity
    trial: TrialRecord | None = None

    def __post_init__(self) -> None:
        if (self.plan.study_id, self.plan.hypothesis_id, self.plan.feature_id, self.plan.dataset_snapshot_id) != (
            self.study.study_id, self.study.hypothesis_id, self.study.feature_id, self.study.dataset_snapshot_id
        ):
            raise DiscoveryValidationError("execution plan references do not match frozen StudyManifest")

    def register_and_start(self, *, registered_at_utc: str, started_at_utc: str) -> TrialRecord:
        if self.trial is not None:
            raise DiscoveryValidationError("study session already has a trial")
        registered = self.trial_ledger.register_new(
            study=self.study, code_identity=self.code_identity,
            environment_identity=self.environment_identity, registered_at_utc=registered_at_utc,
        )
        self.trial = self.trial_ledger.transition(registered.trial_id, to_status=TrialStatus.RUNNING,
                                                  occurred_at_utc=started_at_utc)
        return self.trial

    def record_exposure(
        self, *, inspection_type: InspectionType | str, start_time: str, end_time: str,
        inspected_at_utc: str, scope_family: str = "DISCOVERY_RESEARCH",
    ) -> InspectionRecord:
        if self.trial is None or self.trial.status is not TrialStatus.RUNNING:
            raise DiscoveryValidationError("trial must be RUNNING before statistical exposure")
        kind = InspectionType(inspection_type)
        if kind not in {InspectionType.FORWARD_RETURN_RESULTS, InspectionType.BINNING_RESULTS, InspectionType.REGIME_RESULTS}:
            raise DiscoveryValidationError("governed D3 exposure type is unsupported")
        return self.contamination_ledger.record(InspectionRecord(
            schema_version=1, dataset_snapshot_id=self.study.dataset_snapshot_id,
            start_time=start_time, end_time=end_time, scope_family=scope_family,
            inspection_type=kind, inspected_at_utc=inspected_at_utc,
            hypothesis_id=self.study.hypothesis_id, feature_id=self.study.feature_id,
            study_id=self.study.study_id,
        ))

    def complete(self, *, completed_at_utc: str) -> TrialRecord:
        if self.trial is None: raise DiscoveryValidationError("trial was not registered")
        self.trial = self.trial_ledger.transition(self.trial.trial_id, to_status=TrialStatus.COMPLETED,
                                                  occurred_at_utc=completed_at_utc)
        return self.trial

    def terminate(self, *, status: TrialStatus | str, occurred_at_utc: str) -> TrialRecord:
        if self.trial is None: raise DiscoveryValidationError("trial was not registered")
        selected = TrialStatus(status)
        if selected not in {TrialStatus.ABORTED, TrialStatus.INVALID}:
            raise DiscoveryValidationError("failed session must terminate ABORTED or INVALID")
        self.trial = self.trial_ledger.transition(self.trial.trial_id, to_status=selected,
                                                  occurred_at_utc=occurred_at_utc)
        return self.trial
