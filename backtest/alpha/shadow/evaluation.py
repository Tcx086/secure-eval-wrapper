"""Preregistered diagnostics over every interval; drift never changes the model."""
import math
from collections import Counter

from backtest.alpha.search.runtime import shifted
from backtest.factors.engine import time
from .contracts import METRICS, ShadowDriftAssessment, ShadowVerdict, LABELS


def measurements(docs):
    scalar = lambda rows,key:[r[key] for r in rows if r.get(key) is not None]
    factors,predictions,raw,signals = (docs.get(k,[]) for k in ("factors","predictions","raw_alpha","signals"))
    economics = [r["payload"] for r in docs.get("economics",[])]
    capacity = [r["payload"] for r in docs.get("capacity",[])]
    series = dict(factor_mean=scalar(factors,"value"), factor_missingness=[float(r.get("value") is None) for r in factors],
        prediction_mean=scalar(predictions,"value"), raw_alpha_mean=scalar(raw,"value"), signal_activation=[float(r.get("value") is not None and r["value"] != 0) for r in signals],
        stress_fraction=[float(r["regime_label"] == "STRESS") for r in economics if r.get("regime_label") is not None],
        known_cost_mean=scalar(economics,"total_known_cost"),capacity_availability=[float(r.get("capacity_proxy") is not None) for r in capacity],
        portfolio_gross=[r["payload"]["diagnostics"]["gross"] for r in docs.get("states",[])])
    return {k:dict(value=math.fsum(v)/len(v) if v else None,count=len(v)) for k,v in series.items()}


def drift(policy, values, at):
    results = {}
    for key in METRICS:
        baseline, current, threshold = policy.baseline[key],values[key],policy.thresholds[key]
        delta = None
        status = "INSUFFICIENT_EVIDENCE"
        if min(baseline["count"],current["count"]) >= policy.minimum_samples and baseline["value"] is not None and current["value"] is not None:
            delta = abs(current["value"]-baseline["value"])/max(1.,abs(baseline["value"]))
            status = "FAIL" if delta > threshold["fail"] else "WARNING" if delta > threshold["warning"] else "PASS"
        results[key] = dict(status=status,relative_absolute_shift=delta,baseline=dict(baseline),current=current)
    return ShadowDriftAssessment(payload=dict(available_time=at,policy_id=policy.shadow_drift_policy_id,metrics=results,automatic_retraining=False))


