"""Synthetic capture receipts are test authority, never real-world provenance."""
from dataclasses import replace

from backtest.alpha.economics.sources import event_record, event_from_record
from backtest.alpha.portfolio_research.example import quote_events
from backtest.alpha.search.contracts import require
from backtest.alpha.search.runtime import shifted
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.factors.engine import time
from backtest.replay.example import BASE_MS, observation, exact
from backtest.replay.contracts import timestamp


def grid(spec, start, end):
    cadence = spec.freeze.source.cadence_us
    n = int((time(start)-time(spec.freeze.shadow_start_time)).total_seconds()*1e6)
    length = int((time(end)-time(start)).total_seconds()*1e6)
    require(n >= 0 and n % cadence == 0 and length > 0 and length % cadence == 0 and end <= spec.planned_end, "batch boundaries must cover complete registered source intervals")
    return [(n+i)//cadence for i in range(0,length,cadence)]


def generated(spec, start, end):
    source = spec.freeze.source
    require(source.family == "SYNTHETIC_GENERATOR_V1", "not a synthetic capture source")
    events, coverage = [], []
    for n in grid(spec,start,end):
        at = shifted(spec.freeze.shadow_start_time,n*source.cadence_us)
        gap = source.scenario == "GAP_DEGRADED_STRESS" and n == 3
        absent=[o.identity for o in source.instruments if gap or source.scenario=="GAP_DEGRADED_STRESS" and n==7 and o.venue=="OKX"]
        coverage.append(dict(start=at,end=shifted(at,source.cadence_us),status="SOURCE_OUTAGE" if gap else "PARTIAL_CAPTURE" if absent else "CAPTURED",
            instruments=[o.to_record() for o in source.instruments],missing_instrument_ids=absent))
        if gap: continue
        for delay in (0,50000):
            when = shifted(at,delay)
            ms = int(time(when).timestamp()*1000)-BASE_MS
            for owner in source.instruments:
                if owner.identity in absent: continue
                base = 100. if owner.symbol=="BTCUSDT" else 50.
                direction = -1 if source.scenario == "DECLINING" else 1
                price = base*(1+direction*(n+delay/source.cadence_us)*.0002)
                width = .03 if source.scenario == "GAP_DEGRADED_STRESS" and n >= 5 else .0005
                # Reuse the validated native bootstrap fixture, replacing only
                # the explicitly synthetic trade/quote generation recipe.
                rows = quote_events(owner,[ms])
                for row in rows:
                    if row.kind == "TRADE": row=observation(ms,owner.venue,owner.symbol,price=price,ordinal=ms)
                    elif row.kind != "BOOK_CONTROL":
                        r=row.fact.record
                        row=exact(ms,int(r["stream_ordinal"]),venue=owner.venue.lower(),symbol=owner.symbol,event=r["event_type"],seq=10,
                            bid=f"{price-width:.8f}",ask=f"{price+width:.8f}",cycle=r["cycle_id"])
                    if source.scenario == "GAP_DEGRADED_STRESS" and n == 4:
                        row=replace(row,quality="DEGRADED",quality_reasons=("SYNTHETIC_DEGRADED_INTERVAL",))
                    events.append(row)
    return sorted(events,key=lambda e:(e.available_time,e.event_id)),coverage


def source_document(spec, start, end, prior_snapshot_id, *, events=None, coverage=None):
    start,end=timestamp(start),timestamp(end)
    expected_intervals=grid(spec,start,end)
    source=spec.freeze.source
    if source.family == "SYNTHETIC_GENERATOR_V1":
        expected,declared=generated(spec,start,end)
        require(events is None or canonical_json_bytes([event_record(e) for e in sorted(events,key=lambda e:(e.available_time,e.event_id))]) == canonical_json_bytes([event_record(e) for e in expected]), "synthetic capture receipt/facts mismatch")
        require(coverage is None or canonical_json_bytes(coverage)==canonical_json_bytes(declared), "synthetic source gap substitution")
        events,coverage=expected,declared
    require(events is not None and coverage is not None and len(events)<=10000, "explicit source facts and interval coverage required")
    events=sorted(events,key=lambda e:(e.available_time,e.event_id))
    require(len(coverage)==len(expected_intervals), "hidden source gap")
    for n,row in zip(expected_intervals,coverage):
        at=shifted(spec.freeze.shadow_start_time,n*source.cadence_us)
        require(set(row)=={"start","end","status","instruments","missing_instrument_ids"} and row["start"]==at and row["end"]==shifted(at,source.cadence_us) and
            row["status"] in {"CAPTURED","PARTIAL_CAPTURE","SOURCE_OUTAGE"} and canonical_json_bytes(row["instruments"])==canonical_json_bytes([o.to_record() for o in source.instruments]), "source continuity/coverage mismatch")
        rows=[e for e in events if at<=e.available_time<row["end"]]
        missing=set(row["missing_instrument_ids"]); owners={o.identity for o in source.instruments}
        require(len(missing)==len(row["missing_instrument_ids"]) and missing<=owners and {e.instrument.identity for e in rows}==owners-missing and
            row["status"]==("SOURCE_OUTAGE" if missing==owners else "PARTIAL_CAPTURE" if missing else "CAPTURED"), "declared capture/outage differs from actual facts")
    require(len({e.factual_id for e in events})==len(events) and all(start<=e.available_time<end and e.available_time>spec.freeze.freeze_information_cutoff and e.instrument in source.instruments for e in events), "duplicate, historical or out-of-range factual identity")
    body=dict(source_id=source.shadow_source_id,session_id=spec.shadow_session_id,freeze_id=spec.freeze.shadow_freeze_id,prior_snapshot_id=prior_snapshot_id,
        start=start,end=end,events=[event_record(e) for e in events],coverage=coverage,provenance="SYNTHETIC_PROSPECTIVE_NON_EVIDENTIARY" if source.provenance=="PROSPECTIVE_CAPTURE" else "PSEUDO_SHADOW_REPLAY")
    return dict(**body,snapshot_id=semantic_id("shadow-source-snapshot",body))


def verify_source(spec, doc, prior, start):
    require(doc["start"]==start and doc["prior_snapshot_id"]==prior, "source snapshot chain discontinuity")
    expected=source_document(spec,start,doc["end"],prior,events=[event_from_record(v) for v in doc["events"]],coverage=doc["coverage"])
    require(canonical_json_bytes(expected)==canonical_json_bytes(doc), "source snapshot receipt changed")
    return [event_from_record(v) for v in doc["events"]]
