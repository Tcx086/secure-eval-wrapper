import copy
import json
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from backtest.discovery.data.liquidation_facts_v1 import SCHEMAS, normalize
from backtest.discovery.data.liquidation_landing_v1 import land, committed_rows
from backtest.discovery.research.liquidation_pressure_v1 import LiquidationPressureReaderV1

FIXTURES = json.loads((Path(__file__).parent / 'fixtures/liquidation-pressure-v1/sources.json').read_text(encoding='utf-8-sig'))
CHANNELS = {'binance_liquidation': ('forceOrder',1000), 'okx_liquidation':('liquidation-orders',None),
            'bybit_liquidation':('allLiquidation',500), 'binance_oi':('openInterest',5000),
            'okx_oi':('open-interest',3000), 'bybit_oi':('tickers',100), 'binance_mark':('markPrice',1000)}


def envelope(name, ordinal=1):
    channel, cadence = CHANNELS[name]
    return dict(venue=name.split('_')[0], source_channel=channel, source_cadence_ms=cadence,
                source_method='REST_POLL' if name == 'binance_oi' else 'WS',
                raw_payload=json.dumps(FIXTURES[name]), received_time=1800000000200,
                received_monotonic_ns='9999999999999999999', capture_session='fixture', message_ordinal=str(ordinal),
                request_start_monotonic='9999999999999999000' if name == 'binance_oi' else None,
                response_received_monotonic='9999999999999999999' if name == 'binance_oi' else None,
                instrument_metadata=copy.deepcopy(FIXTURES['okx_metadata']))


@pytest.mark.parametrize('name', CHANNELS)
def test_schemas_exactness_identity_and_timestamps(name):
    env = envelope(name)
    rows = normalize(env)
    assert rows
    for row in rows:
        assert set(row) == set(SCHEMAS[row['schema_version']].names)
        assert row['received_time'] == env['received_time']
        assert row['exchange_event_time'] < row['received_time']
        assert row['received_monotonic_ns'] == env['received_monotonic_ns']
        assert row['identity_strength'] == 'WEAK'
        assert row['identity_key'] == normalize(env)[rows.index(row)]['identity_key']
        assert row['identity_key'] != normalize(envelope(name, 2))[rows.index(row)]['identity_key']
        if row['schema_version'] == 'LiquidationFactV1':
            assert row['native_event_id'] is row['native_order_id'] is row['native_trade_id'] is None


def test_side_and_price_semantics_all_venues():
    b = normalize(envelope('binance_liquidation'))[0]
    assert (b['execution_side'], b['liquidated_position_side'], b['price_semantics']) == ('SELL','LONG','AVERAGE_FILL')
    assert b['quantity_native'] == '0.12345678901234567890'
    with localcontext() as ctx:
        ctx.prec = 128
        assert Decimal(b['notional_quote']) == Decimal(b['price']) * Decimal(b['quantity_native'])
    o = normalize(envelope('okx_liquidation'))
    assert [(r['execution_side'], r['liquidated_position_side']) for r in o] == [('SELL','LONG'),('BUY','SHORT'),('SELL','UNKNOWN')]
    assert o[0]['quantity_base'] == '0.130000'
    assert o[0]['price_semantics'] == 'LIQUIDATION_ACCOUNT_TRANSFER_MARK'
    y = normalize(envelope('bybit_liquidation'))
    assert [(r['execution_side'], r['liquidated_position_side']) for r in y] == [('SELL','LONG'),('BUY','SHORT'),('SELL','LONG')]
    assert all(r['price_semantics'] == 'BANKRUPTCY' for r in y)
    assert y[0]['event_fingerprint'] == y[2]['event_fingerprint']
    assert len({r['identity_key'] for r in y}) == 3  # Identical legitimate details survive.


def test_reverse_binance_side_and_eth():
    env = envelope('binance_liquidation')
    p = json.loads(env['raw_payload']); p['o'].update(s='ETHUSDT', S='BUY'); env['raw_payload'] = json.dumps(p)
    r = normalize(env)[0]
    assert (r['instrument'], r['execution_side'], r['liquidated_position_side']) == ('ETHUSDT','BUY','SHORT')


def test_missing_contract_metadata_never_zero_or_guessed():
    e = envelope('okx_liquidation'); e['instrument_metadata'] = {}
    for r in normalize(e):
        assert r['quantity_base'] is None and r['notional_quote'] is None
        assert r['normalization_status'] == 'PARTIAL'


