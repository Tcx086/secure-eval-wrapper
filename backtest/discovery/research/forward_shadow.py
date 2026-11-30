from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Sequence

import numpy as np
import pandas as pd

from backtest.discovery.data.models import ObservationEnvelope, TradePayload, Venue
from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError, utc_datetime, utc_text

from .bootstrap import BootstrapMethod, bootstrap_ci
from .overlap import overlap_diagnostics


LIVE_FEATURE_IMPLEMENTATION = (
    "CANDIDATE_ACTIVITY_VOL_V1::TRADE_INTENSITY_5M::"
    "LIVE_FULL_FEED_NATIVE_COUNT_PER_300_SECONDS::V2"
)
HISTORICAL_FEATURE_IMPLEMENTATION = (
    "CANDIDATE_ACTIVITY_VOL_V1::TRADE_INTENSITY_5M::"
    "SYSTEMATIC_1_IN_32_SAMPLED_COUNT_SCALED_PER_300_SECONDS::V1"
)
OUTCOME_IMPLEMENTATION = "FORWARD_ABSOLUTE_LOG_RETURN::HORIZON_SEPARATED::V2"
HORIZONS_SECONDS = (300, 900)
DEFAULT_BOOTSTRAP_ITERATIONS = 2_000
DEFAULT_RANDOM_SEED = 20260814
DEFAULT_BLOCK_LENGTH_MINUTES = 60


@dataclass(frozen=True)
class TradeIntensityFeaturePoint:
    bucket_start: str
    bucket_end: str
    feature_evaluation_time: str
    feature_available_time: str
    native_trade_count: int
    trade_intensity_per_second: float
    close_price: float
    contributing_observation_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        start = utc_datetime(self.bucket_start, field="bucket_start")
        end = utc_datetime(self.bucket_end, field="bucket_end")
        evaluation = utc_datetime(
            self.feature_evaluation_time, field="feature_evaluation_time"
        )
        available = utc_datetime(self.feature_available_time, field="feature_available_time")
        if end - start != timedelta(minutes=5):
            raise DiscoveryValidationError("trade-intensity feature requires five complete minutes")
        if available > evaluation:
            raise DiscoveryValidationError(
                "feature_available_time must not exceed feature_evaluation_time"
            )
        if evaluation < end:
            raise DiscoveryValidationError("completed aggregate cannot be evaluated before bucket_end")
        if self.native_trade_count < 0 or self.trade_intensity_per_second < 0:
            raise DiscoveryValidationError("trade intensity counts must be non-negative")
        if not math.isfinite(self.close_price) or self.close_price <= 0:
            raise DiscoveryValidationError("feature close price must be positive and finite")

    def to_record(self) -> dict[str, Any]:
        return {
            "bucket_start": self.bucket_start,
            "bucket_end": self.bucket_end,
            "feature_evaluation_time": self.feature_evaluation_time,
            "feature_available_time": self.feature_available_time,
            "native_trade_count": self.native_trade_count,
            "trade_intensity_per_second": self.trade_intensity_per_second,
            "close_price": self.close_price,
            "contributing_observation_ids": list(self.contributing_observation_ids),
        }


def live_full_feed_intensity(native_trade_count: int) -> float:
    if type(native_trade_count) is not int or native_trade_count < 0:
        raise DiscoveryValidationError("native trade count must be a non-negative integer")
    return native_trade_count / 300.0


def historical_systematic_sampled_intensity(
    sampled_trade_count: int, *, sampling_modulus: int = 32
) -> float:
    if type(sampled_trade_count) is not int or sampled_trade_count < 0:
        raise DiscoveryValidationError("sampled trade count must be a non-negative integer")
    if type(sampling_modulus) is not int or sampling_modulus <= 0:
        raise DiscoveryValidationError("sampling modulus must be a positive integer")
    return sampled_trade_count * sampling_modulus / 300.0


