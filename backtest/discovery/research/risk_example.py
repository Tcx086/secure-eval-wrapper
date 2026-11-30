"""Deterministic synthetic risk campaign; python -m ...risk_example --output NEW_ROOT."""
import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from backtest.alpha.search.example import CODE, ENV
from backtest.discovery.identity import semantic_id
from backtest.discovery.models import EvaluationUniverse, StudyManifest
from backtest.discovery.trial_ledger import ContaminationLedger, TrialLedger
from .execution_plan import CampaignManifest, StudyExecutionPlan
from .risk_contracts import HedgeCandidate, RiskAsset, RiskFactor, RiskObservation, RiskPlan, RiskScenario, StrategyReturns
from .risk_study import RiskStudy, risk_inputs, risk_snapshot


def synthetic_inputs():
    rng = np.random.default_rng(71)
    start = datetime(2030,1,1,tzinfo=timezone.utc)
    stamp = lambda i: (start+timedelta(hours=i)).isoformat().replace("+00:00","Z")
    times = tuple(stamp(i+1) for i in range(384))
    factor = rng.normal(0,.01,384)
    factor[-64:] = rng.normal(-.04,.025,64)
    noise = rng.normal(0,.003,(384,3))
    noise[192:320] *= 20
    noise[-64:] *= .2
    returns = factor[:,None]*np.array([1.,.8,1.2]) + noise
    def observations(values):
        return tuple(RiskObservation(evaluation_time=t,available_at=t,value=float(v)) for t,v in zip(times,values))
    assets = tuple(RiskAsset(asset_class="CRYPTO",economic_underlying=u,instrument_identity=s,venue=v,
        quote_currency="USD",settlement_currency="USD",contract_type="LINEAR",return_convention="PERIOD_PNL_OVER_FIXED_CAPITAL",
        notional_convention="CASH_NOTIONAL",valuation_authority="SYNTHETIC_UNIT_NOTIONAL",calendar="SYNTHETIC_COMMON_UTC")
        for u,s,v in (("BTC","BTCUSD","SYNTHETIC_A"),("ETH","ETHUSD","SYNTHETIC_A"),("BTC","BTCUSD","SYNTHETIC_B")))
    ids = ("btc-trend","eth-order-flow","cross-venue-momentum","market-hedge")
    families = (("MOMENTUM",),("LIQUIDITY_TAKING",),("MOMENTUM","RELATIVE_VALUE"),("DIRECTIONAL",))
    series = tuple(StrategyReturns(strategy_id=s,candidate_id="synthetic-"+s,trial_id="synthetic-trial-"+s,
        simulation_authority="SYNTHETIC_ASSIGNED_FIXTURE_NOT_REAL_TRACK_RECORD",assets=(assets[j%3],),families=families[j],
        declared_risk=("MARKET_NEUTRAL",) if j == 1 else ("UNKNOWN",),currency="USD",capital_base=100000.,
        frequency_seconds=3600,calendar="SYNTHETIC_COMMON_UTC",period_start=stamp(0),period_end=times[-1],
        exposure_basis="UNIT_NOTIONAL_RETURN" if j == 3 else "CAPITAL_RETURN",
        observations=observations(returns[:,j] if j<3 else factor)) for j,s in enumerate(ids))
    factors = (RiskFactor(factor_id="crypto-market",group="CRYPTO_MARKET",source_authority="SYNTHETIC_SEED_71",
        economic_definition="assigned synthetic common market return",unit="DECIMAL_RETURN",convention="RETURN",
        frequency_seconds=3600,calendar="SYNTHETIC_COMMON_UTC",observations=observations(factor)),)
    scenario = RiskScenario(name="CRYPTO_MARKET_CRASH",shocks={"crypto-market":{"value":-.2,"unit":"DECIMAL_RETURN","convention":"RETURN"}},
        horizon_seconds=3600,scope=ids,assumptions=("constant linear sensitivity",),source="SYNTHETIC_ASSUMPTION_NO_PROBABILITY")
    hedge = HedgeCandidate(name="short-market",portfolio_id="synthetic-portfolio",strategy_id="market-hedge",
        intent="MARKET_BETA_REDUCTION",target_factor="crypto-market",direction=-1,research_notional=80000.,currency="USD",
        valuation_authority="SYNTHETIC_UNIT_NOTIONAL",horizon_seconds=3600,rebalancing="FIXED_NOTIONAL_EACH_PERIOD",
        costs=dict(fees=10.,slippage=5.,impact=None,funding_carry=None,exit=None,borrow_roll=None),
        capacity_assumption="UNKNOWN; shared capacity cannot be added",residual_risks=("BASIS_RISK", "SHORT_SQUEEZE",))
    plan = RiskPlan(portfolio_id="synthetic-portfolio",strategy_ids=ids,factor_ids=("crypto-market",),
        weights={s:1/3 for s in ids[:3]},reporting_currency="USD",research_capital=100000.,target_times=times,
        fit_end=times[191],as_of=times[-1],frequency_seconds=3600,calendar="SYNTHETIC_COMMON_UTC",
        tail_thresholds={s:-.025 for s in ids},scenarios=(scenario,),hedges=(hedge,),regime_authority="SYNTHETIC_REGISTERED_REGIMES",
        regime_definition="normal rows 0..319; stress rows 320..383; assigned before generation")
    regimes = tuple(dict(evaluation_time=t,available_at=t,authority=plan.regime_authority,
        label="NORMAL_REGIME" if i<320 else "STRESS_REGIME",quality="HEALTHY") for i,t in enumerate(times))
    return plan,series,factors,regimes


