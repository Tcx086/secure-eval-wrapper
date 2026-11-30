"""Bounded, disposable work projections in the existing marker-derived index."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from .capture_paths import INTENTS

MAX_NEW_PARTS = 4096
MAX_MARKERS = 2048
MAX_BACKLOG_GROUPS = 4096
DIRECTORY_TOKEN = '.identity'


def directory_identity(root):
    try:
        stat = (root / INTENTS).stat()
        generation = stat.st_ctime_ns if os.name == 'nt' else json.loads((root / INTENTS / DIRECTORY_TOKEN).read_text())
        return [stat.st_dev, stat.st_ino, generation]
    except FileNotFoundError:
        return None


def create_schema(index):
    db = index.db
    (index.root / INTENTS).mkdir(parents=True, exist_ok=True)
    if os.name != 'nt':
        # POSIX directory inodes can be reused; ctime changes on every publication.
        # Keep the generation when rebuilding only the index, including on retry.
        token = index.root / INTENTS / DIRECTORY_TOKEN
        try:
            json.loads(token.read_text())
        except (FileNotFoundError, ValueError):
            # The caller owns maintenance; an interrupted token write is disposable.
            token.with_name(f'.{token.name}.{os.getpid()}.tmp').unlink(missing_ok=True)
            index.p._atomic_json(token, uuid.uuid4().hex)
    index._set('publication_directory_identity', directory_identity(index.root))
    index._set('work_pending_count', 0)
    for sql in (
        "CREATE TABLE work_pending(path TEXT PRIMARY KEY)",
        "CREATE TABLE work_parts(path TEXT PRIMARY KEY,group_key TEXT NOT NULL,bytes INTEGER NOT NULL,rows INTEGER NOT NULL,uncompressed INTEGER NOT NULL)",
        "CREATE INDEX work_group_parts ON work_parts(group_key,path)",
        "CREATE TABLE work_groups(group_key TEXT PRIMARY KEY,dataset TEXT,parent TEXT,hour TEXT,part_count INTEGER DEFAULT 0,bytes INTEGER DEFAULT 0,rows INTEGER DEFAULT 0,uncompressed INTEGER DEFAULT 0,periodic_ready INTEGER DEFAULT 0,blocked INTEGER DEFAULT 0,cursor TEXT DEFAULT '')",
        "CREATE INDEX work_periodic ON work_groups(hour,group_key) WHERE periodic_ready=1",
        "CREATE INDEX work_final ON work_groups(hour,group_key) WHERE part_count>=2 AND blocked=0",
        "CREATE TABLE work_dirty(group_key TEXT PRIMARY KEY)",
        "CREATE TRIGGER work_add AFTER INSERT ON work_parts BEGIN "
        "UPDATE work_groups SET part_count=part_count+1,bytes=bytes+NEW.bytes,rows=rows+NEW.rows,uncompressed=uncompressed+NEW.uncompressed,blocked=0,cursor='' WHERE group_key=NEW.group_key; "
        "INSERT OR IGNORE INTO work_dirty VALUES (NEW.group_key); END",
        "CREATE TRIGGER work_remove AFTER DELETE ON work_parts BEGIN "
        "UPDATE work_groups SET part_count=part_count-1,bytes=bytes-OLD.bytes,rows=rows-OLD.rows,uncompressed=uncompressed-OLD.uncompressed,blocked=0,cursor='' WHERE group_key=OLD.group_key; "
        "INSERT OR IGNORE INTO work_dirty VALUES (OLD.group_key); "
        "DELETE FROM work_groups WHERE group_key=OLD.group_key AND part_count=0; END",
        "CREATE TRIGGER part_insert AFTER INSERT ON parts BEGIN "
        "UPDATE metadata SET value=CAST(value AS INTEGER)+(NEW.descriptor IS NOT NULL) WHERE key='active_part_count'; "
        "INSERT OR IGNORE INTO work_pending SELECT NEW.path WHERE NEW.descriptor IS NOT NULL AND NEW.relative_path NOT GLOB '*/compact-*'; END",
        "CREATE TRIGGER part_update AFTER UPDATE ON parts BEGIN "
        "UPDATE metadata SET value=CAST(value AS INTEGER)+(NEW.descriptor IS NOT NULL)-(OLD.descriptor IS NOT NULL) WHERE key='active_part_count'; "
        "DELETE FROM work_pending WHERE path=OLD.path; DELETE FROM work_parts WHERE path=OLD.path; "
        "INSERT OR IGNORE INTO work_pending SELECT NEW.path WHERE NEW.descriptor IS NOT NULL AND NEW.relative_path NOT GLOB '*/compact-*'; END",
        "CREATE TRIGGER part_delete AFTER DELETE ON parts BEGIN "
        "UPDATE metadata SET value=CAST(value AS INTEGER)-(OLD.descriptor IS NOT NULL) WHERE key='active_part_count'; "
        "DELETE FROM work_pending WHERE path=OLD.path; DELETE FROM work_parts WHERE path=OLD.path; END",
        "CREATE TRIGGER pending_add AFTER INSERT ON work_pending BEGIN UPDATE metadata SET value=CAST(value AS INTEGER)+1 WHERE key='work_pending_count'; END",
        "CREATE TRIGGER pending_remove AFTER DELETE ON work_pending BEGIN UPDATE metadata SET value=CAST(value AS INTEGER)-1 WHERE key='work_pending_count'; END",
    ):
        db.execute(sql)
    # A mutation outside an index/work transaction invalidates the derived cache.
    # Factual markers are never updated by these triggers.
    for table in ('parts', 'markers', 'work_pending', 'work_parts', 'work_groups', 'work_dirty'):
        for event in ('INSERT', 'UPDATE', 'DELETE'):
            db.execute(f"CREATE TRIGGER seal_{table}_{event} AFTER {event} ON {table} BEGIN "
                       "INSERT OR REPLACE INTO metadata VALUES ('cache_sealed','false'); END")


@contextlib.contextmanager
def publication(root, marker, *, output=None, fault_hook=None):
    """Durable intent precedes the immutable commit; index consumption removes it.

    A process-owned publication lock distinguishes an abandoned intent from an
    in-flight writer. Failure before the marker leaves the spool retryable.
    """
    from . import l2_persistence as p
    relative = marker.relative_to(root).as_posix()
    intent = root / INTENTS / (hashlib.sha256(relative.encode()).hexdigest() + '.json')
    with p._compaction_lock(root, filename='publication.lock', blocking=True):
        value = {'marker': relative, 'output': output}
        if intent.exists():
            if json.loads(intent.read_text(encoding='utf-8')) != value:
                raise ValueError('PUBLICATION_INTENT_CONFLICT')
        else:
            p._atomic_json(intent, value)
        if fault_hook:
            fault_hook('publication_after_intent')
        yield
        if fault_hook:
            fault_hook('publication_after_marker_before_notify')


def discover(index):
    """Consume a bounded handoff snapshot; never hold landing for a batch read."""
    p, root = index.p, index.root
    directory = root / INTENTS
    with os.scandir(directory) as entries:
        paths = [Path(entry.path) for entry in islice((e for e in entries if e.name != DIRECTORY_TOKEN), MAX_MARKERS)]
    committed = []
    for path in paths:
        temporary = path.name.endswith('.tmp')
        if not temporary:
            try:
                value = json.loads(path.read_text(encoding='utf-8'))
                if path.suffix != '.json' or not isinstance(value, dict) or not isinstance(value.get('marker'), str):
                    raise ValueError('invalid intent')
            except (OSError, ValueError) as error:
                raise ValueError(f'PUBLICATION_FRONTIER_REBUILD_REQUIRED: {path.name}') from error
            marker = p._within(root, value['marker'])
            if marker.parent not in (root / 'commits', root / 'compaction/commits'):
                raise ValueError('PUBLICATION_FRONTIER_REBUILD_REQUIRED: invalid marker path')
            if marker.exists():
                committed.append((path, value))
                continue
        try:
            with p._compaction_lock(root, filename='publication.lock'):
                # Recheck after excluding a live publisher. It may have committed
                # between the first probe and this very short critical section.
                if not temporary and marker.exists():
                    continue
                output = None if temporary else value.get('output')
                if output:
                    target = p._within(root, output)
                    if not index.committed_path(target):
                        target.unlink(missing_ok=True)
                        index.metrics.setdefault('abandoned_outputs_removed', []).append(output)
                path.unlink(missing_ok=True)
        except (BlockingIOError, PermissionError) as error:
            if error.filename is not None:
                raise
            index.metrics['publication_busy'] = True
    index.apply([value['marker'] for _, value in committed])
    for path, _ in committed:
        try:
            with p._compaction_lock(root, filename='publication.lock'):
                path.unlink(missing_ok=True)
        except (BlockingIOError, PermissionError) as error:
            if error.filename is not None:
                raise
            index.metrics['publication_busy'] = True
    index.metrics['publication_intents_processed'] = index.metrics.get('publication_intents_processed', 0) + len(paths)
    with os.scandir(directory) as entries:
        return int(next((e for e in entries if e.name != DIRECTORY_TOKEN), None) is not None)


def refresh_groups(index, config):
    db = index.db
    db.execute("UPDATE work_groups SET periodic_ready=(part_count>=2 AND "
               "(bytes>=? OR rows>=? OR rows>? OR uncompressed>? OR part_count>?)) "
               "WHERE group_key IN (SELECT group_key FROM work_dirty)", config)
    db.execute("DELETE FROM work_dirty")


def verify_provenance(index, keys, *, hashes=True):
    """Recheck only work being inspected/consumed against its immutable marker."""
    markers = {}
    for key in keys:
        descriptor, introduced = index.db.execute('SELECT descriptor,introduced_by FROM parts WHERE path=?', (key,)).fetchone()
        if introduced not in markers:
            known = index.db.execute('SELECT digest,size,mtime,ctime FROM markers WHERE path=?', (introduced,)).fetchone()
            if not hashes:
                try:
                    stat = (index.root / introduced).stat()
                except FileNotFoundError as error:
                    raise ValueError('INDEX_RECONCILIATION: indexed marker missing') from error
                if (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) == known[1:]:
                    markers[introduced] = None
                    continue
            try:
                marker, digest, *_ = index._marker(introduced)
            except FileNotFoundError as error:
                raise ValueError('INDEX_RECONCILIATION: indexed marker missing') from error
            if digest != known[0]:
                raise ValueError('INDEX_RECONCILIATION: marker hash mismatch')
            markers[introduced] = marker['files'] if introduced.startswith('commits/') else [marker['output']]
        if markers[introduced] is not None and json.loads(descriptor) not in markers[introduced]:
            raise ValueError('INDEX_RECONCILIATION: active descriptor mismatch')


def prepare(index, config, scope_paths=None):
    """Read each newly active landing footer once, in a fixed-size transaction."""
    db, p = index.db, index.p
    before = time.perf_counter()
    prior = db.execute("SELECT value FROM metadata WHERE key='work_config'").fetchone()
    with db:
        if prior and json.loads(prior[0]) != list(config):
            if len(db.execute('SELECT group_key FROM work_groups LIMIT ?', (MAX_BACKLOG_GROUPS+1,)).fetchall()) > MAX_BACKLOG_GROUPS:
                raise RuntimeError('PLANNER_CONFIGURATION_REBUILD_REQUIRED: group projection exceeds one quantum')
            if json.loads(prior[0])[2:4] != list(config)[2:4]:
                # Changed admission bounds require explicit projection recovery.
                if index._meta('active_part_count') > MAX_NEW_PARTS:
                    raise RuntimeError('PLANNER_CONFIGURATION_REBUILD_REQUIRED: source projection exceeds one quantum')
                db.execute("DELETE FROM work_parts")
                db.execute("INSERT OR IGNORE INTO work_pending SELECT path FROM parts WHERE descriptor IS NOT NULL AND relative_path NOT GLOB '*/compact-*'")
                index.metrics['planner_recovery_reason'] = 'changed_admission_bounds'
            else:
                db.execute("INSERT OR IGNORE INTO work_dirty SELECT group_key FROM work_groups")
                db.execute("UPDATE work_groups SET blocked=0,cursor=''")
                index.metrics['planner_recovery_reason'] = 'changed_planning_limits'
        index._set('work_config', config)
        if scope_paths is not None:
            db.execute("CREATE TEMP TABLE IF NOT EXISTS preparation_scope(path TEXT PRIMARY KEY)")
            db.execute("DELETE FROM preparation_scope")
            db.executemany("INSERT INTO preparation_scope VALUES (?)", ((key,) for key in sorted(set(scope_paths))))
        scope = " JOIN preparation_scope USING(path)" if scope_paths is not None else ""
        pending = db.execute(f"SELECT parts.path,parts.relative_path,parts.descriptor FROM work_pending JOIN parts USING(path){scope} ORDER BY work_pending.path LIMIT ?", (MAX_NEW_PARTS,)).fetchall()
        verify_provenance(index, [row[0] for row in pending], hashes=False)
        skipped, oversized = [], []
        opened = 0
        for key, relative, encoded in pending:
            source = p._within(index.root, relative)
            descriptor = json.loads(encoded)
            if not source.name.startswith('compact-'):
                hour, rows, uncompressed = p._source_metadata(source, descriptor['dataset'])
                opened += 1
                if hour is None:
                    skipped.append({'relative_path': relative, 'reason': 'cross_hour_or_missing_statistics'})
                elif rows > config[2] or uncompressed > config[3]:
                    oversized.append({'relative_path': relative, 'rows': rows, 'uncompressed_bytes': uncompressed, 'reason': 'single_source_exceeds_hard_bound'})
                else:
                    parent = source.parent.relative_to(index.root).as_posix()
                    group = json.dumps([descriptor['dataset'], p.path_identity(parent, windows=p.WINDOWS_LINEAGE), hour], separators=(',', ':'))
                    db.execute("INSERT OR IGNORE INTO work_groups(group_key,dataset,parent,hour) VALUES (?,?,?,?)", (group, descriptor['dataset'], parent, hour))
                    db.execute("INSERT INTO work_parts VALUES (?,?,?,?,?)", (key, group, descriptor['byte_size'], rows, uncompressed))
            db.execute("DELETE FROM work_pending WHERE path=?", (key,))
        refresh_groups(index, config)
        index._seal()
        if index.fault_hook:
            index.fault_hook('planner_before_commit')
    index.metrics.update(planner_sources_visited=len(pending), planner_footers_opened=opened,
                         planner_metadata_ms=(time.perf_counter()-before)*1000)
    return skipped, oversized


def backlog(index, force, hour, after_hour=""):
    condition = 'part_count>=2 AND blocked=0' if force else 'periodic_ready=1'
    op = '<=' if force else '<'
    rows = index.db.execute(f"SELECT part_count FROM work_groups WHERE {condition} AND hour{op}? AND hour>? ORDER BY hour,group_key LIMIT ?", (hour, after_hour, MAX_BACKLOG_GROUPS+1)).fetchall()
    pending = index._meta('work_pending_count')
    if (not isinstance(pending, int) or pending < 0
            or bool(pending) != bool(index.db.execute('SELECT 1 FROM work_pending LIMIT 1').fetchone())):
        raise ValueError('INDEX_REBUILD_REQUIRED: pending-work counter mismatch')
    return {'outstanding_groups': len(rows), 'outstanding_parts': sum(row[0] for row in rows),
            'unplanned_parts': pending, 'backlog_is_lower_bound': len(rows) > MAX_BACKLOG_GROUPS}


def select(index, *, force, max_groups, config, through_hour=None, after_hour=""):
    p, db = index.p, index.db
    now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H')
    if through_hour is not None:
        if not force or datetime.strptime(through_hour, '%Y-%m-%dT%H').strftime('%Y-%m-%dT%H') != through_hour or through_hour > now:
            raise ValueError('invalid closed compaction hour')
    selection_hour = through_hour or now
    condition = 'part_count>=2 AND blocked=0' if force else 'periodic_ready=1'
    op = '<=' if force else '<'
    groups = db.execute(f"SELECT group_key,dataset,hour,cursor FROM work_groups WHERE {condition} AND hour{op}? AND hour>? ORDER BY hour,group_key LIMIT ?", (selection_hour,after_hour,max_groups+1)).fetchall()
    selections, nodes, meta = [], {}, {}
    visited = 0
    budget = max_groups * (config[4]+1)
    with db:
        for key, dataset, hour, cursor in groups:
            if len(selections) == max_groups or visited >= budget:
                break
            rows = db.execute("SELECT w.path,p.relative_path,p.descriptor,w.bytes,w.rows,w.uncompressed FROM work_parts w JOIN parts p USING(path) WHERE group_key=? AND w.path>? ORDER BY w.path LIMIT ?", (key,cursor,budget-visited)).fetchall()
            selected, sizes = [], [0,0,0]
            initial_selections = len(selections)
            finished = True
            last_key = cursor
            def emit():
                selections.append((dataset, list(selected)))
                meta[tuple(str(path) for path in selected)] = (hour, 'CLOSED_HOUR' if hour < now else 'FINAL_PARTIAL_HOUR')
            for path_key, relative, descriptor, compressed, count, uncompressed in rows:
                visited += 1
                if selected and (sizes[1]+count>config[2] or sizes[2]+uncompressed>config[3] or len(selected)+1>config[4]):
                    if len(selected)>=2:
                        emit()
                    selected, sizes = [], [0,0,0]
                    if len(selections)==max_groups:
                        finished = False
                        break
                source = p._within(index.root, relative)
                nodes[source] = json.loads(descriptor)
                selected.append(source)
                sizes = [sizes[0]+compressed, sizes[1]+count, sizes[2]+uncompressed]
                last_key = path_key
                if len(selected)>=2 and (sizes[0]>=config[0] or sizes[1]>=config[1]):
                    emit()
                    selected, sizes = [], [0,0,0]
                    if len(selections)==max_groups:
                        finished = False
                        break
            more = db.execute("SELECT 1 FROM work_parts WHERE group_key=? AND path>? LIMIT 1", (key,last_key)).fetchone()
            if finished and not more:
                if force and len(selected)>=2:
                    emit()
                elif len(selections) == initial_selections:
                    db.execute('UPDATE work_groups SET blocked=?,periodic_ready=0,cursor=\'\' WHERE group_key=?', (int(force),key))
            elif finished and not selections:
                # Bound a run of individually valid but mutually unmergeable parts.
                carry = rows[-2][0] if len(rows)>1 else cursor
                db.execute('UPDATE work_groups SET cursor=? WHERE group_key=?', (carry,key))
                index.metrics['planner_cursor_advanced'] = carry != cursor
        index._seal()
    index.metrics['planner_candidate_parts_visited'] = visited
    return selections, nodes, meta, selection_hour


def select_scoped(index, config, through_hour):
    """One ordinary compaction group from an immutable, bounded hour frontier.

    Only cached metadata is scanned; unrelated historical/future groups and
    their planner cursors cannot enlarge or starve this preparation workset.
    """
    rows = index.db.execute("SELECT w.group_key,p.relative_path,p.descriptor,w.bytes,w.rows,w.uncompressed,g.dataset,g.hour "
        "FROM preparation_scope s JOIN work_parts w USING(path) JOIN parts p USING(path) JOIN work_groups g USING(group_key) "
        "WHERE g.hour<=? ORDER BY w.group_key,w.path", [through_hour]).fetchall()
    nodes, selections, metadata = {}, [], {}
    selected, sizes, group = [], [0, 0, 0], None
    def emit():
        selections.append((group[0], list(selected)))
        metadata[tuple(str(file) for file in selected)] = (group[1], "CLOSED_HOUR")
    for key, relative, descriptor, compressed, count, uncompressed, dataset, hour in rows:
        next_group = (dataset, hour, key)
        if group != next_group or (selected and (sizes[1]+count > config[2] or sizes[2]+uncompressed > config[3] or len(selected)+1 > config[4])):
            if len(selected) >= 2:
                emit()
                break
            selected, sizes, group = [], [0, 0, 0], next_group
        source = index.p._within(index.root, relative)
        nodes[source] = json.loads(descriptor)
        selected.append(source)
        sizes = [sizes[0]+compressed, sizes[1]+count, sizes[2]+uncompressed]
        if len(selected) >= 2 and (sizes[0] >= config[0] or sizes[1] >= config[1]):
            emit()
            break
    else:
        if len(selected) >= 2:
            emit()
    index.metrics['planner_candidate_parts_visited'] = len(rows)
    return selections, nodes, metadata, through_hour


def preparation_cutoff(root):
    file = root/"compaction/closed-preparation.json"
    if not file.exists():
        if (root/"compaction/preparation-enabled.json").exists():
            raise ValueError("missing closed preparation protection")
        return dict(through_hour="", pending=[])
    value = json.loads(file.read_text(encoding="utf8"))
    from .segment_certification import digest
    if value.pop("state_hash", None) != digest(value) or value.get("schema_version") != "v2-closed-preparation-v1":
        raise ValueError("corrupt closed preparation protection")
    datetime.strptime(value["through_hour"], "%Y-%m-%dT%H")
    if not isinstance(value["pending"], list):
        raise ValueError("invalid closed preparation debt")
    return value
