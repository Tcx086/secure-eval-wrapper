from copy import deepcopy
from decimal import Decimal
import unittest
import importlib.util
from pathlib import Path
spec = importlib.util.spec_from_file_location('market_detail', Path(__file__).parents[1] / 'discovery/data/market_detail.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
execution_quote = module.execution_quote


def test_detail_diagnostics_distinguish_identity_conflicts_without_claiming_continuity():
    import pytest
    row=dict(product='MATCH_TRADE',venue='okx',instrument_id='BTC-USDT-SWAP',trade_id='1',price='100')
    result=module.diagnose_records([row,{**row,'connection_id':'reconnected'},{**row,'price':'101'},
        dict(product='OPTION_BBO',quality_flags=['NO_ASK'])])
    assert result['duplicate_matches'] == result['conflicting_matches'] == result['flagged_quotes'] == 1
    assert not result['sequence_continuity_proven']
    with pytest.raises(ValueError,match='bound'):
        module.diagnose_records([row,{**row,'trade_id':'2'}],maximum_identities=1)


def test_option_candidate_rejects_nonfinite_clocks():
    import pytest
    row = dict(product='OPTION_BBO', connection_id='live', received_time_ms=1000,
        exchange_time_ms=1000, expiry_time_ms=5000, ask_price='1', ask_amount='2',
        price_currency='BTC', amount_unit='BTC')
    for field in ('decision_time_ms', 'max_age_ms'):
        args = dict(side='buy', amount=1, decision_time_ms=1100, max_age_ms=1000, connection_id='live')
        args[field] = float('nan') if field == 'decision_time_ms' else float('inf')
        with pytest.raises(ValueError):
            execution_quote(row, **args)


class QuoteTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(product='OPTION_BBO', connection_id='live', received_time_ms=1000,
                        exchange_time_ms=990, expiry_time_ms=10000, quality_flags=[],
                        bid_price='0.0105', ask_price='0.0115', bid_amount='10', ask_amount='2',
                        price_currency='BTC', amount_unit='BTC')

    def quote(self, **kwargs):
        args = dict(side='buy', amount='1', decision_time_ms=1100, max_age_ms=500, connection_id='live')
        args.update(kwargs)
        return execution_quote(self.row, **args)

    def test_uses_ask_to_buy_bid_to_sell_not_midpoint(self):
        self.assertEqual(self.quote()['price'], Decimal('0.0115'))
        self.assertEqual(self.quote(side='sell')['price'], Decimal('0.0105'))

    def test_no_overfill_stale_lookahead_or_reconnect_carry(self):
        for args in [dict(amount='3'), dict(decision_time_ms=1600), dict(decision_time_ms=999),
                     dict(connection_id='new'), dict(connection_id=None), dict(amount='NaN')]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.quote(**args)

    def test_empty_crossed_and_expired_quotes_not_executable(self):
        for field, value in [('ask_amount', None), ('ask_price', '0'), ('quality_flags', ['CROSSED']), ('expiry_time_ms', 1050)]:
            original = deepcopy(self.row)
            self.row[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.quote()
            self.row = original


if __name__ == '__main__':
    unittest.main()
