"""Authoritative active-part selection and bounded, ordered replay batches."""
import json
import time
from bisect import bisect_right
from copy import deepcopy
from decimal import Decimal
from functools import lru_cache
from itertools import accumulate

import duckdb
import pyarrow.parquet as pq

from . import l2_persistence as p
from .l2_reconstruction import ReplayBook


def iter_facts(root, relative_path, *, expected_descriptor, batch_size=128):
    """Read one pinned active part without materializing its history or deriving a book.

    Additive event-replay hook. Existing replay/checkpoint selection is unchanged.
    Native integer identifiers are restored to their spool string representation.
    """
    import pyarrow as pa

    if not 1 <= batch_size <= 1024:
        raise ValueError("invalid factual batch bound")
    active, descriptors = p._active_descriptors(root, authoritative=True)
    path = p._within(root, relative_path)
    if path not in active or descriptors[path] != expected_descriptor:
        raise ValueError("pinned exact L2 active descriptor changed")
    descriptor = descriptors[path]
    schema = {"frames": p.FRAME_SCHEMA, "controls": p.CONTROL_SCHEMA}.get(descriptor["dataset"])
    if schema is None:
        raise ValueError("derived checkpoints are not factual replay events")
    p._verify_file(path, descriptor)
    with pq.ParquetFile(path) as parquet:
        p._verify_schema(parquet, schema)
        for batch in parquet.iter_batches(batch_size=batch_size, use_threads=False):
            for row in batch.to_pylist():
                for field in schema:
                    value = row[field.name]
                    if value is not None and pa.types.is_integer(field.type):
                        row[field.name] = str(value)
                    elif value is not None and pa.types.is_timestamp(field.type):
                        row[field.name] = p._millis(value)
                p._validate_records([row], [])
                yield row


