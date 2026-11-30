"""Deterministic numerical acceptance and native retained-history integration."""
import json
import math
from dataclasses import replace
from statistics import NormalDist

import numpy as np
import pytest

import backtest
from pathlib import Path
from backtest.alpha.search.example import (variant, events, search_registration, register_bindings, CODE, ENV, AUDIT)
from backtest.alpha.search.governance import SearchPlanner, SearchExecutor
from backtest.discovery.trial_ledger import TrialLedger, ContaminationLedger
from backtest.discovery.identity import canonical_json_bytes
from backtest.discovery.validation import DiscoveryValidationError, thaw_json
from backtest.discovery.research.selection_statistics import (
    return_moments, effective_sample_size, probabilistic_sharpe_ratio,
    effective_trials, expected_maximum_sharpe, cscv_pbo, MAX_CANDIDATES,
)
from backtest.discovery.research.selection_robustness import (
    SelectionRobustnessPolicy, CandidateReturnMatrix, build_selection_scope,
    evaluate_selection_robustness, write_selection_artifacts, verify_selection_artifacts, return_series_id,
)
from backtest.factors.registry import FactorRegistry
from backtest.replay.sources import EventReplaySource
from backtest.replay.example import at
from backtest.validation.standard import ValidationStandard


def numerical(x, selected=0, lag=0):
    ids = [str(j) for j in range(x.shape[1])]
    m = return_moments(x[:, selected])
    ess = effective_sample_size(x[:, selected], max_lag=lag)
    trials = effective_trials(x, ids)
    benchmark = expected_maximum_sharpe([return_moments(x[:, j])["sharpe"] for j in range(x.shape[1])], trials["effective_trial_count"])
    psr = probabilistic_sharpe_ratio(m, ess["effective_sample_count"])
    dsr = probabilistic_sharpe_ratio(m, ess["effective_sample_count"], benchmark=benchmark["benchmark_sharpe"])
    pbo = cscv_pbo(x, ids, folds=8, minimum_block_size=10, metric="SHARPE")
    return psr, dsr, pbo, trials


def test_real_edge_and_stable_winner():
    x = np.random.default_rng(31).normal(0, 1, (800, 6))
    x[:, 0] += .8
    psr, dsr, pbo, _ = numerical(x)
    assert psr["probability"] > .99 and dsr["probability"] > .95
    assert pbo["probability"] < .1
    assert pbo["combination_count"] == math.comb(8, 4)
    assert pbo["blocks"] == [[i * 100, (i + 1) * 100] for i in range(8)]


def test_pure_noise_many_trials_deflates_apparent_winner():
    x = np.random.default_rng(731).normal(size=(240, 128))
    winner = int(np.argmax(x.mean(axis=0) / x.std(axis=0, ddof=1)))
    psr, dsr, pbo, trials = numerical(x, winner)
    assert psr["probability"] > .95
    assert dsr["probability"] < psr["probability"] - .15
    assert pbo["probability"] > .3
    assert 1 < trials["effective_trial_count"] <= 128


def test_correlated_identical_and_near_singular_trials():
    rng = np.random.default_rng(22)
    common = rng.normal(size=(500, 1))
    for noise in (0, 1e-10, .01):
        x = np.repeat(common, 64, axis=1) + rng.normal(0, noise, (500, 64))
        result = effective_trials(x, list(map(str, range(64))))
        assert result["status"] == "MEASURED"
        assert 1 <= result["effective_trial_count"] < 1.1


def test_autocorrelation_reduces_sample_and_confidence():
    rng = np.random.default_rng(7)
    x = rng.normal(size=1000)
    for i in range(1, len(x)):
        x[i] += .9 * x[i - 1]
    x += .4 - x.mean()
    moments = return_moments(x)
    ess = effective_sample_size(x, max_lag=25)
    assert 1 < ess["effective_sample_count"] < len(x) / 3
    adjusted = probabilistic_sharpe_ratio(moments, ess["effective_sample_count"])
    iid = probabilistic_sharpe_ratio(moments, len(x))
    assert .5 < adjusted["probability"] < iid["probability"]


def test_psr_reference_formula_and_units():
    moments = dict(status="MEASURED", raw_sample_count=100, sharpe=.2, skew=-.8, kurtosis=7)
    answer = probabilistic_sharpe_ratio(moments, 80, benchmark=.1)
    expected = NormalDist().cdf((.2 - .1) * math.sqrt(79) / math.sqrt(1 + .8 * .2 + 6 * .2**2 / 4))
    assert answer["probability"] == pytest.approx(expected, abs=1e-14)
    assert answer["annualization"] == "NONE"
    assert probabilistic_sharpe_ratio(moments, 100, benchmark=.2)["probability"] == .5


