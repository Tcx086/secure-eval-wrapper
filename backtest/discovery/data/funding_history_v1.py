"""Opt-in, bounded public funding recovery. No network is used on import or by CI."""
from __future__ import annotations

import argparse
import calendar
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .funding_v1 import HISTORY, INSTRUMENTS, VERSION, epoch, hashed, land, normalize, quality, verify_marker
from .l2_persistence import _atomic_json, _compaction_lock, _within
from .node_role import require_factual_write

DAY = 86_400_000


def request_spec(venue, instrument, start, end):
    if venue not in INSTRUMENTS or instrument not in INSTRUMENTS[venue]:
        raise ValueError('unsupported funding market')
    if venue == 'hyperliquid':
        return 'https://api.hyperliquid.xyz/info', dict(type='fundingHistory', coin=instrument, startTime=start, endTime=end)
    params = dict(symbol=instrument, startTime=start, endTime=end, limit=1000) if venue == 'binance' else dict(
        instId=instrument, after=end + 1, before=start - 1, limit=400)
    return HISTORY[venue] + '?' + urllib.parse.urlencode(params), None


class PublicClient:
    def __init__(self, *, opener=urllib.request.urlopen, sleep=time.sleep, clock=time.time, monotonic=time.monotonic):
        self.opener, self.sleep, self.clock, self.monotonic = opener, sleep, clock, monotonic
        self.next_request = 0.0

    def fetch(self, venue, instrument, start, end):
        url, body = request_spec(venue, instrument, start, end)
        # One request every three seconds across all six markets, including retries.
        for attempt in range(4):
            self.sleep(max(0, self.next_request - self.monotonic()))
            self.next_request = self.monotonic() + 3
            started = int(self.clock() * 1000)
            request = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                             headers={'Content-Type': 'application/json', 'User-Agent': 'Factory-Funding-V1'})
            try:
                with self.opener(request, timeout=20) as response:
                    raw = response.read(1024 * 1024 + 1)
                received = int(self.clock() * 1000)
                if len(raw) > 1024 * 1024:
                    raise ValueError('funding response exceeds byte bound')
                return dict(venue=venue, source_channel=HISTORY[venue], source_method='REST_BACKFILL',
                            raw_payload=raw.decode('utf-8'), received_time=received,
                            capture_session='funding-history-v1', message_ordinal=str(start),
                            request=dict(url=url, body=body, instrument=instrument, start_ms=start, end_ms=end, started_ms=started))
            except urllib.error.HTTPError as error:
                if error.code not in (429, 418, 500, 502, 503, 504) or attempt == 3:
                    raise
                retry = error.headers.get('Retry-After', '')
                if retry:
                    try:
                        seconds = float(retry)
                    except ValueError:
                        from email.utils import parsedate_to_datetime
                        seconds = parsedate_to_datetime(retry).timestamp() - self.clock()
                    # Do not retry early when the server asks for a longer pause.
                    if seconds > 60:
                        raise RuntimeError('server retry delay exceeds bounded recovery; rerun later') from error
                    self.next_request = max(self.next_request, self.monotonic() + max(0, seconds))
                else:
                    self.next_request = max(self.next_request, self.monotonic() + (60 if error.code in (429, 418) else 2 ** attempt))
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt == 3:
                    raise
                self.next_request = max(self.next_request, self.monotonic() + 2 ** attempt)
        raise AssertionError('retry bound')


def _okx_limit(now):
    date = datetime.fromtimestamp(now / 1000, timezone.utc)
    month = date.month - 3
    year = date.year
    if month <= 0:
        month += 12
        year -= 1
    return int(date.replace(year=year, month=month, day=min(date.day, calendar.monthrange(year, month)[1])).timestamp() * 1000)


