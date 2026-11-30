import contextlib
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import pyarrow.parquet as pq

from backtest.discovery.data import compaction_work as work
from backtest.discovery.data import l2_persistence as p
from backtest.discovery.data.active_part_index import ActivePartIndex, INDEX_PATH
from backtest.tests.test_active_part_index import land, oracle
from backtest.tests.test_l2_persistence import _frame, _spool


def factual_rows(root):
    active, _ = p._resolve_compaction_lineage(root)
    rows = [row for path in active for row in pq.ParquetFile(path).read().to_pylist()]
    assert len({row['source_frame_id'] for row in rows}) == len(rows)
    return sorted(row['source_frame_id'] for row in rows)


@pytest.mark.parametrize('stage', ['publication_after_intent', 'publication_after_marker_before_notify'])
def test_publication_death_cannot_hide_landing(tmp_path, stage, monkeypatch):
    root = tmp_path / 'dataset'
    land(root, 1)
    p.compact_dataset(root)
    spool = _spool(tmp_path / 'new.json', [_frame('2')])
    code = '''import os,sys
from pathlib import Path
from backtest.discovery.data import l2_persistence as p
p.write_spool(Path(sys.argv[1]),Path(sys.argv[2]),fault_hook=lambda s: os._exit(73) if s==sys.argv[3] else None)
'''
    result = subprocess.run([sys.executable, '-B', '-c', code, str(spool), str(root), stage])
    assert result.returncode == 73
    # A retry is necessary only if death preceded the factual marker.
    if stage == 'publication_after_intent':
        p.write_spool(spool, root)
    monkeypatch.setattr(ActivePartIndex, '_enumerate', lambda _: pytest.fail('historical scan'))
    result = p.compact_dataset(root, force=True)
    assert result['maintenance_quiescent'] and result['source_parts'] == 2
    assert len(factual_rows(root)) == 2


@pytest.mark.parametrize('stage', ['planner_before_commit', 'compaction_after_selection',
                                  'compaction_before_duckdb', 'compaction_during_duckdb',
                                  'compaction_after_publish', 'compaction_after_commit_before_retirement',
                                  'compaction_during_source_retirement'])
def test_process_death_at_every_work_boundary(tmp_path, stage):
    root = tmp_path / 'dataset'
    for i in range(1, 5):
        land(root, i)
    expected = factual_rows(root)
    p.compact_dataset(root)  # Establish a warm index and noneligible periodic tail.
    code = '''import os,sys
from pathlib import Path
from backtest.discovery.data import l2_persistence as p
p.compact_dataset(Path(sys.argv[1]),force=True,fault_hook=lambda s: os._exit(73) if s==sys.argv[2] else None)
'''
    assert subprocess.run([sys.executable, '-B', '-c', code, str(root), stage]).returncode == 73
    assert factual_rows(root) == expected
    resumed = p.compact_dataset(root, force=True)
    assert resumed['maintenance_quiescent']
    assert factual_rows(root) == expected
    hashes = {path.name for path in (root / 'compaction/commits').glob('*.json')}
    assert len(hashes) == 1
    assert p.compact_dataset(root, force=True)['compactions'] == 0


@pytest.mark.parametrize('damage', ['missing', 'corrupt', 'lost_pending', 'corrupt_group'])
def test_lost_derived_work_rebuilds_from_markers(tmp_path, damage):
    root = tmp_path / 'dataset'
    for i in range(1, 4):
        land(root, i)
    p.compact_dataset(root)
    if damage == 'missing':
        (root / INDEX_PATH).unlink()
    elif damage == 'corrupt':
        (root / INDEX_PATH).write_bytes(b'broken derived state')
    else:
        with contextlib.closing(sqlite3.connect(root / INDEX_PATH)) as db, db:
            db.execute('DELETE FROM work_parts' if damage == 'lost_pending' else 'UPDATE work_groups SET part_count=0')
    result = p.compact_dataset(root, force=True)
    assert result['maintenance_quiescent'] and result['source_parts'] == 3
    assert len(factual_rows(root)) == 3
    with contextlib.closing(ActivePartIndex(root)) as index:
        oracle(index)


def test_restart_zero_and_small_new_work_never_scan_history(tmp_path, monkeypatch):
    root = tmp_path / 'dataset'
    for i in range(1, 9):
        land(root, i)
    p.compact_dataset(root, force=True)
    monkeypatch.setattr(ActivePartIndex, 'active', lambda _: pytest.fail('full active resolution'))
    monkeypatch.setattr(ActivePartIndex, '_enumerate', lambda _: pytest.fail('marker enumeration'))
    monkeypatch.setattr(p, '_compacted_files', lambda _: pytest.fail('historical filesystem enumeration'))
    metadata = p._source_metadata
    monkeypatch.setattr(p, '_source_metadata', lambda *_: pytest.fail('old footer reopened'))
    for force in (False, True, True):
        result = p.compact_dataset(root, force=force)
        assert result['compactions'] == result['index']['planner_sources_visited'] == 0
        assert result['maintenance_quiescent'] == force
    monkeypatch.setattr(p, '_source_metadata', metadata)
    for i in (9,10):
        land(root, i)
    result = p.compact_dataset(root, target_rows=2)
    assert result['compactions'] == 1
    assert result['index']['planner_sources_visited'] == 2
    assert len(factual_rows(root)) == 10


