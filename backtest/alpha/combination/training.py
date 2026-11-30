"""Governed TRAIN-only combination fitting using M8's deterministic ridge math."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from backtest.alpha.expression.training import _model_bytes,_outcome,_outcome_id
from backtest.alpha.expression.contracts import RawAlphaObservation,finite
from backtest.alpha.search.contracts import require
from backtest.alpha.search.runtime import shifted
from backtest.discovery.identity import canonical_json_bytes,canonical_sha256
from backtest.discovery.models import DatasetSnapshot,DatasetSourceFile
from backtest.discovery.research.features import FeaturePoint
from backtest.discovery.research.outcomes import evaluate_outcome
from backtest.discovery.research.splits import PurgeEmbargoContract
from backtest.factors.engine import time
from backtest.discovery.code_provenance import runtime_code
from backtest.replay.contracts import timestamp
from .contracts import CombinationFitPlan,CombinationArtifact,MAX_ROWS,MAX_CHANNELS
from .runtime import _vector


def combination_snapshot(rows,outcomes,*,name="M10 synthetic alpha observations"):
    require(0<len(rows)<=MAX_ROWS*MAX_CHANNELS and 2<=len(outcomes)<=MAX_ROWS,"bounded combination observations required")
    content=canonical_json_bytes(dict(raw_alpha=[r.to_record() for r in rows],outcomes=[o.to_record() for o in outcomes]))
    return DatasetSnapshot(1,name,"SYNTHETIC_COMBINATION",sorted({r.instrument.symbol for r in rows}),sorted({r.instrument.venue for r in rows}),
        "SYNTHETIC",min(r.evaluation_time for r in rows),max([r.available_time for r in rows]+[timestamp(o.outcome_window_end) for o in outcomes]),
        [DatasetSourceFile("observations.json",len(content),hashlib.sha256(content).hexdigest())],"M10_ALPHA_OBSERVATIONS_V1",len(rows)+len(outcomes),None,min(r.evaluation_time for r in rows))


def validate_inputs(plan,rows,outcomes,auth,*,validate_labels=True):
    from .governance import snapshot
    require(tuple(r.raw_alpha_observation_id for r in rows)==plan.source_observation_ids and tuple(_outcome_id(o) for o in outcomes)==plan.outcome_observation_ids,"ordered combination observation IDs differ from plan")
    require(combination_snapshot(rows,outcomes,name=snapshot(plan).dataset_name).dataset_snapshot_id==snapshot(plan).dataset_snapshot_id,"combination snapshot differs from exact observations")
    actual={r.raw_alpha_observation_id:r for r in auth["rows"]}
    require(all(actual.get(r.raw_alpha_observation_id)==r for r in rows),"unpublished/substituted alpha input")
    order=plan.spec.input_policy.ordered_raw_alpha_spec_ids
    require(tuple(rows)==tuple(sorted(rows,key=lambda r:(r.evaluation_time,order.index(r.raw_alpha_spec_id),r.available_time,r.raw_alpha_observation_id))),"combination records must follow time/semantic channel order")
    targets={timestamp(o.evaluation_time):o for o in outcomes}
    times=plan.training_times if isinstance(plan,CombinationFitPlan) else plan.evaluation_times
    require(len(targets)==len(outcomes) and tuple(targets)==times,"one ordered target per registered callback required")
    if not validate_labels: return
    if isinstance(plan,CombinationFitPlan):
        require(all(plan.training_start<=r.evaluation_time<=plan.training_end and r.available_time<=plan.information_cutoff for r in rows),
            "combination FIT input lies outside registered TRAIN range/cutoff")
    contract=PurgeEmbargoContract(plan.outcome_spec.horizon_seconds,plan.embargo_seconds if isinstance(plan,CombinationFitPlan) else 0.)
    for at,outcome in targets.items():
        require(outcome.feature_id==plan.target_feature_id and outcome.outcome_type==plan.outcome_spec.outcome_type and
            timestamp(outcome.feature_cutoff_time)==timestamp(outcome.outcome_window_start)==at,"combination outcome scope mismatch")
        end=timestamp(contract.outcome_window_end(at))
        require(timestamp(outcome.outcome_window_end)==end and end<=plan.information_cutoff,"immature combination outcome beyond information cutoff")
        if outcome.value is not None:
            require(outcome.missing_reason is None and finite(outcome.value) and outcome.target_observation_time is not None and
                at<timestamp(outcome.target_observation_time)<=plan.information_cutoff,"immature or invalid combination target")
        if isinstance(plan,CombinationFitPlan):
            require(outcome.value is not None and end<shifted(plan.evaluation_start,-int(plan.embargo_seconds*1000000)) and
                plan.evaluation_start>shifted(plan.information_cutoff,int(plan.embargo_seconds*1000000)),"combination training label violates purge/embargo")
        factors=[r for r in auth["factors"] if r.feature_id==plan.target_feature_id and r.evaluation_time==at]
        require(len(factors)==1 and factors[0].instrument==plan.spec.instrument,"outcome anchor must match exact output Instrument")
        r=factors[0]
        point=FeaturePoint(r.feature_id,r.instrument.symbol,r.instrument.venue,r.instrument.instrument_id,r.evaluation_time,r.available_time,
            r.value,r.source_factual_ids,r.source_time_start,r.source_time_end)
        expected=evaluate_outcome(point,[e.fact for e in auth["events"] if e.instrument==plan.spec.instrument],plan.outcome_spec)
        require(expected==outcome,"combination target does not reproduce authenticated factual observations")


def coefficients(plan,rows,outcomes):
    matrix=[]
    for at in plan.training_times:
        selected,values,_,missing=_vector(plan.spec,rows,at)
        require(missing=="AVAILABLE" and all(r["available_time"]<=plan.information_cutoff for r in selected),"ineligible combination TRAIN vector")
        matrix.append(values)
    # Private mathematical adapter only: no ModelSpec/ModelArtifact is created or
    # published. The M8 solver's envelope is discarded; M10 owns all provenance.
    numerical=SimpleNamespace(model_spec=SimpleNamespace(hyperparameters={"ridge_lambda":plan.spec.ridge_lambda},
        model_spec_id=plan.spec.combination_spec_id,outcome=plan.outcome_spec),feature_set=SimpleNamespace(feature_set_id=plan.spec.input_policy.combination_input_policy_id),
        input_policy=SimpleNamespace(ordered_feature_ids=plan.spec.input_policy.ordered_raw_alpha_spec_ids))
    result=json.loads(_model_bytes(numerical,matrix,[o.value for o in outcomes]))
    return tuple(result["weights"]),result["intercept"],matrix


def fit_combination(plan,rows,outcomes,*,planner,session,search_space_id,authority_root,output_root,audit_time):
    from .governance import start_attempt,check_attempt,expose,finish
    from .sources import authenticate_sources
    from .artifacts import publish
    require(isinstance(plan,CombinationFitPlan) and not Path(output_root).exists(),"fit plan/new output root required")
    program,reg,join=start_attempt(plan,planner=planner,session=session,search_space_id=search_space_id,audit_time=audit_time)
    try:
        check_attempt(plan,session,reg,program,audit_time)
        rows=tuple(RawAlphaObservation.from_record(r.to_record()) for r in rows)
        outcomes=tuple(_outcome(o.to_record()) for o in outcomes)
        auth=authenticate_sources(plan.spec,root=authority_root,source_references=reg["source_references"],m9_references=reg["m9_references"])
        validate_inputs(plan,rows,outcomes,auth)
        exposure=expose(plan,auth,rows,outcomes,planner,session,audit_time)
        weights,intercept,_=coefficients(plan,rows,outcomes)
        content=dict(format="M10_LINEAR_JSON_V1",combination_spec_id=plan.spec.combination_spec_id,ordered_raw_alpha_spec_ids=plan.spec.input_policy.ordered_raw_alpha_spec_ids,
            weights=weights,intercept=intercept,units="DECIMAL_RETURN")
        artifact=CombinationArtifact(fit_plan=plan,weights=weights,intercept=intercept,artifact_sha256=canonical_sha256(content),runtime_code=runtime_code(),
            code_identity=session.code_identity,environment_identity=session.environment_identity,fit_trial_id=session.trial.trial_id,
            fit_execution_plan_id=session.plan.execution_plan_id,search_space_id=search_space_id,search_variant_id=join["variant_id"])
        manifest=publish(plan,rows,outcomes,artifact,auth,reg,join,exposure,session,output_root,audit_time,phase="FIT")
        finish(planner,session,audit_time=audit_time,bundle_id=manifest["combination_bundle_id"])
        return artifact
    except BaseException as exc:
        if session.trial.status.value=="RUNNING": finish(planner,session,audit_time=audit_time,exc=exc)
        raise


def verify_combination_fit(root,*,planner,authority_root):
    from .artifacts import verify_combination_bundle
    from backtest.alpha.evidence.storage import json_record
    require(json_record(root,"manifest.json")["phase"]=="FIT","combination fit authority required")
    manifest=verify_combination_bundle(root,planner=planner,authority_root=authority_root)
    return CombinationArtifact.from_record(json_record(root,"fit/combination-artifact.json")),manifest
