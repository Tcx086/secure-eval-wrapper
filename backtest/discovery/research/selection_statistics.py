"""Bounded, per-period selection statistics. See SELECTION_ROBUSTNESS_V1.md."""
from itertools import combinations
from math import comb, exp, isfinite, log, sqrt
from statistics import NormalDist

import numpy as np

from .diagnostics_common import average_ranks

MAX_CANDIDATES = 256
MAX_ROWS = 100_000
MAX_CELLS = 1_000_000
MAX_FOLDS = 12
MAX_COMBINATIONS = 924
MAX_LAG = 100


def unavailable(reason, *, status="NOT_COMPUTABLE", **inputs):
    return dict(status=status, reason=reason, **inputs)


def return_moments(values):
    """Sample sd (ddof=1); standardized central moments (Pearson kurtosis)."""
    x = np.asarray(values, dtype=float)
    raw = int(x.size)
    base = dict(raw_sample_count=raw, method_version="RETURN_MOMENTS_V1",
                ddof=1, kurtosis_convention="PEARSON", annualization="NONE")
    if x.ndim != 1 or raw > MAX_ROWS:
        return unavailable("return series shape/capacity", **base)
    base["missing_count"] = int(np.isnan(x).sum())
    if not np.isfinite(x).all():
        return unavailable("STRICT_COMPLETE: missing/nonfinite returns are not zero", **base)
    if raw < 4:
        return unavailable("at least four observations required", **base)
    # Scaling avoids overflow in the central third/fourth moments.
    scale = float(np.max(np.abs(x)))
    if scale == 0:
        return unavailable("zero variance", **base)
    y = x / scale
    centered = y - y.mean()
    sd = float(y.std(ddof=1))
    if sd <= np.finfo(float).eps * max(1.0, abs(float(y.mean()))):
        return unavailable("zero/numerically degenerate variance", **base)
    z = centered / sqrt(float(np.mean(centered ** 2)))
    result = dict(mean=float(y.mean()) * scale, standard_deviation=sd * scale,
                  sharpe=float(y.mean()) / sd, skew=float(np.mean(z ** 3)),
                  kurtosis=float(np.mean(z ** 4)))
    if not all(isfinite(v) for v in result.values()):
        return unavailable("nonfinite moments", **base)
    return dict(status="MEASURED", reason=None, **base, **result)


def effective_sample_size(values, *, max_lag):
    """Fixed-lag, Bartlett-weighted positive ACF inflation; never increase N."""
    moments = return_moments(values)
    base = dict(raw_sample_count=moments["raw_sample_count"], effective_sample_count=None,
                max_lag=max_lag, method_version="POSITIVE_BARTLETT_ACF_ESS_V1",
                missing_count=moments.get("missing_count"))
    if type(max_lag) is not int or not 0 <= max_lag <= MAX_LAG:
        return unavailable("invalid frozen lag policy", **base)
    if moments["status"] != "MEASURED":
        return unavailable(moments["reason"], **base)
    n = len(values)
    if n < max(4, 2 * max_lag + 2):
        return unavailable("insufficient observations for frozen lag policy", **base)
    x = np.asarray(values, dtype=float)
    x = x / np.max(np.abs(x))
    x -= x.mean()
    denominator = float(x @ x)
    correlations = [float(x[:-k] @ x[k:]) / denominator for k in range(1, max_lag + 1)]
    inflation = 1 + 2 * sum((1 - k / (max_lag + 1)) * max(0.0, rho)
                            for k, rho in enumerate(correlations, 1))
    base["effective_sample_count"] = min(float(n), n / inflation)
    return dict(status="MEASURED", reason=None, **base, autocorrelations=correlations,
                variance_inflation=inflation)


