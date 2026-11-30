import math

import pytest

from backtest.engine.contracts import Intent
from backtest.engine.runner import BacktestEngine
from backtest.execution.simulator import ArrivedOrder, ExecutionAssumptions, ExecutionSimulator
from backtest.portfolio.ledger import Ledger
from backtest.engine.contracts import MarketFrame, Decision


@pytest.mark.parametrize('field', ['open', 'high', 'low', 'close', 'volume'])
@pytest.mark.parametrize('value', [math.nan, math.inf, -1])
def test_frames_reject_invalid_market_values(field, value):
    values = dict(dataset_id='synthetic', row_number=0, open_time='2026-01-01T00:00:00Z',
        event_time='2026-01-01T00:01:00Z', symbol='SYNTH', market_type='synthetic',
        interval='1m', open=100, high=101, low=99, close=100, volume=1,
        source='synthetic', native_interval=True)
    values[field] = value
    with pytest.raises(ValueError):
        MarketFrame(**values)


@pytest.mark.parametrize('field,value', [('reference_price', math.nan), ('notional_scale', math.nan),
    ('reference_price', math.inf), ('notional_scale', math.inf), ('intent', 'invalid')])
def test_decision_rejects_invalid_economics(field, value):
    values = dict(strategy_id='example', strategy_version='1', event_time='2026-01-01T00:00:00Z',
        symbol='SYNTH', market_type='synthetic', intent=Intent.ENTER_LONG, reference_price=100,
        source_frame_identity='synthetic', input_maximum_time='2026-01-01T00:00:00Z', reason='test')
    values[field] = value
    with pytest.raises(ValueError):
        Decision(**values)


@pytest.mark.parametrize('field', ['quantity', 'reference_price'])
@pytest.mark.parametrize('value', [math.nan, math.inf, -math.inf, 0, -1])
def test_fill_rejects_invalid_numbers(field, value):
    args = dict(order_side=1, quantity=1, reference_price=100)
    args[field] = value
    with pytest.raises(ValueError):
        ExecutionSimulator(ExecutionAssumptions(1, 1)).fill(**args)


@pytest.mark.parametrize('fee,slippage', [(math.nan, 0), (math.inf, 0), (-1, 0),
    (0, math.nan), (0, math.inf), (0, -1), (0, 10000), (0, 10001)])
def test_invalid_cost_assumptions_fail_at_construction(fee, slippage):
    with pytest.raises(ValueError):
        ExecutionAssumptions(fee, slippage)


def test_overflow_does_not_become_a_fill():
    with pytest.raises(ValueError):
        ExecutionSimulator(ExecutionAssumptions(1, 1)).fill(
            order_side=1, quantity=1e308, reference_price=1e308)


def test_reductions_and_reversal_allocate_entry_fees_once():
    engine = BacktestEngine(dict(execution=dict(fee_bps=10, slippage_bps=0),
                                portfolio=dict(initial_equity=1000, notional_per_trade=100)))
    ledger = Ledger(1000)
    def execute(intent, price, fraction=1):
        engine.execute_arrival(ArrivedOrder('example', '1', 'SYNTH',
            '2026-01-01T00:00:00Z', intent, price, str(len(ledger.fills)),
            'synthetic', fraction), ledger)
    execute(Intent.ENTER_LONG, 100)
    execute(Intent.REDUCE, 110, .5)
    assert ledger.cash_pnl == pytest.approx(4.845)
    assert ledger.positions[('example', 'SYNTH')].entry_fee_remaining == pytest.approx(.05)
    execute(Intent.REVERSE_SHORT, 120)
    execute(Intent.EXIT, 100)
    assert not ledger.positions
    assert sum(t['net_pnl'] for t in ledger.trades) == pytest.approx(ledger.cash_pnl)
    assert ledger.account_equity() == pytest.approx(1000 + ledger.cash_pnl)
