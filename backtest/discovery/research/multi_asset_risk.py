"""Bounded descriptive risk mathematics. Pure evaluation is not publication authority."""
from collections import Counter
from itertools import combinations
from math import fsum

import numpy as np

from backtest.alpha.diagnostics.panels import _select
from backtest.alpha.search.contracts import require
from backtest.discovery.validation import thaw_json
from backtest.factors.engine import time
from backtest.replay.contracts import timestamp
from .diagnostics_common import correlation_estimate, correlation_matrix
from .risk_contracts import MultiAssetRiskEvidence, RiskFactor, RiskPlan, StrategyReturns
from .selection_statistics import effective_sample_size


def unavailable(reason, status="NOT_COMPUTABLE", **detail):
    return dict(status=status, reason=reason, **detail)


def _align(plan, series, factors):
    sources = {}
    for s in (*series, *factors):
        name = s.strategy_id if isinstance(s, StrategyReturns) else s.factor_id
        sources[name] = [dict(observation_id=r.observation_id, evaluation_time=r.evaluation_time,
            available_time=r.available_at, freshness_time=r.evaluation_time, value=r.value,
            quality=r.quality, missingness=r.missingness) for r in s.observations]
    rows, audits = [], {name: Counter() for name in sources}
    matched = {name: [] for name in sources}
    for at in plan.target_times:
        values = {}
        for name, source in sources.items():
            is_factor = name in plan.factor_ids
            method = plan.factor_alignment if is_factor else "EXACT_EVALUATION_TIME"
            age = plan.max_factor_age_seconds if is_factor else 0
            row, reason = _select(source, at, method, age * 1000000)
            if row is not None and reason == "AVAILABLE" and row["quality"] != "HEALTHY":
                reason = "QUALITY_REJECTED"
            values[name] = row["value"] if reason == "AVAILABLE" else None
            audits[name][reason] += 1
            matched[name].append(dict(target_time=at, observation_id=row["observation_id"] if row else None,
                age_seconds=(time(at)-time(row["evaluation_time"])).total_seconds() if row else None, status=reason))
        rows.append(values)
    audit = {name: dict(n_raw=len(plan.target_times), source_observations=len(sources[name]),
        n_aligned=c["AVAILABLE"], n_dropped=len(plan.target_times)-c["AVAILABLE"],
        drop_reasons={k:v for k,v in c.items() if k != "AVAILABLE"}, matched=matched[name],
        distinct_sources=len({r["observation_id"] for r in matched[name] if r["status"] == "AVAILABLE"})) for name,c in audits.items()}
    return rows, audit


def _dependence(rows, ids, minimum):
    return dict(pearson=correlation_matrix(rows, labels=ids, kind="PEARSON", minimum_samples=minimum).to_record(),
        spearman=correlation_matrix(rows, labels=ids, kind="SPEARMAN", minimum_samples=minimum).to_record(),
        pairs={a+"|"+b:correlation_estimate([r[a] for r in rows], [r[b] for r in rows], kind="PEARSON",
            minimum_samples=minimum).to_record() for a,b in combinations(ids,2)}, interpretation="OBSERVED_SYNTHETIC_RETURN_DEPENDENCE")


def _covariance(values):
    cov = np.atleast_2d(np.cov(values, rowvar=False, ddof=1))
    if not np.isfinite(cov).all():
        raise FloatingPointError("nonfinite covariance")
    eigen = np.linalg.eigvalsh(cov)
    tolerance = 1e-10 * max(1., float(np.max(np.abs(cov))))
    require(float(eigen.min()) >= -tolerance, "covariance is not positive semidefinite")
    return cov


def _concentration(parts):
    absolute = np.abs(parts)
    total = float(absolute.sum())
    return dict(absolute_contribution_hhi=float(np.sum((absolute/total)**2)) if total > 1e-14 else None,
        largest_absolute_share=float(absolute.max()/total) if total > 1e-14 else None,
        interpretation="ABSOLUTE_CONTRIBUTIONS; SIGNED_CONTRIBUTIONS_RETAINED; NOT_DIVERSIFICATION_CERTIFICATION")