def test_sparse_oi_delta_does_not_refresh_oi():
    e = envelope('bybit_oi')
    p = json.loads(e['raw_payload']); p['type'] = 'delta'; p['data'] = {'symbol':'BTCUSDT','markPrice':'100010'}
    e['raw_payload'] = json.dumps(p)
    r = normalize(e)[0]
    assert r['open_interest_native'] is None and r['open_interest_event_time'] is None
    assert r['mark_price_event_time'] == p['ts']
    oi = normalize(envelope('bybit_oi'))[0]
    assert oi['open_interest_convention'] == 'BOTH_SIDES'
    assert oi['single_side_open_interest'] == '500.0000'
    assert oi['funding_interval'] == '8'
    assert normalize(envelope('binance_oi'))[0]['open_interest_base'] is None
    assert normalize(envelope('okx_oi'))[0]['open_interest_value_currency'] == 'USD'


@pytest.mark.parametrize('name', ['binance_liquidation','okx_liquidation','bybit_liquidation'])
@pytest.mark.parametrize('bad', [None, 0.1, 'NaN', '-1', '1e-3', 'x'])
def test_malformed_size_atomic_rejection(name, bad):
    e = envelope(name); p = json.loads(e['raw_payload'])
    if name.startswith('binance'): p['o']['z'] = bad
    elif name.startswith('okx'): p['data'][0]['details'][1]['sz'] = bad
    else: p['data'][1]['v'] = bad
    e['raw_payload'] = json.dumps(p)
    with pytest.raises(ValueError): normalize(e)


@pytest.mark.parametrize('name', ['binance_liquidation','okx_liquidation','bybit_liquidation'])
def test_bad_side_rejected(name):
    e = envelope(name); p = json.loads(e['raw_payload'])
    if name.startswith('binance'): p['o']['S'] = 'long'
    elif name.startswith('okx'): p['data'][0]['details'][0]['side'] = 'buy'
    else: p['data'][0]['S'] = 'long'
    e['raw_payload'] = json.dumps(p)
    with pytest.raises(ValueError): normalize(e)


def spool(root, rows, name='a.json'):
    pending = root / 'spool/pending'; pending.mkdir(parents=True, exist_ok=True)
    (pending / name).write_text(json.dumps({'schema_version':'liquidation-pressure-spool-v1','envelopes':rows}), encoding='utf-8')
    return pending


SPARSE_BYBIT_FIELDS = [
    ('openInterestValue', 'open_interest_quote_value', '123.45'),
    ('singleOpenInterestValue', 'single_side_open_interest_value', '61.7250'),
    ('fundingIntervalHour', 'funding_interval', '8'),
    ('basisRate', 'premium_or_basis', '-0.0001234500'),
]


def sparse_bybit(source, value, ordinal=1):
    env = envelope('bybit_oi', ordinal)
    payload = json.loads(env['raw_payload'])
    payload.update(type='delta', data={'symbol': 'BTCUSDT', source: value})
    env['raw_payload'] = json.dumps(payload)
    return env


@pytest.mark.parametrize('source,field,value', SPARSE_BYBIT_FIELDS)
def test_bybit_supported_sparse_state(source, field, value):
    from backtest.discovery.data.liquidation_facts_v1 import STATE
    # A prior full snapshot must not leak values into a later factual observation.
    normalize(envelope('bybit_oi'))
    rows = normalize(sparse_bybit(source, value))
    assert len(rows) == 1
    row = rows[0]
    assert row['schema_version'] == 'DerivativeStateFactV1'
    assert row['normalization_status'] == 'NORMALIZED' and row['normalization_reason'] is None
    metadata = dict(open_interest_unit='BTC', open_interest_value_currency='USDT',
                    open_interest_convention='BOTH_SIDES', state_update_type='DELTA')
    assert {k: row[k] for k in STATE} == {k: metadata.get(k) if k != field else value for k in STATE}


@pytest.mark.parametrize('stage', ['after_normalization', 'after_temp_file', 'after_parquet_publish',
                                  'after_commit_marker', 'before_ack'])
