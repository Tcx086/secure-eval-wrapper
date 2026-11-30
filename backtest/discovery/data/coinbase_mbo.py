"""Exact public Coinbase Exchange full-feed facts and deterministic MBO replay.

Protocol consulted 2026-10-01: docs.cdp.coinbase.com/exchange/websocket-feed/channels
and /authentication. Full/level3 require Exchange market-data authentication.
No order endpoint or private user/activate telemetry is implemented here.
"""
from __future__ import annotations

import json
import re
from collections import OrderedDict
from copy import deepcopy
from decimal import Decimal, localcontext
from pathlib import Path

from . import l2_persistence as storage
from .segment_certification import digest, integer

SCHEMA = "coinbase-raw-mbo-v1"
CHECKPOINT = "coinbase-mbo-checkpoint-v1"
PRODUCTS = {"BTC-USD", "ETH-USD"}
EVENTS = {"received", "open", "done", "match", "change"}


def decimal(value, *, positive=False):
    if not isinstance(value, str) or len(value) > 100 or not re.fullmatch(r"\d+(?:\.\d+)?", value):
        raise ValueError("invalid exact Coinbase decimal")
    number = Decimal(value)
    if positive and number <= 0:
        raise ValueError("Coinbase decimal must be positive")
    return number


def text_decimal(value):
    result = format(value, "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


def sequence(value):
    if type(value) is int and value >= 0:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r"0|[1-9]\d*", value):
        return value
    raise ValueError("invalid exact source sequence")


def order_id(value):
    if not isinstance(value, str) or not value or len(value) > 128:
        raise ValueError("invalid order identity")
    return value