def replay(root, *, venue, venue_symbol, start_ms, end_ms, metrics=None, trace=None, authoritative=False, view=None):
    if venue not in {"binance", "okx", "bybit"} or start_ms > end_ms:
        raise ValueError("invalid replay lane/window")
    started = time.perf_counter()
    active, descriptors = p._active_descriptors(root, authoritative=authoritative)
    stats = {"active_files_total": len(active), "files_selected": 0, "rows_total": sum(descriptors[f]["row_count"] for f in active), "rows_materialized": 0}
    selected = set()
    metadata = {}
    def file_metadata(file):
        meta = metadata.pop(file, None)
        if meta is None:
            meta = pq.ParquetFile(file).metadata
        metadata[file] = meta
        # ponytail: eight footers cap replay RSS; increase only if repeated reads dominate.
        if len(metadata) > 8:
            metadata.pop(next(iter(metadata)))
        return meta
    symbol = venue_symbol.replace("-USDT-SWAP", "USDT")
    candidates = sorted(f for f in active if f"venue={venue}" in f.parts and f"symbol={symbol}" in f.parts)
    payload_columns = {
        "frames": "schema_version,event_type,cycle_id,stream_ordinal,venue,market_type,symbol,venue_symbol,source,received_time,available_time,first_update_id,final_update_id,previous_final_update_id,last_update_id,seq_id,prev_seq_id,update_id,cross_sequence,bid_prices,bid_sizes,ask_prices,ask_sizes",
        "controls": "schema_version,event_type,cycle_id,stream_ordinal,reason_code",
        "checkpoints": ",".join(p.CHECKPOINT_SCHEMA.names),
    }

    @lru_cache(maxsize=2)
    def payload_group(file_id, group, full=False):
        file = candidates[file_id]
        with pq.ParquetFile(file) as parquet:
            columns = None if full else payload_columns[descriptors[file]["dataset"]].split(",")
            return parquet.read_row_group(group, columns=columns, use_threads=False)

    row_offsets = {}

    def files(dataset, low=None, high=end_ms, anchor=-1, upper_ordinal=None):
        result = []
        field = {"frames": "available_time", "controls": "observed_time", "checkpoints": "checkpoint_time"}[dataset]
        ordinal = "source_stream_ordinal" if dataset == "checkpoints" else "stream_ordinal"
        for file in candidates:
            if descriptors[file]["dataset"] != dataset:
                continue
            meta = file_metadata(file)
            possible = False
            for i in range(meta.num_row_groups):
                group = meta.row_group(i)
                columns = {group.column(j).path_in_schema: group.column(j).statistics for j in range(group.num_columns)}
                ts, seq, lane = columns.get(field), columns.get(ordinal), columns.get("venue_symbol")
                if lane and lane.has_min_max and not lane.min <= venue_symbol <= lane.max:
                    continue
                if ts and ts.has_min_max and ((high is not None and p._millis(ts.min) > high) or (low is not None and p._millis(ts.max) < low)):
                    continue
                if seq and seq.has_min_max and int(seq.max) <= anchor:
                    continue
                if seq and seq.has_min_max and upper_ordinal is not None and int(seq.min) > upper_ordinal:
                    continue
                possible = True
                break
            if possible:
                if file not in selected:
                    p._verify_file(file, descriptors[file])
                    selected.add(file)
                result.append(str(file))
        return sorted(result)

    # Sort scalar row locators, not nested book payloads. Hydrate at most two
    # authoritative Parquet row groups; returning views retains the existing API.
    with duckdb.connect() as db:
        db.execute("SET TimeZone='UTC'")
        db.execute("SET memory_limit='256MB'")
        db.execute("SET threads=1")
        paths = [str(file) for file in candidates]
        db.execute("CREATE TEMP TABLE replay_file_ids AS SELECT unnest(?::VARCHAR[]) AS filename, generate_subscripts(?::VARCHAR[],1)-1 AS replay_file", [paths, paths])

        def rows(query, args, *, full_payload=False):
            cursor = db.execute(query, args)
            names = [column[0] for column in cursor.description]
            while batch := cursor.fetchmany(512):
                stats["rows_materialized"] += len(batch)
                for values in batch:
                    row = dict(zip(names, values))
                    if "replay_file" in row:
                        file_id, physical_row = row["replay_file"], row["replay_row"]
                        if file_id not in row_offsets:
                            meta = file_metadata(candidates[file_id])
                            row_offsets[file_id] = list(accumulate((meta.row_group(i).num_rows for i in range(meta.num_row_groups)), initial=0))
                        offsets = row_offsets[file_id]
                        group = bisect_right(offsets, physical_row)-1
                        payload = payload_group(file_id, group, full_payload).slice(physical_row-offsets[group], 1).to_pylist()[0]
                        ordinal = "source_stream_ordinal" if descriptors[candidates[file_id]]["dataset"] == "checkpoints" else "stream_ordinal"
                        if payload[ordinal] != row["stream_ordinal"]:
                            raise ValueError("replay row locator mismatch")
                        row = payload if full_payload else {**payload, "replay_time": row["replay_time"]}
                    yield row

        checkpoint = None
        checkpoint_paths = files("checkpoints", high=start_ms)
        offset = 0
        while checkpoint_paths:
            checkpoint = next(rows("SELECT source_stream_ordinal AS stream_ordinal, replay_file, file_row_number AS replay_row, epoch_ms(checkpoint_time) AS replay_time FROM read_parquet(?, hive_partitioning=false, filename=true, file_row_number=true) JOIN replay_file_ids USING (filename) WHERE venue=? AND venue_symbol=? AND checkpoint_time<=epoch_ms(CAST(? AS BIGINT)) ORDER BY checkpoint_time DESC, source_stream_ordinal DESC LIMIT 1 OFFSET ?", [checkpoint_paths, venue, venue_symbol, start_ms, offset]), None)
            if checkpoint is None:
                break
            source_ordinal = int(checkpoint["source_stream_ordinal"])
            paths = files("frames", high=end_ms if view is None else None, anchor=source_ordinal-1, upper_ordinal=source_ordinal)
            anchors = list(rows("SELECT stream_ordinal, replay_file, file_row_number AS replay_row FROM read_parquet(?, hive_partitioning=false, filename=true, file_row_number=true) JOIN replay_file_ids USING (filename) WHERE venue=? AND venue_symbol=? AND source_frame_id=? AND fact_content_hash=? AND stream_ordinal=? LIMIT 2", [paths, venue, venue_symbol, checkpoint["source_frame_id"], checkpoint["source_fact_content_hash"], checkpoint["source_stream_ordinal"]], full_payload=True)) if paths else []
            if len(anchors) != 1 or anchors[0]["cycle_id"] != checkpoint["cycle_id"]:
                raise ValueError("checkpoint source anchor mismatch")
            # Buffered-delta time can predate the source snapshot. Try an older
            # checkpoint rather than establishing trust before that source arrived.
            source_available = p._millis(anchors[0]["available_time"])
            if view is None:
                if source_available <= start_ms:
                    break  # Preserve the default inclusive checkpoint/replay contract.
            elif max(source_available, p._millis(checkpoint["latest_available_time"]),
                     p._millis(checkpoint["latest_received_time"])) < start_ms:
                # S(t-): latest_available_time is the last applied frame, not a maximum.
                # Bound the entire cycle prefix, including Binance's buffered deltas.
                # ponytail: conservatively include superseded facts; track exact dependencies only if seed rejection is costly.
                crosses_boundary = False
                for dataset, field in (("frames", "available_time"), ("controls", "observed_time")):
                    history_paths = files(dataset, low=start_ms, high=None, upper_ordinal=source_ordinal)
                    if history_paths and next(rows(
                        f"SELECT 1 AS crosses_boundary FROM read_parquet(?, hive_partitioning=false) WHERE venue=? AND venue_symbol=? AND cycle_id=? AND stream_ordinal<=? AND epoch_ms({field})>=? LIMIT 1",
                        [history_paths, venue, venue_symbol, checkpoint["cycle_id"], source_ordinal, start_ms]), None):
                        crosses_boundary = True
                        break
                if not crosses_boundary:
                    break
            checkpoint = None
            offset += 1
        book = ReplayBook(venue)
        anchor = -1
        if checkpoint:
            expected = p._hash_fields("microstructure.trusted-l2-book.v1", [(field, checkpoint[field]) for field in ("bid_prices", "bid_sizes", "ask_prices", "ask_sizes")])
            if checkpoint["book_content_hash"] != expected:
                raise ValueError("checkpoint content hash mismatch")
            # Restore the post-apply state, including Binance's buffered-delta watermark.
            book.latest = dict(anchors[0])
            if venue == "binance":
                book.latest["final_update_id"] = int(checkpoint["native_sequence_watermark"])
            book.sides = {side: {Decimal(price): (price, size) for price, size in zip(checkpoint[f"{prefix}_prices"], checkpoint[f"{prefix}_sizes"], strict=True)} for side, prefix in (("bids", "bid"), ("asks", "ask"))}
            if not all(book.sides.values()) or max(book.sides["bids"]) >= min(book.sides["asks"]):
                raise ValueError("invalid checkpoint book")
            book.trust = "LIVE"
            book.bootstrap_cycle = checkpoint["cycle_id"]
            anchor = int(checkpoint["source_stream_ordinal"])

        queries, args = [], []
        for dataset, field in (("frames", "available_time"), ("controls", "observed_time")):
            paths = files(dataset, anchor=anchor)
            if paths:
                queries.append(f"SELECT stream_ordinal, replay_file, file_row_number AS replay_row, epoch_ms({field}) AS replay_time FROM read_parquet(?, hive_partitioning=false, filename=true, file_row_number=true) JOIN replay_file_ids USING (filename) WHERE venue=? AND venue_symbol=? AND stream_ordinal>? AND {field}<=epoch_ms(CAST(? AS BIGINT))")
                args.extend([paths, venue, venue_symbol, anchor, end_ms])
        output = []
        if view is not None and checkpoint:
            # Availability can differ from emission order. Reconstruct the boundary
            # separately so the normal stream-ordered replay remains unchanged.
            boundary = deepcopy(book)
            if queries:
                for row in rows("SELECT * FROM (" + " UNION ALL BY NAME ".join(queries) + ") WHERE replay_time<? ORDER BY stream_ordinal", args + [start_ms]):
                    boundary.step(row)
            output.append(view(boundary, start_ms))
        if queries:
            # stream_ordinal is the parent emission order, including bootstrap buffering;
            # snapshot availability can precede its emission after alignment.
            for row in rows("SELECT * FROM (" + " UNION ALL BY NAME ".join(queries) + ") ORDER BY stream_ordinal", args):
                decision = book.step(row)
                if row["replay_time"] >= start_ms:
                    output.append(book.view(row["replay_time"]) if view is None else view(book, row["replay_time"]))
                    if trace is not None:
                        trace.append(decision)
    stats.update(files_selected=len(selected), peak_rss_bytes=p._process_metrics()["peak_rss_bytes"], runtime_ms=(time.perf_counter()-started)*1000)
    if metrics is not None:
        metrics.update(stats)
    return output
