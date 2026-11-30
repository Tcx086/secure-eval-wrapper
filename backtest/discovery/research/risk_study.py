"""Risk campaign registration and semantic replay using existing ledgers/storage."""
from pathlib import Path

from backtest.alpha.evidence.storage import hashes, json_record, verify_files, write_json
from backtest.alpha.search.contracts import require
from backtest.alpha.search.governance import _Entry
from backtest.discovery.identity import canonical_json_bytes, canonical_sha256, semantic_id
from backtest.discovery.models import DatasetSnapshot, DatasetSourceFile, InspectionRecord, StudyManifest, TrialStatus
from backtest.discovery.registry import AppendOnlyJournal
from backtest.discovery.validation import DiscoveryValidationError, thaw_json
from backtest.replay.contracts import timestamp
from .execution_plan import CampaignManifest, StudyExecutionPlan
from .multi_asset_risk import evaluate_risk
from .risk_contracts import RiskFactor, RiskPlan, StrategyReturns


def risk_inputs(series, factors, regimes=()):
    require(1 <= len(series) <= 16 and 1 <= len(factors) <= 12 and len(regimes) <= 4096, "risk input bound")
    return dict(series=[s.to_record() for s in sorted(series,key=lambda s:s.strategy_id)],
        factors=[f.to_record() for f in sorted(factors,key=lambda f:f.factor_id)],
        regimes=sorted((dict(r) for r in regimes),key=lambda r:r["evaluation_time"]))


def risk_snapshot(data):
    series = [StrategyReturns.from_record(r) for r in data["series"]]
    for row in data["factors"]: RiskFactor.from_record(row)
    encoded = canonical_json_bytes(data)
    require(len(encoded) <= 64*1024*1024, "risk input artifact bound")
    return DatasetSnapshot(1, "Synthetic strategy-return risk fixture", "SYNTHETIC_RISK_INPUTS",
        sorted({a.instrument_identity for s in series for a in s.assets}),
        sorted({a.venue for s in series for a in s.assets}), "SYNTHETIC",
        min(s.period_start for s in series), max(s.period_end for s in series),
        [DatasetSourceFile("risk-inputs.json",len(encoded),canonical_sha256(data))], "MULTI_ASSET_RISK_V1",
        sum(len(s.observations) for s in series), None, min(s.period_start for s in series))


def _evaluate(plan, data):
    return evaluate_risk(plan, tuple(StrategyReturns.from_record(s) for s in data["series"]),
        tuple(RiskFactor.from_record(f) for f in data["factors"]), regimes=data["regimes"])


