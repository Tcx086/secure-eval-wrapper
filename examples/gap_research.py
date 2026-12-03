"""Synthetic native transport/landing fixtures; never real acquisition evidence."""
import argparse
import json
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

from backtest.data_access import load_certified
from backtest.data_access.certified import sha256
from backtest.discovery.data import ObservationEnvelope, TradePayload
from backtest.discovery.data.schema import observations_to_table
from backtest.discovery.data.v2_run import create_contract


def run(output):
    root = Path(output).resolve()
    repo = Path(__file__).resolve().parents[1]
    if root == repo or repo in root.parents:
        raise ValueError('Keep generated fixtures outside source')
    root.mkdir(parents=True, exist_ok=False)
    start = pd.Timestamp('2026-01-01T00:00:00Z')
    ms = start.value // 1_000_000
    contract = create_contract('synthetic-gap-demo', 'a'*40, ms, ms+3_600_000, 'v2-producer-barrier-v2')
    (root/'v2-run-contract.json').write_text(json.dumps(contract))
    # OBSERVED_LIVE here is a synthetic test of the native transport contract.
    # The enclosing demo is SYNTHETIC_ONLY and creates no PASS certificates.
    observations = [ObservationEnvelope(schema_version=1, observation_kind='TRADE', venue='BINANCE',
        market_type='PERPETUAL', symbol='BTCUSDT', instrument_id='BTCUSDT', source_channel='aggTrade',
        source_event_key=str(i), exchange_event_time=start+pd.Timedelta(seconds=i),
        received_time=start+pd.Timedelta(seconds=i), available_time=start+pd.Timedelta(seconds=i),
        timing_provenance='OBSERVED_LIVE', latency_sensitive_eligible=True,
        availability_rule='SYNTHETIC TRANSPORT FIXTURE ONLY', payload=TradePayload(100+i,1,'BUY',str(i)))
        for i in (0,1,2,3,6,7)]
    table = observations_to_table(observations)
    table = table.replace_schema_metadata({**(table.schema.metadata or {}), b'd2.source':b'websocket', b'd2.producer_release_identity':b'synthetic-fixture'})
    file = root/'trades.parquet'
    pq.write_table(table,file)
    (root/'raw-receipts').mkdir()
    (root/'producer-receipts').mkdir()
    descriptor = dict(relative_path=file.name, byte_size=file.stat().st_size, sha256=sha256(file), row_count=6,
        venue='binance', symbol='BTCUSDT', observation_kind='TRADE', min_available_time=start.isoformat(),
        max_available_time=(start+pd.Timedelta(seconds=7)).isoformat())
    (root/'raw-receipts/synthetic.json').write_text(json.dumps(dict(schema_version='v2-raw-landing-receipt-v1',
        dataset_root='.', landing=dict(schema_version='raw-capture-landing-output-v1', spool_sha256='a'*64, files=[descriptor]))))
    for i,(left,right) in enumerate(((0,4),(6,8))):
        (root/f'producer-receipts/{i}.json').write_text(json.dumps(dict(schema_version='v2-producer-barrier-v2',
            run_id=contract['run_id'],producer='binance:TRADE_TAPE',durable_barrier='PASS',continuous_live=True,
            live_since_ms=ms+left*1000,through_ms=ms+right*1000,published_ms=ms+right*1000,
            recovery=dict(lanes=dict(BTCUSDT=dict(cycle_id=str(i),connected_ms=ms+left*1000,ready_ms=ms+left*1000))))))
    args = (['binance/BTCUSDT/perpetual_trades'], start, start+pd.Timedelta(hours=1))
    strict = load_certified(*args, root=root)
    exploratory = load_certified(*args, root=root, mode='ALLOW_GAPS')
    assert not strict.units and len(exploratory.segments) == 2
    assert exploratory.coverage['joint_certified_hours'] == 0
    report = dict(classification='SYNTHETIC_ONLY', data_classification='EXPLORATORY',
        strict_units=len(strict.units), coverage=exploratory.coverage)
    (root/'report.json').write_text(json.dumps(report,indent=2))
    return report


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',required=True)
    print(json.dumps(run(parser.parse_args().output),indent=2))
