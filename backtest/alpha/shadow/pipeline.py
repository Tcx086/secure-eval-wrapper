"""M13 temporal adapter around unchanged M3/M6/M8/M10/M11/M12 evaluators."""
import math
from dataclasses import replace
from pathlib import Path

import backtest
from backtest.alpha.combination.contracts import AlphaCombinationSpec, CombinationArtifact
from backtest.alpha.combination.runtime import CombinationRuntime
from backtest.alpha.combination.signals import CombinationSignalGraphSpec, CombinationSignalRuntime
from backtest.alpha.combination.sources import path
from backtest.alpha.economics.contracts import EconomicsResearchPlan, LiquidityMetricObservation
from backtest.alpha.economics.runtime import EconomicsRuntime
from backtest.alpha.portfolio_research.contracts import PortfolioResearchPlan
from backtest.alpha.portfolio_research.runtime import PortfolioRuntime
from backtest.alpha.search.contracts import require
from backtest.alpha.search.runtime import ResearchRuntime, CompiledVariant, shifted
from backtest.discovery.data.models import ObservationEnvelope
from backtest.discovery.identity import canonical_sha256, semantic_id
from backtest.discovery.code_provenance import research_operation
from backtest.discovery.research.features import FeaturePoint
from backtest.discovery.research.outcomes import evaluate_outcome
from backtest.factors.registry import FactorRegistry
from backtest.replay.contracts import TimerSpec
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from backtest.replay.sources import EventReplaySource
from .authority import expression_runtime

LAYERS=("factors","predictions","raw_alpha","signals","combined_alpha","combined_signals","economics","costs","liquidity","capacity","feasibility","regimes","desired_exposure","intents","hypothetical_actions","fills","states")


def retime_portfolio(spec):
    """Instantiate only calendar slots, preregistered by the M13 session identity."""
    plan=PortfolioResearchPlan.from_record(spec.freeze.upstream["portfolio_plan"])
    rebalance=replace(plan.spec.rebalance,times=spec.evaluation_times,rebalance_policy_id="")
    policy=replace(plan.spec,rebalance=rebalance,end_time=shifted(spec.planned_end,-1),portfolio_construction_id="")
    return replace(plan,spec=policy,portfolio_research_plan_id="")


