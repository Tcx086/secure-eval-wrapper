import json
import os
import subprocess
from pathlib import Path

import pytest

from backtest.discovery.data import l2_persistence as p
from backtest.discovery.data.l2_replay_reader import replay
from backtest.discovery.research.liquidation_pressure_v1 import book_context_view
from backtest.tests.test_l2_persistence import _checkpoint, _control, _frame, _spool


def checkpoint(frame, *, created=1000, available=None, received=None):
    row = dict(_checkpoint(), checkpoint_time=created,
               source_frame_id=frame['source_frame_id'], source_fact_content_hash=frame['fact_content_hash'],
               source_stream_ordinal=frame['stream_ordinal'],
               latest_available_time=frame['available_time'] if available is None else available,
               latest_received_time=frame['received_time'] if received is None else received,
               native_sequence_watermark=frame['seq_id'])
    for field in ('bid_prices', 'bid_sizes', 'ask_prices', 'ask_sizes'):
        row[field] = frame[field]
    row['book_content_hash'] = p._hash_fields('microstructure.trusted-l2-book.v1',
        [(field, row[field]) for field in ('bid_prices', 'bid_sizes', 'ask_prices', 'ask_sizes')])
    return row


def land(tmp_path, records, checkpoints):
    root = tmp_path/'book'
    p.write_spool(_spool(tmp_path/'input.json', records, checkpoints), root)
    return root


def read(root, *, view=book_context_view, trace=None, metrics=None):
    return replay(root, venue='okx', venue_symbol='BTC-USDT-SWAP', start_ms=1000,
                  end_ms=1999, authoritative=True, view=view, trace=trace, metrics=metrics)


def test_source_at_boundary_is_normal_event_not_initial_seed(tmp_path):
    source = _frame('1', event='snapshot', available_time=1000)
    root = land(tmp_path, [source], [checkpoint(source)])
    trace = []
    views = read(root, trace=trace)
    assert len(views) == len(trace) == 1
    assert views[0]['available_time'] == 1000 and views[0]['total_depth'] == '2.0'
    assert trace[0]['accepted'] and trace[0]['trustBefore'] == 'AWAITING_SNAPSHOT'
    assert trace[0]['trustAfter'] == 'LIVE'  # Proves the callback came from normal step(), not restoration.
    legacy_trace = []
    assert read(root, view=None, trace=legacy_trace) == [] and legacy_trace == []


@pytest.mark.parametrize('frontier', [1000, 1100])
def test_checkpoint_frontier_at_or_after_boundary_is_not_seed(tmp_path, frontier):
    source = _frame('1', event='snapshot', available_time=900)
    delta = _frame('2', available_time=1000, prev_seq_id='10', seq_id='11', bid_sizes=['7.0'])
    root = land(tmp_path, [source, delta], [checkpoint(source, available=frontier)])
    trace = []
    views = read(root, trace=trace)
    assert len(views) == len(trace) == 1  # No synthesized callback precedes the normal t=1000 update.
    assert views[0]['total_depth'] == '8.0' and trace[0]['accepted']
    assert trace[0]['trustBefore'] == trace[0]['trustAfter'] == 'LIVE'
    assert read(root, view=None) == [{'available_time':1000, 'best_bid':'100.00', 'best_ask':'101.00'}]


def test_checkpoint_received_frontier_is_also_fail_closed(tmp_path):
    source = _frame('1', event='snapshot', available_time=900)
    root = land(tmp_path, [source], [checkpoint(source, received=1000)])
    assert read(root) == []


def test_checkpoint_created_at_boundary_with_older_information_is_admissible(tmp_path):
    source = _frame('1', event='snapshot', available_time=900)
    root = land(tmp_path, [source], [checkpoint(source)])
    trace = []
    views = read(root, trace=trace)
    assert len(views) == 1 and trace == []  # Only a synthesized initial callback; no in-window facts.
    assert views[0]['available_time'] == 1000 and views[0]['total_depth'] == '2.0'
    assert read(root, view=None) == []


@pytest.mark.parametrize('rejection', ['source', 'frontier'])
def test_older_checkpoint_fallback_reconstructs_all_pre_boundary_updates(tmp_path, rejection):
    source = _frame('1', event='snapshot', available_time=700)
    update = _frame('2', available_time=800, prev_seq_id='10', seq_id='11', bid_sizes=['4.0'])
    boundary = _frame('3', event='snapshot', available_time=1000, bid_sizes=['9.0'])
    newer = checkpoint(boundary) if rejection == 'source' else checkpoint(update, available=1000)
    root = land(tmp_path, [source, update, boundary], [checkpoint(source, created=700), newer])
    trace = []
    views = read(root, trace=trace)
    assert [v['total_depth'] for v in views] == ['5.0', '10.0']
    assert [v['available_time'] for v in views] == [1000, 1000]
    assert len(trace) == 1 and trace[0]['accepted']
    assert trace[0]['trustBefore'] == trace[0]['trustAfter'] == 'LIVE'
    expected = [] if rejection == 'source' else [{'available_time':1000, 'best_bid':'100.00', 'best_ask':'101.00'}]
    assert read(root, view=None) == expected  # Existing default checkpoint selection is unchanged.