def _risk(cov, weights, series):
    product = cov @ weights
    variance = float(weights @ product)
    require(variance >= -1e-10, "negative portfolio variance")
    variance = max(0., variance)  # PSD roundoff only; signed contributions are never clipped.
    parts = weights * product
    require(abs(float(parts.sum())-variance) <= 1e-10 * max(1., variance), "risk contributions do not reconcile")
    volatility = float(np.sqrt(variance))
    by_asset, by_cluster = {}, {}
    for s, part in zip(series, parts):
        classes = {a.asset_class for a in s.assets}
        group = next(iter(classes)) if len(classes) == 1 else "UNKNOWN_MULTI_ASSET_ATTRIBUTION"
        by_asset[group] = by_asset.get(group, 0.) + float(part)
        # Overlapping declared memberships are diagnostic totals, NOT an additive partition.
        for family in s.families:
            by_cluster[family] = by_cluster.get(family, 0.) + float(part)
    return dict(status="MEASURED", variance=variance, volatility=volatility, annualized=False,
        covariance=cov.tolist(), weights=weights.tolist(),
        marginal_variance=(2*product).tolist(), marginal_volatility=(product/volatility).tolist() if volatility > 1e-7 else None,
        component_variance=parts.tolist(), by_strategy={s.strategy_id:float(p) for s,p in zip(series,parts)},
        by_asset_class=by_asset, by_declared_cluster=by_cluster,
        cluster_attribution="OVERLAPPING_NON_ADDITIVE", reconciliation_tolerance=1e-10,
        near_zero_variance=variance <= 1e-14, concentration=_concentration(parts))


def _fit(plan, x, y, evaluation_x, evaluation_y):
    n, k = x.shape
    if n < max(plan.minimum_samples, k+2):
        return unavailable("insufficient common training observations", "INSUFFICIENT_DATA", n_train=n), None
    scale = np.std(x, axis=0, ddof=1)
    if np.any(scale <= 1e-12):
        return unavailable("constant or near-zero factor variation", n_train=n), None
    mean = np.mean(x, axis=0)
    design = np.column_stack((np.ones(n), (x-mean)/scale))
    condition = float(np.linalg.cond(design))
    if not np.isfinite(condition) or condition > plan.condition_limit or np.linalg.matrix_rank(design) < k+1:
        return unavailable("singular or poorly conditioned factors", condition_number=condition if np.isfinite(condition) else None, n_train=n), None
    coefficients = np.linalg.lstsq(design, y, rcond=None)[0]
    if not np.isfinite(coefficients).all():
        raise FloatingPointError("nonfinite regression coefficients")
    beta = coefficients[1:]/scale[:, None]
    intercept = coefficients[0] - mean @ beta
    residual = y - intercept - x @ beta
    predicted = x @ beta
    residual_cov, factor_cov = _covariance(residual), _covariance(x)
    total_variance = np.var(y, axis=0, ddof=1)
    explained = [float(1-r/v) if v > 1e-14 else None for r,v in zip(np.diag(residual_cov),total_variance)]
    oos_residual = evaluation_y - intercept - evaluation_x @ beta
    residual_rows = [dict(zip(plan.strategy_ids, map(float,row))) for row in oos_residual]
    result = dict(status="MEASURED", method="OLS_CENTERED_TRAIN_SCALED_V1", n_train=n,
        n_evaluation=len(evaluation_y), factor_ids=list(plan.factor_ids), strategy_ids=list(plan.strategy_ids),
        coefficients=beta.tolist(), intercept=intercept.tolist(), explained_variance_fraction=explained,
        residual_variance=np.diag(residual_cov).tolist(), condition_number=condition,
        residual_correlation=_dependence(residual_rows, plan.strategy_ids, plan.minimum_samples),
        uncertainty="NO_CONFIDENCE_INTERVALS; AUTOCORRELATION/HEAVY_TAILS_NOT_ADJUSTED; COUNTS_ARE_NOT_INDEPENDENT_SAMPLES",
        coefficient_units={f:"RETURN_PER_REGISTERED_FACTOR_UNIT" for f in plan.factor_ids},
        fit_end=plan.fit_end, oos_refit=False)
    require(np.isfinite(beta).all() and np.isfinite(intercept).all() and np.isfinite(predicted).all(), "nonfinite regression")
    return result, (beta, factor_cov, residual_cov, residual, predicted)


