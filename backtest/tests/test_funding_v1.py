import hashlib
import json
from pathlib import Path
import urllib.error

import pytest

from backtest.discovery.data.funding_v1 import (CHANNELS, HISTORY, INSTRUMENTS, LIVE, REALIZED,
    committed_rows, land, normalize, quality, verify_marker)
from backtest.discovery.data.funding_history_v1 import DAY, PublicClient, backfill, request_spec
from backtest.discovery.data.v2_manifest import expected_segments, load_manifest

T = 1791590400000  # 2026-10-10T00:00:00Z
HOUR = 3_600_000


def envelope(venue='binance', *, history=False, rate='-0.000012500', time=T, received=T + DAY):
    if venue == 'binance':
        payload = [dict(symbol='BTCUSDT', fundingRate=rate, fundingTime=time, markPrice='60000')] if history else dict(
            e='markPriceUpdate', s='BTCUSDT', E=time, r=rate, T=time + HOUR, p='60000')
    elif venue == 'okx':
        item = dict(instId='BTC-USDT-SWAP', instType='SWAP', fundingTime=str(time), formulaType='withRate',
                    fundingRate='0.999' if history else rate, method='current_period')
        if history:
            item['realizedRate'] = rate
        else:
            item.update(ts=str(time - 100), nextFundingTime=str(time + 4 * HOUR), settState='settled', settFundingRate='0.002')
        payload = dict(code='0', data=[item]) if history else dict(arg=dict(channel='funding-rate', instId=item['instId']), data=[item])
    else:
        payload = [dict(coin='BTC', fundingRate=rate, time=time, premium='0.0')] if history else [
            dict(universe=[dict(name='BTC'), dict(name='ETH')]), [dict(funding=rate), dict(funding='0.000000000000000001')]]
    env = dict(venue=venue, source_channel=HISTORY[venue] if history else CHANNELS[venue],
               source_method='REST_BACKFILL' if history else 'REST_POLL' if venue == 'hyperliquid' else 'WS',
               raw_payload=json.dumps(payload), received_time=received, capture_session='fixture', message_ordinal='1')
    if history:
        env['request'] = dict(instrument=INSTRUMENTS[venue][0], start_ms=time, end_ms=time + DAY - 1,
                              started_ms=received - 100, url=HISTORY[venue], body=None)
    return env


def spool(root, env, name='input'):
    pending = root / 'spool/pending'
    pending.mkdir(parents=True, exist_ok=True)
    (pending / f'{name}.json').write_text(json.dumps(dict(schema_version='funding-spool-v1', envelopes=[env])))
    return pending


@pytest.mark.parametrize('venue', INSTRUMENTS)
@pytest.mark.parametrize('history', [False, True])
def test_parsing_causality_and_exact_decimal(venue, history):
    env = envelope(venue, history=history)
    row = normalize(env)[0]
    assert row['rate'] == '-0.000012500'
    assert row['observation_type'] == (REALIZED if history else LIVE)
    assert row['available_time_ms'] == row['received_time_ms'] == T + DAY
    assert row['publication_time_ms'] is None
    assert row['raw_sha256'] == hashlib.sha256(env['raw_payload'].encode()).hexdigest()
    if venue == 'okx':
        native = json.loads(row['native_json'])
        assert native['formulaType'] == 'withRate'
        if history:
            assert native['fundingRate'] == '0.999' and native['realizedRate'] == row['rate']
        else:
            assert native['settFundingRate'] == '0.002' and row['observation_type'] == LIVE
    if venue == 'hyperliquid':
        assert row['funding_interval_ms'] == HOUR
    elif venue == 'okx' and not history:
        assert row['funding_interval_ms'] == 4 * HOUR
    else:
        assert row['funding_interval_ms'] is None


def test_interval_changes_zero_negative_and_future_clock():
    env = envelope('okx', rate='0')
    p = json.loads(env['raw_payload'])
    p['data'][0]['nextFundingTime'] = str(T + HOUR)
    env['raw_payload'] = json.dumps(p)
    assert normalize(env)[0]['funding_interval_ms'] == HOUR
    assert normalize(env)[0]['rate'] == '0'
    env = envelope(time=T + DAY + 100)
    assert normalize(env)[0]['available_time_ms'] == T + DAY + 100


@pytest.mark.parametrize('change', ['numeric_rate', 'instrument', 'identity', 'future_settlement', 'unknown_realized'])
def test_trust_boundaries_fail_closed(change):
    env = envelope('okx', history=True)
    p = json.loads(env['raw_payload'])
    if change == 'numeric_rate': p['data'][0]['realizedRate'] = 0.1
    if change == 'instrument': p['data'][0]['instId'] = 'BTC-USD-SWAP'
    if change == 'identity': env['source_channel'] = 'unofficial'
    if change == 'future_settlement': p['data'][0]['fundingTime'] = str(T + 2 * DAY)
    if change == 'unknown_realized': p['data'][0]['realizedRate'] = ''
    env['raw_payload'] = json.dumps(p)
    with pytest.raises(ValueError): normalize(env)


