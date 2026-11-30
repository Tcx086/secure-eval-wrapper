"""Derived measurements only. No causal labels or authoritative-row mutation."""
from __future__ import annotations

from decimal import Decimal, localcontext
from pathlib import Path
from typing import Iterable

from backtest.discovery.data.liquidation_landing_v1 import committed_rows


class LiquidationPressureReaderV1:
    def __init__(self, roots=()):
        self.roots = tuple(Path(root).resolve() for root in roots)

    def read(self, start: int, end: int, window_ms=5000, *, context=(), max_rows=500000):
        return self.windows((r for root in self.roots for r in committed_rows(root)), start, end,
                            window_ms, context=context, max_rows=max_rows)

    def windows(self, rows: Iterable[dict], start: int, end: int, window_ms=5000, *, context=(), max_rows=500000):
        if window_ms not in (1000, 5000, 60000) or end <= start or end - start > 3600000:
            raise ValueError('supported windows: 1s/5s/1m, at most one hour per query')
        groups = {}
        count = 0
        for row in rows:
            if not start <= row['received_time'] < end:
                continue
            count += 1
            if count > max_rows:
                raise ValueError('research row budget exceeded; split query')
            at = start + (row['received_time'] - start) // window_ms * window_ms
            key = (row['venue'], row['instrument'], at)
            g = groups.setdefault(key, {'venue': key[0], 'instrument': key[1], 'window_start': at,
                'window_end': min(at + window_ms, end), 'window_ms': window_ms,
                'observed_liquidation_rows': 0, 'long_liquidation_count': 0, 'short_liquidation_count': 0,
                'unknown_position_count': 0, 'unknown_position_notional': Decimal(0), 'long_liquidation_base_size': Decimal(0), 'short_liquidation_base_size': Decimal(0),
                'long_liquidation_notional': Decimal(0), 'short_liquidation_notional': Decimal(0),
                'gross_liquidation_notional': Decimal(0), 'net_liquidation_pressure': Decimal(0),
                'coverage': set(), 'coverage_semantics': set(), 'price_semantics': set(), 'quantity_semantics': set(), 'aggregation_mode': set(), 'identity_strength': set(), '_oi': None, '_price': None,
                '_missing_base': set(), '_missing_notional': set(), '_prior': None})
            if row['schema_version'] == 'LiquidationFactV1':
                g['observed_liquidation_rows'] += 1
                for k in ('source_coverage', 'price_semantics', 'quantity_semantics', 'aggregation_mode', 'identity_strength'):
                    g[{'source_coverage': 'coverage'}.get(k, k)].add(row[k])
                g['coverage_semantics'].add({'binance': 'SAMPLED_CUMULATIVE_FORCE_ORDER_SNAPSHOTS',
                    'okx': 'LIMITED_LIQUIDATION_ORDER_COVERAGE', 'bybit': 'FULL_AS_DOCUMENTED'}[row['venue']])
                side = row['liquidated_position_side'].lower()
                if side not in ('long', 'short'):
                    g['unknown_position_count'] += 1
                    if row['notional_quote'] is None:
                        g['unknown_position_notional'] = None
                    elif g['unknown_position_notional'] is not None:
                        with localcontext() as ctx:
                            ctx.prec = 512
                            g['unknown_position_notional'] += Decimal(row['notional_quote'])
                else:
                    g[f'{side}_liquidation_count'] += 1
                    for field, raw, missing in [('base_size', 'quantity_base', '_missing_base'), ('notional', 'notional_quote', '_missing_notional')]:
                        if row[raw] is None:
                            g[missing].add(side)
                        else:
                            with localcontext() as ctx:
                                ctx.prec = 512
                                g[f'{side}_liquidation_{field}'] += Decimal(row[raw])
            else:
                event = row.get('open_interest_event_time')
                if row.get('open_interest_native') is not None and event is not None:
                    if g['_oi'] is None or (event, row['received_time']) > (g['_oi']['open_interest_event_time'], g['_oi']['received_time']):
                        g['_oi'] = row
                if row.get('mark_price') is not None:
                    if g['_price'] is None or row['mark_price_event_time'] > g['_price']['mark_price_event_time']:
                        g['_price'] = row
        contexts = {}
        for item in context:
            # Caller joins existing trade/L2 research-reader output; no copied authoritative facts.
            expected_end = min(item['window_start'] + window_ms, end)
            if (not start <= item['window_start'] < end or (item['window_start']-start) % window_ms
                    or item['window_end'] != expected_end or item['available_time'] >= expected_end):
                raise ValueError('noncausal/out-of-range research context')
            key = (item['venue'], item['instrument'], item['window_start'])
            if key in contexts:
                raise ValueError('duplicate market context')
            contexts[key] = item
        previous_oi, first_oi, previous_price = {}, {}, {}
        output = []
        for key, g in sorted(groups.items()):
            lane = key[:2]
            g['oi_level'] = g['oi_delta'] = g['oi_pct_delta'] = g['rolling_oi_change'] = None
            g['oi_unit'] = g['oi_convention'] = g['oi_age_ms'] = g['oi_source_cadence_ms'] = None
            oi = g['_oi']
            if oi:
                cadence = oi['source_cadence_ms']
                age = g['window_end'] - oi['open_interest_event_time']
                g.update(oi_level=oi['open_interest_native'], oi_unit=oi['open_interest_unit'],
                         oi_convention=oi['open_interest_convention'], oi_age_ms=age, oi_source_cadence_ms=cadence)
                prev = previous_oi.get(lane)
                eligible = oi['open_interest_unit'] not in (None, 'UNKNOWN') and cadence is not None and window_ms >= cadence and 0 <= age <= max(2 * cadence, window_ms)
                if eligible and prev and 0 < oi['open_interest_event_time'] - prev['open_interest_event_time'] <= 2 * window_ms:
                    if (oi['open_interest_unit'], oi['open_interest_convention']) == (prev['open_interest_unit'], prev['open_interest_convention']):
                        with localcontext() as ctx:
                            ctx.prec = 512
                            delta = Decimal(oi['open_interest_native']) - Decimal(prev['open_interest_native'])
                            g['oi_delta'] = format(delta, 'f')
                            if Decimal(prev['open_interest_native']):
                                g['oi_pct_delta'] = format(delta / Decimal(prev['open_interest_native']) * 100, 'f')
                            first_oi.setdefault(lane, prev)
                            g['rolling_oi_change'] = format(Decimal(oi['open_interest_native']) - Decimal(first_oi[lane]['open_interest_native']), 'f')
                if eligible:
                    previous_oi[lane] = oi
                else:
                    previous_oi.pop(lane, None); first_oi.pop(lane, None)
            g['price_return'] = None
            if g['_price']:
                p = g['_price']
                prev = previous_price.get(lane)
                if prev and p['mark_price_event_time'] > prev['mark_price_event_time'] and Decimal(prev['mark_price']):
                    with localcontext() as ctx:
                        ctx.prec = 64
                        g['price_return'] = format(Decimal(p['mark_price']) / Decimal(prev['mark_price']) - 1, 'f')
                previous_price[lane] = p
            for side in ('long', 'short'):
                if side in g['_missing_base']: g[f'{side}_liquidation_base_size'] = None
                if side in g['_missing_notional']: g[f'{side}_liquidation_notional'] = None
            longs, shorts = g['long_liquidation_notional'], g['short_liquidation_notional']
            if g['unknown_position_notional'] is None or longs is None or shorts is None:
                g['gross_liquidation_notional'] = g['net_liquidation_pressure'] = None
            else:
                with localcontext() as ctx:
                    ctx.prec = 512
                    g['gross_liquidation_notional'] = longs + shorts + g['unknown_position_notional']
                    g['net_liquidation_pressure'] = None if g['unknown_position_count'] else shorts - longs  # Positive = forced buying support.
            if not g['observed_liquidation_rows']:
                # Absence of a liquidation record does not establish a healthy quiet feed.
                for k in list(g):
                    if 'liquidation_count' in k or 'liquidation_base_size' in k or 'liquidation_notional' in k or k == 'net_liquidation_pressure':
                        g[k] = None
            g['measurement_status'] = 'OBSERVED_SOURCE_RECORDS_ONLY' if g['observed_liquidation_rows'] else 'LIQUIDATION_COVERAGE_UNAVAILABLE'
            g['evidence_state'] = 'INSUFFICIENT_EVIDENCE'  # V1 exports measurements; no intuitive thresholds.
            context_row = contexts.get(key, {})
            if context_row.get('price_return') is not None:
                g['price_return'] = context_row['price_return']
            for field in ('signed_aggressive_trade_flow', 'spread', 'depth_unit', 'spread_unit', 'top10_bid_depth', 'top10_ask_depth', 'total_depth', 'book_imbalance'):
                g[field] = context_row.get(field)
            for k in list(g):
                if k.startswith('_'): del g[k]
                elif isinstance(g[k], Decimal): g[k] = format(g[k], 'f')
                elif isinstance(g[k], set): g[k] = sorted(g[k])
            output.append(g)
        return output