def test_expected_max_reference_and_fractional_boundary():
    sharpes = [-.1, .1, -.2, .2]
    sigma = np.std(sharpes, ddof=1)
    gamma = .5772156649015329
    expected = sigma * ((1 - gamma) * NormalDist().inv_cdf(.75) + gamma * NormalDist().inv_cdf(1 - 1 / (4 * math.e)))
    assert expected_maximum_sharpe(sharpes, 4)["benchmark_sharpe"] == pytest.approx(expected)
    values = [expected_maximum_sharpe(sharpes, n)["benchmark_sharpe"] for n in (1, 1.000000001, 1.5, 2, 2.000000001, 4)]
    assert values[0] == 0 and values == sorted(values)


def test_is_winner_fails_oos_and_ties_are_symmetric():
    # Complementary regimes: every IS winner loses in its complementary OOS set.
    regimes = np.repeat(np.array([3, 2, 1, .5, -.5, -1, -2, -3]), 20)
    x = np.column_stack([regimes, -regimes])
    result = cscv_pbo(x, ["a", "b"], folds=8, minimum_block_size=10, metric="MEAN_RETURN")
    assert result["probability"] > .8
    identical = cscv_pbo(np.column_stack([regimes, regimes]), ["a", "b"], folds=8, minimum_block_size=10, metric="MEAN_RETURN")
    assert identical["probability"] == 0  # Exactly median, STRICTLY_BELOW boundary.
    assert all(p == [.5, .5] for p in identical["oos_percentiles"])
    permuted = cscv_pbo(x[:, ::-1], ["b", "a"], folds=8, minimum_block_size=10, metric="MEAN_RETURN")
    assert result["probability"] == permuted["probability"]


@pytest.mark.parametrize("values", [[0]*10, [2]*10, [1, 2, 3], [1, None, 2, 3], [1, np.nan, 2, 3], [1, np.inf, 2, 3]])
def test_degenerate_missing_and_small_series(values):
    stat = return_moments(values)
    assert stat["status"] == "NOT_COMPUTABLE"
    assert effective_sample_size(values, max_lag=1)["effective_sample_count"] is None
    json.dumps(stat, allow_nan=False)


@pytest.mark.parametrize("values", [np.r_[np.zeros(99), 1e100], np.random.default_rng(1).standard_t(3, 1000), np.array([-1e300, 1e300]*10)])
def test_extreme_skew_fat_tails_and_scale(values):
    stat = return_moments(values)
    assert stat["status"] == "MEASURED"
    result = probabilistic_sharpe_ratio(stat, len(values))
    assert result["status"] == "MEASURED" and 0 <= result["probability"] <= 1
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("shape,folds,metric,reason", [((80, 1), 8, "SHARPE", "insufficient"),
    ((15, 2), 8, "SHARPE", "insufficient"), ((80, 2), 3, "SHARPE", "fold"),
    ((80, 2), 14, "SHARPE", "fold"), ((80, 2), 8, "CALMAR", "unsupported"),
    ((80, MAX_CANDIDATES+1), 8, "SHARPE", "capacity")])
def test_pbo_insufficient_and_bounds(shape, folds, metric, reason):
    result = cscv_pbo(np.ones(shape), list(map(str, range(shape[1]))), folds=folds, minimum_block_size=4, metric=metric)
    assert result["status"] == "NOT_APPLICABLE" and reason in result["reason"]
    assert result["probability"] is None


def test_degenerate_columns_excluded_and_undefined_fold_not_dropped():
    x = np.random.default_rng(5).normal(size=(80, 2))
    result = effective_trials(np.column_stack([x, np.ones(80), np.full(80, np.nan)]), ["a", "b", "constant", "missing"])
    assert set(result["exclusions"]) == {"constant", "missing"}
    assert result["usable_candidate_count"] == 2
    assert effective_trials(x[:, :1], ["a"])["status"] == "NOT_COMPUTABLE"
    x[:40, 0] = 1
    pbo = cscv_pbo(x, ["a", "b"], folds=2, minimum_block_size=10, metric="SHARPE")
    assert pbo["probability"] is None and "undefined fold" in pbo["reason"]