def test_immutable_evidence_duplicates_revisions_restart_and_as_of(tmp_path):
    env = envelope(history=True)
    pending = spool(tmp_path, env)
    assert land(tmp_path, pending)['rows_written'] == 1
    before = {p: p.read_bytes() for p in (tmp_path / 'commits').glob('*.json')}
    env['received_time'] += 1000
    env['request']['started_ms'] += 1000
    spool(tmp_path, env, 'second')
    assert land(tmp_path, pending)['duplicates'] == 1
    revised = envelope(history=True, rate='0')
    spool(tmp_path, revised, 'revision')
    assert land(tmp_path, pending)['conflicts'] == 1
    assert len(list(committed_rows(tmp_path))) == 2
    assert list(committed_rows(tmp_path, as_of_ms=T + HOUR)) == []
    assert len(list((tmp_path / 'evidence').glob('*.json'))) == 3
    assert all(p.read_bytes() == content for p, content in before.items())
    (tmp_path / 'funding-index.sqlite').unlink()
    spool(tmp_path, revised, 'restart')
    assert land(tmp_path, pending)['duplicates'] == 1


@pytest.mark.parametrize('stage', ['after_parquet_publish', 'before_commit_marker', 'before_ack'])
def test_crash_recovery_has_no_unmarked_authority(tmp_path, stage):
    pending = spool(tmp_path, envelope(history=True))
    def fail(point):
        if point == stage: raise RuntimeError('injected crash')
    with pytest.raises(RuntimeError): land(tmp_path, pending, fault=fail)
    assert list(pending.glob('*.json'))
    assert len(list(committed_rows(tmp_path))) == (1 if stage == 'before_ack' else 0)
    land(tmp_path, pending)
    assert len(list(committed_rows(tmp_path))) == 1
    assert not list(pending.glob('*.json'))


def test_rejections_and_tampering_are_observable(tmp_path):
    env = envelope(history=True); env['source_channel'] = 'wrong'
    pending = spool(tmp_path, env)
    assert land(tmp_path, pending)['rejections'] == 1
    assert list(committed_rows(tmp_path)) == []
    path = next((tmp_path / 'commits').glob('*.json'))
    marker = json.loads(path.read_text())
    verify_marker(tmp_path, marker)
    marker['rows_written'] = 1
    with pytest.raises(ValueError, match='hash mismatch'): verify_marker(tmp_path, marker)
    path = next((tmp_path / 'evidence').glob('*.json'))
    path.write_text('{}')
    with pytest.raises(ValueError): list(committed_rows(tmp_path))


def test_quality_reports_known_missing_unknown_schedules_and_delays(tmp_path):
    # An observed OKX target supplies evidence of a missing settlement without guessing an 8h schedule.
    pending = spool(tmp_path, envelope('okx', time=T + HOUR), 'target')
    spool(tmp_path, envelope('hyperliquid', history=True, time=T + 76), 'settled')
    land(tmp_path, pending)
    report = quality(tmp_path, T, T + 2 * HOUR, now_ms=T + DAY)
    okx = next(s for s in report['sources'] if s['venue'] == 'okx' and s['instrument'].startswith('BTC'))
    assert okx['missing_settlement_times_ms'] == [T + HOUR]
    hl = next(s for s in report['sources'] if s['venue'] == 'hyperliquid' and s['instrument'] == 'BTC')
    assert hl['missing_settlement_times_ms'] == [T + HOUR, T + 2 * HOUR]
    assert hl['delayed_or_retrospective'] == 1
    assert next(s for s in report['sources'] if s['venue'] == 'binance')['coverage'] == 'UNKNOWN'
    assert report['production_coverage_certified'] is False


class FixtureClient:
    def __init__(self): self.calls = []
    def fetch(self, venue, instrument, start, end):
        self.calls.append((start, end))
        env = envelope(venue, history=True, time=start, received=T + 3 * DAY)
        env['request'].update(start_ms=start, end_ms=end)
        return env


def test_checkpoint_bounds_and_recovery_after_commit(tmp_path):
    client = FixtureClient()
    def crash(_): raise RuntimeError('checkpoint crash')
    with pytest.raises(RuntimeError):
        backfill(tmp_path, 'binance', 'BTCUSDT', T, T + 2 * DAY - 1, client=client, now_ms=T + 3 * DAY, fault=crash)
    assert len(list(committed_rows(tmp_path))) == 1
    result = backfill(tmp_path, 'binance', 'BTCUSDT', T, T + 2 * DAY - 1, client=client, now_ms=T + 3 * DAY, max_pages=1)
    assert result['status'] == 'INCOMPLETE'
    result = backfill(tmp_path, 'binance', 'BTCUSDT', T, T + 2 * DAY - 1, client=client, now_ms=T + 3 * DAY)
    assert result['cursor_ms'] == T + 2 * DAY
    assert len(list(committed_rows(tmp_path))) == 2
    count = len(client.calls)
    backfill(tmp_path, 'binance', 'BTCUSDT', T, T + 2 * DAY - 1, client=client, now_ms=T + 3 * DAY)
    assert len(client.calls) == count
    for start, end in client.calls: assert end - start < DAY