class Pipeline:
    @research_operation
    def __init__(self,spec,root,events,watermark,*,admissions=None):
        self.spec,self.root,self.events,self.watermark=spec,root,events,watermark
        self.source=EventReplaySource.synthetic(events) if events else EventReplaySource(lambda:iter(()),dict(kind="SYNTHETIC_ONLY",source_digest=canonical_sha256([])),True)
        self.expressions={eid:expression_runtime(d,root,admitted=admissions[eid] if admissions is not None else None)
            for eid,d in spec.freeze.upstream["binding"]["expressions"].items()}
        for runtime in self.expressions.values():
            runtime.factor=ResearchRuntime(CompiledVariant(runtime.graph.variant,runtime.registry),replay_input_id=self.source.source_id)
            runtime.resume_boundary=None
        self.combinations={cid:CombinationRuntime(AlphaCombinationSpec.from_record(v["spec"]),CombinationArtifact.from_record(v["artifact"]) if v["artifact"] else None)
            for cid,v in spec.freeze.upstream["binding"]["combinations"].items()}
        self.combined_signals={cid:CombinationSignalRuntime(CombinationSignalGraphSpec.from_record(v["signal_graph"]))
            for cid,v in spec.freeze.upstream["binding"]["combinations"].items() if v["signal_graph"]}
        self.economics={}
        for cid,d in spec.freeze.upstream["binding"]["economics"].items():
            plan=EconomicsResearchPlan.from_record(d["plan"])
            auth=dict(source=self.source,registry=FactorRegistry(path(root,d["registry"]),Path(backtest.__file__).parent),liquidity=[],rows=[],diagnostics=d["qualification"]["diagnostics"])
            self.economics[cid]=EconomicsRuntime(plan,auth)
        self.portfolio=PortfolioRuntime(retime_portfolio(spec),dict(authorities={},source=self.source)) if spec.mode=="PORTFOLIO_SHADOW" else None

    def describe(self): return dict(strategy_id="m13-shadow-observer",strategy_version="1",parameters={"session_id":self.spec.shadow_session_id})

    def reset(self, context):
        for r in self.expressions.values(): r.reset()
        for r in self.economics.values(): r.reset(context)
        if self.portfolio: self.portfolio.reset(context)

    def on_cohort(self,cohort,market,portfolio):
        at=cohort.simulation_time
        for r in self.expressions.values(): r.on_cohort(cohort,market,portfolio)
        raw={a.raw_alpha_observation_id:a for r in self.expressions.values() for a in r.raw_alphas}
        if at in self.spec.evaluation_times:
            for r in self.combinations.values():
                ids=set(r.spec.input_policy.ordered_raw_alpha_spec_ids)
                r.evaluate([a for a in raw.values() if a.raw_alpha_spec_id in ids],evaluation_time=at)
        for cid,r in self.combined_signals.items():
            previous=r.engine.current_time
            r.evaluate([v for v in self.combinations[cid].observations if v.available_time<=at and (previous is None or v.available_time>previous)],evaluation_time=at)
        for cid,r in self.economics.items():
            r.now=at; r.events.update({e.event_id:e for e in cohort.events}); r.context.evaluate(cohort,market)
            require(len(r.events)<=10000,"shadow factual history capacity")
            trades=[e for e in cohort.events if e.instrument==r.plan.spec.instrument and e.kind=="TRADE"]
            if trades:
                observed=all(e.quality.value=="HEALTHY" for e in trades)
                # Registered synthetic source recipe, not executable depth.
                r.auth["liquidity"].append(LiquidityMetricObservation(spec=r.plan.spec.capacity.liquidity,window_end=at,available_time=at,
                    value=1000000. if observed else None,quality="HEALTHY" if observed else "INVALID",missing_reason="AVAILABLE" if observed else "UPSTREAM_MISSING"))
            if at in self.spec.evaluation_times:
                rows=[a for a in self.combinations[r.plan.spec.source_spec_id].observations if a.evaluation_time==at]
                require(len(rows)==1,"M13 V1 requires zero publication delay combined alpha")
                alpha=rows[0]
                from backtest.alpha.economics.costs import trade_reference
                r.decisions[at]=trade_reference(market.instruments.get(r.plan.spec.instrument),r.plan.spec.latency.reference_max_age_us,r.plan.spec.feasibility.quality_policy)
                r.auth["rows"].append(alpha)
            due=[a for a in r.auth["rows"] if shifted(a.evaluation_time,r.plan.delay_us)==at]
            for alpha in due:
                r._arrival(alpha,market.instruments.get(r.plan.spec.instrument))
            if self.portfolio:
                prior=self.spec.freeze.upstream["binding"]["economics"][cid]["qualification"]
                self.portfolio.auth["authorities"][cid]=dict(prior,economics=[v.to_record() for v in r.economics],
                    feasibility={v.payload["economics_observation_id"]:v.to_record() for v in r.feasibility},capacity={v.observation_id:v.to_record() for v in r.capacities})
        if self.portfolio: self.portfolio.on_cohort(cohort,market,portfolio)
        return ()

    def run(self):
        s=self.spec
        times=set(s.evaluation_times)
        times.update(shifted(t,retime_portfolio(s).spec.rebalance.delay_us) for t in s.evaluation_times)
        times.update(shifted(t,r.plan.delay_us) for t in s.evaluation_times for r in self.economics.values())
        # Fixed heartbeat cohorts expose every outage; batch edges add no cohort.
        n=0
        while (t:=shifted(s.freeze.shadow_start_time,n*s.freeze.source.cadence_us))<s.planned_end:
            times.add(t); n+=1
        times={t for t in times if t<self.watermark}
        # Each consumer still enforces its frozen age policy. A stricter global
        # stale flag must not override a longer permitted M11/M12 input age.
        maximum_age=max([retime_portfolio(s).spec.rebalance.market_max_age_us]+
            [max(r.plan.spec.feasibility.book_max_age_us,r.plan.spec.latency.reference_max_age_us) for r in self.economics.values()])
        replay=EventBacktestEngine(ReplayConfig(s.freeze.shadow_start_time,shifted(self.watermark,-1),stale_after_microseconds=maximum_age,max_events=10000,max_cohorts=1000,max_instruments=8)).run(
            sources=[self.source],strategies=[self],timers=[TimerSpec("m13-"+str(i),t,"m13-shadow-observer",{}) for i,t in enumerate(sorted(times))])
        require(not replay.decisions and not replay.fills,"shadow observer leaked M3 trading decisions")
        records=lambda rows:[v.to_record() for v in rows]
        docs={k:[] for k in LAYERS}
        for r in self.expressions.values():
            for key,rows in (("factors",r.factor.observations),("predictions",r.predictions),("raw_alpha",r.raw_alphas),("signals",r.signal.observations)):
                docs[key].extend(records(rows))
        for r in self.combinations.values(): docs["combined_alpha"].extend(records(r.observations))
        for r in self.combined_signals.values(): docs["combined_signals"].extend(records(r.observations))
        for r in self.economics.values():
            for key,rows in (("economics",r.economics),("costs",r.costs),("capacity",r.capacities),("feasibility",r.feasibility),("regimes",r.context.regime_observations)): docs[key].extend(records(rows))
            docs["liquidity"].extend(records(r.auth["liquidity"]))
        if self.portfolio:
            r=self.portfolio
            for key,rows in (("desired_exposure",r.desires),("intents",r.intents),("states",r.states)): docs[key]=records(rows)
            docs["hypothetical_actions"]=r.requests
            docs["fills"]=[dict(v,available_time=v["event_time"],shadow_fill_id=semantic_id("shadow-fill",v)) for v in r.ledger.fills]
        # Shared factor nodes are deduplicated by semantic identity, never value.
        for key,rows in docs.items():
            docs[key]=sorted({canonical_sha256(v):v for v in rows}.values(),key=lambda v:(available(v),canonical_sha256(v)))
        require(sum(map(len,docs.values()))<=100000,"shadow observation capacity")
        return docs,self.outcomes()

    def outcomes(self):
        rows=[]
        for r in self.expressions.values():
            spec=r.model.artifact.model_spec.outcome
            require(spec.clock.value=="AVAILABLE_TIME" and spec.outcome_type.value=="FORWARD_SIMPLE_RETURN","shadow outcome semantics unsupported")
            factors={f.factor_observation_id:f for f in r.factor.observations}
            for p in r.predictions:
                target=shifted(p.evaluation_time,int(spec.horizon_seconds*1e6))
                deadline=shifted(target,int(spec.maximum_alignment_gap_seconds*1e6)) if spec.alignment_rule.value=="FIRST_AT_OR_AFTER" else target
                status="PENDING_MATURITY"; value=None; result=None
                if deadline<self.watermark:
                    facts=[e.fact for e in self.events if isinstance(e.fact,ObservationEnvelope) and e.available_time<=deadline and e.quality.value=="HEALTHY"]
                    factor=factors.get(p.feature_observation_ids[0])
                    if factor and factor.value is not None and factor.source_factual_ids:
                        point=FeaturePoint(p.ordered_feature_ids[0],p.instrument.symbol,p.instrument.venue,p.instrument.instrument_id,p.evaluation_time,factor.available_time,
                            factor.value,factor.source_factual_ids,factor.source_time_start,factor.source_time_end)
                        result=evaluate_outcome(point,facts,spec)
                    status="INVALID_TARGET" if p.value is None else "MISSING_TARGET" if result is None or result.value is None else "MATURE"
                    value=result.value if result else None
                bps=value*10000 if value is not None else None
                body=dict(prediction_id=p.prediction_observation_id,evaluation_time=p.evaluation_time,available_time=deadline if status!="PENDING_MATURITY" else p.available_time,
                    maturity_time=deadline,target_time=target,status=status,outcome_bps=bps,outcome=None if result is None else result.to_record(),
                    reason="FORECAST_UNAVAILABLE" if status=="INVALID_TARGET" else result.missing_reason if result else "TARGET_PENDING_OR_MISSING",
                    squared_error_bps=(p.value*10000-bps)**2 if status=="MATURE" else None,direction_correct=float((p.value>0)==(value>0)) if status=="MATURE" else None)
                require(body["squared_error_bps"] is None or math.isfinite(body["squared_error_bps"]),"undefined shadow error")
                rows.append(dict(**body,outcome_id=semantic_id("shadow-outcome",body)))
        return sorted(rows,key=lambda r:(r["evaluation_time"],r["prediction_id"]))


def available(record): return record.get("available_time",record.get("payload",record.get("signal",{})).get("available_time"))
