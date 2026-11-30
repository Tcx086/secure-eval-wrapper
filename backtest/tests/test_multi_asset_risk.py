"""Synthetic numerical, causality, governance and cross-asset acceptance; no live claims."""
import json
from dataclasses import replace

import numpy as np
import pytest

from backtest.alpha.search.example import CODE, ENV
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.trial_ledger import ContaminationLedger, TrialLedger
from backtest.discovery.validation import DiscoveryValidationError
from backtest.discovery.research.multi_asset_risk import evaluate_risk
from backtest.discovery.research.risk_contracts import RiskAsset, RiskObservation, RiskPlan, StrategyReturns
from backtest.discovery.research.risk_example import registration, synthetic_inputs
from backtest.discovery.research.risk_study import RiskStudy, risk_inputs


def changed(obj, **kw):
    return replace(obj, **kw, **{obj._id_field:""})


def values(series, vector):
    return changed(series,observations=tuple(changed(o,value=float(v),missingness="AVAILABLE") for o,v in zip(series.observations,vector)))


@pytest.fixture(scope="module")
def fixture():
    return synthetic_inputs()


@pytest.fixture(scope="module")
def evidence(fixture):
    p,s,f,r = fixture
    return evaluate_risk(p,s,f,regimes=r).to_record()["payload"]


def test_hidden_common_beta_stress_coloss_and_declared_neutral_discrepancy(evidence):
    assert evidence["fidelity"] == "SYNTHETIC_ONLY"
    exposure = evidence["factor_exposures"]
    assert exposure["status"] == "MEASURED"
    assert np.allclose(exposure["coefficients"][0],[1,.8,1.2,1],atol=.1)
    assert evidence["measured_vs_declared"]["eth-order-flow"]["market_neutral_discrepancy"]
    pair = "btc-trend|eth-order-flow"
    stress = evidence["stress_dependence"]
    assert abs(stress["scopes"]["NORMAL_REGIME"]["dependence"]["pairs"][pair]["estimate"]) < .3
    assert stress["correlation_change"][pair] > .6
    assert stress["scopes"]["STRESS_REGIME"]["tail_co_loss"][pair]["conditional_b_given_a"] > .7
    assert stress["scopes"]["STRESS_REGIME"]["tail_co_loss"][pair]["joint_loss_count"] > 20
    assert evidence["portfolio_risk_decomposition"]["economic_diversification"] == "COMMON_RISK_CONCENTRATION"
    assert "crypto-market" in evidence["risk_clusters"]["measured_dominant_factor"]


def test_hedge_reduces_systematic_variance_but_retains_costs_and_scenarios(evidence):
    hedge, = evidence["hedge_scenarios"]
    assert hedge["status"] == "MEASURED"
    assert hedge["systematic_variance_reduction"] > 0
    assert hedge["variance_reduction"] > 0
    assert abs(hedge["residual_factor_exposure"]["exposure"][0]) < .3
    assert abs(hedge["stress_scenarios"][0]["linear_return_response"]) < abs(evidence["stress_scenarios"][0]["linear_return_response"])
    assert not hedge["executable_hedge_ready"]
    assert hedge["economics"]["net_benefit"] is None
    assert hedge["economics"]["known_cost_total"] == 15
    assert "BASIS_RISK" in hedge["residual_risks"]
    assert hedge["hedged_risk"]["component_variance"][-1] < 0
    assert hedge["hedged_risk"]["marginal_variance"][-1] > 0
    assert sum(hedge["hedged_risk"]["component_variance"]) == pytest.approx(hedge["hedged_risk"]["variance"],abs=1e-12)


def test_strategy_asset_factor_contributions_reconcile(evidence):
    risk = evidence["portfolio_risk_decomposition"]
    assert sum(risk["by_strategy"].values()) == pytest.approx(risk["variance"])
    assert sum(risk["by_asset_class"].values()) == pytest.approx(risk["variance"])
    f = risk["factor_decomposition"]
    assert f["factor_explained_variance"]+f["residual_variance"]+f["factor_residual_cross_variance"] == pytest.approx(risk["variance"])
    assert risk["cluster_attribution"] == "OVERLAPPING_NON_ADDITIVE"
    assert evidence["return_dependence"]["spearman"]["sample_counts"][0][1] == 192
    assert evidence["return_dependence"]["stability"]["btc-trend|eth-order-flow"]["valid_windows"] == 6


