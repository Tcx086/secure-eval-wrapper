"""Demonstrate causal rejection and the limits of price-proxy execution, offline."""
import json
from backtest.engine.contracts import Decision, Intent
from backtest.execution.simulator import ExecutionAssumptions, ExecutionSimulator


def run():
    try:
        Decision('example','1','2026-01-01T00:00:00Z','SYNTH','synthetic',Intent.ENTER_LONG,
            100,'fixture','2026-01-01T00:00:01Z','deliberate future input')
    except ValueError:
        rejected=True
    else:
        raise AssertionError('look-ahead input was accepted')
    fill=ExecutionSimulator(ExecutionAssumptions(2,1)).fill(order_side=1,quantity=1_000_000,reference_price=100)
    assert fill.quantity == 1_000_000
    return dict(classification='SYNTHETIC_ONLY',lookahead_rejected=rejected,
        unconstrained_quantity=fill.quantity,capacity_validation='UNSUPPORTED',
        explanation='The price proxy fills any valid quantity. This is not evidence that market depth can fill it.')


if __name__ == '__main__':
    print(json.dumps(run(),indent=2))
