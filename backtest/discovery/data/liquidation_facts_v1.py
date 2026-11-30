"""Independent exact liquidation/state facts; public source semantics audited 2026-09-17."""
from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal, localcontext
from typing import Any

import pyarrow as pa

VENUES = ('binance', 'okx', 'bybit')
INSTRUMENTS = ('BTCUSDT', 'ETHUSDT')
METADATA_VERSION = 'liquidation-source-audit-v1:2026-09-17'
DECIMAL = re.compile(r'-?\d+(?:\.\d+)?\Z')
COMMON = '''schema_version venue market_type instrument native_instrument identity_key identity_strength
exchange_event_time received_time received_monotonic_ns source_channel source_push_timestamp
raw_payload_hash raw_payload normalization_status normalization_reason source_metadata_version
source_coverage source_availability source_method source_cadence_ms capture_session message_ordinal
request_start_monotonic response_received_monotonic'''.split()
LIQUIDATION = '''liquidated_position_side execution_side native_event_id native_order_id native_trade_id
price price_semantics quantity_native quantity_native_unit quantity_base quantity_base_unit notional_quote
quote_currency mark_price index_price aggregation_mode quantity_semantics event_fingerprint
native_order_price native_order_quantity native_last_filled_quantity metadata_json'''.split()
STATE = '''open_interest_native open_interest_unit open_interest_base open_interest_quote_value
open_interest_value_currency open_interest_convention single_side_open_interest single_side_open_interest_value
mark_price index_price funding_rate funding_interval premium_or_basis state_update_type
open_interest_event_time mark_price_event_time index_price_event_time funding_rate_event_time'''.split()
TIMES = set('exchange_event_time received_time source_push_timestamp source_cadence_ms open_interest_event_time mark_price_event_time index_price_event_time funding_rate_event_time'.split())
SCHEMAS = {name: pa.schema([pa.field(k, pa.int64() if k in TIMES else pa.string()) for k in COMMON + extra],
                          metadata={b'schema_version': name.encode()})
           for name, extra in [('LiquidationFactV1', LIQUIDATION), ('DerivativeStateFactV1', STATE)]}


def decimal(value: Any, *, signed=False, positive=False) -> str:
    if not isinstance(value, str) or len(value) > 128 or not DECIMAL.fullmatch(value):
        raise ValueError('expected exact decimal string')
    d = Decimal(value)
    if (not signed and d < 0) or (positive and d <= 0):
        raise ValueError('decimal outside domain')
    return value


def optional_decimal(value: Any, *, signed=False) -> str | None:
    return None if value is None or value == '' else decimal(value, signed=signed)


def multiply(*values: str) -> str:
    with localcontext() as ctx:
        ctx.prec = 512
        result = Decimal(1)
        for value in values:
            result *= Decimal(decimal(value))
        return format(result, 'f')


def timestamp(value: Any) -> int:
    if isinstance(value, bool) or not re.fullmatch(r'\d{1,16}', str(value)):
        raise ValueError('invalid exchange timestamp')
    result = int(value)
    if not 0 < result < 253402300800000:
        raise ValueError('invalid exchange timestamp range')
    return result


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def instrument(native: str, venue: str) -> str | None:
    return next((s for s in INSTRUMENTS if native == (s[:-4] + '-USDT-SWAP' if venue == 'okx' else s)), None)


