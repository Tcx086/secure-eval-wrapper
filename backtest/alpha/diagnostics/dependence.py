"""Full registered comparisons using F2R0 correlation/window/bootstrap engines."""
from itertools import combinations

from backtest.alpha.search.contracts import require
from backtest.discovery.research.diagnostics_common import correlation_estimate, correlation_matrix, CorrelationKind, MissingDataPolicy
from backtest.discovery.research.information_coefficient import (
    AlignedICObservation, CorrelationConfidencePolicy, FixedWindowPolicy, _correlation_ci, _window_estimates)
from backtest.discovery.research.overlap import overlap_diagnostics
from backtest.factors.engine import time


def _pair_rows(rows, a, b):
    # Private F2R0 mathematical carriers only. They are never emitted as IC or
    # outcome evidence: both numbers are same-time published panel measurements.
    return tuple(AlignedICObservation(r["target_time"], r["target_time"], r["target_time"], r["target_time"],
        r["legs"][a]["value"], r["legs"][b]["value"]) for r in rows)


def _activation(rows, a, b):
    counts = {k: 0 for k in ("active_A", "active_B", "joint_active", "A_only", "B_only", "neither",
        "same_direction", "opposite_direction", "one_flat", "both_flat", "one_missing", "both_missing", "abstain_A", "abstain_B")}
    for row in rows:
        x, y = row["legs"][a]["value"], row["legs"][b]["value"]
        aa, ab = x is not None and x != 0, y is not None and y != 0
        counts["active_A"] += aa
        counts["active_B"] += ab
        counts["joint_active" if aa and ab else "A_only" if aa else "B_only" if ab else "neither"] += 1
        counts["abstain_A"] += x is None or x == 0
        counts["abstain_B"] += y is None or y == 0
        if x is None or y is None:
            key = "both_missing" if x is None and y is None else "one_missing"
        elif x == 0 or y == 0:
            key = "both_flat" if x == y == 0 else "one_flat"
        else:
            key = "same_direction" if (x > 0) == (y > 0) else "opposite_direction"
        counts[key] += 1
    return dict(n_raw=len(rows), counts=counts, rates={k: v / len(rows) if rows else None for k,v in counts.items()},
        rate_denominator="ALL_REGISTERED_ROWS_IN_SCOPE", status="MEASURED" if rows else "INSUFFICIENT_DATA")