def book_context_view(book, at):
    """Opt-in view of the existing trusted replay kernel; never another copy of L2 facts."""
    from heapq import nlargest, nsmallest
    row = {'available_time': at, 'book_trust': book.trust}
    if book.trust != 'LIVE':
        return row
    with localcontext() as ctx:
        ctx.prec = 512
        bids, asks = book.sides['bids'], book.sides['asks']
        bid = sum((Decimal(bids[p][1]) for p in nlargest(10, bids)), Decimal(0))
        ask = sum((Decimal(asks[p][1]) for p in nsmallest(10, asks)), Decimal(0))
        total = sum((Decimal(v[1]) for side in book.sides.values() for v in side.values()), Decimal(0))
        row.update(depth_unit='CONTRACT' if book.venue == 'okx' else 'BASE', spread_unit='QUOTE',
                   spread=format(min(asks) - max(bids), 'f'), top10_bid_depth=format(bid, 'f'),
                   top10_ask_depth=format(ask, 'f'), total_depth=format(total, 'f'),
                   book_imbalance=format((bid - ask) / (bid + ask), 'f') if bid + ask else None)
    return row


def market_context(*, l2_root, loaded_trades, venue, instrument, start, end, window_ms=5000):
    """Join the existing L2 replay and verified trade snapshot readers on available time.

    loaded_trades is load_verified_snapshot(...) output. Its quality gate is respected.
    Book depth retains native captured units (OKX contracts); total_depth sums all captured levels.
    Signed trade flow is base size; the existing research primitive uses float (derived only).
    """
    from collections import defaultdict
    from datetime import datetime, timezone
    from backtest.discovery.data.l2_replay_reader import replay
    from backtest.discovery.identity import semantic_id
    from backtest.discovery.research.features import evaluate_trade_feature
    from backtest.discovery.validation import utc_datetime
    if window_ms not in (1000, 5000, 60000) or not 0 < end - start <= 3600000:
        raise ValueError('invalid context window')
    native = instrument[:-4] + '-USDT-SWAP' if venue == 'okx' else instrument
    books = replay(Path(l2_root).resolve(), venue=venue, venue_symbol=native, start_ms=start, end_ms=end-1,
                   authoritative=True, view=book_context_view) if l2_root is not None else []
    # Replay ordering follows native stream ordinal, never blindly reorders facts by exchange time.
    windows = {}
    for book in books:
        at = book['available_time']
        if start <= at < end:
            windows[start + (at-start)//window_ms*window_ms] = book
    buckets = defaultdict(list)
    if loaded_trades is not None:
        if not loaded_trades.verified or not loaded_trades.eligibility.descriptive_eligible:
            raise ValueError('trade snapshot is not verified/descriptively eligible')
        if len(loaded_trades.observations) > 500000:
            raise ValueError('trade context budget exceeded; split snapshot')
        for obs in loaded_trades.observations:
            if obs.venue.value.lower() != venue or obs.instrument_id != native or obs.market_type.value != 'PERPETUAL':
                continue
            at = int(utc_datetime(obs.available_time, field='available_time').timestamp()*1000)
            if start <= at < end:
                buckets[start + (at-start)//window_ms*window_ms].append(obs)
    out = []
    for at in range(start, end, window_ms):
        stop = min(at + window_ms, end)
        row = {'venue':venue, 'instrument':instrument, 'window_start':at, 'window_end':stop, 'available_time':at}
        # No arbitrary forward filling of a book absent from the window.
        book = windows.get(at)
        if book:
            row.update(book)
        trades = buckets.get(at, [])
        if trades:
            for primitive, key in [('SIGNED_TRADE_FLOW','signed_aggressive_trade_flow'),('SIMPLE_RETURN','price_return')]:
                point = evaluate_trade_feature(trades, feature_id=semantic_id('feature', {'pressure_context':primitive}),
                    primitive=primitive, evaluation_time=datetime.fromtimestamp((stop-1)/1000, timezone.utc),
                    lookback_seconds=(stop-at)/1000, research_clock='AVAILABLE_TIME')
                row[key] = point.value
                row['available_time'] = max(row['available_time'], int(utc_datetime(point.available_time, field='available_time').timestamp()*1000))
        out.append(row)
    return out

def aggregate_compatible_oi(windows, *, instrument, unit, convention):
    """Explicit native-unit boundary. Contract multipliers are venue-specific: never sum them.

    Call with one window per venue; unlike/UNKNOWN conventions and units are excluded.
    No valuation or base conversion is inferred here.
    """
    if unit not in ('BTC', 'ETH') or instrument != unit + 'USDT' or convention in (None, 'UNKNOWN', 'TOTAL_UNSPECIFIED_COUNTING'):
        raise ValueError('cross-venue OI needs a proven base unit and counting convention')
    rows = list(windows)
    if len({(r['window_start'], r['window_end']) for r in rows}) > 1 or len({r['venue'] for r in rows}) != len(rows):
        raise ValueError('one aligned observation per venue required')
    included, excluded = [], []
    for row in rows:
        compatible = (row['instrument'], row['oi_unit'], row['oi_convention']) == (instrument, unit, convention)
        (included if compatible and row['oi_level'] is not None else excluded).append(row)
    with localcontext() as ctx:
        ctx.prec = 512
        total = format(sum((Decimal(r['oi_level']) for r in included), Decimal(0)), 'f') if included else None
    return {'open_interest': total, 'unit': unit, 'convention': convention,
            'included_venues': sorted(r['venue'] for r in included),
            'excluded_venues': sorted(r['venue'] for r in excluded)}