def test_sparse_state_landing_durable_ack_restart(tmp_path, stage):
    envs = [sparse_bybit(source, value, i) for i, (source, _, value) in enumerate(SPARSE_BYBIT_FIELDS)]
    expected = [r for env in envs for r in normalize(env)]
    assert len(expected) == 4
    pending = spool(tmp_path, envs)
    deferred = land(tmp_path, pending, finalize=False, now_ms=envs[0]['received_time'])
    assert deferred['pending_normalized_rows'] == 4 and deferred['factual_acked_rows'] == 0
    assert (pending/'a.json').exists() and list(committed_rows(tmp_path)) == []

    def crash(at):
        assert (pending/'a.json').exists()  # Every durability stage precedes raw disposal / factual ACK.
        if at in ('after_commit_marker', 'before_ack'):
            assert list(committed_rows(tmp_path)) == expected
        else:
            assert list(committed_rows(tmp_path)) == []
        if at == stage:
            raise RuntimeError('sparse crash')

    with pytest.raises(RuntimeError, match='sparse crash'):
        land(tmp_path, pending, fault=crash)
    assert (pending/'a.json').exists()
    result = land(tmp_path, pending)
    assert result['factual_acked_rows'] == 4 and result['rejections'] == 0
    assert result['transport_inputs_disposed'] == 1 and not list(pending.glob('*.json'))
    markers = list((tmp_path/'commits').glob('*.json'))
    assert len(markers) == 1
    marker_bytes = markers[0].read_bytes()
    marker = json.loads(marker_bytes)
    assert marker['authority'] == 'NORMALIZED_FACTS'
    assert marker['inputs'][0]['normalized_rows'] == 4
    assert marker['inputs'][0]['filtered_envelopes'] == marker['inputs'][0]['rejected_envelopes'] == 0
    assert [item['dataset'] for item in marker['files']] == ['derivative_state']
    assert list(committed_rows(tmp_path)) == expected
    (tmp_path/'identity-index.sqlite').unlink()
    spool(tmp_path, envs, 'retry.json')
    retry = land(tmp_path, pending)
    assert retry['rows_written'] == 0 and retry['duplicates'] == retry['factual_acked_rows'] == 4
    assert list(committed_rows(tmp_path)) == expected and markers[0].read_bytes() == marker_bytes
    assert len(list((tmp_path/'commits').glob('*.json'))) == 1
    assert land(tmp_path, pending)['factual_acked_rows'] == 0


def test_unsupported_sparse_ticker_remains_filtered(tmp_path):
    env = sparse_bybit('lastPrice', '123.45')
    assert normalize(env) == []
    result = land(tmp_path, spool(tmp_path, [env]))
    assert result['factual_acked_rows'] == result['rows_written'] == result['rejections'] == 0
    assert result['transport_inputs_disposed'] == 1 and list(committed_rows(tmp_path)) == []
    receipt = json.loads(next((tmp_path/'receipts').glob('*.json')).read_text())
    assert receipt['inputs'][0]['filtered_envelopes'] == 1 and receipt['files'] == []


