"""Capability checks on the existing specialized factual schema (no renormalization)."""
import math
from datetime import datetime

from .continuous_trade_spool import _source_fact
from .segment_certification import digest


def millis(value):
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("source timestamp lacks timezone")
        return int(parsed.timestamp() * 1000)
    raise ValueError("invalid source timestamp")


def validate_state(product, rows, *, start_ms, end_ms, previous=None, completed_snapshots=None, universes=None, continuous=False):
    if product["capability"] not in {"DERIVATIVES_STATE", "LEVERAGE_STATE"}:
        raise ValueError("state capability mismatch")
    family = product["product"]
    if previous is not None:
        value = {k: v for k, v in previous.items() if k != "artifact_hash"}
        if value.get("schema_version") != ("specialized-state-checkpoint-v2" if continuous else "specialized-state-checkpoint-v1") or value.get("product_id") != product["id"] or digest(value) != previous.get("artifact_hash"):
            raise ValueError("state checkpoint identity/hash mismatch")
    seen = set()
    snapshots = {}
    state = dict(previous["state"]) if previous else {}
    completed_history = set(previous.get("observed_snapshots", [])) if previous else set()
    frontier = previous.get("snapshot_frontier") if previous else None
    latest = previous["latest_available"] if previous else None
    prior_snapshot = previous["latest_snapshot"] if previous else None
    for row in rows:
        clean = {k: v.isoformat().replace("+00:00", "Z") if isinstance(v, datetime) else v for k, v in row.items() if v is not None}
        if family == "market_state" and row.get("premium") is None:
            clean["premium"] = None  # Official nullable field, not an invented zero.
        _source_fact(clean, 0)
        if (row["schema_version"], row["venue"], row["source_family"], row["symbol"]) != (product["schema_version"], product["venue"], family, product["instrument"]):
            raise ValueError("specialized source identity mismatch")
        available = millis(row["available_time"])
        if not start_ms <= available < end_ms or available < millis(row["received_time"]):
            raise ValueError("state outside canonical segment")
        key = row["source_event_key"]
        if key in seen:
            raise ValueError("duplicate source state identity")
        prior_member = state.get(row["instrument_id"], {})
        if prior_member.get("source_event_key") == key:
            raise ValueError("duplicate source state across boundary")
        seen.add(key)
        if latest is not None and available < latest:
            raise ValueError("state availability regression")
        for field in ("strike", "price", "amount", "open_interest", "mark_iv", "mark_price", "underlying_price", "funding", "premium", "oracle_price", "mark_oracle_spread"):
            value = row.get(field)
            if value is not None and (type(value) not in {int, float} or not math.isfinite(value)):
                raise ValueError(f"non-finite state field: {field}")
        positive = ("strike", "price", "amount", "underlying_price", "oracle_price")
        if family != "option_state":
            positive += ("mark_price",)
        for field in positive:
            if row.get(field) is not None and row[field] <= 0:
                raise ValueError(f"non-positive state field: {field}")
        for field in ("open_interest", "mark_iv", "mark_price"):
            if row.get(field) is not None and row[field] < 0:
                raise ValueError(f"negative state field: {field}")
        if product["venue"] == "deribit":
            channels = {"option_trade": {f"trades.option.{product['instrument']}.100ms"},
                        "option_instrument": {"public/get_instruments", f"instrument.state.option.{product['instrument']}"},
                        "option_state": {"public/get_book_summary_by_currency"}}
            if row["source_channel"] not in channels[family]:
                raise ValueError("invalid Deribit source channel")
            expected_source = "rest" if row["source_channel"].startswith("public/") else "websocket"
            if row["source"] != expected_source:
                raise ValueError("Deribit source/channel mismatch")
            if row.get("underlying") != product["instrument"] or not row["instrument_id"].startswith(product["instrument"] + "-"):
                raise ValueError("option underlying identity mismatch")
            if row.get("option_type") not in {"call", "put"} or millis(row["expiry_time"]) <= 0:
                raise ValueError("invalid option metadata")
            if family == "option_trade" and (row.get("direction") not in {"buy", "sell"} or row.get("trade_id") != key):
                raise ValueError("invalid option trade identity")
            if family == "option_trade":
                seq = row.get("trade_sequence")
                if type(seq) is not int or seq < 0:
                    raise ValueError("option trade sequence unavailable")
                if prior_member.get("trade_sequence") is not None and seq != prior_member["trade_sequence"]+1:
                    raise ValueError("option trade sequence discontinuity")
            if family == "option_instrument" and not row.get("instrument_state"):
                raise ValueError("missing instrument lifecycle state")
        else:
            if row["instrument_id"] != product["instrument"] or row["source_channel"] != "info/metaAndAssetCtxs" or row["source"] != "rest":
                raise ValueError("invalid Hyperliquid state source")
            if not math.isclose(row["mark_oracle_spread"], row["mark_price"]-row["oracle_price"], rel_tol=1e-12, abs_tol=1e-9):
                raise ValueError("mark/oracle dislocation mismatch")
        snapshot = row.get("snapshot_id")
        if snapshot:
            if continuous and snapshot not in snapshots:
                prefix = "deribit-options:" if product["venue"] == "deribit" else "hyperliquid-state:"
                if not snapshot.startswith(prefix):
                    raise ValueError("invalid continuous snapshot identity")
                scheduled = millis(snapshot[len(prefix):])
                if scheduled > available or frontier is not None and scheduled <= frontier:
                    raise ValueError("reused/regressed continuous snapshot")
                frontier = scheduled
            if snapshot in completed_history:
                raise ValueError("reused snapshot across boundary")
            if row["source_event_key"] != f"{snapshot}:{row['instrument_id']}":
                raise ValueError("snapshot member identity mismatch")
            members = snapshots.setdefault(snapshot, {"instruments": set(), "at": available})
            members["instruments"].add(row["instrument_id"])
            members["at"] = max(members["at"], available)
            prior_snapshot = snapshot
        state[row["instrument_id"]] = {"source_event_key": key, "available_time": available, "fact_hash": digest(clean),
                                       "trade_sequence": row.get("trade_sequence")}
        if len(state) > 100_000:
            raise ValueError("specialized state capacity exceeded")
        latest = available
    if snapshots and (completed_snapshots is None or not set(snapshots).issubset(completed_snapshots)):
        raise ValueError("partial/unacknowledged state poll")
    if product["semantics"] == "periodic":
        # Require a successful whole poll, not merely the last row of an interrupted
        # poll. Completion receipts come from the existing worker status protocol.
        if not snapshots:
            raise ValueError("missing periodic state snapshot")
        times = []
        for snapshot, members in snapshots.items():
            if family == "option_state":
                expected = (universes or {}).get(snapshot)
                if expected is None or members["instruments"] != set(expected):
                    raise ValueError("option state/universe mismatch")
            times.append(members["at"])
        cadence = product["cadence_ms"]
        previous_time = previous["latest_available"] if previous else start_ms
        if any(right-left > cadence*2 for left, right in zip([previous_time]+sorted(times), sorted(times)+[end_ms])):
            raise ValueError("missing state cadence")
    if not continuous:
        completed_history.update(snapshots)
        if len(completed_history) > 25_000:
            raise ValueError("snapshot history exceeds bounded seven-day capacity")
    value = dict(schema_version="specialized-state-checkpoint-v2" if continuous else "specialized-state-checkpoint-v1", product_id=product["id"], state=state,
                 observed_snapshots=sorted(completed_history),
                 latest_available=latest, latest_snapshot=prior_snapshot)
    if continuous:
        value["snapshot_frontier"] = frontier
    return {**value, "artifact_hash": digest(value)}
