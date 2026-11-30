"""Read Factory matching-event and option-BBO segments without mixing aggregates.

Only checksum-published segments are visible. Live .open files and unfinished
compressions are deliberately excluded. Decimal preserves monetary precision.
"""
from decimal import Decimal
import gzip
import hashlib
import json
from pathlib import Path
from math import isfinite


def iter_envelopes(root, *, verify=True):
    root = Path(root)
    for receipt in sorted((root / 'archive').glob('*/*.manifest.json')):
        meta = json.loads(receipt.read_text())
        if meta.get('schema_version') != 'factory-market-detail-segment-v1':
            raise ValueError('invalid segment receipt')
        filename = meta['file']
        if Path(filename).name != filename or not filename.endswith('.jsonl.gz'):
            raise ValueError('invalid segment path')
        file = receipt.parent / filename
        if file.is_symlink() or file.stat().st_size != meta['bytes']:
            raise ValueError('invalid segment size/path')
        if verify:
            with file.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if digest != meta['sha256']:
                raise ValueError('segment checksum mismatch')
        count = 0
        with gzip.open(file, 'rt') as stream:
            for line in stream:
                row = json.loads(line)
                if row.get('schema_version') != 'factory-market-detail-v1':
                    raise ValueError('invalid envelope')
                count += 1
                yield row
        if count != meta['rows']:
            raise ValueError('segment row count mismatch')


def iter_records(root, *, product, venue=None, underlying=None, verify=True):
    if product not in ('MATCH_TRADE', 'OPTION_BBO'):
        raise ValueError('choose MATCH_TRADE or OPTION_BBO explicitly')
    for envelope in iter_envelopes(root, verify=verify):
        for row in envelope.get('records', []):
            if row['product'] != product or venue and row['venue'] != venue or underlying and row['underlying'] != underlying:
                continue
            yield {**row, 'received_time_ms': envelope['received_time_ms'],
                   'session_id': envelope['session_id'], 'connection_id': envelope['connection_id'],
                   'message_ordinal': envelope['ordinal']}


def execution_quote(row, *, side, amount, decision_time_ms, max_age_ms, connection_id):
    """Conservative top-of-book candidate, NOT a guaranteed fill or realized P&L.

    Caller must replay CONTROL disconnects and pass the currently live connection
    ID (None during gaps). Multi-leg synchronization, fees, latency and exercise
    accounting belong to the strategy's execution model. No midpoint substitution.
    """
    if row.get('product') != 'OPTION_BBO' or side not in ('buy', 'sell'):
        raise ValueError('option quote and buy/sell side required')
    if not connection_id or row.get('connection_id') != connection_id:
        raise ValueError('quote belongs to an inactive connection')
    if not isfinite(max_age_ms) or not max_age_ms > 0:
        raise ValueError('finite positive quote age policy required')
    if any(type(value) not in (int, float) or not isfinite(value) for value in
           (decision_time_ms, row['received_time_ms'], row['exchange_time_ms'], row['expiry_time_ms'])):
        raise ValueError('finite quote and decision clocks required')
    for field in ('received_time_ms', 'exchange_time_ms'):
        age = decision_time_ms - row[field]
        if age < 0 or age > max_age_ms:
            raise ValueError('future or stale quote')
    if decision_time_ms >= row['expiry_time_ms'] or any(f in row.get('quality_flags', []) for f in ('CROSSED', 'LOCKED')):
        raise ValueError('expired or invalid market')
    prefix = 'ask' if side == 'buy' else 'bid'
    price = Decimal(row[prefix + '_price'] or '0')
    available = Decimal(row[prefix + '_amount'] or '0')
    requested = Decimal(str(amount))
    if not all(n.is_finite() for n in (price, available, requested)) or price <= 0 or requested <= 0 or requested > available:
        raise ValueError('no executable side or insufficient displayed amount')
    return {'price': price, 'amount': requested, 'price_currency': row['price_currency'],
            'amount_unit': row['amount_unit'], 'assumption': 'TOP_OF_BOOK_CANDIDATE_NOT_GUARANTEED_FILL'}


def diagnose_records(records, *, maximum_identities=100000):
    """Bounded identity diagnostics; no deduplication, repair or completeness claim."""
    if type(maximum_identities) is not int or maximum_identities <= 0:
        raise ValueError('positive identity bound required')
    seen = {}
    result = dict(records=0, duplicate_matches=0, conflicting_matches=0,
                  option_bbo=0, flagged_quotes=0, sequence_continuity_proven=False)
    occurrence = {'received_time_ms', 'session_id', 'connection_id', 'message_ordinal'}
    for row in records:
        result['records'] += 1
        if row['product'] == 'OPTION_BBO':
            result['option_bbo'] += 1
            result['flagged_quotes'] += bool(row.get('quality_flags'))
        elif row['product'] == 'MATCH_TRADE':
            key = (row['venue'], row['instrument_id'], row['trade_id'])
            content = json.dumps({k:v for k,v in row.items() if k not in occurrence}, sort_keys=True, allow_nan=False)
            digest = hashlib.sha256(content.encode()).hexdigest()
            if key in seen:
                result['duplicate_matches' if seen[key] == digest else 'conflicting_matches'] += 1
            else:
                if len(seen) >= maximum_identities:
                    raise ValueError('diagnostic identity bound exceeded; choose a smaller interval')
                seen[key] = digest
        else:
            raise ValueError('unsupported detail product')
    return result