class RiskStudy:
    """Single-writer bounded gateway. TrialLedger alone owns trial/status sequence."""
    def __init__(self, root, *, trials, contamination):
        self.trials, self.contamination = trials, contamination
        self.registrations = AppendOnlyJournal(Path(root)/"risk-registrations.jsonl", record_type="risk-registration",
            identity_field="entry_id", loader=_Entry.from_record)
        self.results = AppendOnlyJournal(Path(root)/"risk-results.jsonl", record_type="risk-result",
            identity_field="entry_id", loader=_Entry.from_record)

    def _prior(self, study, lineage=()):
        u = study.evaluation_universe
        direct = self.contamination.prior_inspections(dataset_snapshot_id=study.dataset_snapshot_id,
            start_time=u.start_time,end_time=u.end_time)
        related_studies = {r.payload["study"]["study_id"] for r in self.registrations.records()
            if set(r.payload["upstream_lineage"]) & set(lineage)}
        related = [i for i in self.contamination.records() if i.study_id in related_studies]
        return tuple(sorted({i.inspection_id:i for i in (*direct,*related)}.values(),key=lambda i:i.inspection_id))

    def register_campaign(self, campaign, variants, *, code, environment, at):
        """variants: execution-plan ID -> (RiskPlan, StudyExecutionPlan, StudyManifest, inputs)."""
        campaign = CampaignManifest.from_record(campaign.to_record())
        at = timestamp(at)
        require(1 <= len(variants) <= 16 and len(self.registrations.records())+len(variants) <= 128, "risk campaign capacity")
        require(set(variants) == set(campaign.study_execution_plan_ids), "every registered variant must be retained")
        require(dict(campaign.multiple_testing_policy) == {"method":"DESCRIPTIVE_ONLY", "selection":"NONE"}, "no hidden hedge winner selection")
        require(timestamp(campaign.created_at_utc) <= at, "registration predates campaign")
        require(not any(r.payload["campaign"]["campaign_id"] == campaign.campaign_id for r in self.registrations.records()), "campaign already registered")
        validated = []
        for pid,(plan,execution,study,data) in sorted(variants.items()):
            plan = RiskPlan.from_record(plan.to_record())
            execution = StudyExecutionPlan.from_record(execution.to_record())
            study = StudyManifest.from_record(study.to_record())
            snapshot = risk_snapshot(data)
            require(execution.execution_plan_id == pid and execution.study_id == study.study_id and
                execution.dataset_snapshot_id == study.dataset_snapshot_id == snapshot.dataset_snapshot_id,
                "execution/study/snapshot mismatch")
            require(execution.hypothesis_id == study.hypothesis_id and execution.feature_id == study.feature_id, "execution lineage mismatch")
            require(study.study_type == "MULTI_ASSET_RISK_V1" and
                dict(study.planned_binning_policy) == dict(execution.binning_spec) == {"risk_plan_id":plan.plan_id}, "study must freeze exact risk plan")
            require(dict(execution.split_spec) == {"fit_end":plan.fit_end, "as_of":plan.as_of} and
                dict(study.planned_split_policy) == dict(execution.split_spec), "fit/evaluation choices must be frozen")
            require(execution.research_clock.value == "AVAILABLE_TIME" and
                dict(execution.minimum_sample_policy) == {"minimum_samples":plan.minimum_samples} and
                dict(execution.quality_eligibility) == {"quality":"HEALTHY_ONLY"} and
                dict(execution.stability_spec) == {"registered_rolling_rows":plan.rolling_rows}, "execution policy conflicts with risk plan")
            require(timestamp(study.evaluation_universe.start_time) == plan.target_times[0] and
                timestamp(study.evaluation_universe.end_time) == plan.target_times[-1], "sample range mismatch")
            require(timestamp(study.created_at_utc) <= timestamp(campaign.created_at_utc), "campaign predates study")
            lineage = sorted({"candidate:"+s["candidate_id"] for s in data["series"]} | {"trial:"+s["trial_id"] for s in data["series"]})
            prior = self._prior(study,lineage)
            require(all(timestamp(i.inspected_at_utc) <= at for i in prior), "registration backdates known exposure")
            # Validate contracts/bindings without inspecting numerical outcomes at registration.
            require({s["strategy_id"] for s in data["series"]} == set(plan.strategy_ids) and
                {f["factor_id"] for f in data["factors"]} == set(plan.factor_ids), "input universe mismatch")
            validated.append((plan,execution,study,data,prior,lineage))
        trials = []
        for plan,execution,study,data,prior,lineage in validated:
            trial = self.trials.register_new(study=study,code_identity=code,environment_identity=environment,registered_at_utc=at)
            self.registrations.append(_Entry(kind="RISK_REGISTRATION",payload=dict(campaign=campaign.to_record(),plan=plan.to_record(),
                execution=execution.to_record(),study=study.to_record(),input_digest=canonical_sha256(data),trial_id=trial.trial_id,
                registered_at=at,prior_inspection_ids=[i.inspection_id for i in prior],upstream_lineage=lineage,
                contamination_class="PREVIOUSLY_SEEN" if prior else "SYNTHETIC_REGISTERED_RESEARCH_NOT_OOS_CERTIFICATION")))
            trials.append(trial)
        return tuple(trials)

    def _registration(self, trial_id):
        matches = [r for r in self.registrations.records() if r.payload["trial_id"] == trial_id]
        require(len(matches) == 1, "unregistered risk trial")
        return matches[0]

    def run(self, trial_id, plan, data, *, output, at):
        registration = self._registration(trial_id)
        reg = registration.payload
        at = timestamp(at)
        require(at >= timestamp(reg["registered_at"]) and at >= plan.as_of, "run predates registration/data cutoff")
        require(self.trials.get(trial_id).status is TrialStatus.REGISTERED, "attempt cannot be rerun")
        # A partial registration cannot execute and hide omitted variants.
        peers = [r for r in self.registrations.records() if r.payload["campaign"]["campaign_id"] == reg["campaign"]["campaign_id"]]
        require({r.payload["execution"]["execution_plan_id"] for r in peers} == set(reg["campaign"]["study_execution_plan_ids"]), "incomplete campaign registration")
        self.trials.transition(trial_id,to_status="RUNNING",occurred_at_utc=at)
        try:
            require(plan.to_record() == RiskPlan.from_record(reg["plan"]).to_record() and canonical_sha256(data) == reg["input_digest"], "registered inputs or choices changed")
            study = StudyManifest.from_record(reg["study"])
            require(self.trials.get(trial_id).study_id == study.study_id, "trial study substitution")
            prior = self._prior(study,reg["upstream_lineage"])
            require(all(timestamp(i.inspected_at_utc) <= at for i in prior), "run backdates inspection")
            u = study.evaluation_universe
            exposure = self.contamination.record(InspectionRecord(1,study.dataset_snapshot_id,u.start_time,u.end_time,
                "MULTI_ASSET_RISK", "FORWARD_RETURN_RESULTS",at,hypothesis_id=study.hypothesis_id,feature_id=study.feature_id,study_id=study.study_id))
            evidence = _evaluate(plan,data)
            root = Path(output)
            root.mkdir(parents=True,exist_ok=False)
            write_json(root/"risk-inputs.json",data)
            write_json(root/"risk-plan.json",plan.to_record())
            write_json(root/"risk-evidence.json",evidence.to_record())
            write_json(root/"registration.json",registration.to_record())
            result = _Entry(kind="RISK_RESULT",payload=dict(trial_id=trial_id,registration_id=registration.entry_id,
                evidence_id=evidence.evidence_id,inspection_id=exposure.inspection_id,prior_inspection_ids=[i.inspection_id for i in prior],
                status="COMPLETED",contamination_class="PREVIOUSLY_SEEN" if prior else reg["contamination_class"]))
            self.results.append(result)
            write_json(root/"result.json",result.to_record())
            manifest = dict(schema_version=1,trial_id=trial_id,evidence_id=evidence.evidence_id,
                files=hashes(root,["risk-inputs.json","risk-plan.json","risk-evidence.json","registration.json","result.json"]))
            manifest["risk_bundle_id"] = semantic_id("multi-asset-risk-bundle",manifest)
            write_json(root/"manifest.json",manifest)
            self.trials.transition(trial_id,to_status="COMPLETED",occurred_at_utc=at)
            return evidence
        except Exception as exc:
            status = "INVALID" if isinstance(exc,(DiscoveryValidationError,ValueError,TypeError,KeyError)) else "ABORTED"
            self.results.append(_Entry(kind="RISK_FAILURE",payload=dict(trial_id=trial_id,status=status,reason=type(exc).__name__+": "+str(exc))))
            self.trials.transition(trial_id,to_status=status,occurred_at_utc=at)
            raise

    def verify(self, root):
        """Require retained independent registration/result/trial/inspection authorities, then replay."""
        manifest = json_record(root,"manifest.json")
        require(manifest["risk_bundle_id"] == semantic_id("multi-asset-risk-bundle",{k:v for k,v in manifest.items() if k != "risk_bundle_id"}), "risk manifest identity")
        verify_files(root,manifest["files"],complete=True)
        registration = self._registration(manifest["trial_id"])
        require(json_record(root,"registration.json") == registration.to_record(), "retained registration mismatch")
        reg = registration.payload
        require(self.trials.get(manifest["trial_id"]).status is TrialStatus.COMPLETED, "terminal trial required")
        results = [r for r in self.results.records() if r.payload["trial_id"] == manifest["trial_id"]]
        require(len(results) == 1 and results[0].to_record() == json_record(root,"result.json"), "retained result mismatch")
        result = results[0].payload
        require(result["status"] == "COMPLETED" and result["registration_id"] == registration.entry_id, "result registration mismatch")
        inspection = next((i for i in self.contamination.records() if i.inspection_id == result["inspection_id"]),None)
        require(inspection is not None and inspection.study_id == reg["study"]["study_id"] and inspection.dataset_snapshot_id == reg["study"]["dataset_snapshot_id"], "inspection authority missing")
        require(set(result["prior_inspection_ids"]) <= {i.inspection_id for i in self.contamination.records()}, "prior inspections missing")
        plan = RiskPlan.from_record(json_record(root,"risk-plan.json"))
        data = json_record(root,"risk-inputs.json")
        require(plan.to_record() == RiskPlan.from_record(reg["plan"]).to_record() and canonical_sha256(data) == reg["input_digest"], "registered inputs mismatch")
        evidence = _evaluate(plan,data)
        require(evidence.evidence_id == manifest["evidence_id"] == result["evidence_id"] and evidence.to_record() == json_record(root,"risk-evidence.json"), "risk semantic replay mismatch")
        return evidence