def evaluate(session, docs, outcomes, watermark, *, final=False):
    p,f = session.freeze.evaluation,session.freeze
    primary = f.upstream["binding"]["expressions"][session.primary_expression_id]["spec"]
    model = primary["model_runtime"]["model_runtime_id"]
    rawids = {r["raw_alpha_spec_id"] for r in primary["signal_graph"]["raw_alpha_specs"]}
    fid = primary["model_runtime"]["input_policy"]["ordered_feature_ids"][0]
    channel = f.upstream["binding"]["primary_economics_channel_id"]
    econid = f.upstream["binding"]["economics"][channel]["plan"]["spec"]["alpha_economics_spec_id"]
    selected = dict(docs,factors=[r for r in docs["factors"] if r["feature_id"] == fid],predictions=[r for r in docs["predictions"] if r["model_runtime_id"] == model],
        raw_alpha=[r for r in docs["raw_alpha"] if r["raw_alpha_spec_id"] in rawids],signals=[r for r in docs["signals"] if r["signal_graph_id"] == primary["signal_graph"]["signal_graph_id"]],
        economics=[r for r in docs["economics"] if r["payload"]["alpha_economics_spec_id"] == econid])
    capids = {r["payload"]["capacity_evidence_id"] for r in selected["economics"]}
    selected["capacity"] = [r for r in docs["capacity"] if r["observation_id"] in capids]
    assessment = drift(f.drift,measurements(selected),watermark)
    observations = selected["predictions"]
    ids = {r["prediction_observation_id"] for r in observations}
    targets = [r for r in outcomes if r["prediction_id"] in ids]
    mature = [r for r in targets if r["status"] == "MATURE"]
    unusable={r["prediction_observation_id"] for r in observations if r["value"] is None}
    unusable.update(r["prediction_id"] for r in targets if r["status"] in {"MISSING_TARGET","INVALID_TARGET"})
    missing = len(unusable)/len(observations) if observations else 1.
    technical = sum(r["quality"] == "INVALID" for r in observations)/len(observations) if observations else 1.
    error = math.fsum(r["squared_error_bps"] for r in mature)/len(mature) if mature else None
    accuracy = math.fsum(r["direction_correct"] for r in mature)/len(mature) if mature else None
    elapsed = int((time(watermark)-time(f.shadow_start_time)).total_seconds()*1e6)
    calendar = []
    for i in range((elapsed+p.calendar_segment_us-1)//p.calendar_segment_us):
        start = shifted(f.shadow_start_time,i*p.calendar_segment_us); end = shifted(start,p.calendar_segment_us)
        rows = [r for r in mature if start <= r["evaluation_time"] < end]
        calendar.append(dict(start=start,end=end,complete=end<=watermark,count=len(rows),directional_accuracy=math.fsum(r["direction_correct"] for r in rows)/len(rows) if rows else None))
    contexts=[r["payload"] for r in selected["economics"]]
    regimes={}
    for label in ("NORMAL","STRESS","UNAVAILABLE"):
        rows=[]
        for row in mature:
            prior=[r for r in contexts if r["available_time"]<=row["evaluation_time"]]
            context=max(prior,key=lambda r:r["available_time"]) if prior else None
            actual=(context["regime_label"] if context else None) or "UNAVAILABLE"
            if actual==label: rows.append(row)
        regimes[label]=dict(publications=sum((r["regime_label"] or "UNAVAILABLE")==label for r in contexts),mature_count=len(rows),
            directional_accuracy=math.fsum(r["direction_correct"] for r in rows)/len(rows) if rows else None,
            mean_squared_error_bps=math.fsum(r["squared_error_bps"] for r in rows)/len(rows) if rows else None)
    states = docs["states"]
    capital = f.upstream["portfolio_plan"]["spec"]["research_capital"]
    peak,dd = capital,0.
    for row in states:
        equity = row["payload"]["equity"]; peak=max(peak,equity); dd=max(dd,(peak-equity)/peak)
    loss = max(0.,1-states[-1]["payload"]["equity"]/capital) if states else 0.
    # Intents mature only after every source horizon, irrespective of performance.
    horizon = max(c["horizon_seconds"] for c in f.upstream["portfolio_plan"]["spec"]["universe"]["channels"])
    mature_intents = sum(shifted(r["payload"]["available_time"],int(horizon*1e6)) < watermark for r in docs["intents"])
    reasons = []
    if elapsed < p.minimum_duration_us: reasons.append("MINIMUM_DURATION")
    if len(mature) < p.minimum_mature_predictions: reasons.append("MINIMUM_MATURE_PREDICTIONS")
    if mature_intents < p.minimum_mature_intents: reasons.append("MINIMUM_MATURE_INTENTS")
    if sum(r["complete"] and r["count"]>0 for r in calendar) < p.minimum_calendar_segments: reasons.append("CALENDAR_COVERAGE")
    if any(regimes[label]["mature_count"]==0 for label in p.required_regimes): reasons.append("REGIME_COVERAGE")
    insufficient = list(reasons)
    if missing > p.maximum_missing_fraction: reasons.append("MISSINGNESS")
    if technical > p.maximum_technical_failure_fraction: reasons.append("TECHNICAL_FAILURE_RATE")
    if accuracy is not None and accuracy < p.minimum_directional_accuracy: reasons.append("DIRECTIONAL_ACCURACY")
    if error is not None and error > p.maximum_mean_squared_error_bps: reasons.append("PREDICTION_ERROR")
    if any(r["complete"] and r["directional_accuracy"] is not None and r["directional_accuracy"] < p.minimum_directional_accuracy for r in calendar): reasons.append("SEQUENTIAL_STABILITY")
    if any(r["status"] not in p.allowed_drift for r in assessment.payload["metrics"].values()): reasons.append("DRIFT")
    if states and (dd > p.maximum_drawdown or loss > p.maximum_loss_fraction): reasons.append("LOSS_CONSTRAINT")
    if p.economics_requirement == "REQUIRE_COMPLETE_ROUND_TRIP": reasons.append("ROUND_TRIP_ECONOMICS_INCOMPLETE")
    provenance = "SYNTHETIC_PROSPECTIVE_NON_EVIDENTIARY" if f.source.provenance == "PROSPECTIVE_CAPTURE" else "PSEUDO_SHADOW_REPLAY"
    if provenance == "PSEUDO_SHADOW_REPLAY": reasons.append("PROSPECTIVE_PROVENANCE_UNPROVED")
    status = "INSUFFICIENT_MATURITY" if insufficient else "SHADOW_FAILED" if reasons else "SHADOW_PASSED" if final else "SHADOW_ACTIVE"
    if not final and reasons and not insufficient: status="SHADOW_ACTIVE"
    fees=math.fsum(r["fee"] for r in docs["fills"])
    crossing=math.fsum(r["signed_fill_cost_vs_trade_mark"] for r in docs["fills"])
    adjusted=states[-1]["payload"]["equity"]/capital-1 if states else None
    metrics = dict(mature_predictions=len(mature),mature_intents=mature_intents,missing_fraction=missing,technical_failure_fraction=technical,
        directional_accuracy=accuracy,mean_squared_error_bps=error,zero_benchmark_squared_error_bps=math.fsum(r["outcome_bps"]**2 for r in mature)/len(mature) if mature else None,
        maximum_drawdown=dd if states else None,loss_fraction=loss if states else None,known_cost_adjusted_return=adjusted,
        gross_fill_price_mtm_return=adjusted+fees/capital if states else None,gross_trade_mark_mtm_return=adjusted+(fees+crossing)/capital if states else None,
        fees=fees if states else None,turnover=math.fsum(abs(r["quantity"]*r["price"]) for r in docs["fills"])/capital if states else None,
        maximum_gross_exposure=max((r["payload"]["diagnostics"]["gross"] for r in states),default=None),
        portfolio_status="MEASURED" if states else "NOT_APPLICABLE_EXPRESSION_SHADOW",
        capacity_failures=sum(r["payload"]["capacity_proxy"] is None or r["payload"]["test_notional"]>r["payload"]["capacity_proxy"] for r in selected["capacity"]),
        net_sharpe=None,round_trip_cost_completeness="INCOMPLETE")
    verdict = ShadowVerdict(payload=dict(session_id=session.shadow_session_id,available_time=watermark,status=status,reasons=reasons,policy_id=p.shadow_evaluation_policy_id,
        provenance=provenance,labels=LABELS,ceiling="PROSPECTIVE_SHADOW_PASSED" if status=="SHADOW_PASSED" else "SHADOW_RESEARCH_ONLY",
        formal_prospective_claim=False,live_ready=False,economics="ECONOMICS_INCOMPLETE",metrics=metrics))
    return dict(drift=assessment.to_record(),verdict=verdict.to_record(),calendar=calendar,regimes=regimes,maturity=dict(Counter(r["status"] for r in targets)),performance=metrics)