def normalize(envelope: dict) -> list[dict]:
    """One captured message, atomic validation. No mutable ticker cache/freshness fabrication."""
    venue = envelope['venue']
    if venue not in VENUES:
        raise ValueError('unsupported venue')
    raw = envelope['raw_payload']
    if not isinstance(raw, str) or len(raw.encode()) > 1048576:
        raise ValueError('invalid payload size')
    # Numeric factual fields must remain strings. JSON numbers fail decimal validation.
    payload = json.loads(raw)
    channel = envelope['source_channel']
    out = []

    def base(version, native, event_time, index, push=None):
        symbol = instrument(native, venue)
        if symbol is None:
            return None
        row = dict.fromkeys(SCHEMAS[version].names)
        row.update(schema_version=version, venue=venue, market_type='perp', instrument=symbol,
                   native_instrument=native, exchange_event_time=timestamp(event_time),
                   received_time=timestamp(envelope['received_time']), received_monotonic_ns=str(envelope['received_monotonic_ns']),
                   source_channel=channel, source_push_timestamp=None if push is None else timestamp(push),
                   raw_payload_hash=hashlib.sha256(raw.encode()).hexdigest(), raw_payload=raw,
                   normalization_status='NORMALIZED', source_metadata_version=METADATA_VERSION,
                   source_coverage='UNKNOWN', source_availability='AVAILABLE',
                   source_method=envelope['source_method'], source_cadence_ms=envelope['source_cadence_ms'],
                   capture_session=envelope['capture_session'], message_ordinal=str(envelope['message_ordinal']),
                   request_start_monotonic=envelope.get('request_start_monotonic'),
                   response_received_monotonic=envelope.get('response_received_monotonic'))
        if row['source_method'] not in ('WS', 'REST_POLL'):
            raise ValueError('invalid source method')
        for key in ('received_monotonic_ns', 'request_start_monotonic', 'response_received_monotonic'):
            if row[key] is not None and not re.fullmatch(r'\d+', row[key]):
                raise ValueError('invalid monotonic timestamp')
        if not isinstance(row['capture_session'], str) or not row['capture_session']:
            raise ValueError('missing observation identity')
        row['identity_key'] = digest([venue, channel, row['capture_session'], row['message_ordinal'], index])
        row['identity_strength'] = 'WEAK'
        return row

    def liquidation(native, item, i, event, push, execution, position, price, quantity, price_semantics, quantity_semantics):
        row = base('LiquidationFactV1', native, event, i, push)
        if row is None:
            return
        if execution not in ('BUY', 'SELL', 'UNKNOWN') or position not in ('LONG', 'SHORT', 'UNKNOWN'):
            raise ValueError('invalid liquidation side')
        price = decimal(price, positive=True)
        quantity = decimal(quantity)
        row.update(execution_side=execution, liquidated_position_side=position, price=price,
                   price_semantics=price_semantics, quantity_native=quantity,
                   quantity_native_unit='CONTRACT' if venue == 'okx' else row['instrument'][:-4],
                   quantity_base_unit=row['instrument'][:-4], quote_currency='USDT',
                   quantity_semantics=quantity_semantics, aggregation_mode='SOURCE_ORDER_SNAPSHOT' if venue == 'binance' else 'SOURCE_DETAILS',
                   source_coverage={'binance': 'SAMPLED', 'okx': 'UNKNOWN', 'bybit': 'FULL_AS_DOCUMENTED'}[venue],
                   source_availability='AVAILABLE' if venue == 'bybit' else 'SOURCE_LIMITED')
        if venue == 'okx':
            metadata = envelope.get('instrument_metadata', {}).get(native)
            row['metadata_json'] = json.dumps(metadata, sort_keys=True) if metadata else None
            if metadata and metadata.get('ctType') == 'linear' and metadata.get('ctValCcy') == row['quantity_base_unit'] and metadata.get('ctMult'):
                row['quantity_base'] = multiply(quantity, decimal(metadata['ctVal'], positive=True), decimal(metadata['ctMult'], positive=True))
            else:
                row.update(normalization_status='PARTIAL', normalization_reason='CONTRACT_METADATA_UNAVAILABLE')
        else:
            row['quantity_base'] = quantity
        if row['quantity_base'] is not None:
            row['notional_quote'] = multiply(price, row['quantity_base'])
        row['event_fingerprint'] = digest([venue, native, event, execution, position, price, quantity, push, item])
        row['identity_key'] = digest([row['event_fingerprint'], row['identity_key']])
        if venue == 'binance':
            row.update(native_order_price=decimal(item['p']), native_order_quantity=decimal(item['q']),
                       native_last_filled_quantity=decimal(item['l']))
        out.append(row)

    if venue == 'binance':
        p = payload.get('data', payload)
        if channel == 'forceOrder':
            if p.get('e') != 'forceOrder':
                raise ValueError('wrong liquidation event')
            o = p['o']
            if o['S'] not in ('BUY', 'SELL'):
                raise ValueError('invalid Binance side')
            liquidation(o['s'], o, 0, o['T'], p['E'], o['S'], 'LONG' if o['S'] == 'SELL' else 'SHORT',
                        o['ap'], o['z'], 'AVERAGE_FILL', 'CUMULATIVE_FILLED_ORDER_SNAPSHOT')
        elif channel == 'openInterest':
            r = base('DerivativeStateFactV1', p['symbol'], p['time'], 0)
            if r:
                r.update(open_interest_native=decimal(p['openInterest']), open_interest_unit='UNKNOWN',
                         open_interest_convention='TOTAL_UNSPECIFIED_COUNTING', open_interest_event_time=r['exchange_event_time'],
                         state_update_type='SNAPSHOT', normalization_status='PARTIAL', normalization_reason='OI_UNIT_UNDOCUMENTED')
                out.append(r)
        elif channel == 'markPrice':
            if p.get('e') != 'markPriceUpdate':
                raise ValueError('wrong mark event')
            r = base('DerivativeStateFactV1', p['s'], p['E'], 0, p['E'])
            if r:
                r.update(mark_price=decimal(p['p'], positive=True), index_price=decimal(p['i'], positive=True),
                         funding_rate=decimal(p['r'], signed=True), state_update_type='SNAPSHOT',
                         mark_price_event_time=r['exchange_event_time'], index_price_event_time=r['exchange_event_time'],
                         funding_rate_event_time=r['exchange_event_time'])
                out.append(r)
        else:
            raise ValueError('unknown Binance channel')
    elif venue == 'okx':
        if payload.get('arg', {}).get('channel') != channel or not isinstance(payload.get('data'), list):
            raise ValueError('invalid OKX channel/data')
        for i, p in enumerate(payload['data']):
            if instrument(p.get('instId'), venue) is None:
                continue  # The public liquidation subscription is SWAP-wide.
            if p.get('instType') != 'SWAP':
                raise ValueError('not a perpetual instrument')
            if channel == 'liquidation-orders':
                if not isinstance(p.get('details'), list):
                    raise ValueError('missing liquidation details')
                for j, item in enumerate(p['details']):
                    if item['side'] not in ('buy', 'sell') or item['posSide'] not in ('long', 'short', 'net'):
                        raise ValueError('invalid OKX sides')
                    pos = item['posSide'].upper() if item['posSide'] != 'net' else 'UNKNOWN'
                    exe = item['side'].upper()
                    if (pos, exe) in (('LONG', 'BUY'), ('SHORT', 'SELL')):
                        raise ValueError('conflicting OKX position/execution side')
                    liquidation(p['instId'], item, f'{i}:{j}', item['ts'], None, exe, pos,
                                item['bkPx'], item['sz'], 'LIQUIDATION_ACCOUNT_TRANSFER_MARK', 'LIQUIDATED_CONTRACTS')
            elif channel == 'open-interest':
                r = base('DerivativeStateFactV1', p['instId'], p['ts'], i)
                r.update(open_interest_native=decimal(p['oi']), open_interest_unit='CONTRACT',
                         open_interest_base=decimal(p['oiCcy']), open_interest_quote_value=decimal(p['oiUsd']),
                         open_interest_value_currency='USD', open_interest_convention='TOTAL_UNSPECIFIED_COUNTING',
                         open_interest_event_time=r['exchange_event_time'], state_update_type='SNAPSHOT')
                out.append(r)
            else:
                raise ValueError('unknown OKX channel')
    else:
        if not isinstance(payload.get('topic'), str) or payload['topic'].split('.')[0] != channel:
            raise ValueError('invalid Bybit channel')
        if channel == 'allLiquidation':
            if not isinstance(payload.get('data'), list):
                raise ValueError('expected Bybit liquidation array')
            for i, p in enumerate(payload['data']):
                if p['S'] not in ('Buy', 'Sell'):
                    raise ValueError('invalid Bybit position side')
                if payload['topic'] != 'allLiquidation.' + p['s']:
                    raise ValueError('Bybit topic instrument mismatch')
                liquidation(p['s'], p, i, p['T'], payload['ts'], 'SELL' if p['S'] == 'Buy' else 'BUY',
                            'LONG' if p['S'] == 'Buy' else 'SHORT', p['p'], p['v'], 'BANKRUPTCY', 'EXECUTED_SIZE')
        elif channel == 'tickers':
            p = payload['data']
            if payload.get('type') not in ('snapshot', 'delta') or payload['topic'] != 'tickers.' + p['symbol']:
                raise ValueError('invalid ticker envelope')
            r = base('DerivativeStateFactV1', p['symbol'], payload['ts'], 0, payload['ts'])
            if r:
                # Sparse deltas are facts. No carry-forward masquerading as a new OI observation.
                r.update(open_interest_native=optional_decimal(p.get('openInterest')), open_interest_unit=r['instrument'][:-4],
                         open_interest_base=optional_decimal(p.get('openInterest')),
                         open_interest_quote_value=optional_decimal(p.get('openInterestValue')),
                         open_interest_value_currency='USDT', open_interest_convention='BOTH_SIDES',
                         single_side_open_interest=optional_decimal(p.get('singleOpenInterest')),
                         single_side_open_interest_value=optional_decimal(p.get('singleOpenInterestValue')),
                         mark_price=optional_decimal(p.get('markPrice')), index_price=optional_decimal(p.get('indexPrice')),
                         funding_rate=optional_decimal(p.get('fundingRate'), signed=True),
                         funding_interval=optional_decimal(p.get('fundingIntervalHour')),
                         premium_or_basis=optional_decimal(p.get('basisRate'), signed=True), state_update_type=payload['type'].upper())
                for field in ('open_interest', 'mark_price', 'index_price', 'funding_rate'):
                    if r['open_interest_native' if field == 'open_interest' else field] is not None:
                        r[field + '_event_time'] = r['exchange_event_time']
                if any(r[k] is not None for k in ('open_interest_native', 'open_interest_quote_value',
                        'single_side_open_interest', 'single_side_open_interest_value', 'mark_price',
                        'index_price', 'funding_rate', 'funding_interval', 'premium_or_basis')):
                    out.append(r)
        else:
            raise ValueError('unknown Bybit channel')
    return out