def probabilistic_sharpe_ratio(moments, effective_n, *, benchmark=0.0):
    base = dict(probability=None, benchmark_sharpe=benchmark, effective_sample_count=effective_n,
                method_version="NONNORMAL_PSR_V1", annualization="NONE")
    if moments["status"] != "MEASURED":
        return unavailable(moments["reason"], **base)
    if effective_n is None or not isfinite(effective_n) or not 1 < effective_n <= moments["raw_sample_count"] or not isfinite(benchmark):
        return unavailable("invalid sample count or benchmark", **base)
    sr, skew, kurt = (moments[k] for k in ("sharpe", "skew", "kurtosis"))
    variance = 1 - skew * sr + (kurt - 1) * sr * sr / 4
    if not isfinite(variance) or variance <= 0:
        return unavailable("nonpositive Sharpe uncertainty", **base)
    z = (sr - benchmark) * sqrt((effective_n - 1) / variance)
    if not isfinite(z):
        return unavailable("nonfinite standardized Sharpe", **base)
    base["probability"] = NormalDist().cdf(z)
    return dict(status="MEASURED", reason=None, **base, selected_sharpe=sr,
                skew=skew, kurtosis=kurt, standard_error=sqrt(variance / (effective_n - 1)))


def effective_trials(matrix, candidate_ids):
    x = np.asarray(matrix, dtype=float)
    base = dict(method_version="TRIAL_CORRELATION_PARTICIPATION_V1", effective_trial_count=None,
                raw_candidate_count=len(candidate_ids), usable_candidate_ids=[], exclusions={})
    if x.ndim != 2 or x.shape[1] != len(candidate_ids) or len(set(candidate_ids)) != len(candidate_ids):
        return unavailable("invalid matrix shape/candidate identity", **base)
    if x.shape[0] > MAX_ROWS or x.shape[1] > MAX_CANDIDATES or x.size > MAX_CELLS:
        return unavailable("matrix capacity exceeded", **base)
    keep = []
    for j, cid in enumerate(candidate_ids):
        stat = return_moments(x[:, j])
        if stat["status"] == "MEASURED":
            keep.append(j)
            base["usable_candidate_ids"].append(cid)
        else:
            base["exclusions"][cid] = stat["reason"]
    base["usable_candidate_count"] = len(keep)
    if len(keep) < 2:
        return unavailable("fewer than two usable candidates", **base)
    y = x[:, keep] / np.max(np.abs(x[:, keep]), axis=0)
    corr = np.corrcoef(y, rowvar=False)
    if not np.isfinite(corr).all():
        return unavailable("nonfinite correlation matrix", **base)
    try:
        eig = np.linalg.eigvalsh((corr + corr.T) / 2)
    except np.linalg.LinAlgError:
        return unavailable("correlation eigensolver failed", **base)
    if eig.min() < -1e-8:
        return unavailable("correlation matrix not positive semidefinite", **base)
    eig = np.maximum(eig, 0)
    base["effective_trial_count"] = float(np.clip(eig.sum() ** 2 / (eig @ eig), 1, len(keep)))
    return dict(status="MEASURED", reason=None, **base, eigenvalues=eig.tolist())


def expected_maximum_sharpe(sharpes, effective_trial_count):
    base = dict(method_version="EXPECTED_MAX_NORMAL_BLP_V1", benchmark_sharpe=None,
                effective_trial_count=effective_trial_count, null_mean=0.0,
                null_convention="ZERO_MEAN_TRIAL_SHARPE", annualization="NONE")
    x = np.asarray(sharpes, dtype=float)
    n = effective_trial_count
    if x.ndim != 1 or len(x) < 2 or not np.isfinite(x).all() or n is None or not isfinite(n) or not 1 <= n <= len(x):
        return unavailable("invalid trial Sharpe inputs", **base)
    dispersion = float(x.std(ddof=1))
    base.update(trial_sharpe_mean=float(x.mean()), trial_sharpe_dispersion=dispersion, dispersion_ddof=1)
    if not isfinite(dispersion):
        return unavailable("nonfinite trial dispersion", **base)
    gamma = 0.5772156649015329
    # ponytail: the extreme-value approximation is unstable below two trials;
    # linear interpolation from the exact N=1 null is explicit, not a new fit.
    def approximation(count):
        return (1 - gamma) * NormalDist().inv_cdf(1 - 1 / count) + gamma * NormalDist().inv_cdf(1 - 1 / (count * exp(1)))
    factor = (n - 1) * approximation(2) if n < 2 else approximation(n)
    base["benchmark_sharpe"] = dispersion * factor
    return dict(status="MEASURED", reason=None, small_n_policy="LINEAR_1_TO_2", **base)


