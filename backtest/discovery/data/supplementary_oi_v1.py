"""OI-only admission around existing parsers and durable landing; no native authority."""
import argparse
import json
from pathlib import Path

from .liquidation_facts_v1 import digest, normalize as source_normalize
from .liquidation_landing_v1 import land as source_land
from .node_role import require_factual_write


def normalize(envelope):
    pair = envelope['venue'], envelope['source_channel'], envelope['source_method']
    if pair not in {('binance', 'openInterest', 'REST_POLL'), ('okx', 'open-interest', 'WS')}:
        raise ValueError('only Binance/OKX live OI is admitted')
    rows = source_normalize(envelope)
    for row in rows:
        if row['schema_version'] != 'DerivativeStateFactV1':
            raise ValueError('not an OI fact')
        # The existing Binance parser deliberately keeps the undocumented native
        # OI unit UNKNOWN. Never relabel a contract count as BTC/ETH or USD.
        # OKX supplies contracts, base quantity and USD value separately.
        row['identity_key'] = digest([row['venue'], row['source_channel'], row['native_instrument'],
                                      row['exchange_event_time'], row['raw_payload_hash']])
        row['identity_strength'] = 'SOURCE_TIMESTAMP_AND_PAYLOAD'
    return rows


def land(root, pending, **kwargs):
    require_factual_write(Path(root).resolve())
    return source_land(root, pending, normalize_fact=normalize,
                       identity_digest=lambda row: row['identity_key'], **kwargs)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--pending', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(land(args.root, args.pending)))
