"""Offline synthetic IOC conservation example; no exchange connectivity."""
from dataclasses import dataclass
from decimal import Decimal
import json

from backtest.engine.contracts import Intent
from backtest.execution.liquidity import LinearInstrumentSpec, STRICT_L2_PROFILE
from backtest.replay.contracts import EventDecision, TimerSpec
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from backtest.replay.example import at, exact, instrument
from backtest.replay.sources import EventReplaySource


@dataclass
class SyntheticOrders:
    strategy_id: str
    times: tuple[int, ...]

    def describe(self):
        return dict(strategy_id=self.strategy_id, strategy_version="1",
                    parameters={"times": self.times, "label": "SYNTHETIC_ONLY"})

    def reset(self, context):
        pass

    def on_cohort(self, cohort, market, portfolio):
        if cohort.simulation_time not in {at(t) for t in self.times}:
            return []
        return [EventDecision(self.strategy_id, "1", cohort.simulation_time, instrument("OKX"),
            Intent.ENTER_LONG, cohort.simulation_time, cohort.cohort_id, "synthetic capacity example",
            execution_profile=STRICT_L2_PROFILE, quantity="0.8")]


def example():
    # Synthetic contract metadata, not a current exchange instrument specification.
    spec = LinearInstrumentSpec(instrument("OKX").identity, "CONTRACTS", "0.1", "0.01", "0.01", "synthetic-v1")
    config = ReplayConfig(start_time=at(0), end_time=at(2), delay_microseconds=0,
                          execution_profile=STRICT_L2_PROFILE, strict_instruments=(spec,))
    result = EventBacktestEngine(config).run(
        sources=[EventReplaySource.synthetic([exact(0, 1)])],
        strategies=[SyntheticOrders("a", (0, 2)), SyntheticOrders("b", (1,))],
        timers=[TimerSpec("tick-1", at(1), "example"), TimerSpec("tick-2", at(2), "example")])
    assert [Decimal(r["filled_quantity"]) for r in result.arrivals] == [Decimal("0.8"), Decimal("0.2"), Decimal(0)]
    return result


if __name__ == "__main__":
    result = example()
    print(json.dumps({"profile": STRICT_L2_PROFILE, "economics_complete": False,
                      "filled_native_quantities": [r["filled_quantity"] for r in result.arrivals]}))