@pytest.mark.parametrize('history', ['disconnect', 'update', 'replacement', 'none'])
@pytest.mark.parametrize('in_window', [False, True])
def test_replay_initial_boundary_reconstruction(tmp_path, history, in_window):
    from backtest.tests.test_l2_persistence import _frame, _control, _checkpoint, _spool
    from backtest.discovery.data.l2_persistence import write_spool, replay_interval
    from backtest.discovery.data.l2_replay_reader import replay
    from backtest.discovery.research.liquidation_pressure_v1 import book_context_view, market_context
    root = tmp_path/'book'
    records = [_frame('1', event='snapshot', available_time=1000)]
    if history in ('disconnect', 'replacement'):
        records.append(_control('2', 'DISCONNECT', 1500))
    if history == 'update':
        records.append(_frame('2', available_time=1500, prev_seq_id='10', seq_id='11', bid_sizes=['7.0']))
    if history == 'replacement':
        records.append(_frame('3', event='snapshot', available_time=1700,
                              bid_prices=['98.00'], bid_sizes=['3.0'], ask_prices=['102.00'], ask_sizes=['4.0']))
    if in_window:
        records.append(_control('4', 'DISCONNECT', 2500))
    write_spool(_spool(tmp_path/'book.json', records, [_checkpoint()]), root)
    options = dict(venue='okx', venue_symbol='BTC-USDT-SWAP', start_ms=2000, end_ms=2999)
    before_trace = []
    before = replay_interval(root, **options, trace=before_trace)
    assert before == ([None] if in_window else [])  # Default never synthesizes an initial view.
    views = replay(root, **options, authoritative=True, view=book_context_view)
    initial = {'available_time': 2000, 'book_trust': 'UNTRUSTED' if history == 'disconnect' else 'LIVE'}
    if history != 'disconnect':
        bid, ask, spread = {'none': ('1.0', '1.0', '1.00'), 'update': ('7.0', '1.0', '1.00'),
                            'replacement': ('3.0', '4.0', '4.00')}[history]
        with localcontext() as ctx:
            ctx.prec = 512
            initial.update(depth_unit='CONTRACT', spread_unit='QUOTE', spread=spread,
                           top10_bid_depth=bid, top10_ask_depth=ask,
                           total_depth=format(Decimal(bid)+Decimal(ask), 'f'),
                           book_imbalance=format((Decimal(bid)-Decimal(ask))/(Decimal(bid)+Decimal(ask)), 'f'))
    assert views == [initial] + ([{'available_time': 2500, 'book_trust': 'UNTRUSTED'}] if in_window else [])
    context = market_context(l2_root=root, loaded_trades=None, venue='okx', instrument='BTCUSDT',
                             start=2000, end=3000, window_ms=1000)
    assert context == [dict(venue='okx', instrument='BTCUSDT', window_start=2000, window_end=3000, **views[-1])]
    after_trace = []
    assert json.dumps(replay_interval(root, **options, trace=after_trace)) == json.dumps(before)
    assert after_trace == before_trace


@pytest.mark.parametrize('snapshot_time', [2000, 2100])
def test_boundary_reads_all_pre_window_history_without_reordering_normal_replay(tmp_path, snapshot_time):
    from backtest.tests.test_l2_persistence import _frame, _control, _checkpoint, _spool
    from backtest.discovery.data.l2_persistence import write_spool, replay_interval
    from backtest.discovery.data.l2_replay_reader import replay
    from backtest.discovery.research.liquidation_pressure_v1 import book_context_view
    root = tmp_path/'book'
    records = [_frame('1', event='snapshot', available_time=1000),
               _frame('2', event='snapshot', available_time=snapshot_time, bid_sizes=['9.0']),
               _control('3', 'DISCONNECT', 1500)]
    write_spool(_spool(tmp_path/'book.json', records, [_checkpoint()]), root)
    options = dict(venue='okx', venue_symbol='BTC-USDT-SWAP', start_ms=2000, end_ms=2999)
    calls = []
    def view(book, at):
        calls.append(book_context_view(book, at))
        return calls[-1]
    trace, default_trace = [], []
    views = replay(root, **options, view=view, trace=trace)
    assert views == calls  # Boundary callback runs first, after all pre-window history.
    assert views[0] == {'available_time': 2000, 'book_trust': 'UNTRUSTED'}
    assert len(views) == 2 and views[1]['available_time'] == snapshot_time
    assert views[1]['book_trust'] == 'LIVE' and views[1]['total_depth'] == '10.0'
    assert replay_interval(root, **options, trace=default_trace) == [
        {'available_time': snapshot_time, 'best_bid': '100.00', 'best_ask': '101.00'}]
    assert trace == default_trace and len(trace) == 1
    assert trace[0]['trustBefore'] == trace[0]['trustAfter'] == 'LIVE'
    assert trace[0]['accepted'] is True and trace[0]['reason'] is None


@pytest.mark.parametrize('stage', ['after_normalization','after_temp_file','after_parquet_publish','after_commit_marker'])
def test_crash_restart_exactly_once_both_domains(tmp_path, stage):
    envs = [envelope(n) for n in CHANNELS]
    expected = [r for e in envs for r in normalize(e)]
    pending = spool(tmp_path, envs)
    def crash(at):
        if at == stage: raise RuntimeError('simulated crash')
    with pytest.raises(RuntimeError): land(tmp_path, pending, fault=crash)
    assert (pending/'a.json').exists()  # No false ACK.
    land(tmp_path, pending)
    assert not list(pending.glob('*.json'))
    observed = list(committed_rows(tmp_path))
    assert sorted(observed,key=lambda r:r['identity_key']) == sorted(expected,key=lambda r:r['identity_key'])
    assert land(tmp_path,pending)['rows_written'] == 0
    spool(tmp_path,envs,'replay.json')
    result = land(tmp_path,pending)
    assert result['duplicates'] == len(expected)
    assert len(list(committed_rows(tmp_path))) == len(expected)
    (tmp_path/'identity-index.sqlite').unlink()  # Rebuildable, never authoritative.
    spool(tmp_path,envs,'replay-again.json'); land(tmp_path,pending)
    assert len(list(committed_rows(tmp_path))) == len(expected)