def setup_campaign(root, count=3, *, policy_changes=None, parent=None, planner=None, registered_policy=True):
    source = EventReplaySource.synthetic(events())
    variants = [replace(variant(), max_history=64 + j + (10 if parent else 0), search_variant_id="") for j in range(count)]
    space, registration = search_registration(variants, source, parent=parent,
        prior=tuple(i.inspection_id for i in planner.contamination.records()) if planner else (),
        reason="continued after screen" if parent else None)
    snapshot = next(iter(registration["plans"].values())).dataset_snapshot_id
    policy = SelectionRobustnessPolicy(selection_metric="SHARPE", max_lag=5, folds=8, minimum_block_size=10,
        comparability=dict(objective="SHARPE", horizon_seconds=.001, frequency_seconds=.001,
            return_unit="SIMPLE_RETURN", cost_basis="NET", instruments=["BINANCE:BTCUSDT"],
            period_start=at(100), period_end=at(340), dataset_snapshot_ids=[snapshot],
            return_authority="REGISTERED_SYNTHETIC_FIXTURE", semantic_level="SYNTHETIC_RETURN",
            risk_free_per_period=0, annualization="NONE", ddof=1, missingness="STRICT_COMPLETE"))
    if policy_changes:
        policy = replace(policy, **policy_changes, policy_id="")
    if registered_policy:
        plans = {pid: replace(p, stability_spec={"selection_robustness": policy.to_record()}, execution_plan_id="") for pid, p in registration["plans"].items()}
        registration = {k: ({plans[pid].execution_plan_id: plans[pid] if k == "plans" else value for pid, value in values.items()}
                           if k != "sources" else values) for k, values in registration.items()}
        space = replace(space, campaign=replace(space.campaign, study_execution_plan_ids=tuple(registration["plans"]), campaign_id=""),
            variants={pid: v.choices() for pid, v in registration["variants"].items()}, search_space_id="")
    planner = planner or SearchPlanner(root / "g", trial_ledger=TrialLedger(root / "trials"), contamination_ledger=ContaminationLedger(root / "inspections.jsonl"))
    registry = FactorRegistry(root / "registry", Path(backtest.__file__).parent)
    for v in variants:
        register_bindings(registry, v.bindings)
    planner.register(space, **registration)
    executor = SearchExecutor(planner, registry, code_identity=CODE, environment_identity=ENV)
    return planner, space, registration, executor, source, policy


def matrix_for(scope, policy, values, *, trial_ids=None):
    attempts = [a for a in scope.payload["audit"]["attempts"] if trial_ids is None or a["trial_id"] in trial_ids]
    assert len(attempts) == values.shape[1]
    columns = [dict(candidate_id="candidate-" + str(j), trial_id=a["trial_id"], variant_id=a["search_variant_id"],
        execution_plan_id=a["execution_plan_id"], comparability=thaw_json(policy.comparability), source_artifact_id="") for j, a in enumerate(attempts)]
    rows = [dict(period_start=at(100+i), period_end=at(101+i), values=[float(v) if np.isfinite(v) else None for v in row],
                 signal_available_at=[at(100+i)]*len(columns), return_available_at=[at(101+i)]*len(columns),
                 missing_reasons=["MISSING_MARKET_STATE" if not np.isfinite(v) else "" for v in row]) for i, row in enumerate(values)]
    for j, column in enumerate(columns):
        column["source_artifact_id"] = return_series_id(column, rows, j)
    return CandidateReturnMatrix(selection_scope_id=scope.selection_scope_id, columns=tuple(columns), rows=tuple(rows), as_of=AUDIT)


@pytest.fixture(scope="module")
def governed(tmp_path_factory):
    root = tmp_path_factory.mktemp("selection")
    p, space, reg, executor, source, policy = setup_campaign(root)
    for pid in reg["plans"]:
        assert executor.execute(space.search_space_id, pid, source=source, audit_time=AUDIT)["status"] == "COMPLETED"
    scope = build_selection_scope(p, space.search_space_id)
    x = np.random.default_rng(31).normal(0, .01, (240, 3))
    x[:, 0] += .008
    matrix = matrix_for(scope, policy, x)
    return p, space, policy, scope, matrix