@pytest.mark.parametrize('kind', ['delta', 'DISCONNECT', 'snapshot'])
@pytest.mark.parametrize('event_time', [1000, 1100])
def test_boundary_and_later_events_follow_initial_view(tmp_path, kind, event_time):
    source = _frame('1', event='snapshot', available_time=900)
    event = (_control('2', kind, event_time) if kind == 'DISCONNECT' else
             _frame('2', event=kind, available_time=event_time, prev_seq_id='10', seq_id='11', bid_sizes=['7.0']))
    root = land(tmp_path, [source, event], [checkpoint(source, created=900)])
    trace = []
    views = read(root, trace=trace)
    assert len(views) == 2 and len(trace) == 1 and trace[0]['accepted']
    assert views[0]['available_time'] == 1000 and views[0]['book_trust'] == 'LIVE'
    assert views[0]['total_depth'] == '2.0'
    assert views[1]['available_time'] == event_time
    if kind == 'DISCONNECT':
        assert views[1] == {'available_time':event_time, 'book_trust':'UNTRUSTED'}
        assert trace[0]['trustAfter'] == 'UNTRUSTED'
        expected = [None]
    else:
        assert views[1]['total_depth'] == '8.0' and trace[0]['trustAfter'] == 'LIVE'
        expected = [{'available_time':event_time, 'best_bid':'100.00', 'best_ask':'101.00'}]
    default_trace = []
    assert read(root, view=None, trace=default_trace) == expected and default_trace == trace


@pytest.mark.parametrize('venue,early_availability,snapshot_availability',
    [(venue, at, 800) for at in (950, 1000, 1200, 2500) for venue in ('okx', 'binance')]
    + [('binance', 950, 2500)])