def test_corrupt_committed_file_prevents_ack(tmp_path):
    pending = spool(tmp_path,[envelope('bybit_liquidation')]); land(tmp_path,pending)
    target = next(tmp_path.rglob('*.parquet')); target.write_bytes(b'corruption')
    spool(tmp_path,[envelope('bybit_liquidation')],'replay.json')
    with pytest.raises(ValueError): land(tmp_path,pending)
    assert (pending/'replay.json').exists()


def test_rejections_are_durable_and_counted(tmp_path):
    e = envelope('bybit_liquidation'); e['raw_payload'] = 'invalid json'
    p = spool(tmp_path,[e]); result = land(tmp_path,p)
    assert result['rejections'] == 1 and result['rows_written'] == 0
    assert next((tmp_path/'rejections').glob('*.parquet')).exists()


def test_reader_preserves_coverage_cadence_nulls_and_no_lookahead():
    e = envelope('okx_oi'); a = normalize(e)[0]
    b = copy.deepcopy(a); b.update(received_time=a['received_time']+5000, exchange_event_time=a['exchange_event_time']+5000,
        open_interest_event_time=a['open_interest_event_time']+5000, open_interest_native='2000000')
    reader = LiquidationPressureReaderV1()
    windows = reader.windows([a,b],1800000000000,1800000010000,5000)
    assert windows[1]['oi_delta'] == '-216113.01000000309'
    assert windows[1]['gross_liquidation_notional'] is None
    assert all(r['oi_delta'] is None for r in reader.windows([a,b],1800000000000,1800000010000,1000))
    with pytest.raises(ValueError):
        reader.windows([a],1800000000000,1800000010000,context=[dict(venue='okx',instrument='BTCUSDT',window_start=1800000000000,window_end=1800000005000,available_time=1800000005001)])
    l = normalize(envelope('bybit_liquidation'))
    w = reader.windows(l,1800000000000,1800000005000)[0]
    assert w['long_liquidation_count'] == 2 and w['short_liquidation_count'] == 1
    assert w['coverage'] == ['FULL_AS_DOCUMENTED'] and w['price_semantics'] == ['BANKRUPTCY']
    assert w['net_liquidation_pressure'] == '-20000.02400000'


def test_existing_l2_replay_opt_in_context_and_default_unchanged(tmp_path):
    from backtest.tests.test_l2_persistence import _frame, _spool
    from backtest.discovery.data.l2_persistence import write_spool, replay_interval
    from backtest.discovery.research.liquidation_pressure_v1 import market_context
    root = tmp_path/'book'
    row = _frame('1', event='snapshot', available_time=1000,
                 bid_prices=['100','99','98'],bid_sizes=['1','2','3'],ask_prices=['101','102'],ask_sizes=['4','5'])
    write_spool(_spool(tmp_path/'b.json',[row]),root)
    before = replay_interval(root,venue='okx',venue_symbol='BTC-USDT-SWAP',start_ms=0,end_ms=5000)
    joined = market_context(l2_root=root,loaded_trades=None,venue='okx',instrument='BTCUSDT',start=0,end=5000)
    assert joined[0]['top10_bid_depth'] == '6'
    assert joined[0]['top10_ask_depth'] == '9'
    assert joined[0]['total_depth'] == '15'
    assert joined[0]['spread'] == '1' and joined[0]['book_imbalance'] == '-0.2'
    assert replay_interval(root,venue='okx',venue_symbol='BTC-USDT-SWAP',start_ms=0,end_ms=5000) == before
    assert set(before[0]) == {'available_time','best_bid','best_ask'}