def test_oos_values_never_refit_coefficients_or_covariance(fixture,evidence):
    p,s,f,r = fixture
    perturb = tuple(changed(v,observations=tuple(changed(o,value=o.value*4+.1) if o.evaluation_time>p.fit_end else o for o in v.observations)) for v in s)
    output = evaluate_risk(p,perturb,f,regimes=r).payload
    assert canonical_json_bytes(output["factor_exposures"]["coefficients"]) == canonical_json_bytes(evidence["factor_exposures"]["coefficients"])
    assert canonical_json_bytes(output["covariance"]) == canonical_json_bytes(evidence["covariance"])


def test_constant_returns_undefined_correlation_zero_variance(fixture):
    p,s,f,r = fixture
    result = evaluate_risk(p,tuple(values(v,np.zeros(384)) for v in s),f).payload
    assert result["return_dependence"]["pearson"]["values"][0][1] is None
    assert result["return_dependence"]["pairs"]["btc-trend|eth-order-flow"]["status"] == "UNDEFINED_CONSTANT_INPUT"
    assert result["portfolio_risk_decomposition"]["variance"] == 0
    assert result["portfolio_risk_decomposition"]["marginal_volatility"] is None
    assert result["hedge_scenarios"][0]["variance_reduction_fraction"] is None


def test_perfect_negative_correlation_singular_covariance_and_zero_portfolio(fixture):
    p,s,f,r = fixture
    v = np.array([o.value for o in f[0].observations])
    ss = (values(s[0],v),values(s[1],-v),values(s[2],v),s[3])
    p = changed(p,weights={s[0].strategy_id:.5,s[1].strategy_id:.5})
    result = evaluate_risk(p,ss,f).payload
    assert result["return_dependence"]["pearson"]["values"][0][1] == pytest.approx(-1)
    assert result["covariance"]["singular"]
    assert result["portfolio_risk_decomposition"]["variance"] < 1e-14


def test_signed_negative_marginal_contribution(fixture):
    p,s,f,r = fixture
    p = changed(p,weights={s[0].strategy_id:.5,s[1].strategy_id:.5})
    x = np.array([o.value for o in f[0].observations])
    ss = (values(s[0],x),values(s[1],-.2*x),s[2],s[3])
    risk = evaluate_risk(p,ss,f).payload["portfolio_risk_decomposition"]
    assert risk["component_variance"][1] < 0 and risk["marginal_variance"][1] < 0


@pytest.mark.parametrize("mode",["duplicate","near_collinear","constant"])
def test_unstable_factor_fit_is_explicit(fixture,mode):
    p,s,f,r = fixture
    if mode == "constant":
        ff = (changed(f[0],observations=tuple(changed(o,value=0.) for o in f[0].observations)),)
    else:
        obs = tuple(changed(o,value=float(o.value+(1e-13*np.sin(i) if mode=="near_collinear" else 0))) for i,o in enumerate(f[0].observations))
        ff = (f[0],changed(f[0],factor_id="duplicate",observations=obs))
        p = changed(p,factor_ids=("crypto-market","duplicate"))
    output = evaluate_risk(p,s,ff).payload
    assert output["factor_exposures"]["status"] == "NOT_COMPUTABLE"
    assert output["portfolio_risk_decomposition"]["factor_decomposition"]["status"] == "NOT_COMPUTABLE"
    canonical_json_bytes(output)


@pytest.mark.parametrize("case,reason",[("currency","MISSING_FX_AUTHORITY"),("calendar","MIXED_TRADING_CALENDARS"),
    ("frequency","MIXED_FREQUENCIES"),("option","UNSUPPORTED_NONLINEAR_DERIVATIVE")])
def test_incompatible_inputs_fail_closed(fixture,case,reason):
    p,s,f,r = fixture
    kwargs = {"currency":"CAD"} if case=="currency" else {"calendar":"EQUITY_SESSION"} if case=="calendar" else {"frequency_seconds":86400} if case=="frequency" else {"assets":(changed(s[0].assets[0],contract_type="OPTION"),)}
    output = evaluate_risk(p,(changed(s[0],**kwargs),*s[1:]),f).payload
    assert output["status"] == "NOT_COMPUTABLE" and reason in output["reasons"]
    assert output["portfolio_risk_decomposition"]["status"] == "NOT_COMPUTABLE"