def backfill(root: Path, venue: str, instrument: str, start_ms: int, end_ms: int, *,
             max_pages=32, client=None, now_ms=None, fault=None):
    now = int(time.time() * 1000) if now_ms is None else epoch(now_ms)
    epoch(start_ms); epoch(end_ms)
    if not 0 <= end_ms - start_ms <= 93 * DAY or end_ms > now or not 1 <= max_pages <= 256:
        raise ValueError('invalid bounded recovery window')
    request_spec(venue, instrument, start_ms, end_ms)
    root = root.resolve()
    require_factual_write(root)
    root.mkdir(parents=True, exist_ok=True)
    client = client or PublicClient()
    job = dict(dataset_version=VERSION, venue=venue, instrument=instrument, requested_start_ms=start_ms, requested_end_ms=end_ms)
    key = hashed(job)
    checkpoint = root / 'checkpoints' / (key + '.json')
    with _compaction_lock(root, filename='funding-history.lock'):
        state = json.loads(checkpoint.read_text()) if checkpoint.exists() else dict(
            **job, effective_start_ms=max(start_ms, _okx_limit(now)) if venue == 'okx' else start_ms,
            cursor_ms=max(start_ms, _okx_limit(now)) if venue == 'okx' else start_ms,
            status='INCOMPLETE', pages=0, obtained_min_ms=None, obtained_max_ms=None)
        if any(state[k] != v for k, v in job.items()):
            raise ValueError('funding checkpoint identity mismatch')
        if checkpoint.exists():
            if state.get('checkpoint_hash') != hashed({k: v for k, v in state.items() if k != 'checkpoint_hash'}):
                raise ValueError('funding checkpoint checksum mismatch')
            if not state['effective_start_ms'] <= state['cursor_ms'] <= max(end_ms + 1, state['effective_start_ms']):
                raise ValueError('funding checkpoint cursor outside request')
            if state.get('last_marker_path'):
                marker = json.loads(_within(root, state['last_marker_path']).read_text())
                verify_marker(root, marker)
                if marker['marker_hash'] != state['last_marker_hash']:
                    raise ValueError('funding checkpoint marker mismatch')
        pending = root / 'spool' / 'history'
        # Land crash-left inputs before requesting another page. Checkpoint replay is deduplicated.
        while True:
            recovered = land(root, pending)
            if recovered['rejections']:
                raise ValueError('recovered funding rejection requires review')
            if not recovered['transport_inputs_disposed']:
                break
        try:
            for _ in range(max_pages):
                cursor = state['cursor_ms']
                if cursor > end_ms:
                    state['status'] = 'RETRIEVAL_FINISHED_COVERAGE_UNVERIFIED'
                    break
                # <=24h windows are below all response caps even if a venue switches to hourly.
                upper = min(end_ms, cursor + DAY - 1)
                env = client.fetch(venue, instrument, cursor, upper)
                spool_id = hashed(env)
                spool = pending / (spool_id + '.json')
                _atomic_json(spool, dict(schema_version='funding-spool-v1', envelopes=[env]))
                result = land(root, pending)
                if result['rejections']:
                    raise ValueError('funding history rejected; see immutable rejection evidence')
                rows = normalize(env)
                cap = {'binance': 1000, 'okx': 400, 'hyperliquid': 500}[venue]
                if len(rows) >= cap:
                    raise ValueError('response cap reached; narrow window before advancing checkpoint')
                for row in rows:
                    settlement = row['settlement_time_ms']
                    state['obtained_min_ms'] = min(state['obtained_min_ms'] or settlement, settlement)
                    state['obtained_max_ms'] = max(state['obtained_max_ms'] or settlement, settlement)
                state['pages'] += 1
                state['cursor_ms'] = upper + 1
                state['status'] = 'RETRIEVAL_FINISHED_COVERAGE_UNVERIFIED' if upper == end_ms else 'INCOMPLETE'
                state['last_retrieved_ms'] = env['received_time']
                state['last_marker_path'], state['last_marker_hash'] = result['marker_path'], result['marker_hash']
                if fault:
                    fault('before_checkpoint')
                state['checkpoint_hash'] = hashed({k: v for k, v in state.items() if k != 'checkpoint_hash'})
                _atomic_json(checkpoint, state)
        except Exception as error:
            _atomic_json(root / 'history-status.json', dict(**job, status='FAILED', reason=str(error)[:500], cursor_ms=state['cursor_ms']))
            raise
        state['checkpoint_hash'] = hashed({k: v for k, v in state.items() if k != 'checkpoint_hash'})
        _atomic_json(checkpoint, state)
        _atomic_json(root / 'history-status.json', state)
        return state


def utc_ms(text):
    date = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if date.tzinfo is None:
        raise ValueError('timestamps require an explicit UTC offset')
    return int(date.timestamp() * 1000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('backfill', 'quality'))
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--venue', choices=INSTRUMENTS)
    parser.add_argument('--instrument')
    parser.add_argument('--start', default='2026-10-10T00:00:00Z')
    parser.add_argument('--end', help='inclusive UTC end, defaults to current retrieval time')
    parser.add_argument('--max-pages', type=int, default=32)
    parser.add_argument('--enable', action='store_true')
    args = parser.parse_args()
    now = int(time.time() * 1000)
    start, end = utc_ms(args.start), utc_ms(args.end) if args.end else now
    if args.command == 'quality':
        result = quality(args.root, start, end, now_ms=now)
    else:
        if not args.enable or not args.venue or not args.instrument:
            parser.error('backfill requires --enable, --venue and --instrument')
        result = backfill(args.root, args.venue, args.instrument, start, end, max_pages=args.max_pages)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
