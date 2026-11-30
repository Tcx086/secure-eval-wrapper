"""Reproducible wall-clock attribution of the frozen pre-closure audit."""
import argparse
import inspect
import json
import time
from contextlib import contextmanager
from collections import Counter
from pathlib import Path

from backtest.tests import reference_trade_audit as old
from backtest.discovery.data import schema


def run(root):
    times = Counter()
    def timed(name, fn, *args, **kwargs):
        start = time.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            times[name] += time.perf_counter() - start
    def batches(parquet):
        iterator = parquet.iter_batches(batch_size=1000)
        while True:
            try:
                yield timed('arrow_read', next, iterator)
            except StopIteration:
                return
    @contextmanager
    def temporary():
        directory = timed('temp_db_setup', old.tempfile.TemporaryDirectory, prefix='trade-audit-')
        try:
            yield directory.name
        finally:
            timed('temp_db_finalize', directory.cleanup)
    @contextmanager
    def database(filename):
        connection = timed('temp_db_setup', old.sqlite3.connect, filename)
        try:
            yield connection
        finally:
            timed('temp_db_finalize', connection.close)
    conversion = inspect.getsource(schema.table_to_observations)
    conversion = conversion.replace('table.to_pylist()', "timed('to_pylist', table.to_pylist)")
    conversion = conversion.replace('ObservationEnvelope.from_record(record)', "timed('envelope_validation', ObservationEnvelope.from_record, record)")
    scope = {**vars(schema), 'timed': timed}
    exec(conversion, scope)
    source = inspect.getsource(old.audit_trades)
    source = source.replace('tempfile.TemporaryDirectory(prefix="trade-audit-")', 'temporary()')
    source = source.replace('closing(sqlite3.connect(str(Path(scratch) / "identities.sqlite")))', 'database(str(Path(scratch) / "identities.sqlite"))')
    source = source.replace('identities.execute("CREATE TABLE', 'timed("temp_db_setup", identities.execute, "CREATE TABLE')
    source = source.replace('metadata = parquet.schema_arrow.metadata or {}', 'metadata_started = time.perf_counter()\n                    metadata = parquet.schema_arrow.metadata or {}')
    source = source.replace('for batch in parquet.iter_batches', 'times["metadata_checks"] += time.perf_counter() - metadata_started\n                    for batch in parquet.iter_batches')
    source = source.replace('pq.ParquetFile(file)', "timed('parquet_open', pq.ParquetFile, file)")
    source = source.replace('parquet.iter_batches(batch_size=1000)', 'batches(parquet)')
    source = source.replace('table_to_observations(pa.Table.from_batches([batch], schema=parquet.schema_arrow))', "timed('conversion_total', conversion, pa.Table.from_batches([batch], schema=parquet.schema_arrow))")
    source = source.replace('identities.execute("INSERT INTO identities VALUES (?, ?, ?, ?)", key)', "timed('sqlite_insert', identities.execute, 'INSERT INTO identities VALUES (?, ?, ?, ?)', key)")
    source = source.replace('lanes[f"{venue}|perp|{observation.symbol}|TRADE"] += 1', "start_lane = time.perf_counter()\n                            lanes[f'{venue}|perp|{observation.symbol}|TRADE'] += 1\n                            times['lane_count'] += time.perf_counter() - start_lane")
    scope = {**vars(old), 'timed': timed, 'batches': batches, 'conversion': scope['table_to_observations'], 'time': time, 'times': times, 'temporary': temporary, 'database': database}
    exec(source, scope)
    started = time.perf_counter()
    result = scope['audit_trades'](root)
    return {'runtime_seconds': time.perf_counter() - started, 'seconds': dict(times), 'audit': result}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(run(args.root), indent=2))