@pytest.mark.parametrize("classes",[("CRYPTO","EQUITY"),("CRYPTO","FIXED_INCOME"),("EQUITY","COMMODITY")])
def test_synthetic_cross_asset_contracts_and_asset_risk(fixture,classes):
    p,s,f,r = fixture
    ss = tuple(changed(v,assets=(changed(v.assets[0],asset_class=classes[i%2]),)) for i,v in enumerate(s))
    result = evaluate_risk(p,ss,f).payload
    assert result["status"] == "MEASURED"
    assert set(result["portfolio_risk_decomposition"]["by_asset_class"]) == set(classes)
    assert result["fidelity"] == "SYNTHETIC_ONLY"


def test_missing_and_quality_exclusions_not_zero(fixture):
    p,s,f,r = fixture
    obs = tuple(changed(o,value=None,missingness="SOURCE_MISSING") if i%7==0 else changed(o,quality="DEGRADED") if i%11==0 else o for i,o in enumerate(s[0].observations))
    result = evaluate_risk(p,(changed(s[0],observations=obs),*s[1:]),f).payload
    audit = result["data_quality"]["alignment"][s[0].strategy_id]
    assert audit["n_dropped"] > 0 and audit["drop_reasons"]["SOURCE_MISSING"] > 0 and audit["drop_reasons"]["QUALITY_REJECTED"] > 0
    assert result["covariance"]["n_common"] < 192
    assert result["return_dependence"]["pearson"]["sample_counts"][0][1] < 192


def test_future_publications_and_small_training_samples(fixture):
    p,s,f,r = fixture
    ff = (changed(f[0],observations=tuple(changed(o,available_at=p.as_of) for o in f[0].observations)),)
    result = evaluate_risk(p,s,ff).payload
    assert result["status"] == "INSUFFICIENT_DATA"
    assert result["data_quality"]["alignment"]["crypto-market"]["n_aligned"] == 1
    assert result["data_quality"]["common_train_count"] == 0


def test_backward_asof_staleness_and_missing_supersession(fixture):
    p,s,f,r = fixture
    obs = list(f[0].observations[::3])
    obs[1] = changed(obs[1],value=None,missingness="SOURCE_MISSING")
    ff = (changed(f[0],convention="LEVEL",unit="LEVEL",observations=tuple(obs)),)
    p = changed(p,factor_alignment="BACKWARD_ASOF",max_factor_age_seconds=3600)
    result = evaluate_risk(p,s,ff).payload
    audit = result["data_quality"]["alignment"]["crypto-market"]
    assert audit["drop_reasons"]["STALE_INPUT"] > 0
    assert audit["drop_reasons"]["SOURCE_MISSING"] > 0
    assert audit["matched"][4]["status"] == "SOURCE_MISSING"
    assert audit["distinct_sources"] < audit["n_aligned"]
    assert result["stress_scenarios"][0]["status"] == "NOT_COMPUTABLE"
    assert evaluate_risk(p,s,f).payload["status"] == "NOT_COMPUTABLE"


def test_future_regimes_excluded_and_expost_remains_descriptive(fixture):
    p,s,f,r = fixture
    late = tuple(dict(row,available_at=p.as_of) for row in r)
    output = evaluate_risk(p,s,f,regimes=late).payload
    assert output["stress_dependence"]["scopes"]["NORMAL_REGIME"]["n_eligible"] == 0
    p = changed(p,regime_mode="DESCRIPTIVE_ONLY")
    output = evaluate_risk(p,s,f,regimes=late).payload
    assert output["stress_dependence"]["scopes"]["STRESS_REGIME"]["n_eligible"] == 64
    assert output["stress_dependence"]["scopes"]["STRESS_REGIME"]["use"] == "DESCRIPTIVE_ONLY_NOT_ALLOCATION_INPUT"


def test_scarce_tails_and_small_stress_scope_not_reliable(fixture):
    p,s,f,r = fixture
    p = changed(p,tail_thresholds={k:-100 for k in p.strategy_ids})
    output = evaluate_risk(p,s,f,regimes=r[-2:]).payload
    assert all(v["status"]=="INSUFFICIENT_DATA" for v in output["tail_co_loss"].values())
    assert all(v["conditional_b_given_a"] is None for v in output["tail_co_loss"].values())
    assert output["stress_dependence"]["scopes"]["STRESS_REGIME"]["portfolio_risk"]["status"] == "INSUFFICIENT_DATA"


