"""Scope-specific classification, outside all statistical engines."""
from backtest.discovery.identity import semantic_id
from .contracts import DistinctnessDecision, LABELS


def classify_distinctness(plan, dependence, incremental):
    policy, spec = plan.policy, plan.incremental
    key = "|".join(sorted((spec.reference_id,spec.candidate_id)))
    decisions = {}
    for scope, inc in incremental["scopes"].items():
        pair = dependence["scopes"][scope]["pairs"][key]
        raw = pair["estimates"].get("PEARSON")
        nested = inc["evidence"]["nested_model_evidence"]
        delta = nested["incremental_overlap"]["b_beyond_a"]
        residual = inc["evidence"]["residual_corr_matrix"]["values"][0][1]
        explained = inc["baseline_reconstruction"]["explained_fraction"]
        tails = pair["tail"]
        blocked = []
        if plan.panel.regime_interpretation != "CAUSAL_ONLINE": blocked.append("DESCRIPTIVE_EX_POST_ONLY")
        if raw is None or raw["estimate"] is None: blocked.append("DEPENDENCE_UNDEFINED_OR_DIRECTIONAL")
        if pair["n_valid"] < policy.minimum_samples or nested["common_evaluation_samples"] < policy.minimum_samples: blocked.append("INSUFFICIENT_COMMON_SAMPLE")
        if pair["effective_sample"]["conservative_effective_sample_count"] < policy.minimum_effective_samples: blocked.append("INSUFFICIENT_EFFECTIVE_SAMPLE")
        if policy.require_confidence and (raw is None or raw["confidence_interval"] is None): blocked.append("CONFIDENCE_UNAVAILABLE")
        if delta is None: blocked.append("NESTED_OOS_UNAVAILABLE")
        if explained is None: blocked.append("BASELINE_RECONSTRUCTION_UNDEFINED")
        if tails["status"] != "MEASURED": blocked.append("TAIL_UNAVAILABLE")
        if "RESIDUAL_CORRELATION" in policy.required_diagnostics and residual is None: blocked.append("RESIDUAL_CORRELATION_UNDEFINED")
        classification = "INSUFFICIENT_EVIDENCE"
        if not blocked:
            corr = abs(raw["estimate"])
            redundant = explained >= policy.explained_fraction or (corr >= policy.redundant_correlation and residual is not None and abs(residual) >= policy.redundant_residual_correlation)
            if redundant and delta <= policy.negligible_incremental_mse:
                classification = "REDUNDANT"
            elif delta >= policy.minimum_incremental_mse and max(tails["joint_lower_rate"],tails["joint_upper_rate"]) <= policy.maximum_tail_cooccurrence:
                classification = "DISTINCT"
            elif delta > policy.negligible_incremental_mse:
                classification = "PARTIALLY_REDUNDANT"
            else:
                blocked.append("NO_SUPPORTED_INCREMENTAL_INFORMATION")
        decisions[scope] = dict(classification=classification, blocking_diagnostics=blocked, raw_correlation=None if raw is None else raw["estimate"],
            residual_correlation=residual, incremental_oos_mse=delta, baseline_explained_fraction=explained,
            tail=tails, availability=pair["availability"], common_evaluation_samples=nested["common_evaluation_samples"],
            effective_sample=pair["effective_sample"], conditional_scope=scope)
    return DistinctnessDecision(payload=dict(stage="ALPHA_EXPRESSION_DISTINCTNESS_EVALUATED", labels=LABELS,
        candidate_id=spec.candidate_id, baseline_set_id=plan.baseline.baseline_set_id, panel_family=plan.panel.family,
        panel_spec_id=plan.panel.panel_spec_id, policy_id=policy.distinctness_policy_id, m9_plan_id=plan.m9_plan_id,
        dependence_evidence_id=semantic_id("m9-dependence-evidence",dependence), incremental_evidence_id=incremental["incremental_evidence_id"],
        scopes=decisions, aggregation="NONE_NO_GLOBAL_DISTINCTNESS_OR_LIBRARY_ADMISSION"))