def _factor_risk(weights, model):
    if model is None:
        return unavailable("factor model unavailable")
    beta, factor_cov, residual_cov, residual, predicted = model
    exposure = beta @ weights
    contribution = exposure * (factor_cov @ exposure)
    cross = 2*float(np.cov(predicted @ weights, residual @ weights, ddof=1)[0,1])
    return dict(status="MEASURED", exposure=exposure.tolist(), factor_component_variance=contribution.tolist(),
        factor_explained_variance=float(contribution.sum()), residual_variance=float(weights @ residual_cov @ weights),
        factor_residual_cross_variance=cross, sample="COMMON_TRAIN", assumption="LINEAR_MODEL_WITH_INTERCEPT")


def _scenarios(plan, factors, weights, model):
    registry = {f.factor_id:f for f in factors}
    held = {s for s,w in zip(plan.strategy_ids,weights) if w != 0}
    results = []
    for scenario in plan.scenarios:
        reasons = []
        if model is None: reasons.append("MISSING_SENSITIVITIES")
        if not held <= set(scenario.scope): reasons.append("INCOMPLETE_STRATEGY_SCOPE")
        if scenario.horizon_seconds != plan.frequency_seconds: reasons.append("UNSUPPORTED_SHOCK_HORIZON")
        for fid,shock in scenario.shocks.items():
            if fid not in registry:
                reasons.append("UNKNOWN_FACTOR_SENSITIVITY:"+fid)
            elif shock["unit"] != registry[fid].unit or shock["convention"] != ("DELTA_LEVEL" if registry[fid].convention == "LEVEL" else registry[fid].convention):
                reasons.append("INCOMPATIBLE_SHOCK_UNIT_OR_CONVENTION:"+fid)
        response = None
        if not reasons:
            exposure = model[0] @ weights
            response = float(sum(exposure[plan.factor_ids.index(f)]*s["value"] for f,s in scenario.shocks.items()))
        results.append(dict(scenario=scenario.to_record(), status="NOT_COMPUTABLE" if reasons else "MEASURED",
            reasons=reasons, linear_return_response=response, scenario_pnl=None,
            interpretation="PARTIAL_LINEAR_FACTOR_SHOCK_RESPONSE_NOT_TOTAL_PNL_OR_PROBABILITY",
            omitted_factors=[f for f in plan.factor_ids if f not in scenario.shocks],
            residual_risk="RESIDUAL_AND_NONLINEAR_SHOCK_RESPONSE_UNKNOWN"))
    return results


def _tails(plan, rows):
    result = {}
    for a,b in combinations(plan.strategy_ids,2):
        values = [(r[a],r[b]) for r in rows if r[a] is not None and r[b] is not None]
        na = sum(x <= plan.tail_thresholds[a] for x,y in values)
        nb = sum(y <= plan.tail_thresholds[b] for x,y in values)
        joint = sum(x <= plan.tail_thresholds[a] and y <= plan.tail_thresholds[b] for x,y in values)
        effective = [effective_sample_size([float(x <= plan.tail_thresholds[a]) for x,y in values], max_lag=plan.effective_sample_max_lag),
            effective_sample_size([float(y <= plan.tail_thresholds[b]) for x,y in values], max_lag=plan.effective_sample_max_lag)]
        effective_counts = [v["effective_sample_count"] for v in effective]
        adequate = (min(na,nb) >= plan.minimum_tail_events and all(v is not None for v in effective_counts)
            and min(effective_counts) >= plan.minimum_samples)
        result[a+"|"+b] = dict(status="MEASURED" if adequate else "INSUFFICIENT_DATA",
            reason=None if adequate else "scarce tail events or unavailable/insufficient effective sample", thresholds=[plan.tail_thresholds[a],plan.tail_thresholds[b]],
            raw_sample_count=len(values), effective_sample_count=min(effective_counts) if all(v is not None for v in effective_counts) else None,
            effective_sample_diagnostics=effective, severe_loss_counts=[na,nb], joint_loss_count=joint,
            conditional_b_given_a=joint/na if na else None, conditional_a_given_b=joint/nb if nb else None,
            confidence_limitation="DESCRIPTIVE_FREQUENCY_ONLY; DEPENDENCE_REDUCES_EFFECTIVE_INFORMATION; NO_INTERVAL")
    return result