def test_native_evidence_artifacts_validation_and_report(governed, tmp_path):
    p, space, policy, scope, matrix = governed
    bundle = tmp_path / "bundle"
    evidence = write_selection_artifacts(bundle, planner=p, search_space_id=space.search_space_id,
        matrix=matrix, policy=policy, selected_candidate_id="candidate-0")
    assert verify_selection_artifacts(bundle, planner=p) == evidence
    assert evidence.payload["applicability"]["scope_status"] == "COMPLETE"
    assert evidence.payload["dsr"]["status"] == evidence.payload["pbo"]["status"] == "MEASURED"
    assert evidence.payload["applicability"]["raw_trial_history_count"] == 3
    ledger = ValidationStandard().new_ledger()
    ledger.consume_selection_artifacts(bundle, planner=p)
    assert ledger.as_dict()["dsr"]["status"] == "PASS"
    assert ledger.as_dict()["dsr"]["machine_status"] == "MEASURED"
    copied = ledger.as_dict()
    copied["dsr"]["result"]["probability"] = .123
    assert ledger.as_dict()["dsr"]["result"]["probability"] != .123
    json.dumps(ledger.as_dict(), allow_nan=False)
    assert ledger.verdict("SHADOW_ELIGIBLE") == "INVALID"  # No other correctness evidence.
    with pytest.raises(ValueError, match="overridden"):
        ledger.record("dsr", "PASS", detail="trust me")
    from backtest.discovery.research.information_diagnostics_report import InformationDiagnosticsReport
    report = InformationDiagnosticsReport.build(candidate_identity="candidate-0", dataset_snapshot_ids=policy.comparability["dataset_snapshot_ids"], selection_robustness_evidence=evidence)
    assert "## Selection robustness" in report.markdown and evidence.evidence_id in report.source_evidence_ids
    json.dumps(evidence.to_record(), allow_nan=False)


@pytest.mark.parametrize("change", ["missing", "incomparable", "omit", "wrong_policy"])
def test_scope_partial_instead_of_hidden_multiplicity(governed, change):
    _, _, policy, scope, matrix = governed
    rows, cols = thaw_json(matrix.rows), thaw_json(matrix.columns)
    if change == "missing":
        rows[0]["values"][1] = None
        rows[0]["missing_reasons"][1] = "NO_PUBLICATION"
    elif change == "incomparable":
        cols[1]["comparability"]["cost_basis"] = "GROSS"
    elif change == "omit":
        cols.pop()
        for row in rows:
            for key in ("values", "missing_reasons", "signal_available_at", "return_available_at"):
                row[key].pop()
    else:
        policy = replace(policy, max_lag=6, policy_id="")
    for j, col in enumerate(cols):
        col["source_artifact_id"] = return_series_id(col, rows, j)
    matrix = replace(matrix, rows=rows, columns=cols, matrix_id="")
    evidence = evaluate_selection_robustness(scope, matrix, policy, selected_candidate_id="candidate-0")
    assert evidence.payload["applicability"]["scope_status"] == "PARTIAL_SELECTION_SCOPE"
    assert evidence.payload["dsr"]["probability"] is evidence.payload["pbo"]["probability"] is None


@pytest.mark.parametrize("change", ["future_signal", "future_return", "duplicate_time", "nan", "missing_reason", "source", "duplicate_trial"])
def test_matrix_rejects_invalid_authority_and_causality(governed, change):
    matrix = governed[-1]
    rows, cols = thaw_json(matrix.rows), thaw_json(matrix.columns)
    if change == "future_signal": rows[0]["signal_available_at"][0] = at(102)
    elif change == "future_return": rows[0]["return_available_at"][0] = "2099-01-01T00:00:00Z"
    elif change == "duplicate_time": rows[1]["period_start"] = rows[0]["period_start"]
    elif change == "nan": rows[0]["values"][0] = float("nan")
    elif change == "missing_reason": rows[0]["values"][0] = None
    elif change == "source": cols[0]["source_artifact_id"] = "untracked-dataframe"
    else: cols[1]["trial_id"] = cols[0]["trial_id"]
    with pytest.raises((DiscoveryValidationError, ValueError)):
        replace(matrix, rows=rows, columns=cols, matrix_id="")