def test_heavy_tails_autocorrelation_and_finite_serialization(fixture):
    p,s,f,r = fixture
    rng = np.random.default_rng(903)
    x = rng.standard_t(3,384)*.01
    for i in range(1,len(x)): x[i] += .8*x[i-1]
    output = evaluate_risk(p,tuple(values(v,x*(j+1)) for j,v in enumerate(s)),f).to_record()
    json.dumps(output,allow_nan=False)
    tail = output["payload"]["tail_co_loss"]["btc-trend|eth-order-flow"]
    assert tail["effective_sample_count"] < tail["raw_sample_count"]
    assert "AUTOCORRELATION" in output["payload"]["factor_exposures"]["uncertainty"]


@pytest.mark.parametrize("field,value",[("value",float("nan")),("value",float("inf")),("missingness","MISSING")])
def test_observation_validation_rejects_false_numeric_precision(fixture,field,value):
    with pytest.raises((DiscoveryValidationError,ValueError)):
        changed(fixture[1][0].observations[0],**{field:value})


def test_identity_determinism_and_frozen_bounds(fixture):
    p,s,f,r = fixture
    a = evaluate_risk(p,s,f,regimes=r)
    assert a == evaluate_risk(p,s[::-1],f,regimes=r[::-1])
    assert RiskPlan.from_record(p.to_record()) == p
    with pytest.raises(DiscoveryValidationError): changed(p,strategy_ids=p.strategy_ids*5)
    with pytest.raises(DiscoveryValidationError): changed(s[0],fidelity="OBSERVED_LIVE")
    with pytest.raises(DiscoveryValidationError): changed(s[0],return_convention="PREDICTED_RETURN")
    with pytest.raises(TypeError): p.weights["new"] = 1


def test_exact_instrument_adapter_preserves_identity(fixture):
    asset = fixture[1][0].assets[0]
    exact = dict(venue="BINANCE",symbol="BTCUSDT",instrument_id="BTCUSDT",market_type="PERPETUAL")
    new = changed(asset,venue="BINANCE",instrument_identity="BTCUSDT",exact_instrument=exact)
    assert dict(new.exact_instrument) == exact
    with pytest.raises(DiscoveryValidationError): changed(new,instrument_identity="ETHUSDT")


@pytest.mark.parametrize("change",["unknown_factor","units","horizon","scope"])
def test_incomplete_scenarios_do_not_manufacture_pnl(fixture,change):
    p,s,f,r = fixture
    scenario = p.scenarios[0]
    kw = {"shocks":{"unknown":{"value":.1,"unit":"BPS","convention":"CHANGE"}}} if change=="unknown_factor" else {"shocks":{"crypto-market":{"value":10.,"unit":"BPS","convention":"RETURN"}}} if change=="units" else {"horizon_seconds":7200} if change=="horizon" else {"scope":(p.strategy_ids[0],)}
    output = evaluate_risk(changed(p,scenarios=(changed(scenario,**kw),)),s,f).payload
    assert output["stress_scenarios"][0]["status"] == "NOT_COMPUTABLE"
    assert output["stress_scenarios"][0]["linear_return_response"] is None
    assert output["stress_scenarios"][0]["scenario_pnl"] is None


def gateway(tmp_path):
    return RiskStudy(tmp_path/"authority",trials=TrialLedger(tmp_path/"trials"),contamination=ContaminationLedger(tmp_path/"inspections.jsonl"))


def test_governed_publication_replay_tampering_and_no_rerun(tmp_path,fixture):
    p,s,f,r = fixture
    data = risk_inputs(s,f,r)
    study = gateway(tmp_path)
    campaign,variants = registration(p,data)
    trial, = study.register_campaign(campaign,variants,code=CODE,environment=ENV,at=p.as_of)
    root = tmp_path/"bundle"
    evidence = study.run(trial.trial_id,p,data,output=root,at=p.as_of)
    assert study.verify(root) == evidence
    assert study.trials.get(trial.trial_id).status.value == "COMPLETED"
    assert len(study.contamination.records()) == 1
    with pytest.raises(DiscoveryValidationError,match="rerun"): study.run(trial.trial_id,p,data,output=root,at=p.as_of)
    # Even rehashed output forgery cannot substitute independent result/replay authority.
    output = json.loads((root/"risk-evidence.json").read_text())
    output["payload"]["portfolio_risk_decomposition"]["variance"] = 99
    (root/"risk-evidence.json").write_bytes(canonical_json_bytes(output))
    import hashlib
    manifest = json.loads((root/"manifest.json").read_text())
    manifest["files"]["risk-evidence.json"] = hashlib.sha256((root/"risk-evidence.json").read_bytes()).hexdigest()
    manifest["risk_bundle_id"] = semantic_id("multi-asset-risk-bundle",{k:v for k,v in manifest.items() if k!="risk_bundle_id"})
    (root/"manifest.json").write_bytes(canonical_json_bytes(manifest))
    with pytest.raises(DiscoveryValidationError,match="replay"): study.verify(root)


