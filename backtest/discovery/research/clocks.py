from __future__ import annotations

from datetime import datetime
from typing import Iterable

from backtest.discovery.data.models import ObservationEnvelope
from backtest.discovery.validation import DiscoveryValidationError, utc_datetime

from .assumptions import ResearchClock


def clock_time(observation: ObservationEnvelope, clock: ResearchClock | str) -> datetime:
    selected = ResearchClock(clock)
    if selected is ResearchClock.AVAILABLE_TIME:
        return utc_datetime(observation.available_time, field="available_time")
    if selected is ResearchClock.RECEIVED_TIME:
        if observation.received_time is None:
            raise DiscoveryValidationError("RECEIVED_TIME research requires received_time")
        return utc_datetime(observation.received_time, field="received_time")
    return utc_datetime(observation.exchange_event_time, field="exchange_event_time")


def causally_available(observation: ObservationEnvelope, evaluation_time: str | datetime) -> bool:
    """Availability is the mandatory gate even when another descriptive clock is selected."""

    return utc_datetime(observation.available_time, field="available_time") <= utc_datetime(
        evaluation_time, field="evaluation_time"
    )


def assert_feature_causality(
    observations: Iterable[ObservationEnvelope], evaluation_time: str | datetime
) -> None:
    future = [value.observation_id for value in observations if not causally_available(value, evaluation_time)]
    if future:
        raise DiscoveryValidationError(
            f"feature input is not causally available at evaluation_time: {future[0]}"
        )


def assert_regime_causality(regime_available_time: str | datetime, evaluation_time: str | datetime) -> None:
    if utc_datetime(regime_available_time, field="regime.available_time") > utc_datetime(
        evaluation_time, field="evaluation_time"
    ):
        raise DiscoveryValidationError("regime label was not available at evaluation_time")