def _regimes(plan, regimes):
    require(len(regimes) <= 4096 and (not regimes or plan.regime_authority), "unregistered/oversized regimes")
    result = {}
    for row in regimes:
        require(set(row) == {"evaluation_time", "available_at", "authority", "label", "quality"}, "regime schema")
        at, available = timestamp(row["evaluation_time"]), timestamp(row["available_at"])
        require(row["authority"] == plan.regime_authority and row["label"] in {"NORMAL_REGIME", "STRESS_REGIME"}, "regime authority/label mismatch")
        require(at in plan.target_times and at not in result and available >= at, "regime time/duplicate")
        causal = available <= at if plan.regime_mode == "CAUSAL_ONLINE" else available <= plan.as_of
        result[at] = row["label"] if causal and row["quality"] == "HEALTHY" else None
    return result


def _drawdown(values):
    # Fixed-capital additive PnL only; this is not a compounded NAV return series.
    cumulative = np.r_[0., np.cumsum(values)]
    return float(np.max(np.maximum.accumulate(cumulative)-cumulative))


def evaluate_risk(plan, series, factors, *, regimes=()):
    """Run one frozen research configuration; never select or optimize hedge weights."""
    plan = RiskPlan.from_record(plan.to_record())
    require(len(series) == len(plan.strategy_ids) and len(factors) == len(plan.factor_ids), "registered universe mismatch")
    series = tuple(StrategyReturns.from_record(s.to_record()) for s in series)
    factors = tuple(RiskFactor.from_record(f.to_record()) for f in factors)
    require({s.strategy_id for s in series} == set(plan.strategy_ids) and {f.factor_id for f in factors} == set(plan.factor_ids), "registered universe substitution")
    series = tuple(next(s for s in series if s.strategy_id == sid) for sid in plan.strategy_ids)
    factors = tuple(next(f for f in factors if f.factor_id == fid) for fid in plan.factor_ids)
    require(len({a.economic_underlying for s in series for a in s.assets}) <= 8, "economic asset group capacity")
    reasons = []
    if any(s.currency != plan.reporting_currency for s in series): reasons.append("MISSING_FX_AUTHORITY")
    if any(s.frequency_seconds != plan.frequency_seconds for s in (*series,*factors)): reasons.append("MIXED_FREQUENCIES")
    if any(s.calendar != plan.calendar for s in (*series,*factors)): reasons.append("MIXED_TRADING_CALENDARS")
    if any(a.calendar != s.calendar for s in series for a in s.assets): reasons.append("ASSET_SESSION_MISMATCH")
    if any(a.quote_currency != s.currency or a.settlement_currency != s.currency for s in series for a in s.assets): reasons.append("MISSING_FX_AUTHORITY")
    if len({s.gross_net for s in series}) != 1: reasons.append("INCOMPATIBLE_GROSS_NET_RETURNS")
    if any(a.return_convention != s.return_convention for s in series for a in s.assets): reasons.append("INCOMPATIBLE_ASSET_RETURN_CONVENTION")
    if any(a.contract_type not in {"CASH", "LINEAR"} for s in series for a in s.assets): reasons.append("UNSUPPORTED_NONLINEAR_DERIVATIVE")
    if any((time(b)-time(a)).total_seconds() != plan.frequency_seconds for a,b in zip(plan.target_times,plan.target_times[1:])):
        reasons.append("IRREGULAR_TARGET_GRID")
    if plan.factor_alignment == "BACKWARD_ASOF" and any(f.convention != "LEVEL" for f in factors):
        reasons.append("ASOF_REQUIRES_LEVEL_FACTORS; PERIOD_RETURN_OR_CHANGE_CANNOT_BE_CARRIED")
    labels = _regimes(plan, regimes)
    taxonomy = {s.strategy_id:dict(classification="DECLARED_CLASSIFICATION", families=s.families,
        declared_strategy_risk=s.declared_risk, assets=[a.to_record() for a in s.assets]) for s in series}
    base = dict(plan_id=plan.plan_id, portfolio_id=plan.portfolio_id, candidate_ids=sorted({s.candidate_id for s in series}),
        risk_universe=dict(strategies=list(plan.strategy_ids), factors=[f.to_record() | {"observations": "RETAINED_IN_INPUTS"} for f in factors],
            strategy_returns=[s.to_record() | {"observations":"RETAINED_IN_INPUTS"} for s in series]),
        reporting_currency=plan.reporting_currency, research_capital=plan.research_capital,
        allocation_authority="EXPLICIT_REGISTERED_RESEARCH_WEIGHTS_NOT_M10_FORECAST_WEIGHTS",
        strategy_taxonomy=taxonomy, status="MEASURED", fidelity="SYNTHETIC_ONLY", executable_hedge_ready=False,
        provenance=dict(series_ids=[s.series_id for s in series], registry_ids=[f.registry_id for f in factors],
            trial_ids=[s.trial_id for s in series], simulation_authorities=[s.simulation_authority for s in series],
            m9_context_ids=plan.m9_context_ids, m9_context_verification="REFERENCES_ONLY_NOT_AUTHENTICATED_OR_USED_AS_RISK_AUTHORITY",
            authority="PURE_EVALUATOR_NOT_GOVERNED_PUBLICATION"),
        method_versions=dict(risk="1", dependence="F2R0", alignment="M9_SELECT", covariance=plan.covariance_estimator, fit="NUMPY_OLS"),
        limitations=["SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY", "NO_REAL_RETURN_PRODUCER_OR_FX_CONVERSION",
            "NO_REALIZED_HEDGE_OR_NET_PROFITABILITY_CLAIM", "LINEAR_MODEL_RISK; UNKNOWN_UNREGISTERED_EXPOSURES",
            "DECLARED_GROUPS_AND_M9_DISTINCTNESS_DO_NOT_CERTIFY_ECONOMIC_DIVERSIFICATION",
            "NO_PSR_DSR_PBO_FOR_SCENARIO_SCORES; ALL_REGISTERED_HEDGES_RETAINED"],
        residual_risk=dict(unknown_exposure="UNREGISTERED_FACTORS, NONLINEARITY, BASIS, LIQUIDITY, FUNDING, BORROW, MARGIN, EXECUTION"))
    if reasons:
        base.update(status="NOT_COMPUTABLE", reasons=sorted(set(reasons)))
        for name in ("return_dependence", "factor_exposures", "covariance", "portfolio_risk_decomposition", "risk_clusters", "stress_dependence", "tail_co_loss", "hedge_scenarios", "data_quality"):
            base[name] = unavailable("; ".join(sorted(set(reasons))))
        return MultiAssetRiskEvidence(payload=base)
    with np.errstate(over="raise", invalid="raise", divide="raise"):
        try:
            return _evaluate(plan, series, factors, labels, base)
        except (FloatingPointError, OverflowError, np.linalg.LinAlgError) as exc:
            base.update(status="NOT_COMPUTABLE", reason="NUMERICAL_INVALID:"+type(exc).__name__)
            for name in ("return_dependence", "factor_exposures", "covariance", "portfolio_risk_decomposition", "risk_clusters", "stress_dependence", "tail_co_loss", "hedge_scenarios", "data_quality"):
                base[name] = unavailable(base["reason"])
            return MultiAssetRiskEvidence(payload=base)


