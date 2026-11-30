"""Frozen forecast aggregation. This interface has no fitting or fallback path."""
import math

from backtest.alpha.diagnostics.panels import _select
from backtest.alpha.expression.contracts import RawAlphaObservation, finite
from backtest.alpha.search.contracts import require
from backtest.alpha.search.runtime import shifted
from backtest.discovery.identity import canonical_sha256
from backtest.factors.engine import quality
from backtest.discovery.code_provenance import runtime_code
from backtest.replay.contracts import timestamp
from .contracts import AlphaCombinationSpec, CombinationArtifact, CombinedAlphaObservation, MAX_ROWS, MAX_CHANNELS


def _vector(spec, observations, at):
    require(len(observations)<=MAX_ROWS*MAX_CHANNELS,"combination input capacity")
    grouped={c.raw_alpha.raw_alpha_spec_id:[] for c in spec.channels}
    definitions={c.raw_alpha.raw_alpha_spec_id:c.raw_alpha for c in spec.channels}
    for original in observations:
        require(isinstance(original,RawAlphaObservation),"only leaf RawAlphaObservation inputs; nested combiners prohibited")
        row=RawAlphaObservation.from_record(original.to_record())
        require(row.raw_alpha_spec_id in grouped,"unknown/hidden alpha channel")
        source=definitions[row.raw_alpha_spec_id]
        require((row.instrument,row.horizon_seconds,row.units,row.direction_convention)==
            (source.instrument,source.horizon_seconds,source.units,source.direction_convention),"raw-alpha scope/unit substitution")
        grouped[row.raw_alpha_spec_id].append(dict(observation_id=row.raw_alpha_observation_id,evaluation_time=row.evaluation_time,
            available_time=row.available_time,freshness_time=row.evaluation_time,missingness=row.missing_reason,quality=row.quality,value=row.value))
    rows,audit=[],[]
    missing="AVAILABLE"
    for cid in spec.input_policy.ordered_raw_alpha_spec_ids:
        selected,reason=_select(grouped[cid],at,"BACKWARD_ASOF",spec.input_policy.max_age_us[cid])
        if selected is not None and reason=="AVAILABLE" and (selected["quality"]=="INVALID" or
            spec.input_policy.quality_policy=="HEALTHY_ONLY" and selected["quality"]!="HEALTHY"):
            reason="QUALITY_REJECTED"
        if reason!="AVAILABLE" and missing=="AVAILABLE": missing=reason if reason in {"AMBIGUOUS","STALE_INPUT","QUALITY_REJECTED"} else "UPSTREAM_MISSING"
        eligible=[r for r in grouped[cid] if r["available_time"]<=at]
        latest=max((r["available_time"] for r in eligible),default=None)
        audit.append(dict(raw_alpha_spec_id=cid,status=reason,source=selected,
            ambiguous_publication_ids=sorted({r["observation_id"] for r in eligible if r["available_time"]==latest}) if reason=="AMBIGUOUS" else [],
            conversion="BPS_TO_DECIMAL" if definitions[cid].units=="BPS" else "IDENTITY"))
        rows.append(selected)
    values=[None if r is None or r["value"] is None else r["value"]/(10000. if definitions[cid].units=="BPS" else 1.)
        for cid,r in zip(spec.input_policy.ordered_raw_alpha_spec_ids,rows)]
    return rows,values,audit,missing


class CombinationRuntime:
    def __init__(self,spec,artifact=None):
        self.spec=AlphaCombinationSpec.from_record(spec.to_record())
        self.artifact=CombinationArtifact.from_record(artifact.to_record()) if artifact is not None else None
        if self.spec.family=="TRAIN_FITTED_LINEAR":
            require(self.artifact is not None and self.artifact.fit_plan.spec==self.spec and self.artifact.runtime_code==runtime_code(),"missing/incompatible frozen CombinationArtifact")
            self.weights,self.intercept=self.artifact.weights,self.artifact.intercept
        else:
            require(self.artifact is None,"fixed combination cannot consume fitted artifact")
            self.weights=tuple(1./len(self.spec.channels) for _ in self.spec.channels) if self.spec.family=="EQUAL_WEIGHT" else self.spec.weights
            self.intercept=0.
        self.current_time=None
        self.observations,self.pending,self.evaluation_times=[],[],[]

    def evaluate(self,raw_alphas,*,evaluation_time):
        at=timestamp(evaluation_time)
        require(self.current_time is None or at>self.current_time,"combination cohorts must advance strictly")
        require(len(self.evaluation_times)<MAX_ROWS,"combination evaluation capacity")
        if self.artifact:
            plan=self.artifact.fit_plan
            require(at>=plan.evaluation_start and at>shifted(plan.information_cutoff,int(plan.embargo_seconds*1000000)),"combination apply violates fit cutoff/embargo")
        rows,values,audit,missing=_vector(self.spec,raw_alphas,at)
        contributions=[None]*len(rows)
        value=None
        if missing=="AVAILABLE":
            try:
                contributions=[w*v for w,v in zip(self.weights,values)]
                value=math.fsum((*contributions,self.intercept))
                if not finite(value) or not all(finite(v) for v in contributions): missing="UNDEFINED"
            except (ValueError,OverflowError): missing="UNDEFINED"
        if missing!="AVAILABLE": value,contributions=None,[None]*len(rows)
        result=CombinedAlphaObservation(combination_spec_id=self.spec.combination_spec_id,
            combination_artifact_id=self.artifact.combination_artifact_id if self.artifact else None,evaluation_time=at,
            available_time=shifted(at,self.spec.delay_us),instrument=self.spec.instrument,horizon_seconds=self.spec.horizon_seconds,
            value=value,quality=quality([r["quality"] for r in rows if r is not None]),missing_reason=missing,
            source_raw_alpha_spec_ids=self.spec.input_policy.ordered_raw_alpha_spec_ids,
            source_raw_alpha_observation_ids=tuple(r["observation_id"] if r else None for r in rows),
            effective_weights=self.weights,contributions=tuple(contributions),channel_audit=tuple(audit),intercept=self.intercept)
        self.current_time=at
        self.evaluation_times.append(at)
        self.pending.append(result)
        self.observations.extend(r for r in self.pending if r.available_time<=at)
        self.pending=[r for r in self.pending if r.available_time>at]
        require(len(self.observations)+len(self.pending)<=MAX_ROWS,"combination publication capacity")
        return result

    def checkpoint(self):
        require(self.current_time is not None,"no combination checkpoint")
        return dict(combination_spec_id=self.spec.combination_spec_id,simulation_time=self.current_time,
            state_sha256=canonical_sha256(dict(artifact_id=self.artifact.combination_artifact_id if self.artifact else None,
                observations=[r.combined_alpha_observation_id for r in self.observations],pending=[r.combined_alpha_observation_id for r in self.pending],times=self.evaluation_times)))

    def run(self,raw_alphas,times,*,stop_after=None,resume_boundary=None):
        require(self.current_time is None,"restart requires a fresh runtime and replay from anchor")
        matched=resume_boundary is None
        for at in times:
            if stop_after is not None and timestamp(at)>timestamp(stop_after): break
            self.evaluate(raw_alphas,evaluation_time=at)
            if resume_boundary is not None and self.current_time==resume_boundary["simulation_time"]:
                require(self.checkpoint()==resume_boundary,"combination restart diverged")
                matched=True
        require(matched,"combination restart boundary not reached")
        return tuple(self.observations)
