"""Restartable bounded streams; decoding and source truth remain in Discovery."""
from __future__ import annotations

from dataclasses import dataclass
import heapq
from itertools import islice
from pathlib import Path
from typing import Callable, Iterable, Iterator, Mapping, Protocol, TypeVar

import pyarrow as pa
import pyarrow.parquet as pq

from backtest.discovery.data import l2_persistence as l2
from backtest.discovery.data.identity import resolve_relative_path
from backtest.discovery.data.l2_replay_reader import iter_facts
from backtest.discovery.data.models import TimingProvenance
from backtest.discovery.data.schema import table_to_observations, OBSERVATION_SCHEMA_IDENTITY
from backtest.discovery.models import DatasetSnapshot, DatasetSourceFile
from backtest.discovery.validation import require_mapping, thaw_json
from backtest.engine.artifacts import canonical_digest, file_sha256
from backtest.engine.contracts import MarketFrame, stable_id
from .contracts import ExactL2Fact, SimulationEvent, timestamp

T = TypeVar("T", covariant=True)


class ReplaySource(Protocol[T]):
    source_id: str
    provenance: Mapping
    def __iter__(self) -> Iterator[T]: ...


def merge_events(streams: Iterable[Iterable[SimulationEvent]], *, max_sources=256):
    """One lookahead per stream, with monotonic availability checked on every read."""
    streams = tuple(islice(iter(streams), max_sources + 1))
    if len(streams) > max_sources:
        raise ValueError("source bound exceeded")
    heap = []
    iterators = [iter(s) for s in streams]
    previous = {}

    def advance(i):
        event = next(iterators[i], None)
        if event is None:
            return
        if not isinstance(event, SimulationEvent):
            raise TypeError("event stream contains a non-event")
        at = event.available_time
        if i in previous and at < previous[i]:
            raise ValueError("source availability time regression")
        previous[i] = at
        heapq.heappush(heap, (at, i, event))

    try:
        for i in range(len(iterators)):
            advance(i)
        while heap:
            _, i, event = heapq.heappop(heap)
            yield event
            advance(i)
    finally:
        for iterator in iterators:
            close = getattr(iterator, "close", None)
            if close:
                close()