def _evaluate(plan, series, factors, labels, base):
    rows, audit = _align(plan, series, factors)
    ids, fids = plan.strategy_ids, plan.factor_ids
    evaluation = [i for i,t in enumerate(plan.target_times) if t > plan.fit_end]
    train = [i for i,t in enumerate(plan.target_times) if t <= plan.fit_end and all(v is not None for v in rows[i].values())]
    complete_evaluation = [i for i in evaluation if all(v is not None for v in rows[i].values())]
    sample = lambda indices, keys: np.asarray([[rows[i][k] for k in keys] for i in indices], dtype=float).reshape(len(indices), len(keys))
    x, y = sample(train,fids), sample(train,ids)
    ex, ey = sample(complete_evaluation,fids), sample(complete_evaluation,ids)
    distinct = {fid:len({audit[fid]["matched"][i]["observation_id"] for i in train}) for fid in fids}
    exposures, model = (_fit(plan,x,y,ex,ey) if min(distinct.values()) >= plan.minimum_samples else
        (unavailable("insufficient distinct training factor publications", "INSUFFICIENT_DATA", n_train=len(train)),None))
    exposures["distinct_training_factor_publications"] = distinct
    cov = _covariance(y) if len(y) >= plan.minimum_samples else None
    weights = np.asarray([plan.weights.get(s,0.) for s in ids])  # Explicit unallocated registered hedge legs, not missing data.
    risk = _risk(cov, weights, series) if cov is not None else unavailable("insufficient common training sample", "INSUFFICIENT_DATA")
    factor_risk = _factor_risk(weights,model)
    if model is not None and cov is not None:
        reconstructed = sum(factor_risk[k] for k in ("factor_explained_variance", "residual_variance", "factor_residual_cross_variance"))
        require(abs(reconstructed-risk["variance"]) <= 1e-10*max(1.,risk["variance"]), "factor decomposition reconciliation")
    risk["factor_decomposition"] = factor_risk
    clusters = dict(declared_underlying={}, declared_family={}, measured_dominant_factor={}, measured_liquidity_dependence={}, measured_stress_loss_pairs=[])
    discrepancies = {}
    for j,s in enumerate(series):
        for a in s.assets:
            clusters["declared_underlying"].setdefault(a.economic_underlying,[]).append(s.strategy_id)
        for family in s.families:
            clusters["declared_family"].setdefault(family,[]).append(s.strategy_id)
        if model is not None:
            # Comparable magnitudes use beta times TRAIN factor standard deviation, not mixed-unit raw betas.
            magnitude = np.abs(model[0][:,j])*np.sqrt(np.diag(model[1]))
            if float(magnitude.max()) > 1e-12:
                dominant = fids[int(np.argmax(magnitude))]
                clusters["measured_dominant_factor"].setdefault(dominant,[]).append(s.strategy_id)
            for k,f in enumerate(factors):
                if f.group == "LIQUIDITY" and magnitude[k] > 1e-12:
                    clusters["measured_liquidity_dependence"].setdefault(f.factor_id,[]).append(s.strategy_id)
            discrepancies[s.strategy_id] = dict(declared_strategy_risk=s.declared_risk,
                estimated_factor_exposure={f:float(model[0][k,j]) for k,f in enumerate(fids)},
                market_neutral_discrepancy="MARKET_NEUTRAL" in s.declared_risk and any(
                    f.group in {"CRYPTO_MARKET","EQUITY_MARKET"} and f.convention == "RETURN" and f.unit == "DECIMAL_RETURN" and abs(model[0][k,j]) >= plan.material_beta for k,f in enumerate(factors)))
    eval_rows = [rows[i] for i in evaluation]
    dependence = _dependence(eval_rows,ids,plan.minimum_samples)
    rolling = []
    # ponytail: fixed nonoverlapping blocks cap output at 1366 windows; overlapping windows need an explicit future bound.
    for start in range(0,len(evaluation),plan.rolling_rows):
        indices = evaluation[start:start+plan.rolling_rows]
        rolling.append(dict(start=plan.target_times[indices[0]], end=plan.target_times[indices[-1]],
            dependence=_dependence([rows[i] for i in indices],ids,plan.minimum_samples)))
    stability = {}
    for pair in dependence["pairs"]:
        values = [w["dependence"]["pairs"][pair]["estimate"] for w in rolling if w["dependence"]["pairs"][pair]["estimate"] is not None]
        stability[pair] = dict(valid_windows=len(values), range=max(values)-min(values) if len(values)>1 else None,
            status="MEASURED" if len(values)>1 else "INSUFFICIENT_DATA")
    conditional = {}
    for scope in ("ALL_ELIGIBLE", "NORMAL_REGIME", "STRESS_REGIME"):
        indices = [i for i in evaluation if scope == "ALL_ELIGIBLE" or labels.get(plan.target_times[i]) == scope]
        selected = [rows[i] for i in indices]
        complete = [i for i in indices if all(rows[i][s] is not None for s in ids)]
        scope_risk = _risk(_covariance(sample(complete,ids)),weights,series) if len(complete) >= plan.minimum_samples else unavailable("small conditional sample", "INSUFFICIENT_DATA")
        conditional[scope] = dict(dependence=_dependence(selected,ids,plan.minimum_samples),
            tail_co_loss=_tails(plan,selected), portfolio_risk=scope_risk, n_eligible=len(complete),
            use="DESCRIPTIVE_ONLY_NOT_ALLOCATION_INPUT")
    changes = {}
    for pair in dependence["pairs"]:
        normal = conditional["NORMAL_REGIME"]["dependence"]["pairs"][pair]["estimate"]
        stress = conditional["STRESS_REGIME"]["dependence"]["pairs"][pair]["estimate"]
        changes[pair] = stress-normal if normal is not None and stress is not None else None
        t = conditional["STRESS_REGIME"]["tail_co_loss"][pair]
        if t["status"] == "MEASURED" and t["conditional_b_given_a"] >= plan.concentration_threshold:
            clusters["measured_stress_loss_pairs"].append(pair)
    systematic_fraction = factor_risk.get("factor_explained_variance",0.)/risk["variance"] if model is not None and cov is not None and risk["variance"] > 1e-14 else None
    risk["economic_diversification"] = "COMMON_RISK_CONCENTRATION" if systematic_fraction is not None and systematic_fraction >= plan.concentration_threshold else "INSUFFICIENT_EVIDENCE"
    risk["systematic_variance_fraction"] = systematic_fraction
    hedges = []
    for h in plan.hedges:
        hedge = dict(candidate=h.to_record(), executable_hedge_ready=False,
            residual_risks=sorted(set(h.residual_risks)|{"BASIS_RISK_UNCALIBRATED", "LIQUIDITY_CAPACITY_NOT_ADDITIVE", "BORROW_MARGIN_SHORT_SQUEEZE_UNKNOWN"}),
            economics=dict(gross_expected_benefit=None, costs=thaw_json(h.costs), known_cost_total=fsum(v for v in h.costs.values() if v is not None),
                unknown_costs=sorted(k for k,v in h.costs.items() if v is None), net_economic_completeness="INCOMPLETE",
                net_benefit=None, capacity_fidelity="DECLARED_SYNTHETIC_NOT_EXECUTABLE"),
            turnover_requirements=dict(initial_notional=h.research_notional, exit_notional="UNKNOWN_FUTURE_MARK", rebalance=h.rebalancing))
        source = series[ids.index(h.strategy_id)]
        if cov is None or model is None:
            hedge.update(unavailable("common covariance or exposures unavailable"))
        elif h.currency != plan.reporting_currency:
            hedge.update(unavailable("MISSING_FX_AUTHORITY"))
        elif h.horizon_seconds != plan.frequency_seconds or h.rebalancing != "FIXED_NOTIONAL_EACH_PERIOD":
            hedge.update(unavailable("unsupported holding/rebalancing convention", "UNSUPPORTED"))
        elif source.exposure_basis != "UNIT_NOTIONAL_RETURN" or any(a.valuation_authority != h.valuation_authority or a.notional_convention != "CASH_NOTIONAL" or a.multiplier != 1. for a in source.assets):
            hedge.update(unavailable("NOTIONAL_TO_RETURN_SENSITIVITY_AUTHORITY_UNSUPPORTED", "UNSUPPORTED"))
        else:
            adjusted = weights.copy()
            adjusted[ids.index(h.strategy_id)] += h.direction*h.research_notional/plan.research_capital
            after = _risk(cov,adjusted,series)
            after_factors = _factor_risk(adjusted,model)
            before_returns, after_returns = ey @ weights, ey @ adjusted
            hedge.update(status="MEASURED", unhedged_risk=risk, hedged_risk=after,
                variance_reduction=risk["variance"]-after["variance"],
                variance_reduction_fraction=(risk["variance"]-after["variance"])/risk["variance"] if risk["variance"] > 1e-14 else None,
                residual_factor_exposure=after_factors,
                systematic_variance_reduction=factor_risk["factor_explained_variance"]-after_factors["factor_explained_variance"],
                stress_scenarios=_scenarios(plan,factors,adjusted,model), concentration_transfer=after["concentration"],
                evaluation_sample_count=len(ey),
                drawdown_change=_drawdown(after_returns)-_drawdown(before_returns) if len(ey) >= plan.minimum_samples else None,
                worst_period_loss_change=float(max(0.,-np.min(after_returns))-max(0.,-np.min(before_returns))) if len(ey) >= plan.minimum_samples else None,
                return_metric_convention="COMMON_OOS_FIXED_CAPITAL_PNL_BEFORE_ADDITIONAL_HEDGE_COSTS")
        hedges.append(hedge)
    base.update(return_dependence=dependence | dict(rolling=rolling, stability=stability), factor_exposures=exposures,
        measured_vs_declared=discrepancies,
        covariance=dict(status="MEASURED", estimator=plan.covariance_estimator, matrix=cov.tolist(), sample_indices=train,
            n_common=len(train), minimum_eigenvalue=float(np.linalg.eigvalsh(cov).min()), rank=int(np.linalg.matrix_rank(cov)),
            singular=bool(np.linalg.matrix_rank(cov) < len(ids)), fit_end=plan.fit_end) if cov is not None else unavailable("insufficient training rows", "INSUFFICIENT_DATA"),
        portfolio_risk_decomposition=risk, risk_clusters=clusters,
        stress_dependence=dict(scopes=conditional, correlation_change=changes, regime_authority=plan.regime_authority,
            regime_definition=plan.regime_definition, mode=plan.regime_mode), tail_co_loss=_tails(plan,eval_rows),
        stress_scenarios=_scenarios(plan,factors,weights,model), hedge_scenarios=hedges,
        data_quality=dict(alignment=audit, common_train_indices=train, common_evaluation_indices=complete_evaluation,
            common_train_count=len(train), common_evaluation_count=len(complete_evaluation), frequency_seconds=plan.frequency_seconds,
            calendar=plan.calendar, time_convention="UTC_PERIOD_END_AVAILABLE_BY_TARGET", missing="EXPLICIT_NULL_NO_IMPUTATION",
            regime_exclusions=len(evaluation)-sum(labels.get(plan.target_times[i]) is not None for i in evaluation)))
    if cov is None or model is None:
        base["status"] = "INSUFFICIENT_DATA" if cov is None else "NOT_COMPUTABLE"
    return MultiAssetRiskEvidence(payload=base)