def cscv_pbo(matrix, candidate_ids, *, folds, minimum_block_size, metric):
    """Caller enforces registered chronology/availability/non-overlap metadata."""
    x = np.asarray(matrix, dtype=float)
    base = dict(probability=None, method_version="CHRONOLOGICAL_CSCV_V1", fold_count=folds,
                combination_count=0, selection_metric=metric, candidate_universe=list(candidate_ids),
                logits=[], oos_percentiles=[], is_winners=[], minimum_block_size=minimum_block_size,
                tie_policy="AVERAGE_RANK_AND_AVERAGE_OVER_ALL_IS_WINNERS", median_boundary="STRICTLY_BELOW_0.5")
    if metric not in {"SHARPE", "MEAN_RETURN", "NET_RETURN"}:
        return unavailable("unsupported registered objective", status="NOT_APPLICABLE", **base)
    if type(folds) is not int or folds < 2 or folds % 2 or folds > MAX_FOLDS or comb(folds, folds // 2) > MAX_COMBINATIONS:
        return unavailable("invalid/excessive symmetric fold count", status="NOT_APPLICABLE", **base)
    if type(minimum_block_size) is not int or minimum_block_size < 2:
        return unavailable("minimum block size must be at least two", **base)
    if x.ndim != 2 or x.shape[1] != len(candidate_ids) or len(set(candidate_ids)) != len(candidate_ids):
        return unavailable("invalid matrix identity/shape", **base)
    if x.shape[1] < 2 or x.shape[0] < folds * minimum_block_size:
        return unavailable("insufficient candidates/chronological blocks", status="NOT_APPLICABLE", **base)
    if x.shape[1] > MAX_CANDIDATES or x.shape[0] > MAX_ROWS or x.size > MAX_CELLS:
        return unavailable("CSCV matrix capacity exceeded", status="NOT_APPLICABLE", **base)
    if not np.isfinite(x).all():
        return unavailable("STRICT_COMPLETE: missing/nonfinite matrix", **base)
    blocks = np.array_split(np.arange(len(x)), folds)
    base["blocks"] = [[int(b[0]), int(b[-1]) + 1] for b in blocks]
    losses = []
    def score(rows):
        data = x[rows]
        if metric == "SHARPE":
            stats = [return_moments(data[:, j]) for j in range(x.shape[1])]
            return None if any(s["status"] != "MEASURED" for s in stats) else np.array([s["sharpe"] for s in stats])
        return data.mean(axis=0) if metric == "MEAN_RETURN" else data.sum(axis=0)
    for inside in combinations(range(folds), folds // 2):
        ins = score(np.concatenate([blocks[i] for i in inside]))
        out = score(np.concatenate([blocks[i] for i in range(folds) if i not in inside]))
        if ins is None or out is None or not np.isfinite(ins).all() or not np.isfinite(out).all():
            return unavailable("undefined fold metric; no combinations silently dropped", **base)
        winners = np.flatnonzero(ins == ins.max())
        ranks = average_ranks(out)
        percentiles = [float(ranks[j]) / (len(out) + 1) for j in winners]
        base["is_winners"].append([candidate_ids[j] for j in winners])
        base["oos_percentiles"].append(percentiles)
        base["logits"].append([log(p / (1 - p)) for p in percentiles])
        losses.append(sum(p < .5 for p in percentiles) / len(percentiles))
    base.update(probability=float(np.mean(losses)), combination_count=len(losses), fold_overfit_fractions=losses)
    return dict(status="MEASURED", reason=None, **base)