@dataclass(frozen=True)
class EventReplaySource:
    _factory: Callable[[], Iterator[SimulationEvent]]
    provenance: Mapping
    verified: bool = False

    def __post_init__(self):
        object.__setattr__(self, "provenance", require_mapping(self.provenance, field="source provenance"))

    @property
    def source_id(self):
        return stable_id("replay-source", thaw_json(self.provenance))

    def __iter__(self):
        return iter(self._factory())

    @classmethod
    def synthetic(cls, events: Iterable[SimulationEvent], *, limit=10000):
        """Explicit bounded fixture adapter; real files use the streaming constructors."""
        if not 1 <= limit <= 10000:
            raise ValueError("synthetic fixture limit must be between 1 and 10000")
        rows = tuple(islice(events, limit + 1))
        if not rows or len(rows) > limit:
            raise ValueError("empty or oversized synthetic fixture")
        if any(e.fact.timing_provenance is not TimingProvenance.SYNTHETIC_TEST for e in rows):
            raise ValueError("synthetic source requires SYNTHETIC_TEST facts")
        # Canonical file identity does not make row tie order market information.
        digest = canonical_digest(sorted(e.event_id for e in rows))
        first, last = min(e.available_time for e in rows), max(e.available_time for e in rows)
        snapshot = DatasetSnapshot(
            1, "event-replay-example", "synthetic-microstructure", sorted({e.instrument.symbol for e in rows}),
            sorted({e.instrument.venue for e in rows}), "MIXED", first, last,
            [DatasetSourceFile("in-memory-synthetic-events", 0, digest)], "EVENT_REPLAY_V1", len(rows),
            None, first,
        )
        return cls(lambda: iter(rows), {"kind": "SYNTHETIC_ONLY", "labels": ["SYNTHETIC_ONLY", "EXAMPLE_ONLY", "NON_EVIDENTIARY"],
            "snapshot": snapshot.semantic_payload(), "dataset_snapshot_id": snapshot.dataset_snapshot_id,
            "source_digest": digest}, True)

    @classmethod
    def from_snapshot(cls, snapshot: DatasetSnapshot, root: Path):
        """Verified file bytes + existing typed decoder, bounded to 128 rows/file.

        Quality evidence is referenced, not promoted to healthy by replay. File
        order must be monotonic by availability; equal-time row order is free.
        """
        from backtest.discovery.data.quality import QualityStatus
        if snapshot.schema_identity != OBSERVATION_SCHEMA_IDENTITY or len(snapshot.source_files) > 256:
            raise ValueError("unsupported snapshot schema or file bound")
        root = Path(root).resolve()

        def rows(source):
            path = resolve_relative_path(root, source.reference)
            with pq.ParquetFile(path) as parquet:
                for batch in parquet.iter_batches(batch_size=128, use_threads=False):
                    table = pa.Table.from_batches([batch], schema=parquet.schema_arrow)
                    for observation in table_to_observations(table):
                        if (observation.symbol not in snapshot.symbols or observation.venue.value not in snapshot.venues
                            or (snapshot.market_type != "MIXED" and observation.market_type.value != snapshot.market_type)
                            or not timestamp(snapshot.start_time) <= observation.available_time <= timestamp(snapshot.end_time)):
                            raise ValueError("observation outside frozen snapshot universe")
                        yield SimulationEvent(observation, QualityStatus.DEGRADED, ("QUALITY_EVIDENCE_NOT_EVALUATED",))

        def factory():
            total = 0
            for source in snapshot.source_files:
                path = resolve_relative_path(root, source.reference)
                if path.stat().st_size != source.byte_size or file_sha256(path) != source.sha256:
                    raise ValueError("snapshot source size/digest mismatch")
                with pq.ParquetFile(path) as parquet:
                    total += parquet.metadata.num_rows
            if snapshot.row_count is not None and total != snapshot.row_count:
                raise ValueError("snapshot row count mismatch")
            count = 0
            for event in merge_events(rows(source) for source in snapshot.source_files):
                count += 1
                yield event
            if snapshot.row_count is not None and count != snapshot.row_count:
                raise ValueError("snapshot row count mismatch")

        return cls(factory, {"kind": "NORMALIZED_SNAPSHOT", "snapshot": snapshot.semantic_payload(),
            "dataset_snapshot_id": snapshot.dataset_snapshot_id, "quality_reference": snapshot.data_quality_reference,
            "source_digest": canonical_digest([f.to_record() for f in snapshot.source_files])}, True)

    @classmethod
    def exact_l2(cls, root: Path, *, snapshot: DatasetSnapshot, timing_provenance: TimingProvenance):
        """Pin active authoritative parts; never use acceleration rows as observations."""
        root = Path(root).resolve()
        active, descriptors = l2._active_descriptors(root, authoritative=True)
        files = [(path.relative_to(root).as_posix(), descriptors[path]) for path in sorted(active)
                 if descriptors[path]["dataset"] in {"frames", "controls"}]
        if not files or len(files) > 256:
            raise ValueError("empty exact L2 source or file bound exceeded")
        expected = [DatasetSourceFile(relative, d["byte_size"], d["sha256"]) for relative, d in files]
        if (snapshot.schema_identity != "EXACT_L2_CAPTURED_FACTS_V1"
            or tuple(sorted(expected, key=lambda f: f.reference)) != snapshot.source_files
            or snapshot.row_count != sum(d["row_count"] for _, d in files)):
            raise ValueError("exact L2 snapshot does not bind active factual parts")
        provenance = TimingProvenance(timing_provenance)

        def rows(relative, descriptor):
            for row in iter_facts(root, relative, expected_descriptor=descriptor):
                event = SimulationEvent(ExactL2Fact(row, provenance))
                if (event.instrument.venue not in snapshot.venues or event.instrument.symbol not in snapshot.symbols
                    or (snapshot.market_type != "MIXED" and event.instrument.market_type != snapshot.market_type)
                    or not timestamp(snapshot.start_time) <= event.available_time <= timestamp(snapshot.end_time)):
                    raise ValueError("exact L2 fact outside snapshot universe")
                yield event

        pinned = require_mapping({"files": files}, field="L2 pinned parts")

        def factory():
            return merge_events(rows(relative, descriptor) for relative, descriptor in thaw_json(pinned)["files"])

        return cls(factory, {"kind": "AUTHORITATIVE_EXACT_L2", "files": files,
            "timing_provenance": provenance.value, "dataset_snapshot_id": snapshot.dataset_snapshot_id,
            "snapshot": snapshot.semantic_payload(), "quality_reference": snapshot.data_quality_reference,
            "snapshot_policy": "PINNED_ACTIVE_L2_PARTS_V1", "source_digest": canonical_digest(files)}, True)


@dataclass(frozen=True)
class BarReplaySource:
    """An adapter, not a new candle interpretation or scheduler."""
    frames: tuple[MarketFrame, ...]
    dataset_identities: tuple[Mapping, ...]

    def __post_init__(self):
        object.__setattr__(self, "frames", tuple(self.frames))
        object.__setattr__(self, "dataset_identities", tuple(require_mapping(d, field="dataset") for d in self.dataset_identities))

    @property
    def provenance(self):
        return require_mapping({"kind": "LEGACY_MARKET_FRAME", "datasets": thaw_json(self.dataset_identities)}, field="bar source")

    @property
    def source_id(self):
        return stable_id("bar-source", thaw_json(self.provenance))

    def __iter__(self):
        return iter(self.frames)

    def run(self, engine, **kwargs):
        return engine.run(frames=list(self.frames), dataset_identities=thaw_json(self.dataset_identities), **kwargs)