def test_untrusted_book_has_no_depth_and_trade_context_is_causal():
    from types import SimpleNamespace
    from dataclasses import replace
    from backtest.tests.test_discovery_research import trade
    from backtest.discovery.data.l2_reconstruction import ReplayBook
    from backtest.discovery.research.liquidation_pressure_v1 import book_context_view, market_context
    assert book_context_view(ReplayBook('okx'), 1000) == {'available_time':1000,'book_trust':'AWAITING_SNAPSHOT'}
    observations = tuple(replace(trade(i,100+i,1,'SELL'),venue='OKX', observation_id='') for i in (0,1,2,10))
    snapshot = SimpleNamespace(verified=True,eligibility=SimpleNamespace(descriptive_eligible=True),observations=observations)
    start = 1767225600000
    rows = market_context(l2_root=None,loaded_trades=snapshot,venue='okx',instrument='BTCUSDT',start=start,end=start+5000)
    assert rows[0]['signed_aggressive_trade_flow'] == -3
    assert rows[0]['price_return'] == pytest.approx(.02)
    snapshot.verified=False
    with pytest.raises(ValueError): market_context(l2_root=None,loaded_trades=snapshot,venue='okx',instrument='BTCUSDT',start=start,end=start+5000)


def test_unknown_side_still_contributes_to_gross_and_rejects_mismatched_context():
    rows = normalize(envelope('okx_liquidation'))
    result = LiquidationPressureReaderV1().windows(rows,1800000000000,1800000005000)
    eth = next(r for r in result if r['instrument']=='ETHUSDT')
    assert eth['gross_liquidation_notional'] == '1200.03600'
    assert eth['net_liquidation_pressure'] is None
    with pytest.raises(ValueError):
        LiquidationPressureReaderV1().windows(rows,1800000000000,1800000005000,
            context=[dict(venue='okx',instrument='BTCUSDT',window_start=1800000000000,window_end=1800000009999,available_time=1800000008000)])


def test_partial_ack_crash_recovers_remaining_input_without_duplicate_facts(tmp_path, monkeypatch):
    original = Path.unlink
    pending = spool(tmp_path,[envelope('bybit_liquidation')],'a.json')
    spool(tmp_path,[envelope('bybit_liquidation',2)],'b.json')
    def crash_after_unlink(path, *args, **kwargs):
        original(path,*args,**kwargs)
        if path.parent == pending:
            raise RuntimeError('crash during ACK')
    with monkeypatch.context() as patch:
        patch.setattr(Path,'unlink',crash_after_unlink)
        with pytest.raises(RuntimeError,match='during ACK'): land(tmp_path,pending)
    assert len(list(pending.glob('*.json'))) == 1
    land(tmp_path,pending)
    rows = list(committed_rows(tmp_path))
    assert len(rows) == 6 and len({r['identity_key'] for r in rows}) == 6
    assert not list(pending.glob('*.json'))