def test_metadata_and_compaction_quantums_expose_backlog(tmp_path, monkeypatch):
    root = tmp_path / 'dataset'
    for i in range(1, 43):
        land(root, i)
    monkeypatch.setattr(work, 'MAX_NEW_PARTS', 8)
    results = []
    for _ in range(20):
        result = p.compact_dataset(root, force=True, hard_source_parts=2, max_groups=2)
        results.append(result)
        assert result['compactions'] <= 2
        assert result['index']['planner_sources_visited'] <= 8
        assert result['index']['planner_candidate_parts_visited'] <= 6
        if result['maintenance_quiescent']:
            break
        assert result['work']['outstanding_groups'] or result['work']['unplanned_parts']
    assert results[-1]['maintenance_quiescent']
    assert sum(item['source_parts'] for item in results) == 42
    assert len(factual_rows(root)) == 42


def test_duplicate_concurrent_planner_is_rejected(tmp_path):
    root = tmp_path / 'dataset'
    land(root, 1)
    with p._compaction_lock(root):
        with pytest.raises((BlockingIOError, PermissionError)):
            p.compact_dataset(root)


def test_cached_candidate_still_requires_immutable_marker_provenance(tmp_path):
    root = tmp_path / 'dataset'
    land(root, 1)
    land(root, 2)
    p.compact_dataset(root)
    marker = next((root/'commits').glob('*.json'))
    marker.write_bytes(marker.read_bytes()+b' ')
    with pytest.raises(ValueError, match='marker hash mismatch'):
        p.compact_dataset(root, force=True)
    assert len(list(root.rglob('part-*.parquet'))) == 2