def test_changed_registered_choices_invalid_attempt_retained(tmp_path,fixture):
    p,s,f,r = fixture
    data = risk_inputs(s,f,r)
    study = gateway(tmp_path)
    campaign,variants = registration(p,data)
    trial, = study.register_campaign(campaign,variants,code=CODE,environment=ENV,at=p.as_of)
    with pytest.raises(DiscoveryValidationError,match="changed"):
        study.run(trial.trial_id,changed(p,minimum_samples=24),data,output=tmp_path/"invalid",at=p.as_of)
    assert study.trials.get(trial.trial_id).status.value == "INVALID"
    assert study.results.records()[0].payload["status"] == "INVALID"


def test_all_variants_ancestry_and_unexecuted_trials_retained(tmp_path,fixture):
    p,s,f,r = fixture
    data = risk_inputs(s,f,r)
    first,variants = registration(p,data)
    alternative = changed(p,hedges=(changed(p.hedges[0],research_notional=50000.),))
    _,more = registration(alternative,data)
    variants.update(more)
    campaign = replace(first,study_execution_plan_ids=tuple(variants),campaign_id="")
    study = gateway(tmp_path)
    trials = study.register_campaign(campaign,variants,code=CODE,environment=ENV,at=p.as_of)
    assert len(trials) == 2
    entry = study._registration(trials[0].trial_id).payload
    chosen = RiskPlan.from_record(entry["plan"])
    study.run(trials[0].trial_id,chosen,data,output=tmp_path/"first",at=p.as_of)
    assert study.trials.get(trials[1].trial_id).status.value == "REGISTERED"
    study.run(trials[1].trial_id,RiskPlan.from_record(study._registration(trials[1].trial_id).payload["plan"]),data,output=tmp_path/"second",at=p.as_of)
    assert study.results.records()[-1].payload["prior_inspection_ids"]
    assert study.results.records()[-1].payload["contamination_class"] == "PREVIOUSLY_SEEN"


def test_snapshot_substitution_and_campaign_omission_rejected(tmp_path,fixture):
    p,s,f,r = fixture
    data = risk_inputs(s,f,r)
    campaign,variants = registration(p,data)
    study = gateway(tmp_path)
    with pytest.raises(DiscoveryValidationError):
        study.register_campaign(campaign,{},code=CODE,environment=ENV,at=p.as_of)
    other = risk_inputs((values(s[0],np.zeros(384)),*s[1:]),f,r)
    pid = next(iter(variants))
    plan,execution,manifest,_ = variants[pid]
    with pytest.raises(DiscoveryValidationError,match="snapshot"):
        study.register_campaign(campaign,{pid:(plan,execution,manifest,other)},code=CODE,environment=ENV,at=p.as_of)


def test_cross_asset_rate_shocks_keep_units_and_known_exposures(fixture):
    p,s,f,r = fixture
    market = np.array([o.value for o in f[0].observations])
    rate = np.random.default_rng(51).normal(0,5,384)
    rate_factor = changed(f[0],factor_id="rate-change",group="INTEREST_RATE",unit="BPS",convention="CHANGE",
        observations=tuple(changed(o,value=float(v)) for o,v in zip(f[0].observations,rate)))
    ss = tuple(values(v,(j+1)*market-.0002*(j+1)*rate) for j,v in enumerate(s))
    scenario = changed(p.scenarios[0],name="RATE_SHOCK_UP",shocks={"rate-change":{"value":100.,"unit":"BPS","convention":"CHANGE"}})
    p = changed(p,factor_ids=("crypto-market","rate-change"),scenarios=(scenario,))
    result = evaluate_risk(p,ss,(*f,rate_factor)).payload
    assert result["factor_exposures"]["status"] == "MEASURED"
    assert np.allclose(result["factor_exposures"]["coefficients"][1],[-.0002,-.0004,-.0006,-.0008])
    assert result["stress_scenarios"][0]["linear_return_response"] == pytest.approx(-.04)
    assert sum(result["portfolio_risk_decomposition"]["factor_decomposition"]["factor_component_variance"]) == pytest.approx(result["portfolio_risk_decomposition"]["variance"])


