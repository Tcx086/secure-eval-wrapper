"""Persisted-fact counterpart of workstation ExactL2Book and venue reconstructors.

The production TypeScript kernel remains the oracle (test_wave_a_replay.py).
"""
import hashlib
import json
import re
from bisect import bisect_left
from decimal import Decimal
from json.encoder import encode_basestring_ascii


DECIMAL = re.compile(r"\d+(?:\.\d+)?")


class ReplayBook:
    def __init__(self, venue):
        self.venue = venue
        self.trust = "AWAITING_SNAPSHOT"
        self.sides = {"bids": {}, "asks": {}}
        self.latest = None
        self.buffer = []
        self.bootstrap_cycle = None
        self.overflow = False
        self._hash_sides = None
        self._hash_keys = {}
        self._hash_levels = {}

    def invalidate(self, reason):
        self.trust = "UNTRUSTED"
        return False, reason

    def disconnect(self):
        if self.trust == "LIVE":
            self.trust = "UNTRUSTED"
        self.buffer.clear()
        self.bootstrap_cycle = None
        self.overflow = False

    def step(self, row):
        before = self.trust
        event = row["event_type"]
        if row["schema_version"] == "l2-control-event-v1":
            if event == "DISCONNECT":
                self.disconnect()
            elif event in {"BOOTSTRAP_START", "RESYNC_START"}:
                # A reason-bearing RESYNC_START records a rejected fact, not a
                # second kernel operation. Transport bootstrap controls have no reason.
                if not row.get("reason_code") and self.venue == "binance":
                    if self.trust == "LIVE":
                        self.disconnect()
                    if self.trust == "UNTRUSTED":
                        self.trust = "RESYNCING"
                    self.bootstrap_cycle = row["cycle_id"]
                    self.buffer.clear()
                    self.overflow = False
            accepted, reason = True, None
        elif self.venue == "binance" and event == "delta" and self.trust != "LIVE":
            self.bootstrap_cycle = self.bootstrap_cycle or row["cycle_id"]
            if row["cycle_id"] != self.bootstrap_cycle:
                accepted, reason = self.invalidate("CYCLE_MISMATCH")
            elif len(self.buffer) >= 10000:
                self.overflow = True
                accepted, reason = self.invalidate("BOOTSTRAP_BUFFER_OVERFLOW")
            else:
                self.buffer.append(row)
                accepted, reason = True, None
        elif self.venue == "binance" and event == "snapshot":
            accepted, reason = self.bootstrap(row)
        else:
            accepted, reason = self.apply(row)
        return {"accepted": accepted, "reason": reason, "trustBefore": before, "trustAfter": self.trust,
                "book_hash": self.content_hash() if self.trust == "LIVE" else None}

    def bootstrap(self, row):
        if self.overflow:
            return self.invalidate("BOOTSTRAP_BUFFER_OVERFLOW")
        if self.bootstrap_cycle is not None and row["cycle_id"] != self.bootstrap_cycle:
            return self.invalidate("CYCLE_MISMATCH")
        boundary = row["last_update_id"]
        if boundary is None or row["source"] != "rest":
            return self.invalidate("PROTOCOL_VIOLATION")
        boundary = int(boundary)
        while self.buffer and int(self.buffer[0]["final_update_id"]) < boundary:
            self.buffer.pop(0)
        first = next((i for i, fact in enumerate(self.buffer) if int(fact["first_update_id"]) <= boundary <= int(fact["final_update_id"])), None)
        if first is None:
            return self.invalidate("BOOTSTRAP_ALIGNMENT_FAILED")
        del self.buffer[:first]
        accepted, reason = self.apply(row)
        if not accepted:
            return accepted, reason
        accepted, reason = self.apply(self.buffer.pop(0), boundary=boundary)
        while accepted and self.buffer:
            accepted, reason = self.apply(self.buffer.pop(0))
        if accepted:
            self.bootstrap_cycle = row["cycle_id"]
        return accepted, reason

    def apply(self, row, boundary=None):
        from .l2_persistence import _millis
        try:
            if row["market_type"] != "perpetual" or row["symbol"] not in {"BTCUSDT", "ETHUSDT"}:
                raise ValueError("PROTOCOL_VIOLATION")
            if _millis(row["available_time"]) < _millis(row["received_time"]):
                raise ValueError("CAUSAL_TIME_VIOLATION")
            prepared = {}
            for side, prefix in (("bids", "bid"), ("asks", "ask")):
                levels = {}
                for price, size in zip(row[f"{prefix}_prices"], row[f"{prefix}_sizes"], strict=True):
                    if price.startswith("-"):
                        raise ValueError("INVALID_PRICE")
                    if size.startswith("-"):
                        raise ValueError("INVALID_SIZE")
                    if not DECIMAL.fullmatch(price) or not DECIMAL.fullmatch(size):
                        raise ValueError("INVALID_DECIMAL")
                    key = Decimal(price)
                    if key <= 0:
                        raise ValueError("INVALID_PRICE")
                    if key in levels:
                        raise ValueError("DUPLICATE_PRICE_IN_FRAME")
                    levels[key] = (price, size)
                prepared[side] = levels
            snapshot = row["event_type"] == "snapshot"
            if snapshot:
                if self.trust == "UNTRUSTED":
                    self.trust = "RESYNCING"
                if self.venue == "okx" and int(row["prev_seq_id"]) != -1:
                    raise ValueError("PROTOCOL_VIOLATION")
                if self.venue == "okx":
                    int(row["seq_id"])
                if self.venue == "bybit":
                    int(row["update_id"])
                    int(row["cross_sequence"])
                if self.venue == "binance" and (row["source"] != "rest" or row["last_update_id"] is None):
                    raise ValueError("PROTOCOL_VIOLATION")
            else:
                if self.trust != "LIVE":
                    raise ValueError("SNAPSHOT_REQUIRED")
                if row["cycle_id"] != self.latest["cycle_id"]:
                    raise ValueError("CYCLE_MISMATCH")
                if any(row[key] != self.latest[key] for key in ("venue", "symbol", "venue_symbol")):
                    raise ValueError("PROTOCOL_VIOLATION")
                previous = self.latest
                if self.venue == "binance":
                    if boundary is not None:
                        if not int(row["first_update_id"]) <= boundary <= int(row["final_update_id"]):
                            raise ValueError("BOOTSTRAP_ALIGNMENT_FAILED")
                    elif previous["final_update_id"] is None or row["previous_final_update_id"] != previous["final_update_id"]:
                        raise ValueError("SEQUENCE_MISMATCH")
                elif self.venue == "okx" and row["prev_seq_id"] != previous["seq_id"]:
                    raise ValueError("SEQUENCE_MISMATCH")
                elif self.venue == "bybit":
                    if int(row["update_id"]) == 1:
                        raise ValueError("PROTOCOL_VIOLATION")
                    if int(row["update_id"]) <= int(previous["update_id"]) or int(row["cross_sequence"]) < int(previous["cross_sequence"]):
                        raise ValueError("SEQUENCE_MISMATCH")
            if not snapshot:
                self._ensure_hash_cache()
            best = {}
            for side, levels in prepared.items():
                candidates = []
                for price, value in levels.items():
                    if snapshot and Decimal(value[1]) == 0:
                        raise ValueError("INVALID_SIZE")
                    if Decimal(value[1]) != 0:
                        candidates.append(price)
                if not snapshot:
                    for key in self._hash_keys[side]:
                        price = -key if side == "bids" else key
                        if price not in levels or Decimal(levels[price][1]) != 0:
                            candidates.append(price)
                            break
                if not candidates:
                    raise ValueError("EMPTY_BOOK_SIDE")
                best[side] = (max if side == "bids" else min)(candidates)
            if best["bids"] >= best["asks"]:
                raise ValueError("CROSSED_BOOK")
            # All rejection checks precede mutation. Copying 50k unchanged levels
            # for each delta dominated production replay and hid hourly backlog.
            sides = {side: {} for side in self.sides} if snapshot else self.sides
            for side, levels in prepared.items():
                for price, value in levels.items():
                    if Decimal(value[1]) == 0:
                        sides[side].pop(price, None)
                    else:
                        sides[side][price] = value
            if self._hash_sides is self.sides and not snapshot:
                for side, changes in prepared.items():
                    keys, levels = self._hash_keys[side], self._hash_levels[side]
                    for price, value in changes.items():
                        key = -price if side == "bids" else price
                        position = bisect_left(keys, key)
                        exists = position < len(keys) and keys[position] == key
                        if price not in sides[side]:
                            if exists:
                                del keys[position], levels[position]
                        else:
                            # Values passed decimal validation; keep standard JSON string escaping.
                            encoded = ("[" + encode_basestring_ascii(value[0]) + "," + encode_basestring_ascii(value[1]) + "]").encode()
                            if exists:
                                levels[position] = encoded
                            else:
                                keys.insert(position, key)
                                levels.insert(position, encoded)
                self._hash_sides = sides
            self.sides, self.latest, self.trust = sides, row, "LIVE"
            return True, None
        except (ValueError, TypeError, KeyError) as error:
            reason = str(error)
            if reason not in {"PROTOCOL_VIOLATION", "CAUSAL_TIME_VIOLATION", "INVALID_PRICE", "INVALID_SIZE", "INVALID_DECIMAL", "DUPLICATE_PRICE_IN_FRAME", "SNAPSHOT_REQUIRED", "CYCLE_MISMATCH", "BOOTSTRAP_ALIGNMENT_FAILED", "SEQUENCE_MISMATCH", "EMPTY_BOOK_SIDE", "CROSSED_BOOK"}:
                reason = "PROTOCOL_VIOLATION"
            if not (reason == "SNAPSHOT_REQUIRED" and self.trust == "AWAITING_SNAPSHOT"):
                self.trust = "UNTRUSTED"
            return False, reason

    def _ensure_hash_cache(self):
        if self._hash_sides is not self.sides:
            for side in ("bids", "asks"):
                prices = sorted(self.sides[side], reverse=side == "bids")
                self._hash_keys[side] = [-p if side == "bids" else p for p in prices]
                self._hash_levels[side] = [json.dumps(self.sides[side][p], separators=(",", ":")).encode() for p in prices]
            self._hash_sides = self.sides

    def content_hash(self):
        # Cache decimal ordering and JSON encoding, never the content identity.
        # Every call hashes the exact same bytes as the original full-book JSON.
        self._ensure_hash_cache()
        hashed = hashlib.sha256(b"[[")
        hashed.update(b",".join(self._hash_levels["bids"]))
        hashed.update(b"],[")
        hashed.update(b",".join(self._hash_levels["asks"]))
        hashed.update(b"]]")
        return hashed.hexdigest()

    def view(self, at):
        if self.trust != "LIVE":
            return None
        self._ensure_hash_cache()
        return {"available_time": at, "best_bid": self.sides["bids"][-self._hash_keys["bids"][0]][0],
                "best_ask": self.sides["asks"][self._hash_keys["asks"][0]][0]}