def registration(plan,data):
    snapshot = risk_snapshot(data)
    identity = lambda prefix: semantic_id(prefix,{"synthetic":"multi-asset-risk-v1"})
    study = StudyManifest(1,identity("hypothesis"),identity("feature"),snapshot.dataset_snapshot_id,"MULTI_ASSET_RISK_V1",
        EvaluationUniverse(snapshot.symbols,snapshot.venues,plan.target_times[0],plan.target_times[-1]),
        {"fit_end":plan.fit_end,"as_of":plan.as_of},("NORMAL_REGIME","STRESS_REGIME"),("3600 seconds",),
        {"risk_plan_id":plan.plan_id},"EXPLICIT_NULL",plan.target_times[0])
    execution = StudyExecutionPlan(1,study.study_id,study.hypothesis_id,study.feature_id,snapshot.dataset_snapshot_id,
        identity("assumption-manifest"),"AVAILABLE_TIME",({"kind":"SYNTHETIC_STRATEGY_RETURN"},),
        dict(study.planned_split_policy),{"risk_plan_id":plan.plan_id},{"registered_rolling_rows":plan.rolling_rows},
        {"method":"NONE_DESCRIPTIVE"},{"minimum_samples":plan.minimum_samples},{"quality":"HEALTHY_ONLY"},
        {"method":"EXACT_PERIODS"},"MULTI_ASSET_RISK_V1")
    campaign = CampaignManifest(1,"Synthetic multi-asset risk", "MULTI_ASSET_RISK_V1",(execution.execution_plan_id,),
        {"method":"DESCRIPTIVE_ONLY","selection":"NONE"},plan.target_times[0],"REGISTERED")
    return campaign,{execution.execution_plan_id:(plan,execution,study,data)}


def run_example(output):
    root = Path(output)
    root.mkdir(parents=True,exist_ok=False)
    plan,series,factors,regimes = synthetic_inputs()
    data = risk_inputs(series,factors,regimes)
    gateway = RiskStudy(root/"authority",trials=TrialLedger(root/"trials"),contamination=ContaminationLedger(root/"inspections.jsonl"))
    campaign,variants = registration(plan,data)
    trial, = gateway.register_campaign(campaign,variants,code=CODE,environment=ENV,at=plan.as_of)
    evidence = gateway.run(trial.trial_id,plan,data,output=root/"risk",at=plan.as_of)
    assert gateway.verify(root/"risk") == evidence
    return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,required=True)
    args = parser.parse_args()
    result = run_example(args.output)
    print(result.evidence_id, "SYNTHETIC_ONLY; EXECUTABLE_HEDGE_READY=false")