@pytest.mark.parametrize("change",["currency","valuation","rebalancing","multiplier","capital_basis"])
def test_unsupported_hedge_assumptions_are_not_measured(fixture,change):
    p,s,f,r = fixture
    h = p.hedges[0]
    if change == "capital_basis":
        s = (*s[:3],changed(s[3],exposure_basis="CAPITAL_RETURN"))
    elif change == "multiplier":
        s = (*s[:3],changed(s[3],assets=(changed(s[3].assets[0],multiplier=10.),)))
    else:
        h = changed(h,**({"currency":"CAD"} if change=="currency" else {"valuation_authority":"OTHER"} if change=="valuation" else {"rebalancing":"BUY_AND_HOLD"}))
    result = evaluate_risk(changed(p,hedges=(h,)),s,f).payload
    assert result["hedge_scenarios"][0]["status"] in {"NOT_COMPUTABLE","UNSUPPORTED"}
    assert not result["hedge_scenarios"][0]["executable_hedge_ready"]


def test_overflow_is_unavailable_and_ambiguous_publications_are_excluded(fixture):
    p,s,f,r = fixture
    output = evaluate_risk(p,tuple(values(v,np.full(384,1e308)) for v in s),f).payload
    assert output["status"] == "NOT_COMPUTABLE" and "NUMERICAL_INVALID" in output["reason"]
    canonical_json_bytes(output)
    obs = (s[0].observations[0],changed(s[0].observations[0],value=.5),*s[0].observations[1:])
    output = evaluate_risk(p,(changed(s[0],observations=obs),*s[1:]),f).payload
    assert output["data_quality"]["alignment"][s[0].strategy_id]["drop_reasons"]["AMBIGUOUS"] == 1


def test_training_sample_adequacy_counts_distinct_asof_publications(fixture):
    p,s,f,r = fixture
    f = (changed(f[0],convention="LEVEL",observations=f[0].observations[::48]),)
    p = changed(p,factor_alignment="BACKWARD_ASOF",max_factor_age_seconds=48*3600)
    output = evaluate_risk(p,s,f).payload
    assert output["factor_exposures"]["status"] == "INSUFFICIENT_DATA"
    assert output["factor_exposures"]["distinct_training_factor_publications"]["crypto-market"] == 4


def test_repackaged_snapshots_preserve_upstream_inspections_and_reject_backdates(tmp_path,fixture):
    p,s,f,r = fixture
    study = gateway(tmp_path)
    data = risk_inputs(s,f,r)
    campaign,variants = registration(p,data)
    trial, = study.register_campaign(campaign,variants,code=CODE,environment=ENV,at=p.as_of)
    study.run(trial.trial_id,p,data,output=tmp_path/"first",at=p.as_of)
    newer = risk_inputs((values(s[0],np.zeros(384)),*s[1:]),f,r)
    campaign,variants = registration(p,newer)
    with pytest.raises(DiscoveryValidationError,match="backdates"):
        study.register_campaign(campaign,variants,code=CODE,environment=ENV,at=p.target_times[0])
    second, = study.register_campaign(campaign,variants,code=CODE,environment=ENV,at=p.as_of)
    assert study._registration(second.trial_id).payload["prior_inspection_ids"]
    assert study._registration(second.trial_id).payload["contamination_class"] == "PREVIOUSLY_SEEN"


def test_conflicting_execution_plan_policy_is_rejected(tmp_path,fixture):
    p,s,f,r = fixture
    data = risk_inputs(s,f,r)
    campaign,variants = registration(p,data)
    plan,execution,manifest,data = next(iter(variants.values()))
    execution = replace(execution,minimum_sample_policy={"minimum_samples":1},execution_plan_id="")
    campaign = replace(campaign,study_execution_plan_ids=(execution.execution_plan_id,),campaign_id="")
    with pytest.raises(DiscoveryValidationError,match="conflicts"):
        gateway(tmp_path).register_campaign(campaign,{execution.execution_plan_id:(plan,execution,manifest,data)},code=CODE,environment=ENV,at=p.as_of)
