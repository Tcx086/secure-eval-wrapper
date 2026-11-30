"""Registered F3 attempts on the existing TrialLedger and ContaminationLedger."""
from backtest.alpha.search.contracts import require
from backtest.alpha.search.governance import _Entry
from backtest.discovery.models import InspectionRecord, StudyManifest, TrialStatus
from backtest.discovery.registry import AppendOnlyJournal
from backtest.discovery.validation import DiscoveryValidationError
from backtest.replay.contracts import timestamp
from .competition_ecology import EcologyPlan, evaluate_competition


class EcologyStudy:
    def __init__(self, root, *, trials, contamination):
        self.trials, self.contamination = trials, contamination
        self.registrations = AppendOnlyJournal(root / "ecology-registrations.jsonl", record_type="ecology-registration",
            identity_field="entry_id", loader=_Entry.from_record)
        self.results = AppendOnlyJournal(root / "ecology-results.jsonl", record_type="ecology-result",
            identity_field="entry_id", loader=_Entry.from_record)

    def _prior(self, study):
        u = study.evaluation_universe
        return self.contamination.prior_inspections(dataset_snapshot_id=study.dataset_snapshot_id,
            start_time=u.start_time, end_time=u.end_time)

    def register(self, plan, ecology, *, study, code, environment, at):
        plan = EcologyPlan.from_record(plan.to_record())
        study = StudyManifest.from_record(study.to_record())
        at = timestamp(at)
        require(len(self.registrations.records()) < 128, "bounded ecology attempt ledger")
        require(study.study_type == "F3_ECOLOGY_V1" and dict(study.planned_binning_policy) == {"ecology_plan_id":plan.ecology_plan_id}
            and study.dataset_snapshot_id == plan.dataset_snapshot_id, "study must bind exact ecology choices")
        require(study.feature_id in ecology.payload["feature_ids"], "study feature outside candidate dependencies")
        u = study.evaluation_universe
        require(all(timestamp(u.start_time) <= s.evaluation_time <= timestamp(u.end_time) for s in plan.scenarios),
                "scenario time outside registered study")
        require(ecology.payload["instrument"]["symbol"] in u.symbols and ecology.payload["instrument"]["venue"] in u.venues,
                "candidate outside study universe")
        require(timestamp(study.created_at_utc) <= at, "registration predates study")
        require((plan.candidate_id, plan.expression_id, plan.dataset_snapshot_id, plan.rules.ecology_rules_id) ==
            (ecology.payload["candidate_id"], ecology.payload["expression_id"], ecology.payload["dataset_snapshot_id"], ecology.payload["rules"]["ecology_rules_id"]), "registered alpha evidence substitution")
        prior = self._prior(study)
        require(all(timestamp(i.inspected_at_utc) <= at for i in prior), "registration backdates known exposure")
        # Dataset-wide inspections cannot be hidden by changing the ecology family or threshold.
        contaminated = bool(prior) or ecology.payload["contamination_class"] in {"PREVIOUSLY_SEEN", "DESIGN_CONTAMINATED"}
        trial = self.trials.register_new(study=study, code_identity=code, environment_identity=environment, registered_at_utc=at)
        self.registrations.append(_Entry(kind="ECOLOGY_REGISTRATION", payload=dict(plan=plan.to_record(),
            alpha_ecology=ecology.to_record(), study=study.to_record(), trial_id=trial.trial_id, registered_at=at,
            prior_inspection_ids=sorted(i.inspection_id for i in prior), contamination_class="PREVIOUSLY_SEEN" if contaminated else "REGISTERED_RESEARCH_NOT_OOS_CERTIFICATION")))
        return trial

    def run(self, trial_id, plan, ecology, *, at):
        matches = [r.payload for r in self.registrations.records() if r.payload["trial_id"] == trial_id]
        require(len(matches) == 1, "unregistered ecology attempt")
        reg = matches[0]
        at = timestamp(at)
        require(at >= timestamp(reg["registered_at"]), "run predates registration")
        trial = self.trials.get(trial_id)
        require(trial.status is TrialStatus.REGISTERED, "attempt cannot be rerun")
        self.trials.transition(trial_id, to_status="RUNNING", occurred_at_utc=at)
        try:
            require(plan.to_record() == EcologyPlan.from_record(reg["plan"]).to_record() and
                    ecology.to_record() == type(ecology).from_record(reg["alpha_ecology"]).to_record(), "registered choices/evidence changed")
            study = StudyManifest.from_record(reg["study"])
            require(trial.study_id == study.study_id, "trial study substitution")
            prior = self._prior(study)
            require(all(timestamp(i.inspected_at_utc) <= at for i in prior), "run backdates exposure")
            u = study.evaluation_universe
            exposure = self.contamination.record(InspectionRecord(1, study.dataset_snapshot_id, u.start_time, u.end_time,
                "F3_ECOLOGY", "FORWARD_RETURN_RESULTS", at, hypothesis_id=study.hypothesis_id,
                feature_id=study.feature_id, study_id=study.study_id))
            evidence, performance = evaluate_competition(plan, ecology)
            status = "INVALID" if any("failure" in r for r in evidence.payload["results"]) else "COMPLETED"
            row = _Entry(kind="ECOLOGY_RESULT", payload=dict(trial_id=trial_id, plan_id=plan.ecology_plan_id,
                evidence=evidence.to_record(), performance=performance, inspection_id=exposure.inspection_id,
                prior_inspection_ids=sorted(i.inspection_id for i in prior),
                contamination_class="PREVIOUSLY_SEEN" if prior else reg["contamination_class"], status=status))
            self.results.append(row)
            self.trials.transition(trial_id, to_status=status, occurred_at_utc=at)
            return evidence, performance
        except Exception as exc:
            status = "INVALID" if isinstance(exc, (DiscoveryValidationError, ValueError, TypeError, KeyError, OverflowError)) else "ABORTED"
            self.results.append(_Entry(kind="ECOLOGY_RESULT", payload=dict(trial_id=trial_id,
                plan_id=reg["plan"]["ecology_plan_id"], status=status, reason=type(exc).__name__+": "+str(exc))))
            self.trials.transition(trial_id, to_status=status, occurred_at_utc=at)
            raise