def test_official_requests_and_rate_limit_retry_bounds():
    assert 'limit=1000' in request_spec('binance', 'BTCUSDT', T, T + HOUR)[0]
    assert 'limit=400' in request_spec('okx', 'BTC-USDT-SWAP', T, T + HOUR)[0]
    assert request_spec('hyperliquid', 'ETH', T, T + HOUR)[1]['type'] == 'fundingHistory'
    calls, waits = [], []
    def opener(request, **kwargs):
        calls.append(request)
        raise urllib.error.HTTPError(request.full_url, 429, 'limited', {'Retry-After': '7'}, None)
    client = PublicClient(opener=opener, sleep=waits.append, monotonic=lambda: 0)
    with pytest.raises(urllib.error.HTTPError): client.fetch('binance', 'BTCUSDT', T, T + HOUR)
    assert len(calls) == 4 and waits[1:] == [7, 7, 7]
    def blocked(request, **kwargs):
        raise urllib.error.HTTPError(request.full_url, 418, 'blocked', {'Retry-After': '120'}, None)
    with pytest.raises(RuntimeError, match='rerun later'):
        PublicClient(opener=blocked, sleep=waits.append).fetch('binance', 'BTCUSDT', T, T + HOUR)


@pytest.mark.parametrize('venue', INSTRUMENTS)
def test_each_history_source_preserves_requested_and_obtained_windows(tmp_path, venue):
    result = backfill(tmp_path, venue, INSTRUMENTS[venue][0], T, T + HOUR, client=FixtureClient(), now_ms=T + 3 * DAY)
    assert result['requested_start_ms'] == T and result['requested_end_ms'] == T + HOUR
    assert result['obtained_min_ms'] == result['obtained_max_ms'] == T
    assert result['status'] == 'RETRIEVAL_FINISHED_COVERAGE_UNVERIFIED'
    marker = json.loads((tmp_path / result['last_marker_path']).read_text())
    assert marker['marker_hash'] == result['last_marker_hash']
    result['cursor_ms'] += HOUR
    next((tmp_path / 'checkpoints').glob('*.json')).write_text(json.dumps(result))
    with pytest.raises(ValueError, match='checksum'):
        backfill(tmp_path, venue, INSTRUMENTS[venue][0], T, T + HOUR, client=FixtureClient(), now_ms=T + 3 * DAY)


def test_empty_and_capped_responses_never_claim_coverage(tmp_path):
    class Empty(FixtureClient):
        def fetch(self, *args):
            env = super().fetch(*args); env['raw_payload'] = '[]'; return env
    result = backfill(tmp_path, 'binance', 'BTCUSDT', T, T + HOUR, client=Empty(), now_ms=T + 3 * DAY)
    assert result['obtained_min_ms'] is None
    assert result['status'].endswith('COVERAGE_UNVERIFIED')
    class Capped(FixtureClient):
        def fetch(self, *args):
            env = super().fetch(*args)
            payload = json.loads(env['raw_payload'])
            payload['data'] *= 400
            env['raw_payload'] = json.dumps(payload)
            return env
    capped = tmp_path / 'capped'
    with pytest.raises(ValueError, match='cap reached'):
        backfill(capped, 'okx', 'BTC-USDT-SWAP', T, T + HOUR, client=Capped(), now_ms=T + 3 * DAY)
    assert not list((capped / 'checkpoints').glob('*.json'))
    assert json.loads((capped / 'history-status.json').read_text())['cursor_ms'] == T


def test_read_only_research_and_native_certification_invariance(tmp_path, monkeypatch):
    manifest = load_manifest()
    assert sum(p['required'] for p in manifest['products']) == 16
    before = expected_segments(manifest, 'unchanged', T, T + DAY)
    pending = spool(tmp_path, envelope(history=True)); land(tmp_path, pending)
    files = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    monkeypatch.setenv('MICROSTRUCTURE_ROLE', 'RESEARCH')
    assert len(list(committed_rows(tmp_path))) == 1
    quality(tmp_path, T, T + HOUR, now_ms=T + DAY)
    with pytest.raises(PermissionError): land(tmp_path, pending)
    with pytest.raises(PermissionError): backfill(tmp_path, 'binance', 'BTCUSDT', T, T + HOUR, now_ms=T + DAY)
    assert files == {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    assert expected_segments(load_manifest(), 'unchanged', T, T + DAY) == before
