"""Deterministic synthetic L2 construction shared by tests; no factual authority."""

import json
from pathlib import Path

from backtest.discovery.data.l2_persistence import _hash_fields, read_spool


def _frame(
    ordinal: str,
    *,
    event: str = "delta",
    available_time: int = 1_001,
    seq_id: str = "10",
    prev_seq_id: str = "9",
    bid_prices: list[str] | None = None,
    bid_sizes: list[str] | None = None,
    ask_prices: list[str] | None = None,
    ask_sizes: list[str] | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "schema_version": "exact-l2-frame-v1", "source_frame_id": "", "fact_content_hash": "",
        "venue": "okx", "market_type": "perpetual", "symbol": "BTCUSDT", "venue_symbol": "BTC-USDT-SWAP",
        "source": "websocket", "event_type": event, "cycle_id": "c1", "stream_ordinal": ordinal, "local_frame_ordinal": ordinal,
        "exchange_event_time_native": str(900 + int(ordinal)), "exchange_event_time_unit": "ms", "received_time": available_time - 1,
        "available_time": available_time, "first_update_id": None, "final_update_id": None, "previous_final_update_id": None,
        "last_update_id": None, "seq_id": seq_id, "prev_seq_id": "-1" if event == "snapshot" else prev_seq_id, "deprecated_checksum": "0",
        "update_id": None, "cross_sequence": None, "bid_prices": bid_prices or ["100.00"], "bid_sizes": bid_sizes or ["1.0"],
        "ask_prices": ask_prices or ["101.00"], "ask_sizes": ask_sizes or ["1.0"],
    }
    content = [
        "venue", "market_type", "symbol", "venue_symbol", "source", "event_type", "exchange_event_time_native", "exchange_event_time_unit",
        "first_update_id", "final_update_id", "previous_final_update_id", "last_update_id", "seq_id", "prev_seq_id", "deprecated_checksum",
        "update_id", "cross_sequence", "bid_prices", "bid_sizes", "ask_prices", "ask_sizes",
    ]
    row["fact_content_hash"] = _hash_fields("microstructure.exact-l2-fact.v1", [(name, row[name]) for name in content])
    occurrence = ["venue", "market_type", "venue_symbol", "source", "event_type", "cycle_id", "stream_ordinal", "local_frame_ordinal", "received_time", "available_time", "fact_content_hash"]
    row["source_frame_id"] = _hash_fields("microstructure.exact-l2-captured-occurrence.v1", [(name, row[name]) for name in occurrence])
    return row


def _checkpoint() -> dict[str, object]:
    row: dict[str, object] = {
        "derivation_version": "trusted-l2-checkpoint-v1", "venue": "okx", "market_type": "perpetual", "symbol": "BTCUSDT",
        "venue_symbol": "BTC-USDT-SWAP", "cycle_id": "c1", "checkpoint_time": 1_000,
        "source_frame_id": _frame("1", event="snapshot", available_time=1_000)["source_frame_id"],
        "source_fact_content_hash": _frame("1", event="snapshot", available_time=1_000)["fact_content_hash"], "source_stream_ordinal": "1",
        "latest_received_time": 999, "latest_available_time": 1_000, "native_sequence_watermark": "10", "book_content_hash": "",
        "bid_prices": ["100.00"], "bid_sizes": ["1.0"], "ask_prices": ["101.00"], "ask_sizes": ["1.0"],
    }
    row["book_content_hash"] = _hash_fields("microstructure.trusted-l2-book.v1", [
        ("bid_prices", row["bid_prices"]), ("bid_sizes", row["bid_sizes"]), ("ask_prices", row["ask_prices"]), ("ask_sizes", row["ask_sizes"]),
    ])
    return row


def _spool(path: Path, records: list[dict[str, object]], checkpoints: list[dict[str, object]] | None = None, *, validate: bool = True, created_at: int = 1_100) -> Path:
    checkpoints = checkpoints or []
    identity = _hash_fields("microstructure.l2-spool-batch.v1", [("created_at", created_at), ("records", records), ("checkpoints", checkpoints)])
    document = {"schema_version": "l2-durable-spool-batch-v1", "batch_id": f"l2-batch:{identity}", "created_at": created_at, "row_count": len(records), "records": records, "checkpoints": checkpoints}
    path.write_text(json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    if validate:
        assert read_spool(path)[0]["batch_id"] == document["batch_id"]
    return path