def test_screen_sweep_failed_aborted_unexecuted_history(tmp_path):
    p, screen, reg, executor, source, policy = setup_campaign(tmp_path, count=3)
    pids = list(reg["plans"])
    completed = executor.execute(screen.search_space_id, pids[0], source=source, audit_time=AUDIT)
    def fail():
        raise OSError("technical failure before return production")
    aborted = executor.execute(screen.search_space_id, pids[1], source=EventReplaySource(fail, source.provenance, True), audit_time=AUDIT)
    assert aborted["status"] == "ABORTED"
    _, sweep, reg2, executor2, source2, _ = setup_campaign(tmp_path, count=2, parent=screen.search_space_id, planner=p)
    for pid in reg2["plans"]:
        executor2.execute(sweep.search_space_id, pid, source=source2, audit_time=AUDIT)
    scope = build_selection_scope(p, sweep.search_space_id)
    assert scope.payload["registered_variant_count"] == 5
    assert scope.payload["raw_trial_history_count"] == 4
    assert scope.payload["audit"]["counts"]["unexecuted"] == 1
    assert len(scope.payload["audit"]["contamination"]) >= 3
    sweep_trials = [a["trial_id"] for a in scope.payload["audit"]["attempts"] if a["search_space_id"] == sweep.search_space_id]
    matrix = matrix_for(scope, policy, np.random.default_rng(0).normal(size=(240, 2)), trial_ids=sweep_trials)
    evidence = evaluate_selection_robustness(scope, matrix, policy, selected_candidate_id="candidate-0")
    assert evidence.payload["applicability"]["scope_status"] == "PARTIAL_SELECTION_SCOPE"
    assert completed["trial_id"] in evidence.payload["applicability"]["exclusions"]
    assert aborted["trial_id"] in evidence.payload["applicability"]["exclusions"]
    assert len(p.trials.records()) == 4


def test_rehashed_fabricated_result_rejected(governed, tmp_path):
    from backtest.alpha.evidence.storage import hashes
    p, space, policy, _, matrix = governed
    bundle = tmp_path / "bundle"
    write_selection_artifacts(bundle, planner=p, search_space_id=space.search_space_id,
        matrix=matrix, policy=policy, selected_candidate_id="candidate-0")
    path = bundle / "robustness/dsr.json"
    result = json.loads(path.read_bytes())
    result["probability"] = .123
    path.write_bytes(canonical_json_bytes(result))
    manifest = json.loads((bundle / "manifest.json").read_bytes())
    manifest["files"] = hashes(bundle, manifest["files"])
    (bundle / "manifest.json").write_bytes(canonical_json_bytes(manifest))
    with pytest.raises(DiscoveryValidationError, match="statistic mismatch"):
        verify_selection_artifacts(bundle, planner=p)


def test_orthogonal_trial_participation_ratio_and_ess_ceiling():
    x = np.array([[1, 1, 1], [-1, 1, -1], [1, -1, -1], [-1, -1, 1]] * 20)
    result = effective_trials(x, ["a", "b", "c"])
    assert result["effective_trial_count"] == pytest.approx(3)
    for lag in (0, 1, 8):
        assert effective_sample_size(x[:, 0], max_lag=lag)["effective_sample_count"] <= len(x)


def test_overlapping_horizons_are_not_pbo(governed):
    _, _, policy, scope, matrix = governed
    c = {**thaw_json(policy.comparability), "horizon_seconds": .002, "period_end": at(341)}
    policy = replace(policy, comparability=c, policy_id="")
    payload = thaw_json(scope.payload)
    # Pure engine test: matching frozen policy, otherwise the partial-scope guard
    # would mask the independently required overlap rejection.
    for plan in payload["plans"].values():
        plan["stability_spec"]["selection_robustness"] = policy.to_record()
    scope = replace(scope, payload=payload, selection_scope_id="")
    rows, cols = thaw_json(matrix.rows), thaw_json(matrix.columns)
    for i, row in enumerate(rows):
        row["period_end"] = at(102+i)
        row["return_available_at"] = [at(102+i)] * len(cols)
    for j, col in enumerate(cols):
        col["comparability"] = c
        col["source_artifact_id"] = return_series_id(col, rows, j)
    matrix = replace(matrix, selection_scope_id=scope.selection_scope_id, rows=rows, columns=cols, matrix_id="")
    result = evaluate_selection_robustness(scope, matrix, policy, selected_candidate_id="candidate-0")
    assert result.payload["pbo"]["status"] == "NOT_APPLICABLE"
    assert "overlapping" in result.payload["pbo"]["reason"]
    assert result.payload["pbo"]["probability"] is None