def test_smoke_report_rejects_short_running_and_corrupt_capture(tmp_path):
    from backtest.scripts.liquidation_pressure_smoke_report_v1 import report
    root = tmp_path / 'smoke'
    root.mkdir()
    (root/'owner.json').write_text('{"pid":1}')
    source = dict(state='LIVE', subscription_confirmed=True, normalization_rejections=0,
                  backpressure_rejections=0, queue_rows=0, spool_pending_rows=0,
                  spool_pending_bytes=0, terminal_reason=None, max_drain_turn_ms=0)
    status = dict(started_at=1800000000000, observed_at=1800000060000,
                  max_heartbeat_delay_ms=1, rss_bytes=100, sources={'bybit-allLiquidation':source})
    result = report(root, status)
    assert result['verdict'] == 'FAIL'
    assert 'DURATION_LESS_THAN_30M' in result['failures']
    assert 'PROCESS_STILL_OWNS_ROOT' in result['failures']
    assert len([v for v in result['failures'] if v.endswith(':OI_NOT_LIVE')]) == 6
    slow_shutdown = dict(status, observed_at=status['started_at']+1800000,
                         acquisition_ended_at=status['started_at']+1000)
    assert 'DURATION_LESS_THAN_30M' in report(root, slow_shutdown)['failures']
    source_root = root/'bybit-allLiquidation'
    pending = source_root/'spool'/'pending'
    pending.mkdir(parents=True)
    (pending/'one.json').write_text(json.dumps({'schema_version':'liquidation-pressure-spool-v1',
                                               'envelopes':[envelope('bybit_liquidation')]}))
    land(source_root, pending)
    verified = report(root, status)
    assert verified['verified_rows'] == 3 and verified['duplicate_rows'] == 0
    assert 'bybit|BTCUSDT|mark_price:STATE_NOT_OBSERVED' in verified['failures']
    mark_root = root/'binance-markPrice'
    mark_pending = mark_root/'spool'/'pending'
    mark_pending.mkdir(parents=True)
    (mark_pending/'one.json').write_text(json.dumps({'schema_version':'liquidation-pressure-spool-v1',
                                                    'envelopes':[envelope('binance_mark')]}))
    land(mark_root, mark_pending)
    status['sources']['binance-markPrice'] = source
    with_mark = report(root, status)
    assert with_mark['derivative_state_fields']['binance|BTCUSDT|mark_price']['observations'] == 1
    assert with_mark['derivative_state_fields']['binance|BTCUSDT|index_price']['observations'] == 1
    irrelevant = envelope('bybit_liquidation', 2)
    payload = json.loads(irrelevant['raw_payload'])
    payload['topic'] = 'allLiquidation.SOLUSDT'
    for item in payload['data']: item['s'] = 'SOLUSDT'
    irrelevant['raw_payload'] = json.dumps(payload)
    (pending/'1800000000300-empty.json').write_text(json.dumps({'schema_version':'liquidation-pressure-spool-v1','envelopes':[irrelevant]}))
    land(source_root,pending)
    with_empty = report(root,status)
    assert with_empty['verified_rows'] == with_mark['verified_rows']
    assert with_empty['verified_commit_markers'] == with_mark['verified_commit_markers']
    assert with_empty['transport_receipts'] == 1
    assert next((source_root/'receipts').glob('*.json')).exists()
    assert with_empty['rebuildable_index_bytes_at_audit'] > 0
    part = next(source_root.rglob('*.parquet'))
    part.write_bytes(b'corrupt')
    with pytest.raises(ValueError):
        report(root, status)


@pytest.mark.parametrize('trigger', ['ROWS', 'BYTES', 'MAX_AGE', 'FINALIZE'])
def test_rolling_retains_raw_until_bounded_authoritative_publish(tmp_path, trigger):
    env = envelope('binance_liquidation')
    pending = spool(tmp_path, [env])
    now = env['received_time']
    deferred = land(tmp_path, pending, finalize=False, now_ms=now)
    assert deferred['deferred'] and deferred['factual_acked_rows'] == 0
    assert list(pending.glob('*.json')) and not list(committed_rows(tmp_path))
    # A fresh invocation reconstructs the same normalized batch from the raw recovery inbox.
    options = {'max_rows': 1} if trigger == 'ROWS' else {'max_bytes': 1} if trigger == 'BYTES' else {}
    result = land(tmp_path, pending, finalize=trigger == 'FINALIZE',
                  now_ms=now + (1800000 if trigger == 'MAX_AGE' else 0), **options)
    assert result['flush_trigger'] == trigger and result['factual_acked_rows'] == 1
    assert list(committed_rows(tmp_path)) == normalize(env)
    assert not list(pending.glob('*.json'))


def test_raw_rejection_has_only_transport_receipt_never_factual_ack(tmp_path):
    env = envelope('bybit_liquidation'); env['raw_payload'] = '{bad'
    pending = spool(tmp_path, [env])
    def crash(stage):
        if stage == 'before_ack':
            assert (pending/'a.json').exists()
            assert not list((tmp_path/'commits').glob('*.json'))
            receipt = json.loads(next((tmp_path/'receipts').glob('*.json')).read_text())
            assert receipt['authority'] == 'NON_AUTHORITATIVE_TRANSPORT'
            assert receipt['files'] == [] and receipt['inputs'][0]['normalized_rows'] == 0
            raise RuntimeError('before transport disposal')
    with pytest.raises(RuntimeError): land(tmp_path, pending, fault=crash)
    result = land(tmp_path, pending)
    assert result['rejections'] == 1 and result['factual_acked_rows'] == 0
    assert result['transport_inputs_disposed'] == 1 and list(committed_rows(tmp_path)) == []
    assert len(list((tmp_path/'receipts').glob('*.json'))) == 1