def build_trade_intensity_features(
    observations: Sequence[ObservationEnvelope], *, cutoff_time: str
) -> tuple[TradeIntensityFeaturePoint, ...]:
    cutoff = utc_datetime(cutoff_time, field="cutoff_time")
    rows = sorted(
        (
            value
            for value in observations
            if value.venue is Venue.OKX
            and value.symbol.replace("/", "").replace("-", "") == "BTCUSDT"
            and isinstance(value.payload, TradePayload)
            and utc_datetime(value.available_time, field="available_time") <= cutoff
        ),
        key=lambda value: (value.available_time, value.observation_id),
    )
    if not rows:
        return ()

    minute_rows: dict[int, list[ObservationEnvelope]] = {}
    for observation in rows:
        at = int(utc_datetime(observation.available_time, field="available_time").timestamp())
        minute_rows.setdefault(at // 60 * 60, []).append(observation)
    first_minute = min(minute_rows)
    final_complete_minute = int(cutoff.timestamp()) // 60 * 60 - 60
    if final_complete_minute < first_minute:
        return ()

    minute_state: dict[int, dict[str, Any]] = {}
    last_price: float | None = None
    last_price_available: str | None = None
    last_price_observation_id: str | None = None
    for minute in range(first_minute, final_complete_minute + 1, 60):
        values = minute_rows.get(minute, [])
        if values:
            final = values[-1]
            last_price = final.payload.price
            last_price_available = final.available_time
            last_price_observation_id = final.observation_id
        minute_state[minute] = {
            "count": len(values),
            "observation_ids": tuple(value.observation_id for value in values),
            "available_times": tuple(value.available_time for value in values),
            "close_price": last_price,
            "close_available_time": last_price_available,
            "close_observation_id": last_price_observation_id,
        }

    output: list[TradeIntensityFeaturePoint] = []
    for minute in range(first_minute + 4 * 60, final_complete_minute + 1, 60):
        window = [minute_state[value] for value in range(minute - 4 * 60, minute + 1, 60)]
        close_price = window[-1]["close_price"]
        close_available = window[-1]["close_available_time"]
        if close_price is None or close_available is None:
            continue
        bucket_end = utc_datetime(
            pd.Timestamp(minute + 60, unit="s", tz="UTC").isoformat(), field="bucket_end"
        )
        available_times = [
            value
            for state in window
            for value in state["available_times"]
        ] + [close_available]
        maximum_available = max(
            utc_datetime(value, field="contributing.available_time") for value in available_times
        )
        if maximum_available > bucket_end:
            raise DiscoveryValidationError(
                "contributing observation is unavailable at feature evaluation time"
            )
        observation_ids = tuple(
            dict.fromkeys(
                [
                    value
                    for state in window
                    for value in state["observation_ids"]
                ]
                + [window[-1]["close_observation_id"]]
            )
        )
        native_count = sum(int(state["count"]) for state in window)
        output.append(
            TradeIntensityFeaturePoint(
                bucket_start=utc_text(
                    bucket_end - timedelta(minutes=5), field="bucket_start"
                ),
                bucket_end=utc_text(bucket_end, field="bucket_end"),
                feature_evaluation_time=utc_text(bucket_end, field="feature_evaluation_time"),
                feature_available_time=utc_text(
                    maximum_available, field="feature_available_time"
                ),
                native_trade_count=native_count,
                trade_intensity_per_second=live_full_feed_intensity(native_count),
                close_price=float(close_price),
                contributing_observation_ids=observation_ids,
            )
        )
    return tuple(output)


def measure_forward_shadow(
    observations: Sequence[ObservationEnvelope],
    *,
    snapshot_ids: Sequence[str],
    cutoff_time: str,
    prior_processed_watermark: str | None,
    minimum_samples: int,
    bootstrap_iterations: int = DEFAULT_BOOTSTRAP_ITERATIONS,
) -> dict[str, Any]:
    cutoff = utc_datetime(cutoff_time, field="cutoff_time")
    prior = (
        None
        if prior_processed_watermark is None
        else utc_datetime(prior_processed_watermark, field="prior_processed_watermark")
    )
    features = build_trade_intensity_features(observations, cutoff_time=cutoff_time)
    by_evaluation = {
        utc_datetime(value.feature_evaluation_time, field="feature_evaluation_time"): value
        for value in features
    }
    max_horizon = max(HORIZONS_SECONDS)
    mature_features = [
        value
        for value in features
        if utc_datetime(value.feature_evaluation_time, field="feature_evaluation_time")
        + timedelta(seconds=max_horizon)
        <= cutoff
        and (
            prior is None
            or utc_datetime(value.feature_evaluation_time, field="feature_evaluation_time") > prior
        )
    ]
    horizon_evidence: list[dict[str, Any]] = []
    substantive = True
    for ordinal, horizon in enumerate(HORIZONS_SECONDS):
        pairs: list[tuple[TradeIntensityFeaturePoint, float]] = []
        for feature in mature_features:
            target_time = utc_datetime(
                feature.feature_evaluation_time, field="feature_evaluation_time"
            ) + timedelta(seconds=horizon)
            future = by_evaluation.get(target_time)
            if future is None:
                continue
            pairs.append(
                (
                    feature,
                    abs(math.log(future.close_price / feature.close_price)),
                )
            )
        effect = spearman_rank_correlation(
            [value.trade_intensity_per_second for value, _ in pairs],
            [outcome for _, outcome in pairs],
        )
        uncertainty = _block_bootstrap_uncertainty(
            pairs,
            effect=effect,
            iterations=bootstrap_iterations,
            random_seed=DEFAULT_RANDOM_SEED + ordinal,
        )
        overlap = overlap_diagnostics(
            [value.feature_evaluation_time for value, _ in pairs],
            horizon_seconds=horizon,
        )
        if len(pairs) < minimum_samples or effect is None:
            substantive = False
        horizon_evidence.append(
            {
                "horizon_seconds": horizon,
                "sample_count": len(pairs),
                "effect": effect,
                "effect_metric": "SPEARMAN_RANK_CORRELATION",
                "uncertainty": uncertainty,
                "overlap": overlap.to_record(),
                "target_window_provenance": "[feature_evaluation_time, feature_evaluation_time+horizon]",
            }
        )

    times = [
        utc_text(
            utc_datetime(value.feature_evaluation_time, field="feature_evaluation_time"),
            field="feature_evaluation_time",
        )
        for value in mature_features
    ]
    processed = max(times) if times else prior_processed_watermark
    measurement_state = (
        "SUBSTANTIVE_MEASUREMENT" if substantive and mature_features else "INSUFFICIENT_OUTCOME_MATURITY"
    )
    semantic = {
        "schema_version": "forward-shadow-evidence-v1",
        "candidate_id": "CANDIDATE_ACTIVITY_VOL_V1",
        "snapshot_ids": sorted(snapshot_ids),
        "cutoff_time": utc_text(cutoff, field="cutoff_time"),
        "prior_processed_watermark": prior_processed_watermark,
        "processed_watermark": processed,
        "new_evidence_range": {
            "start": min(times) if times else None,
            "end": max(times) if times else None,
        },
        "feature_implementation": LIVE_FEATURE_IMPLEMENTATION,
        "historical_feature_implementation": HISTORICAL_FEATURE_IMPLEMENTATION,
        "live_sampling_policy": "FULL_NATIVE_FEED_NO_SAMPLING_MULTIPLIER",
        "historical_sampling_policy": "SYSTEMATIC_1_IN_32_MULTIPLIER_REMAINS_HISTORICAL_ONLY",
        "outcome_implementation": OUTCOME_IMPLEMENTATION,
        "horizon_evidence": horizon_evidence,
        "pooled_cross_horizon_effect": None,
        "measurement_state": measurement_state,
        "monitor_state": (
            "MEASURED_NO_STABILITY_CLASSIFICATION"
            if measurement_state == "SUBSTANTIVE_MEASUREMENT"
            else "INSUFFICIENT_DATA"
        ),
        "incremental_processing_state": "PRIOR_PROCESSED_WATERMARK_EXCLUSIVE",
        "stale_control_state": "NOT_RUN_F1_PLUMBING_ONLY",
        "causal_alignment_state": "PASSED",
        "falsification_monitor_state": "NOT_RUN_F1_PLUMBING_ONLY",
        "calendar_survival_state": "INSUFFICIENT_DATA",
        "candidate_state_transition": "PROHIBITED_MONITOR_ONLY",
    }
    return {
        "forward_shadow_evidence_id": semantic_id("forward-shadow-evidence", semantic),
        **semantic,
    }


def spearman_rank_correlation(left: Sequence[float], right: Sequence[float]) -> float | None:
    if len(left) < 2 or len(left) != len(right):
        return None
    x = pd.Series(np.asarray(left, dtype=np.float64)).rank(method="average").to_numpy()
    y = pd.Series(np.asarray(right, dtype=np.float64)).rank(method="average").to_numpy()
    value = float(np.corrcoef(x, y)[0, 1])
    return value if math.isfinite(value) else None


def _rank_products(pairs: Sequence[tuple[TradeIntensityFeaturePoint, float]]) -> np.ndarray:
    if len(pairs) < 2:
        return np.asarray([], dtype=float)
    x = pd.Series([value.trade_intensity_per_second for value, _ in pairs]).rank(
        method="average"
    ).to_numpy(dtype=float)
    y = pd.Series([outcome for _, outcome in pairs]).rank(method="average").to_numpy(dtype=float)
    x_std = x.std(ddof=0)
    y_std = y.std(ddof=0)
    if x_std == 0 or y_std == 0:
        return np.asarray([], dtype=float)
    return ((x - x.mean()) / x_std) * ((y - y.mean()) / y_std)


def _block_bootstrap_uncertainty(
    pairs: Sequence[tuple[TradeIntensityFeaturePoint, float]],
    *,
    effect: float | None,
    iterations: int,
    random_seed: int,
) -> dict[str, Any]:
    products = _rank_products(pairs)
    if effect is None or len(products) < 2:
        return {
            "lower": None,
            "upper": None,
            "method": "BLOCK_BOOTSTRAP_RANK_PRODUCT",
            "iterations": iterations,
            "block_length": None,
            "random_seed": random_seed,
        }
    block_length = min(DEFAULT_BLOCK_LENGTH_MINUTES, len(products))
    interval = bootstrap_ci(
        products,
        method=BootstrapMethod.BLOCK_BOOTSTRAP,
        iterations=iterations,
        random_seed=random_seed,
        block_length=block_length,
    )
    return {
        "lower": interval.lower,
        "upper": interval.upper,
        "method": "BLOCK_BOOTSTRAP_RANK_PRODUCT",
        "iterations": interval.iterations,
        "block_length": interval.block_length,
        "random_seed": interval.random_seed,
    }
