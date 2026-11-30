"""Read-only evidence for V2 versus already-validated real replay.

python runtime/scripts/validate-v2-equivalence.py --root <canonical parquet>
  --baseline <directory containing replay-all-lanes-validation.json>
  --output <fresh evidence directory> --venue binance --symbol BTCUSDT
"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sqlite3
import time

import duckdb
import psutil

from backtest.discovery.data import l2_persistence as p
from backtest.discovery.data import segment_certification as s
from backtest.discovery.data.v2_manifest import load_manifest, product_for
from backtest.discovery.data.v2_validation import validate_l2_rows, l2_witness, restore_l2


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"))+"\n").encode()


def verify_inputs(root, document):
    root = Path(root).resolve()
    for item in document["artifacts"]:
        if p._sha256_file(p._within(root,item["path"])) != item["sha256"] or p._sha256_file(p._within(root,item["marker"])) != item["marker_hash"]:
            raise ValueError("factual input changed during equivalence validation")


def verify_legacy_lineage(root, original, baseline, evidence):
    """Read-only link from compacted replay inputs to original factual markers.

    The accepted compactor changes physical files, not factual authority. Follow
    its existing source edges and verify retained descriptor fingerprints and
    marker bytes against the original store; never create another factual copy.
    """
    from backtest.discovery.data.v2_pipeline import overlaps
    root, original = Path(root).resolve(), Path(original).resolve()
    source = json.loads((baseline/"l2-authority-result.json").read_text())
    validated = json.loads((baseline/"replay-all-lanes-validation.json").read_text())
    if source["result"] != "PASS" or source["authority_digest"] != validated["authority_digest"] or Path(source["source_root"]).resolve() != original.resolve():
        raise ValueError("legacy authority binding mismatch")
    seen, markers, leaves = set(), {}, set()
    def connect(directory):
        return sqlite3.connect((directory/"compaction/index/active-parts-v1.sqlite3").resolve().as_uri()+"?mode=ro", uri=True)
    with connect(root) as current, connect(original) as old:
        pending = []
        for folder in evidence:
            document = json.loads((folder/"authority.json").read_text())
            windows = [json.loads(line) for line in (baseline/f"replay-candidate-{document['lane']}-windows.jsonl").read_text().splitlines()]
            pending.extend(a["path"] for a in document["artifacts"] if overlaps(p._within(root,a["path"]),windows[0]["start_ms"],windows[-1]["end_ms"]+1))
        while pending:
            relative = pending.pop()
            if relative in seen: continue
            seen.add(relative)
            key = p.path_identity(relative,windows=p.WINDOWS_LINEAGE)
            item = current.execute("SELECT fingerprint,introduced_by FROM parts WHERE path=?",[key]).fetchone()
            if item is None: raise ValueError("unresolved compaction source")
            fingerprint, marker_path = item
            legacy = old.execute("SELECT fingerprint,introduced_by FROM parts WHERE path=?",[key]).fetchone()
            if marker_path not in markers:
                actual = p._sha256_file(p._within(root,marker_path))
                expected = current.execute("SELECT digest FROM markers WHERE path=?",[marker_path]).fetchone()
                if expected != (actual,): raise ValueError("compaction marker bytes changed")
                marker = json.loads(p._within(root,marker_path).read_text())
                if legacy is not None:
                    if p._sha256_file(p._within(original,marker_path)) != actual: raise ValueError("original marker differs")
                markers[marker_path] = marker
            marker = markers[marker_path]
            descriptors = marker["files"] if marker["schema_version"] == "l2-parquet-group-commit-marker-v1" else [marker["output"]]
            if not any(d["relative_path"] == relative and s.digest(d) == fingerprint for d in descriptors):
                raise ValueError("descriptor/marker identity mismatch")
            if legacy is not None:
                if legacy != item: raise ValueError("original descriptor/authority differs")
                leaves.add(relative)
            elif marker["schema_version"] == "l2-compaction-commit-v1":
                pending.extend(marker["sources"])
            else:
                raise ValueError("factual input is absent from original authority")
            if len(seen) > 1_000_000: raise ValueError("lineage audit capacity exceeded")
    return dict(result="PASS",original_authority_digest=source["authority_digest"],
                original_parts=len(leaves),markers=len(markers),lineage_parts=len(seen))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "baseline", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--venue", choices=["binance", "okx"], required=True)
    parser.add_argument("--symbol", choices=["BTCUSDT", "ETHUSDT"], required=True)
    args = parser.parse_args()
    args.root = args.root.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    lane = f"{args.venue}-{args.symbol}"
    validated = json.loads((args.baseline/"replay-all-lanes-validation.json").read_text())
    baseline_path = args.baseline/f"replay-candidate-{lane}-windows.jsonl"
    if validated["result"] != "PASS" or p._sha256_file(baseline_path) != validated["lanes"][lane]["window_file_sha256"]:
        raise ValueError("validated legacy baseline identity mismatch")
    windows = [json.loads(line) for line in baseline_path.read_text().splitlines()]
    start, end = windows[0]["start_ms"], windows[-1]["end_ms"]+1
    native = args.symbol.replace("USDT", "-USDT-SWAP") if args.venue == "okx" else args.symbol
    product = product_for(load_manifest(), venue=args.venue, product="perpetual_l2", instrument=native)
    with sqlite3.connect((args.root/"compaction/index/active-parts-v1.sqlite3").resolve().as_uri()+"?mode=ro", uri=True) as index:
        selected = [(r,json.loads(d),m) for r,d,m in index.execute("SELECT relative_path,descriptor,introduced_by FROM parts WHERE descriptor IS NOT NULL")
                    if f"venue={args.venue}/" in r and f"symbol={args.symbol}/" in r and json.loads(d)["dataset"] in {"frames", "controls"}]
    authority = []
    for relative, descriptor, marker_path in selected:
        marker = json.loads(p._within(args.root,marker_path).read_text())
        candidates = [marker["output"]] if marker["schema_version"] == "l2-compaction-commit-v1" else marker["files"]
        if descriptor not in candidates:
            raise ValueError("active descriptor has no canonical marker")
        p._verify_file(p._within(args.root,relative), descriptor)
        authority.append(dict(path=relative, sha256=descriptor["sha256"], marker=marker_path, marker_hash=p._sha256_file(p._within(args.root,marker_path))))
    p._atomic_json(args.output/"authority.json", dict(lane=lane, baseline_sha256=p._sha256_file(baseline_path), artifacts=authority))
    traces = [hashlib.sha256() for _ in windows]
    outputs = [hashlib.sha256() for _ in windows]
    counts = [Counter() for _ in windows]
    lasts = [{} for _ in windows]
    checked = set()
    def compare(i):
        expected=windows[i]
        if (counts[i]["rows"] != expected["output_count"] or counts[i]["nonnull"] != expected["non_null_outputs"]
                or outputs[i].hexdigest() != expected["output_sha256"] or traces[i].hexdigest() != expected["trace_sha256"]
                or lasts[i] != {k:expected[k] for k in ("final_view","final_decision")}):
            raise ValueError(f"legacy exact replay mismatch at window {i}: {dict(counts[i])}")
        checked.add(i)
    def observe(row, decision, book):
        at = l2_witness(row)["available_ms"]
        number = (at-start)//s.HOUR_MS
        view = book.view(at)
        traces[number].update(encode(decision))
        outputs[number].update(encode(view))
        counts[number]["rows"] += 1
        counts[number]["nonnull"] += view is not None
        lasts[number] = dict(final_view=view, final_decision=decision)
    before = time.perf_counter()
    checkpoint = None
    process = psutil.Process()
    total = 0
    with duckdb.connect() as db:
        db.execute("SET memory_limit='384MB'")
        db.execute("SET threads=1")
        db.execute("SET max_temp_directory_size='2GB'")
        db.execute("SET temp_directory=?", [str(args.output/"temp")])
        files = [str(p._within(args.root,r)) for r,_,_ in selected]
        def rows(low, high):
            cursor = db.execute("SELECT * FROM read_parquet(?, union_by_name=true,hive_partitioning=false) "
                                "WHERE epoch_ms(coalesce(available_time,observed_time))>=? AND epoch_ms(coalesce(available_time,observed_time))<? ORDER BY stream_ordinal", [files,low,high])
            names = [c[0] for c in cursor.description]
            while batch := cursor.fetchmany(256):
                for value in batch:
                    yield dict(zip(names,value))
        for hour in range(start//s.HOUR_MS*s.HOUR_MS,end,s.HOUR_MS):
            low,high=max(start,hour),min(end,hour+s.HOUR_MS)
            maximum=db.execute("SELECT max(stream_ordinal) FROM read_parquet(?,union_by_name=true,hive_partitioning=false) WHERE epoch_ms(coalesce(available_time,observed_time))>=? AND epoch_ms(coalesce(available_time,observed_time))<?", [files,low,high]).fetchone()[0]
            cursor=db.execute("SELECT * FROM read_parquet(?,union_by_name=true,hive_partitioning=false) WHERE epoch_ms(coalesce(available_time,observed_time))>=? AND stream_ordinal<=? ORDER BY stream_ordinal LIMIT 10001", [files,high,maximum or 0])
            names=[c[0] for c in cursor.description]
            witnesses=[l2_witness(dict(zip(names,v))) for v in cursor.fetchall()]
            result=validate_l2_rows(product,rows(low,high),start_ms=low,end_ms=high,previous=checkpoint,future_witnesses=witnesses,observer=observe)
            checkpoint=result["checkpoint"]
            total+=result["rows"]
            for i,expected in enumerate(windows):
                if i not in checked and expected["end_ms"] < high:
                    compare(i)
            p._atomic_json(args.output/f"checkpoint-{hour}.json",checkpoint)
            progress=dict(hour=hour,rows=total,seconds=time.perf_counter()-before,rss=process.memory_info().rss,
                          io=process.io_counters()._asdict(),native_frontier=checkpoint["frontier"],strict_st_minus=result["strict_st_minus"])
            p._atomic_json(args.output/"progress.json",progress)
            print(json.dumps(progress),flush=True)
    for i in range(len(windows)):
        compare(i)
    if checkpoint.get("deferred_rows") or checkpoint.get("future_witnesses"):
        raise ValueError("unresolved terminal frontier")
    book=restore_l2(checkpoint,args.venue)
    verify_inputs(args.root,json.loads((args.output/"authority.json").read_text()))
    result=dict(result="PASS",lane=lane,rows=total,windows=len(windows),utc_hours=len(list(args.output.glob("checkpoint-*.json"))),
                final_book_hash=book.content_hash(),frontier=checkpoint["frontier"],seconds=time.perf_counter()-before,
                exact_output_and_decision_digests=True,authority_hash=p._sha256_file(args.output/"authority.json"))
    p._atomic_json(args.output/"result.json",result)
    print(json.dumps(result),flush=True)


if __name__ == "__main__":
    main()