def raw_event(raw, received_ms, *, occurrence):
    integer(received_ms, "receive time")
    integer(occurrence, "receive ordinal")
    if not isinstance(raw, str) or len(raw) > 1_048_576:
        raise ValueError("invalid raw MBO message")
    message = json.loads(raw)
    if not isinstance(message, dict) or message.get("product_id") not in PRODUCTS or message.get("type") not in EVENTS:
        raise ValueError("unsupported public MBO message")
    if message.get("private") or any(k.endswith(("user_id", "profile_id", "fee_rate")) or k == "client_oid" for k in message):
        raise ValueError("private telemetry is outside the public MBO contract")
    frontier = sequence(message.get("sequence"))
    if message.get("side") not in {"buy", "sell"}:
        raise ValueError("invalid MBO side")
    timestamp = message.get("time")
    if not isinstance(timestamp, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z", timestamp):
        raise ValueError("invalid source timestamp")
    from datetime import datetime
    datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    kind = message["type"]
    for key in (("maker_order_id", "taker_order_id") if kind == "match" else ("order_id",)):
        order_id(message.get(key))
    for field in ("price", "size", "remaining_size", "old_size", "new_size", "old_price", "new_price", "funds", "old_funds", "new_funds"):
        if message.get(field) is not None:
            decimal(message[field], positive=field in {"price", "old_price", "new_price"})
    if kind == "open":
        decimal(message.get("price"), positive=True)
        decimal(message.get("remaining_size"), positive=True)
    if kind == "match":
        decimal(message.get("price"), positive=True)
        decimal(message.get("size"), positive=True)
        sequence(message.get("trade_id"))
    if kind == "received" and message.get("order_type") not in {"limit", "market"}:
        raise ValueError("invalid received order type")
    if kind == "done" and message.get("reason") not in {"filled", "canceled"}:
        raise ValueError("invalid terminal reason")
    public = {**message, "sequence": frontier}
    value = dict(schema_version=SCHEMA, venue="coinbase", source="coinbase-public", product="full",
                 instrument=message["product_id"], source_contract_version="1", sequence=frontier,
                 event_type=kind, received_time=received_ms, available_time=received_ms,
                 occurrence=str(occurrence), event_time=timestamp, raw=raw, message=public,
                 fact_hash=digest(public))
    return {**value, "raw_id": digest(value)}


def verify_event(event):
    if raw_event(event["raw"], event["received_time"], occurrence=int(event["occurrence"])) != event:
        raise ValueError("MBO raw identity mismatch")


def publish_batch(root, events):
    """Independent MBO facts: immutable JSON payload plus a canonical commit marker.

    Small bounded batches preserve the original feed bytes; no MBO-to-MBP collapse.
    This is a new factual product, not an alternate authority for existing L2 data.
    """
    if not events or len(events) > 10_000:
        raise ValueError("MBO batch must contain 1..10000 receptions")
    for event in events:
        verify_event(event)
    if len({e["raw_id"] for e in events}) != len(events):
        raise ValueError("duplicate MBO reception")
    if len({(e["instrument"], e["available_time"] // 3_600_000) for e in events}) != 1:
        raise ValueError("MBO batch crosses product/hour")
    root = Path(root)
    batch_id = digest(events)
    relative = f"mbo/{events[0]['instrument']}/{events[0]['available_time']//3_600_000}/{batch_id}.json"
    target = root / relative
    marker_path = root / "mbo/commits" / f"{batch_id}.json"
    with storage._compaction_lock(root, filename="mbo-publication.lock"):
        from .segment_certification import _publish
        _publish(target, events)
        marker = dict(schema_version="coinbase-mbo-commit-v1", batch_id=batch_id, rows=len(events),
                      instrument=events[0]["instrument"], source="coinbase-public", path=relative,
                      sha256=storage._sha256_file(target), bytes=target.stat().st_size)
        _publish(marker_path, marker)
    return marker


def publish_snapshot(root, instrument, raw, received_ms):
    integer(received_ms, "snapshot receive time")
    snapshot = json.loads(raw)
    OrderBook(instrument, snapshot)  # Validate the entire seed before publication.
    value = dict(schema_version="coinbase-mbo-snapshot-v1", source="coinbase-public", instrument=instrument,
                 received_time=received_ms, raw=raw, snapshot=snapshot)
    identity = digest(value)
    relative = f"mbo/snapshots/{identity}.json"
    root = Path(root)
    from .segment_certification import _publish
    with storage._compaction_lock(root, filename="mbo-publication.lock"):
        _publish(root/relative, value)
        marker = dict(schema_version="coinbase-mbo-snapshot-commit-v1", path=relative,
                      sha256=storage._sha256_file(root/relative), bytes=(root/relative).stat().st_size,
                      instrument=instrument, source="coinbase-public")
        _publish(root/"mbo/commits"/f"snapshot-{identity}.json", marker)
    return marker


class OrderBook:
    def __init__(self, instrument, snapshot, *, source_identity="coinbase-public"):
        if instrument not in PRODUCTS or source_identity != "coinbase-public":
            raise ValueError("invalid MBO source")
        if snapshot.get("auction_mode") is True:
            raise ValueError("auction snapshot cannot seed continuous-book certification")
        self.instrument = instrument
        self.source_identity = source_identity
        self.frontier = int(sequence(snapshot["sequence"]))
        self.orders = {}
        self.pending = {}
        self.recent = OrderedDict()
        self.snapshot_hash = digest(snapshot)
        self.latest_available = None
        self.last_event_time = snapshot.get("time")
        for key, side in (("bids", "buy"), ("asks", "sell")):
            for price, size, oid in snapshot[key]:
                oid = order_id(oid)
                if oid in self.orders:
                    raise ValueError("duplicate snapshot order")
                self.orders[oid] = dict(side=side, price=text_decimal(decimal(price, positive=True)),
                                        remaining=text_decimal(decimal(size, positive=True)), status="OPEN",
                                        opened_sequence=None, received_time=None, opened_time=None,
                                        first_observed_time=snapshot.get("time"))

    def step(self, event):
        verify_event(event)
        if event["instrument"] != self.instrument or event["source"] != self.source_identity:
            raise ValueError("MBO source identity mismatch")
        seq = int(event["sequence"])
        if seq <= self.frontier:
            if self.recent.get(str(seq)) == event["fact_hash"]:
                return {"status": "DUPLICATE", "labels": []}
            raise ValueError("conflicting/unproven prior source sequence")
        if seq != self.frontier + 1:
            raise ValueError("source sequence gap; snapshot recovery required")
        if self.latest_available is not None and event["available_time"] < self.latest_available:
            raise ValueError("MBO availability regression")
        msg = event["message"]
        kind = msg["type"]
        oid = msg.get("order_id", msg.get("maker_order_id"))
        current = self.orders.get(oid)
        before = dict(current) if current else None
        pending_before = self.pending.get(oid)
        labels = []
        with localcontext() as context:
            context.prec = 256  # Decimal fields have at most 100 characters.
            if kind == "received":
                if oid in self.orders or oid in self.pending:
                    raise ValueError("duplicate received order identity")
                self.pending[oid] = dict(side=msg["side"], received_time=event["event_time"], order_type=msg["order_type"])
            elif kind == "open":
                if current is not None:
                    raise ValueError("order already open")
                pending = self.pending.get(oid)
                if pending and (pending["side"] != msg["side"] or pending["order_type"] == "market"):
                    raise ValueError("invalid received/open transition")
                # A snapshot does not contain non-resting received orders. Open is
                # itself authoritative even when received predates the snapshot.
                self.orders[oid] = dict(side=msg["side"], price=text_decimal(decimal(msg["price"], positive=True)),
                                        remaining=text_decimal(decimal(msg["remaining_size"], positive=True)), status="OPEN",
                                        opened_sequence=str(seq), received_time=pending["received_time"] if pending else None,
                                        opened_time=event["event_time"], first_observed_time=event["event_time"])
                self.pending.pop(oid, None)
                labels.append(dict(kind="new_order_volume", order_id=oid, quantity=msg["remaining_size"]))
            elif kind == "match":
                if current is None:
                    raise ValueError("unknown maker mutation")
                self._same_order(current, msg, "price")
                remaining = decimal(current["remaining"]) - decimal(msg["size"], positive=True)
                if remaining < 0:
                    raise ValueError("negative remaining size")
                current["remaining"] = text_decimal(remaining)
                current["status"] = "FILLED_PENDING_DONE" if remaining == 0 else "OPEN"
                labels.append(dict(kind="fill_event", order_id=oid, taker_order_id=msg["taker_order_id"], quantity=msg["size"], partial=remaining > 0))
            elif kind == "change":
                if msg.get("reason") not in {None, "STP", "modify_order"}:
                    raise ValueError("unsupported change reason")
                if current is not None:
                    if current["status"] != "OPEN":
                        raise ValueError("change after fill")
                    price_key = "old_price" if msg.get("reason") == "modify_order" else "price"
                    self._same_order(current, msg, price_key)
                    if decimal(msg.get("old_size")) != decimal(current["remaining"]):
                        raise ValueError("change old size mismatch")
                    size = decimal(msg.get("new_size"))
                    if msg.get("reason") != "modify_order" and size > decimal(current["remaining"]):
                        raise ValueError("STP cannot increase size")
                    new_price = msg.get("new_price", current["price"])
                    decimal(new_price, positive=True)
                    current.update(remaining=text_decimal(size), price=text_decimal(decimal(new_price)), opened_sequence=None,
                                   status="OPEN" if size > 0 else "ZERO_PENDING_DONE")
                # Official full-feed changes to received/market orders do not
                # mutate the resting book. Never synthesize a missing order.
            elif kind == "done":
                if current is not None:
                    self._same_order(current, msg, "price")
                    if decimal(msg.get("remaining_size")) != decimal(current["remaining"]):
                        raise ValueError("terminal remaining size mismatch")
                    if msg["reason"] == "filled" and decimal(current["remaining"]) != 0:
                        raise ValueError("filled terminal retains quantity")
                    labels.append(dict(kind="cancellation_volume" if msg["reason"] == "canceled" else "terminal_fill",
                                       order_id=oid, quantity=current["remaining"], received_time=current["received_time"],
                                       terminal_time=event["event_time"]))
                    del self.orders[oid]
                self.pending.pop(oid, None)
            # Public membership/volume changes do not prove queue priority or
            # hidden links between different order IDs.
            after = self.orders.get(oid)
            old_level = (before["side"], before["price"]) if before else None
            new_level = (after["side"], after["price"]) if after else None
            old_size = decimal(before["remaining"]) if before else Decimal(0)
            new_size = decimal(after["remaining"]) if after else Decimal(0)
            for level in sorted({v for v in (old_level, new_level) if v}):
                prior = old_size if old_level == level else Decimal(0)
                following = new_size if new_level == level else Decimal(0)
                added, removed = max(following-prior, Decimal(0)), max(prior-following, Decimal(0))
                if added or removed:
                    labels.append(dict(kind="queue_turnover", order_id=oid, side=level[0], price=level[1],
                                       added=text_decimal(added), removed=text_decimal(removed), cause=kind))
                    if added:
                        labels.append(dict(kind="replenishment", order_id=oid, side=level[0], price=level[1],
                                           quantity=text_decimal(added), linkage="OBSERVED_VOLUME_ADDITION_ONLY"))
            if kind == "done":
                labels.append(dict(kind="order_lifetime", order_id=oid, reason=msg["reason"],
                                   **age(before or pending_before or {}, event["event_time"])))
        # ponytail: retain 4096 sequence fingerprints; older reordering requires
        # explicit snapshot recovery instead of an unbounded duplicate dictionary.
        self.recent[str(seq)] = event["fact_hash"]
        while len(self.recent) > 4096:
            self.recent.popitem(last=False)
        if len(self.orders) + len(self.pending) > 2_000_000:
            raise ValueError("MBO state capacity exceeded")
        self.frontier = seq
        self.latest_available = event["available_time"]
        self.last_event_time = event["event_time"]
        return {"status": "APPLIED", "labels": labels, "sequence": str(seq), "raw_id": event["raw_id"]}

    @staticmethod
    def _same_order(order, msg, price_field):
        if order["side"] != msg["side"] or decimal(order["price"]) != decimal(msg.get(price_field), positive=True):
            raise ValueError("order side/price mismatch")

    def checkpoint(self):
        value = dict(schema_version=CHECKPOINT, capability="MBO_L3", source=self.source_identity,
                     instrument=self.instrument, frontier=str(self.frontier), orders=self.orders, pending=self.pending,
                     recent=[list(item) for item in self.recent.items()], snapshot_hash=self.snapshot_hash, latest_available=self.latest_available,
                     last_event_time=self.last_event_time, queue_order_claim="UNPROVEN")
        return deepcopy({**value, "artifact_hash": digest(value)})

    @classmethod
    def restore(cls, checkpoint):
        value = {k: v for k, v in checkpoint.items() if k != "artifact_hash"}
        if value.get("schema_version") != CHECKPOINT or value.get("capability") != "MBO_L3" or digest(value) != checkpoint.get("artifact_hash"):
            raise ValueError("invalid MBO checkpoint hash/schema")
        book = cls(value["instrument"], dict(sequence=value["frontier"], bids=[], asks=[]), source_identity=value["source"])
        for oid, order in value["orders"].items():
            order_id(oid)
            decimal(order["price"], positive=True)
            quantity = decimal(order["remaining"])
            statuses = {"OPEN"} if quantity > 0 else {"FILLED_PENDING_DONE", "ZERO_PENDING_DONE"}
            if order["side"] not in {"buy", "sell"} or order["status"] not in statuses:
                raise ValueError("invalid checkpoint order state")
        book.orders = deepcopy(value["orders"])
        book.pending = deepcopy(value["pending"])
        book.recent = OrderedDict(value["recent"])
        book.snapshot_hash = value["snapshot_hash"]
        book.latest_available = value["latest_available"]
        book.last_event_time = value["last_event_time"]
        if book.checkpoint() != checkpoint:
            raise ValueError("checkpoint does not reproduce state")
        return book

    def synthetic_l2(self):
        levels = {"buy": {}, "sell": {}}
        with localcontext() as context:
            context.prec = 256
            for order in self.orders.values():
                if decimal(order["remaining"]) == 0:
                    continue
                side = levels[order["side"]]
                price = decimal(order["price"])
                side[price] = side.get(price, Decimal(0)) + decimal(order["remaining"])
        value = dict(projection_version="coinbase-mbo-to-mbp-v1", source=self.source_identity,
                     instrument=self.instrument, l3_frontier=str(self.frontier),
                     checkpoint_hash=self.checkpoint()["artifact_hash"],
                     bids=[[text_decimal(p), text_decimal(q)] for p, q in sorted(levels["buy"].items(), reverse=True)],
                     asks=[[text_decimal(p), text_decimal(q)] for p, q in sorted(levels["sell"].items())])
        return {**value, "result_identity": digest(value)}

    def label_state(self):
        queues, orders = {}, {}
        for oid, order in self.orders.items():
            orders[oid] = {**deepcopy(order), "age": age(order, self.last_event_time),
                           "liquidity_persistence": {"survives_at_frontier": decimal(order["remaining"]) > 0,
                               "remaining": order["remaining"], "observed_resting_ns": elapsed(order.get("opened_time"), self.last_event_time)}}
            if decimal(order["remaining"]) > 0:
                queues.setdefault(f"{order['side']}:{order['price']}", []).append(oid)
        return dict(schema_version="mbo-teacher-label-interface-v1", frontier=str(self.frontier),
                    orders=orders, queues={k: sorted(v) for k, v in sorted(queues.items())}, observed_order_age_available=True,
                    snapshot_order_age="LEFT_CENSORED", queue_composition="OBSERVED_MEMBERSHIP",
                    queue_priority="UNPROVEN", replenishment_chain="NOT_IDENTIFIABLE_FROM_PUBLIC_ORDER_IDS")


def elapsed(start, end):
    """Exact source-clock nanoseconds, never a fabricated age for a censored seed."""
    if start is None or end is None:
        return None
    from datetime import datetime
    def ns(value):
        whole, _, fraction = value.rstrip("Z").partition(".")
        delta = datetime.fromisoformat(whole) - datetime(1970, 1, 1)
        return (delta.days*86400+delta.seconds)*1_000_000_000 + int(fraction.ljust(9, "0") or "0")
    duration = ns(end)-ns(start)
    return str(duration) if duration >= 0 else None


def age(order, at):
    duration = elapsed(order.get("received_time"), at)
    return dict(age_ns=duration, observation="EXACT" if duration is not None else "LEFT_CENSORED",
                observed_minimum_ns=elapsed(order.get("first_observed_time"), at))


def land(root, document):
    """One bounded durable spool -> existing MBO factual authority; safe to retry."""
    if document["kind"] == "snapshot":
        marker = publish_snapshot(root, document["instrument"], document["raw"], document["received_ms"])
        stem = Path(marker["path"]).stem
        return dict(instrument=marker["instrument"], at=document["received_ms"], count=0,
                    frontier=sequence(json.loads(document["raw"])["sequence"]),
                    artifacts=[dict(path=marker["path"], role="checkpoint"),
                               dict(path=f"mbo/commits/snapshot-{stem}.json", role="marker")])
    if document["kind"] != "events" or not 1 <= len(document["events"]) <= 10_000:
        raise ValueError("invalid MBO spool")
    events = [raw_event(e["raw"], e["received_ms"], occurrence=e["occurrence"]) for e in document["events"]]
    marker = publish_batch(root, events)
    return dict(instrument=marker["instrument"], at=events[0]["available_time"], count=len(events),
                frontier=events[-1]["sequence"], artifacts=[dict(path=marker["path"], role="data"),
                    dict(path=f"mbo/commits/{marker['batch_id']}.json", role="marker")])


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--input", type=Path, required=True)
    args = parser.parse_args()
    if args.input.stat().st_size > 32*1024*1024:
        raise ValueError("MBO spool byte bound exceeded")
    print(json.dumps(land(args.root, json.loads(args.input.read_text(encoding="utf8")))))
