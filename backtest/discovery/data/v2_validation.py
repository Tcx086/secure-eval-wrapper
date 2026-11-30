"""Offline capability replay used by bounded hourly workers.

The functions consume factual rows, keep a bounded frontier/checkpoint, and never
change the protected capture or compaction protocols.
"""
from copy import deepcopy
import hashlib
import heapq
import json
from datetime import datetime
from decimal import Decimal

from .coinbase_mbo import OrderBook
from .l2_reconstruction import ReplayBook
from .segment_certification import digest
from .v2_state import validate_state


def json_value(value):
    if isinstance(value, datetime):
        return value.isoformat().replace("+00:00", "Z")
    if isinstance(value, dict):
        return {k: json_value(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [json_value(v) for v in value]
    return value


def l2_checkpoint(book, ordinal, maximum_available, deferred_rows=(), future_witnesses=()):
    from .l2_persistence import _json_rows
    value = dict(schema_version="v2-l2-replay-checkpoint-v1", venue=book.venue, frontier=str(ordinal),
                 maximum_available=maximum_available, trust=book.trust, latest=_json_rows([book.latest])[0] if book.latest else None,
                 buffer=_json_rows(book.buffer), bootstrap_cycle=book.bootstrap_cycle, overflow=book.overflow,
                 sides={side: [book.sides[side][p] for p in sorted(book.sides[side])] for side in book.sides})
    if deferred_rows or future_witnesses:
        value.update(deferred_rows=list(deferred_rows), future_witnesses=list(future_witnesses))
    value = json_value(value)
    return {**value, "artifact_hash": digest(value)}


def restore_l2(checkpoint, venue):
    value = {k: v for k, v in checkpoint.items() if k != "artifact_hash"}
    if digest(value) != checkpoint.get("artifact_hash") or value["schema_version"] != "v2-l2-replay-checkpoint-v1" or value["venue"] != venue:
        raise ValueError("L2 checkpoint hash/source mismatch")
    book = ReplayBook(venue)
    book.sides = {side: {Decimal(p): (p, q) for p, q in pairs} for side, pairs in value["sides"].items()}
    book.latest = deepcopy(value["latest"])
    book.buffer = deepcopy(value["buffer"])
    book.trust = value["trust"]
    book.bootstrap_cycle = value["bootstrap_cycle"]
    book.overflow = value["overflow"]
    if l2_checkpoint(book, value["frontier"], value["maximum_available"], value.get("deferred_rows", []), value.get("future_witnesses", [])) != checkpoint:
        raise ValueError("L2 checkpoint did not restore exactly")
    return book


def l2_witness(row):
    from .l2_persistence import _millis
    frame = row["schema_version"] == "exact-l2-frame-v1"
    return dict(ordinal=str(row["stream_ordinal"]), available_ms=_millis(row["available_time"] if frame else row["observed_time"]),
                identity=row["source_frame_id"] if frame else row["control_event_id"],
                content=row["fact_content_hash"] if frame else row["control_event_id"])


def validate_l2_rows(product, rows, *, start_ms, end_ms, previous=None, future_witnesses=(), observer=None):
    """Preserve factual assignment while deferring a causally incomplete prefix.

    A producer/landing witness must identify every future dependency. It becomes
    an obligation matched against the next hour's actual canonical row. No future
    row is applied early and no missing ordinal is silently skipped.
    """
    from .l2_persistence import _millis, FRAME_SCHEMA, CONTROL_SCHEMA
    import pyarrow as pa
    book = restore_l2(previous, product["venue"]) if previous else ReplayBook(product["venue"])
    ordinal = int(previous["frontier"]) if previous else 0
    maximum = previous["maximum_available"] if previous else -1
    if maximum >= start_ms:
        raise ValueError("checkpoint crosses strict S(t-) boundary")
    trace = hashlib.sha256()
    count = 0
    strict = book.content_hash() if book.trust == "LIVE" else None
    latest_hash = strict
    witnesses = {int(w["ordinal"]): w for w in (previous or {}).get("future_witnesses", [])}
    for witness in future_witnesses:
        key = int(witness["ordinal"])
        if (witness["available_ms"] < end_ms or key <= ordinal or not witness["identity"] or not witness["content"]
                or key in witnesses and witnesses[key] != witness):
            raise ValueError("invalid future dependency witness")
        witnesses[key] = witness
    if len(witnesses) > 10_000:
        raise ValueError("future dependency capacity exceeded")
    deferred = []
    scanned = ordinal
    def normalize(row):
        schema = FRAME_SCHEMA if row["schema_version"] == "exact-l2-frame-v1" else CONTROL_SCHEMA
        return {field.name: (_millis(row[field.name]) if pa.types.is_timestamp(field.type)
                           else int(row[field.name]) if pa.types.is_integer(field.type) and row[field.name] is not None
                           else row[field.name]) for field in schema}
    def current_rows():
        nonlocal count
        for value in rows:
            row = normalize(value)
            when = l2_witness(row)["available_ms"]
            if not start_ms <= when < end_ms:
                raise ValueError("L2 source/segment mismatch")
            count += 1
            yield row
    prior_rows = [normalize(r) for r in (previous or {}).get("deferred_rows", [])]
    for row in heapq.merge(prior_rows, current_rows(), key=lambda r: int(r["stream_ordinal"])):
        when = _millis(row["available_time"] if row["schema_version"] == "exact-l2-frame-v1" else row["observed_time"])
        if row["venue"] != product["venue"] or row["venue_symbol"] != product["instrument"] or when >= end_ms:
            raise ValueError("L2 source/segment mismatch")
        current = int(row["stream_ordinal"])
        if current <= scanned:
            raise ValueError("L2 stream frontier gap/duplicate")
        if current-scanned > 10_001:
            raise ValueError("future dependency capacity exceeded")
        for missing in range(scanned+1, current):
            if missing not in witnesses or witnesses[missing]["available_ms"] < end_ms:
                raise ValueError("L2 stream frontier gap/duplicate")
        scanned = current
        if current in witnesses and witnesses.pop(current) != l2_witness(row):
            raise ValueError("future dependency does not match canonical row")
        if current != ordinal+1:
            deferred.append(row)
            if len(deferred) > 10_000:
                raise ValueError("deferred frontier capacity exceeded")
            continue
        # Binance emits its REST snapshot after buffered deltas whose availability
        # can be later. Keep factual assignment untouched; state knowledge is not
        # available before every dependency in the emitted prefix is available.
        effective_available = max(maximum, when)
        if when > maximum:
            strict = latest_hash
        decision = book.step(row)
        if not decision["accepted"]:
            raise ValueError(f"L2 continuity failed: {decision['reason'] or row['event_type']}")
        # Keep only a digest per factual decision, not snapshots of the whole book.
        trace.update(digest(dict(ordinal=str(current), effective_available=effective_available,
                                 strict_before_equal_timestamp=strict if when >= maximum else None,
                                 decision=decision)).encode())
        latest_hash = decision["book_hash"]
        ordinal = current
        maximum = max(maximum, when)
        if observer is not None:
            observer(row, decision, book)
    if any(w["available_ms"] < end_ms for w in witnesses.values()):
        raise ValueError("missing witnessed future dependency")
    if book.trust != "LIVE" and not deferred:
        raise ValueError("segment ends without trusted L2 state")
    checkpoint = l2_checkpoint(book, ordinal, maximum, deferred, sorted(witnesses.values(), key=lambda w: int(w["ordinal"])))
    if len(json.dumps(checkpoint)) > 32*1024*1024:
        raise ValueError("L2 checkpoint capacity exceeded")
    return dict(rows=count, trace_hash=trace.hexdigest(), checkpoint=checkpoint, strict_st_minus="PASS")


def validate_mbo_rows(product, rows, *, start_ms, end_ms, previous=None, snapshot=None):
    if previous is None and snapshot is None:
        raise ValueError("MBO snapshot/checkpoint absent")
    book = OrderBook.restore(previous) if previous else OrderBook(product["instrument"], snapshot)
    if book.instrument != product["instrument"]:
        raise ValueError("MBO checkpoint product mismatch")
    count = 0
    labels = hashlib.sha256()
    for row in rows:
        if not start_ms <= row["available_time"] < end_ms:
            raise ValueError("MBO row outside segment")
        result = book.step(row)
        if result["status"] != "APPLIED":
            raise ValueError("duplicate MBO source message")
        labels.update(digest(result).encode())
        count += 1
    return dict(rows=count, trace_hash=labels.hexdigest(), checkpoint=book.checkpoint(), synthetic_l2=book.synthetic_l2())


def validate_capability(product, rows, *, start_ms, end_ms, previous=None, **context):
    capability = product["capability"]
    if capability == "MBP_L2":
        return validate_l2_rows(product, rows, start_ms=start_ms, end_ms=end_ms, previous=previous,
                                future_witnesses=context.get("future_witnesses", ()))
    if capability == "MBO_L3":
        return validate_mbo_rows(product, rows, start_ms=start_ms, end_ms=end_ms, previous=previous, snapshot=context.get("snapshot"))
    if capability in {"DERIVATIVES_STATE", "LEVERAGE_STATE"}:
        # State snapshots are bounded by the product universe (100k members).
        checkpoint = validate_state(product, rows, start_ms=start_ms, end_ms=end_ms, previous=previous,
                                    completed_snapshots=context.get("completed_snapshots"), universes=context.get("universes"),
                                    continuous=context.get("continuous", False))
        return {"checkpoint": checkpoint}
    raise ValueError("capability validator unavailable")