def _scope(spec, diagnostic, rows, grid):
    labels = tuple(sorted(spec.components))
    horizon = next(iter(spec.components.values()))["horizon_seconds"]
    direction = next(iter(spec.components.values()))["representation"] == "DIRECTION"
    values = [{cid: r["legs"][cid]["value"] for cid in labels} for r in rows]
    matrices, pairs = {}, {}
    confidence = CorrelationConfidencePolicy(**diagnostic.confidence_policy)
    windows = {name: FixedWindowPolicy(**{k:v for k,v in getattr(diagnostic, name).items() if k != "kind"}) for name in ("block_policy", "rolling_policy")}
    for policy in windows.values():
        if rows:
            anchor = policy.anchor_time or rows[0]["target_time"]
            require((time(rows[-1]["target_time"]) - time(anchor)).total_seconds() / (policy.duration_seconds - policy.overlap_seconds) < 4096, "window count capacity")
    for kind in CorrelationKind:
        if direction:
            matrices[kind.value] = dict(labels=labels, values=[[None for _ in labels] for _ in labels],
                sample_counts=[[sum(r[a] is not None and r[b] is not None for r in values) for b in labels] for a in labels],
                status_matrix=[["NOT_APPLICABLE_DIRECTION" for _ in labels] for _ in labels])
        else:
            matrix = correlation_matrix(values, labels=labels, kind=kind, missing_data_policy=spec.missingness_policy, minimum_samples=diagnostic.minimum_samples).to_record()
            matrix["status_matrix"] = [[correlation_estimate([r[a] for r in values], [r[b] for r in values], kind=kind,
                missing_data_policy=spec.missingness_policy, minimum_samples=diagnostic.minimum_samples).status.value for b in labels] for a in labels]
            matrices[kind.value] = matrix
    for a,b in combinations(labels, 2):
        pair = _pair_rows(rows, a, b)
        valid = [r for r in rows if r["legs"][a]["value"] is not None and r["legs"][b]["value"] is not None]
        effective = overlap_diagnostics([r["target_time"] for r in valid], horizon_seconds=horizon).to_record()
        effective["distinct_source_pairs"] = len({(r["legs"][a]["source"]["observation_id"],r["legs"][b]["source"]["observation_id"]) for r in valid})
        effective["distinct_publications"] = {cid:len({r["legs"][cid]["source"]["observation_id"] for r in valid}) for cid in (a,b)}
        effective["conservative_effective_sample_count"] = min(*effective["distinct_publications"].values(),effective["non_overlapping_sample_count_estimate"])
        tails_a, tails_b = diagnostic.tail_thresholds[a], diagnostic.tail_thresholds[b]
        lower = sum(r["legs"][a]["value"] <= tails_a["lower"] and r["legs"][b]["value"] <= tails_b["lower"] for r in valid)
        upper = sum(r["legs"][a]["value"] >= tails_a["upper"] and r["legs"][b]["value"] >= tails_b["upper"] for r in valid)
        strict_rejected = spec.missingness_policy == "STRICT_COMPLETE" and len(valid) != len(rows)
        tail_ok = not strict_rejected and len(valid) >= diagnostic.minimum_samples
        record = dict(component_ids=[a,b], n_raw=len(rows), n_valid=len(valid), n_dropped=len(rows)-len(valid),
            common_times=[r["target_time"] for r in valid], effective_sample=effective,
            availability={"joint_available": len(valid), "A_only": sum(r["legs"][a]["value"] is not None and r["legs"][b]["value"] is None for r in rows),
                "B_only": sum(r["legs"][a]["value"] is None and r["legs"][b]["value"] is not None for r in rows),
                "both_missing": sum(r["legs"][a]["value"] is None and r["legs"][b]["value"] is None for r in rows)},
            activation=_activation(rows,a,b), tail=dict(lower_count=lower, upper_count=upper, denominator=len(valid),
                joint_lower_rate=lower/len(valid) if tail_ok else None, joint_upper_rate=upper/len(valid) if tail_ok else None,
                status="MEASURED" if tail_ok else "INSUFFICIENT_DATA", thresholds={a:dict(tails_a),b:dict(tails_b)}), estimates={})
        if not direction:
            for kind in CorrelationKind:
                estimate = correlation_estimate([r.feature_value for r in pair], [r.outcome_value for r in pair], kind=kind,
                    missing_data_policy=spec.missingness_policy, minimum_samples=diagnostic.minimum_samples)
                enough = effective["conservative_effective_sample_count"] >= diagnostic.minimum_samples and len(valid) >= confidence.block_length
                ci = _correlation_ci(pair, kind=kind, policy=confidence, minimum_samples=diagnostic.minimum_samples) if enough and not strict_rejected else None
                all_windows = {}
                for name,policy in windows.items():
                    empty = tuple(AlignedICObservation(t,t,t,t,None,None) for t in grid)
                    registered = {v.window_start:v.to_record() for v in _window_estimates(empty,policy=policy,kind=kind,missing_data_policy=MissingDataPolicy(spec.missingness_policy))}
                    actual = {v.window_start:v.to_record() for v in _window_estimates(pair,policy=policy,kind=kind,missing_data_policy=MissingDataPolicy(spec.missingness_policy))}
                    all_windows[name] = [actual.get(k,{**v,"n_raw":0,"n_valid":0,"failure_reason":"registered window has no rows in this scope"}) for k,v in sorted(registered.items())]
                record["estimates"][kind.value] = dict(**estimate.to_record(), confidence_interval=None if ci is None else ci.to_record(),
                    confidence_policy=confidence.to_record(), confidence_status="MEASURED" if ci else "INSUFFICIENT_OR_UNDEFINED",
                    windows=all_windows)
        pairs[a + "|" + b] = record
    return dict(matrices=matrices, pairs=pairs, n_raw=len(rows), time_range=[rows[0]["target_time"],rows[-1]["target_time"]] if rows else None)


def dependence_diagnostics(plan, aligned):
    cut = plan.incremental.residualization_policy
    from backtest.replay.contracts import timestamp
    train = [r for r in aligned.rows if r["target_time"] <= timestamp(cut["train_end"])]
    evaluation = [r for r in aligned.rows if r["target_time"] >= timestamp(cut["evaluation_start"])]
    scopes = {"ALL": evaluation}
    if plan.panel.regime:
        scopes.update({"REGIME:" + label: [r for r in evaluation if r["regime"] == label] for label in plan.panel.regime.regime["labels"]})
    return dict(train_descriptive=_scope(plan.panel, plan.dependence, train,[r["target_time"] for r in train]),
        scopes={name:_scope(plan.panel, plan.dependence, rows,[r["target_time"] for r in evaluation]) for name,rows in sorted(scopes.items())},
        diagnostic_family_id=plan.diagnostic_family_id, registered_dimensions=plan.registered_dimensions,
        confidence_claim="DESCRIPTIVE_BLOCK_INTERVALS_NO_MULTIPLICITY_ADJUSTED_SIGNIFICANCE")
