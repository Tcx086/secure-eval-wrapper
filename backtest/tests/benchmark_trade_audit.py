"""Fresh-process audit measurement; optional controlled identity-distinct scale replay."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def worker(args):
    from backtest.discovery.data import microstructure_trade_audit as new
    from backtest.tests import reference_trade_audit as old
    import pyarrow as pa
    import pyarrow.compute as pc
    audit = old if args.engine == 'old' else new
    source_hash = hashlib.sha256(Path(audit.__file__).read_bytes()).hexdigest()
    import sqlite3
    database_bytes = 0
    class MeasuredConnection(sqlite3.Connection):
        def close(self):
            nonlocal database_bytes
            database_bytes = self.execute('PRAGMA page_count').fetchone()[0] * self.execute('PRAGMA page_size').fetchone()[0]
            super().close()
    connect = audit.sqlite3.connect
    audit.sqlite3.connect = lambda *a, **kw: connect(*a, **kw, factory=MeasuredConnection)
    root = args.root
    if args.scale > 1:
        files = sorted(root.rglob('*.parquet'))
        original = audit.pq.ParquetFile
        class RepeatedRoot:
            def rglob(self, pattern):
                return [Path(str(i)) / file.relative_to(args.root) for i in range(args.scale) for file in files]
        class RepeatedParquet:
            def __init__(self, file):
                self.copy = file.parts[0]
                self.inner = original(args.root.joinpath(*file.parts[1:]))
                self.schema_arrow = self.inner.schema_arrow
            def iter_batches(self, **kwargs):
                for batch in self.inner.iter_batches(**kwargs):
                    index = batch.schema.get_field_index('source_event_key')
                    batch = batch.set_column(index, batch.schema.field(index), pc.binary_join_element_wise(pa.scalar(self.copy + ':'), batch.column(index), ''))
                    index = batch.schema.get_field_index('observation_id')
                    batch = batch.set_column(index, batch.schema.field(index), pa.array([''] * batch.num_rows))
                    yield batch
            def close(self):
                self.inner.close()
        audit.pq.ParquetFile = RepeatedParquet
        root = RepeatedRoot()
    started = time.perf_counter()
    result = audit.audit_trades(root, **({'batch_size': args.batch} if args.engine == 'new' else {}))
    args.output.write_text(json.dumps({'runtime_seconds': time.perf_counter() - started, 'engine': args.engine,
        'batch_size': args.batch, 'scale': args.scale, 'logical_identity_db_bytes': database_bytes,
        'python_version': sys.version, 'arrow_version': pa.__version__, 'sqlite_version': sqlite3.sqlite_version,
        'audit_source_sha256': source_hash, 'audit': result}, indent=2))


def main(args):
    import psutil
    with tempfile.TemporaryDirectory(prefix='audit-measure-', dir=args.scratch_parent or args.output.parent) as scratch:
        env = {**os.environ, 'TEMP': scratch, 'TMP': scratch}
        process = subprocess.Popen([args.python, '-B', '-m', 'backtest.tests.benchmark_trade_audit',
            '--root', str(args.root), '--output', str(args.output), '--engine', args.engine,
            '--batch', str(args.batch), '--scale', str(args.scale), '--worker'], env=env)
        peak_rss = peak_disk = peak_db = 0
        while process.poll() is None:
            try:
                parent = psutil.Process(process.pid)
                peak_rss = max(peak_rss, sum(p.memory_info().rss for p in [parent, *parent.children(recursive=True)]))
            except psutil.Error:
                pass
            sizes = []
            for file in Path(scratch).rglob('*'):
                try:
                    if file.is_file():
                        sizes.append((file, file.stat().st_size))
                except FileNotFoundError:
                    pass
            peak_disk = max(peak_disk, sum(size for _, size in sizes))
            peak_db = max(peak_db, sum(size for p, size in sizes if p.suffix == '.sqlite'))
            time.sleep(.05)
        if process.returncode:
            raise RuntimeError(f'audit worker exited {process.returncode}')
        result = json.loads(args.output.read_text())
        result.update(peak_rss_bytes=peak_rss, peak_temp_disk_bytes=peak_disk, peak_identity_db_bytes=peak_db)
        result['scratch_parent'] = str(Path(scratch).parent)
        args.output.write_text(json.dumps(result, indent=2))
        print(json.dumps(result))
        if args.max_seconds is not None and result['runtime_seconds'] > args.max_seconds:
            raise RuntimeError(f'audit exceeded {args.max_seconds}s performance gate')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--engine', choices=['old', 'new'], default='new')
    parser.add_argument('--batch', type=int, default=16384)
    parser.add_argument('--scale', type=int, default=1)
    parser.add_argument('--worker', action='store_true')
    parser.add_argument('--python', default=sys.executable)
    parser.add_argument('--max-seconds', type=float)
    parser.add_argument('--scratch-parent', type=Path)
    args = parser.parse_args()
    worker(args) if args.worker else main(args)