def test_native_checkpoint_latest_time_is_not_maximum_information_time(tmp_path, venue, early_availability, snapshot_availability):
    # Exercise the production book, normalizers and checkpoint encoder, including Binance buffering.
    repo = Path(__file__).resolve().parents[2]
    code = r'''
const { BinanceL2Reconstructor, OkxL2Reconstructor } = require('./workstation/apps/collector/src/ws/l2/reconstructors.ts');
const { normalizeBinanceDepth, normalizeBinanceSnapshot, normalizeOkxBook } = require('./workstation/apps/collector/src/ws/l2/normalizers.ts');
const { frameFromWorker } = require('./runtime/src/l2-capture.ts');
const { makeCheckpoint } = require('./runtime/src/l2-persistence.ts');
const {venue, early, snapshotAt} = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const binance = venue === 'binance';
const kernel = binance ? new BinanceL2Reconstructor() : new OkxL2Reconstructor();
const okx = (action, seqId, prevSeqId, bids) => ({arg:{channel:'books',instId:'BTC-USDT-SWAP'},action,data:[{ts:'700',seqId,prevSeqId,bids,asks:[['101','1']]}]});
const inputs = binance ? [
  [early,{e:'depthUpdate',s:'BTCUSDT',E:700,U:10,u:11,pu:9,b:[['99','9']],a:[]}],
  [900,{e:'depthUpdate',s:'BTCUSDT',E:700,U:12,u:12,pu:11,b:[['100','2']],a:[]}],
  [snapshotAt,{lastUpdateId:10,bids:[['100','1']],asks:[['101','1']]}]
] : [[700,okx('snapshot',10,-1,[['100','1']])], [early,okx('update',11,10,[['99','9']])], [900,okx('update',12,11,[['100','2']])]];
const records = inputs.map(([at,raw],i) => {
  const normalize = binance ? ('lastUpdateId' in raw ? normalizeBinanceSnapshot : normalizeBinanceDepth) : normalizeOkxBook;
  const fact = normalize(JSON.stringify(raw),{cycleId:'c1',receivedTime:String(at-1),availableTime:String(at),localFrameOrdinal:String(i+1)});
  const result = binance ? (fact.eventType==='snapshot' ? kernel.bootstrap(fact) : kernel.pushDelta(fact)) : kernel.apply(fact);
  if (!result.accepted) throw new Error(result.reason);
  return frameFromWorker(fact,String(i+1));
});
const view=kernel.book.view(), source=records.at(-1), native=view.latestNativeIntegrity;
const checkpoint=makeCheckpoint({venue,market_type:'perpetual',symbol:'BTCUSDT',venue_symbol:view.venueSymbol,cycle_id:'c1',
  checkpoint_time:Number(view.latestAvailableTime),latest_available_time:Number(view.latestAvailableTime),latest_received_time:Number(view.latestReceivedTime),
  source_frame_id:source.source_frame_id,source_fact_content_hash:source.fact_content_hash,source_stream_ordinal:source.stream_ordinal,
  native_sequence_watermark:native.finalUpdateId??native.seqId,
  bid_prices:view.bids.map(x=>x.priceText),bid_sizes:view.bids.map(x=>x.sizeText),ask_prices:view.asks.map(x=>x.priceText),ask_sizes:view.asks.map(x=>x.sizeText)},'LIVE');
console.log(JSON.stringify({records,checkpoint}));
'''
    data = json.loads(subprocess.check_output(['node', str(repo/'runtime/node_modules/tsx/dist/cli.mjs'),
        '--eval', code], input=json.dumps({'venue':venue, 'early':early_availability, 'snapshotAt':snapshot_availability}), text=True, cwd=repo,
        env=dict(os.environ, TSX_DISABLE_CACHE='1')))
    cp = data['checkpoint']
    assert cp['latest_available_time'] == 900 and cp['latest_received_time'] == 899
    assert cp['source_stream_ordinal'] == '3' and cp['native_sequence_watermark'] == '12'
    maximum = max(early_availability, snapshot_availability)
    assert max(r['available_time'] for r in data['records']) == maximum
    assert cp['bid_prices'] == ['100', '99'] and cp['bid_sizes'] == ['2', '9']
    if snapshot_availability >= 1000:
        root = tmp_path/'book'
        p.write_spool(_spool(tmp_path/'buffered.json', data['records'][:-1]), root)
        p.write_spool(_spool(tmp_path/'anchor.json', data['records'][-1:], [cp], created_at=2600), root)
    else:
        root = land(tmp_path, data['records'], [cp])
    trace = []
    views = replay(root, venue=venue, venue_symbol=cp['venue_symbol'], start_ms=1000, end_ms=1999,
                   authoritative=True, view=book_context_view, trace=trace)
    if maximum < 1000:
        assert len(views) == 1 and views[0]['total_depth'] == '12' and trace == []
    else:
        assert len(views) == len(trace)  # Every callback has normal-event provenance; no initial seed.
        if snapshot_availability < 1000 and early_availability <= 1999:
            assert len(trace) == 1
        assert all(v['available_time'] == early_availability for v in views)
    if snapshot_availability >= 1000:
        # A late REST anchor in its own part is skipped, not mistaken for a missing/corrupt source.
        assert views == [] and trace == []
        later_trace = []
        later = replay(root, venue=venue, venue_symbol=cp['venue_symbol'], start_ms=snapshot_availability,
                       end_ms=snapshot_availability+999, authoritative=True, view=book_context_view, trace=later_trace)
        assert len(later) == len(later_trace) == 1 and later[0]['total_depth'] == '12'
        assert later_trace[0]['trustBefore'] == 'AWAITING_SNAPSHOT' and later_trace[0]['trustAfter'] == 'LIVE'


def test_pre_anchor_control_at_boundary_cannot_be_hidden_by_checkpoint(tmp_path):
    source = _frame('2', event='snapshot', available_time=900)
    root = land(tmp_path, [_control('1', 'DISCONNECT', 1000), source], [checkpoint(source)])
    trace = []
    views = read(root, trace=trace)
    assert len(views) == len(trace) == 1
    assert views[0] == {'available_time':1000, 'book_trust':'AWAITING_SNAPSHOT'}


def test_compacted_checkpoint_selection_keeps_payloads_out_of_sort(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from backtest.discovery.data import l2_replay_reader as reader

    depth = 4096
    frames = [_frame(str(i+1), event='snapshot', available_time=900+i, seq_id=str(i+1),
                     bid_prices=[str(10000-j) for j in range(depth)], bid_sizes=[str(i+1)]+['1']*(depth-1),
                     ask_prices=[str(10001+j) for j in range(depth)], ask_sizes=['1']*depth) for i in range(80)]
    root = tmp_path/'book'
    checkpoints = [checkpoint(frame, created=901+i) for i, frame in enumerate(frames)]
    for i in range(2):
        p.write_spool(_spool(tmp_path/f'{i}.json', frames[i*40:(i+1)*40],
                             checkpoints[i*40:(i+1)*40], created_at=1000+i), root)
    assert p.compact_dataset(root, force=True)['compactions'] == 2

    connect = reader.duckdb.connect
    @contextmanager
    def constrained_connection():
        with connect() as db:
            def execute(sql, args=None):
                return db.execute(sql.replace("memory_limit='256MB'", "memory_limit='16MB'"), args)
            yield SimpleNamespace(execute=execute)
    monkeypatch.setattr(reader.duckdb, 'connect', constrained_connection)
    trace, metrics = [], {}
    assert read(root, view=lambda book, at: len(book.sides['bids']), trace=trace, metrics=metrics) == [depth]
    assert trace == [] and metrics['rows_materialized'] == 2