def test_current_hour_becomes_eligible_without_new_landing(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    root = tmp_path / 'dataset'
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    for i in (1,2):
        p.write_spool(_spool(tmp_path/f'{i}.json', [_frame(str(i), available_time=int(now.timestamp()*1000)+i)]),root)
    assert p.compact_dataset(root, target_rows=2)['compactions'] == 0
    class NextHour:
        @staticmethod
        def now(_):
            from datetime import timedelta
            return now+timedelta(hours=1)
    monkeypatch.setattr(work, 'datetime', NextHour)
    result = p.compact_dataset(root, target_rows=2)
    assert result['compactions'] == 1 and result['index']['planner_sources_visited'] == 0


def test_legacy_migration_is_explicit_and_preserves_authority(tmp_path):
    root = tmp_path / 'dataset'
    land(root, 1)
    land(root, 2)
    with contextlib.closing(ActivePartIndex(root)) as index:
        expected = index.active()
    with contextlib.closing(sqlite3.connect(root/INDEX_PATH)) as db, db:
        triggers = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")]
        for name in triggers:
            db.execute('DROP TRIGGER '+name)
        for name in ('work_dirty','work_groups','work_parts','work_pending'):
            db.execute('DROP TABLE '+name)
        db.execute('PRAGMA user_version=2')
    with pytest.raises(RuntimeError, match='INDEX_MIGRATION_REQUIRED'):
        p.compact_dataset(root)
    with contextlib.closing(ActivePartIndex(root)) as index:
        assert index.metrics['index_mode']=='COLD_REBUILD'
        assert index.active()==expected
    assert p.compact_dataset(root,force=True)['maintenance_quiescent']


def test_large_index_loss_requires_explicit_recovery(tmp_path):
    from backtest.discovery.data.active_part_rebuild import rebuild
    from backtest.tests.test_active_part_rebuild import cold
    root = tmp_path/'dataset'
    (root/'commits').mkdir(parents=True)
    for i in range(2050):
        (root/'commits'/f'{i}.json').write_text('{"files":[]}')
    with pytest.raises(ValueError, match='INDEX_REBUILD_REQUIRED'):
        p.compact_dataset(root)
    index=cold(root)
    assert rebuild(index)
    index.close()
    assert p.compact_dataset(root,force=True)['maintenance_quiescent']


def test_large_configuration_change_requires_explicit_recovery(tmp_path, monkeypatch):
    root=tmp_path/'dataset'
    for hour in range(1,4):
        for offset in (1,2):
            ordinal=hour*10+offset
            p.write_spool(_spool(tmp_path/f'{ordinal}.json',[_frame(str(ordinal),available_time=hour*3_600_000+offset)]),root)
    p.compact_dataset(root)
    monkeypatch.setattr(work,'MAX_BACKLOG_GROUPS',2)
    with pytest.raises(RuntimeError,match='PLANNER_CONFIGURATION_REBUILD_REQUIRED'):
        p.compact_dataset(root,target_rows=2)
    assert len(factual_rows(root))==6


@pytest.mark.parametrize('damage', ['missing_directory', 'corrupt_intent'])
@pytest.mark.parametrize('reuse_inode', [False, True])
def test_publication_frontier_loss_is_recoverable(tmp_path, monkeypatch, damage, reuse_inode):
    import shutil
    if reuse_inode:
        from types import SimpleNamespace
        monkeypatch.setattr(work, 'os', SimpleNamespace(**(vars(work.os) | {'name': 'posix'})))
        original_identity = work.directory_identity
        def reused_identity(root):
            value = original_identity(root)
            return [1, 1, value[2]] if value is not None else None
        monkeypatch.setattr(work, 'directory_identity', reused_identity)
    from backtest.discovery.data.active_part_rebuild import rebuild
    from backtest.tests.test_active_part_rebuild import cold
    root=tmp_path/'dataset'
    land(root,1)
    p.compact_dataset(root)
    monkeypatch.setattr('backtest.discovery.data.active_part_index.notify',lambda *args: None)
    land(root,2)
    intent=next((root/work.INTENTS).glob('*.json'))
    if damage=='missing_directory':
        shutil.rmtree(root/work.INTENTS)
        # Recreating the directory cannot disguise loss of its previous contents.
        (root/work.INTENTS).mkdir()
    else:
        intent.write_text('{broken')
        with pytest.raises(ValueError,match='PUBLICATION_FRONTIER_REBUILD_REQUIRED'):
            p.compact_dataset(root,force=True)
        # Explicit repair: stop publishers, rebuild canonical markers, then
        # quarantine the corrupt handoff. Never discard it before recovery.
        index=cold(root)
        with p._compaction_lock(root):
            assert rebuild(index)
            assert index.counts()['active_part_count']==2
            index.close()
            intent.rename(root/'compaction/index/corrupt-intent.json')
    result=p.compact_dataset(root,force=True)
    assert result['maintenance_quiescent'] and result['source_parts']==2
    assert len(factual_rows(root))==2


def test_corrupt_pending_counter_cannot_claim_quiescence(tmp_path):
    root=tmp_path/'dataset'
    land(root,1)
    land(root,2)
    with contextlib.closing(ActivePartIndex(root)):
        pass
    with contextlib.closing(sqlite3.connect(root/INDEX_PATH)) as db,db:
        db.execute("UPDATE metadata SET value='0' WHERE key='work_pending_count'")
    with pytest.raises(ValueError,match='pending-work counter mismatch'):
        p.compact_dataset(root,force=True)
    assert len(factual_rows(root))==2


def test_interrupted_intent_temporary_is_not_permanent_backlog(tmp_path):
    root=tmp_path/'dataset'
    land(root,1)
    p.compact_dataset(root)
    temporary=root/work.INTENTS/'.interrupted.123.tmp'
    temporary.write_bytes(b'partial JSON')
    assert p.compact_dataset(root,force=True)['maintenance_quiescent']
    assert not temporary.exists()
    assert len(factual_rows(root))==1


def test_admission_limit_change_cannot_rescan_unplanned_history(tmp_path, monkeypatch):
    root=tmp_path/'dataset'
    for i in range(1,5):
        land(root,i)
    monkeypatch.setattr(work,'MAX_NEW_PARTS',1)
    first=p.compact_dataset(root)
    assert first['work']['unplanned_parts']==3
    with pytest.raises(RuntimeError,match='PLANNER_CONFIGURATION_REBUILD_REQUIRED'):
        p.compact_dataset(root,hard_rows=10)
    assert len(factual_rows(root))==4


def test_existing_output_verification_does_not_hold_landing_lock(tmp_path, monkeypatch):
    root=tmp_path/'dataset'
    land(root,1)
    land(root,2)
    sources=sorted(p._active_files(root))
    with p._compaction_lock(root):
        first=p._compact_parts(root,'frames',sources,None)
        verify=p._verify_compacted_file
        checked=[]
        def verify_without_landing_lock(path,*args):
            if path.name.startswith('compact-'):
                with p._compaction_lock(root,filename='publication.lock'):
                    checked.append(path)
            return verify(path,*args)
        monkeypatch.setattr(p,'_verify_compacted_file',verify_without_landing_lock)
        second=p._compact_parts(root,'frames',sources,None)
    assert first['logical_hash']==second['logical_hash']
    assert len(checked)==1 and len(factual_rows(root))==2