def test_factual_ack_requires_verified_normalized_marker(tmp_path):
    env = envelope('binance_oi'); pending = spool(tmp_path, [env])
    def crash(stage):
        if stage == 'before_ack':
            assert list(committed_rows(tmp_path)) == normalize(env)
            assert (pending/'a.json').exists()
            next(tmp_path.rglob('*.parquet')).write_bytes(b'corrupt before restart')
            raise RuntimeError('crash')
    with pytest.raises(RuntimeError): land(tmp_path, pending, fault=crash)
    with pytest.raises(ValueError): land(tmp_path, pending)
    assert (pending/'a.json').exists()


def test_unknown_oi_fail_closed_and_cross_venue_coverage_is_preserved():
    from backtest.discovery.research.liquidation_pressure_v1 import aggregate_compatible_oi
    rows = [r for name in CHANNELS for r in normalize(envelope(name))]
    b = next(r for r in rows if r['venue'] == 'binance' and r.get('open_interest_native'))
    assert b['open_interest_unit'] == 'UNKNOWN'
    assert b['open_interest_base'] is b['open_interest_quote_value'] is None
    later = dict(b, received_time=b['received_time']+5000, open_interest_event_time=b['open_interest_event_time']+5000)
    windows = LiquidationPressureReaderV1().windows(rows+[later], 1800000000000, 1800000010000)
    assert all(w['oi_delta'] is None for w in windows if w['venue']=='binance')
    expected = {'binance':'SAMPLED_CUMULATIVE_FORCE_ORDER_SNAPSHOTS',
                'okx':'LIMITED_LIQUIDATION_ORDER_COVERAGE', 'bybit':'FULL_AS_DOCUMENTED'}
    for w in windows:
        assert 'coverage_semantics' in w
        if w['observed_liquidation_rows']:
            assert w['coverage_semantics'] == [expected[w['venue']]]
    # Liquidation windows remain per venue: no API silently emits a cross-venue total.
    btc = [w for w in windows if w['instrument']=='BTCUSDT' and w['window_start']==1800000000000]
    total = aggregate_compatible_oi(btc, instrument='BTCUSDT', unit='BTC', convention='BOTH_SIDES')
    assert total['included_venues'] == ['bybit'] and total['excluded_venues'] == ['binance','okx']
    assert total['open_interest'] == next(w['oi_level'] for w in btc if w['venue']=='bybit')
    with pytest.raises(ValueError): aggregate_compatible_oi(btc,instrument='BTCUSDT',unit='UNKNOWN',convention='BOTH_SIDES')


def test_isolation_snapshot_detects_content_time_creation_and_deletion(tmp_path):
    from backtest.scripts.check_worktree_isolation import snapshot, differences
    import os
    cache = tmp_path/'ignored-cache'; cache.write_bytes(b'a')
    before = snapshot(tmp_path)
    stat = cache.stat(); cache.write_bytes(b'b'); os.utime(cache, ns=(stat.st_atime_ns,stat.st_mtime_ns))
    assert str(cache) in differences(before,snapshot(tmp_path))['modified']
    cache.write_bytes(b'a'); os.utime(cache, ns=(stat.st_atime_ns,stat.st_mtime_ns+10000000))
    assert str(cache) in differences(before,snapshot(tmp_path))['modified']
    cache.unlink(); (tmp_path/'new-cache').write_text('new')
    diff = differences(before,snapshot(tmp_path))
    assert str(cache) in diff['deleted'] and str(tmp_path/'new-cache') in diff['created']


def test_identity_conflict_and_normalized_capacity_retain_raw_input(tmp_path, monkeypatch):
    import backtest.discovery.data.liquidation_landing_v1 as landing
    env = envelope('binance_oi')
    pending = spool(tmp_path, [env]); land(tmp_path, pending)
    payload = json.loads(env['raw_payload']); payload['openInterest'] = '1'
    env['raw_payload'] = json.dumps(payload)
    spool(tmp_path, [env], 'conflict.json')
    with pytest.raises(ValueError, match='identity collision'): land(tmp_path, pending)
    assert (pending/'conflict.json').exists() and len(list(committed_rows(tmp_path))) == 1
    root = tmp_path/'bounded'; pending = spool(root, [envelope('bybit_liquidation')])
    monkeypatch.setattr(landing, 'MAX_NORMALIZED_ROWS', 2)
    with pytest.raises(ValueError, match='NORMALIZED_BATCH_CAPACITY'): land(root, pending)
    assert (pending/'a.json').exists() and not list(committed_rows(root))