def test_registered_non_sharpe_objective_does_not_silently_switch(governed):
    _, _, policy, scope, matrix = governed
    c = {**thaw_json(policy.comparability), "objective": "MEAN_RETURN"}
    policy = replace(policy, selection_metric="MEAN_RETURN", comparability=c, policy_id="")
    payload = thaw_json(scope.payload)
    for plan in payload["plans"].values():
        plan["stability_spec"]["selection_robustness"] = policy.to_record()
    scope = replace(scope, payload=payload, selection_scope_id="")
    cols = thaw_json(matrix.columns)
    for j, col in enumerate(cols):
        col["comparability"] = c
        col["source_artifact_id"] = return_series_id(col, matrix.rows, j)
    matrix = replace(matrix, selection_scope_id=scope.selection_scope_id, columns=cols, matrix_id="")
    result = evaluate_selection_robustness(scope, matrix, policy, selected_candidate_id="candidate-0")
    assert result.payload["pbo"]["selection_metric"] == "MEAN_RETURN"
    assert result.payload["pbo"]["status"] == "MEASURED"
    assert result.payload["dsr"]["status"] == "NOT_APPLICABLE"


def test_m7_machine_partial_scope_cannot_be_upgraded_by_declared_support(tmp_path):
    from backtest.alpha.evidence.example import fixture, seal, audit_at
    from backtest.alpha.evidence.selection_robustness import write_selection_evidence
    from backtest.alpha.evidence import EvidenceResolver, EvidenceArtifactIndex
    from backtest.alpha.evidence.storage import hashes
    from backtest.alpha.architecture import EvidenceLink
    c = fixture(tmp_path / "m7", post_result=True)
    seal(c, [])
    p, graph = c["planner"], c["graph"]
    scope = build_selection_scope(p, graph.search_space.search_space_id)
    tids = [a["trial_id"] for a in scope.payload["audit"]["attempts"] if a["status"] == "COMPLETED"]
    # M7's legacy example has no preregistered return/lag plan: intentionally N/A.
    policy = SelectionRobustnessPolicy(selection_metric="SHARPE", max_lag=2, folds=6, minimum_block_size=10,
        comparability=dict(objective="SHARPE", horizon_seconds=.001, frequency_seconds=.001,
            return_unit="SIMPLE_RETURN", cost_basis="NET", instruments=["BINANCE:BTCUSDT"],
            period_start=at(100), period_end=at(310), dataset_snapshot_ids=[graph.scope.snapshot.dataset_snapshot_id],
            return_authority="REGISTERED_SYNTHETIC_FIXTURE", semantic_level="SYNTHETIC_RETURN",
            risk_free_per_period=0, annualization="NONE", ddof=1, missingness="STRICT_COMPLETE"))
    matrix = matrix_for(scope, policy, np.random.default_rng(1).normal(size=(210, len(tids))), trial_ids=tids)
    matrix = replace(matrix, as_of=audit_at(6), matrix_id="")
    bundle = c["root"] / "selection-statistics"
    write_selection_artifacts(bundle, planner=p, search_space_id=graph.search_space.search_space_id,
        matrix=matrix, policy=policy, selected_candidate_id="candidate-0")
    wrapper = "selection-wrapper.json"
    manifest = write_selection_evidence(c["root"], wrapper, bundle_root=bundle, planner=p, graph=graph, selection=c["selection"])
    entries = thaw_json(c["index"].entries)
    entries[manifest["artifact_id"]] = dict(root="evidence", manifest=wrapper, sha256=hashes(c["root"], [wrapper])[wrapper], family="SELECTION_ROBUSTNESS")
    original = next(l for l in c["evidence"].links if l.requirement.evidence_type == "MULTIPLICITY_ACCOUNTING")
    link = replace(original, artifact_id=manifest["artifact_id"], manifest_sha256=entries[manifest["artifact_id"]]["sha256"],
                   assessment="SUPPORTED", evidence_link_id="")
    evidence_graph = replace(c["evidence"], links=tuple(link if l == original else l for l in c["evidence"].links), evidence_graph_id="")
    run = EvidenceResolver(EvidenceArtifactIndex(entries=entries), {"evidence": c["root"]}).resolve(graph, c["policy"], evidence_graph,
        c["selection"], search_artifact_id=c["search_artifact_id"])
    row = next(r["payload"] for r in run.resolved.payload["links"] if r["payload"]["link_id"] == link.evidence_link_id)
    assert row["authentication_status"] == "VERIFIED", row["reason"]
    assert row["declared_assessment"] == "SUPPORTED" and row["resolved_assessment"] == "UNSUPPORTED"
    assert run.decision.payload["stage"] == "EVIDENCE_INCOMPLETE"
    assert run.candidate.payload["contamination_class"] == "DESIGN_CONTAMINATED"
