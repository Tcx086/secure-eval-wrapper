"""Immutable public-safe contracts for the historical shadow campaign corpus.

The contracts in this module carry generated public-market and explicitly synthetic
account inputs only.  They intentionally expose no transport, credential, broker,
submit, cancel, or persistence authority.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Mapping

from secure_eval_wrapper.data_collection.hashing import sha256_payload
from secure_eval_wrapper.data_collection.time_utils import require_utc_datetime


def _text(value: str, name: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{name} must be non-empty text")
    return value.strip()


def _digest(value: str, name: str) -> str:
    if (
        type(value) is not str
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest")
    return value


def _integer(value: int, name: str, *, positive: bool = False) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")
    if positive and value <= 0:
        raise ValueError(f"{name} must be positive")
    if not positive and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _decimal(
    value: Decimal,
    name: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
) -> Decimal:
    if type(value) is not Decimal or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if positive and value <= 0:
        raise ValueError(f"{name} must be positive")
    if nonnegative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


_MAPPING_PROXY_TYPE = type(MappingProxyType({}))
_SEALED_CANONICAL_MAPPINGS: dict[int, Mapping[str, object]] = {}


def _sealed_mapping(values: dict[str, object]) -> Mapping[str, object]:
    proxy = MappingProxyType(values)
    _SEALED_CANONICAL_MAPPINGS[id(proxy)] = proxy
    return proxy


def _is_sealed_canonical_mapping(value: object) -> bool:
    return (
        type(value) is _MAPPING_PROXY_TYPE
        and _SEALED_CANONICAL_MAPPINGS.get(id(value)) is value
    )


def _utc_datetime(value: datetime, name: str) -> datetime:
    if type(value) is not datetime:
        raise ValueError(f"{name} must be an exact datetime")
    return require_utc_datetime(value, field_name=name)


def _freeze(value: object) -> object:
    """Recursively freeze one canonical public payload."""

    if type(value) is _MAPPING_PROXY_TYPE:
        if not _is_sealed_canonical_mapping(value):
            raise ValueError("canonical mapping proxy was not sealed by this module")
        return value
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise ValueError("canonical mapping keys must be strings")
        return _sealed_mapping(
            {key: _freeze(value[key]) for key in sorted(value)}
        )
    if type(value) in (list, tuple):
        return tuple(_freeze(item) for item in value)
    if type(value) in (str, int, bool, Decimal, datetime) or value is None:
        return value
    raise ValueError(f"unsupported canonical payload value: {type(value).__name__}")


def _contains_key(value: object, forbidden: frozenset[str]) -> bool:
    if type(value) is _MAPPING_PROXY_TYPE:
        if not _is_sealed_canonical_mapping(value):
            raise ValueError("canonical mapping proxy was not sealed by this module")
        return any(
            key.lower() in forbidden or _contains_key(item, forbidden)
            for key, item in value.items()
        )
    if type(value) in (tuple, list):
        return any(_contains_key(item, forbidden) for item in value)
    return False


def campaign_event_id(
    *,
    event_index: int,
) -> str:
    """Derive the lineage-independent identity of one logical event position."""

    event_index = _integer(event_index, "event_index")
    identity = sha256_payload(
        {
            "operation": "phase8b-shadow-campaign-logical-event-id-v1",
            "event_index": event_index,
        }
    )
    return f"shadow-campaign-event-{event_index:05d}-{identity[:16]}"


@dataclass(frozen=True, slots=True)
class ShadowCampaignSegment:
    """One immutable generated-corpus regime specification."""

    segment_id: str
    segment_index: int
    regime: str
    start_event_index: int
    event_count: int
    seed: int
    generator_parameters: Mapping[str, object]

    def __post_init__(self) -> None:
        object.__setattr__(self, "segment_id", _text(self.segment_id, "segment_id"))
        object.__setattr__(self, "regime", _text(self.regime, "regime").lower())
        _integer(self.segment_index, "segment_index")
        _integer(self.start_event_index, "start_event_index")
        _integer(self.event_count, "event_count", positive=True)
        _integer(self.seed, "seed")
        object.__setattr__(
            self,
            "generator_parameters",
            _freeze(self.generator_parameters),
        )

    @property
    def start_index(self) -> int:
        """Compatibility alias used by campaign orchestration."""

        return self.start_event_index

    @property
    def end_event_index_exclusive(self) -> int:
        return self.start_event_index + self.event_count

    @property
    def canonical_payload(self) -> Mapping[str, object]:
        return MappingProxyType(
            {
                "segment_id": self.segment_id,
                "segment_index": self.segment_index,
                "regime": self.regime,
                "start_event_index": self.start_event_index,
                "event_count": self.event_count,
                "seed": self.seed,
                "generator_parameters": self.generator_parameters,
            }
        )

    @property
    def segment_sha256(self) -> str:
        return sha256_payload(self.canonical_payload)

    @property
    def canonical_hash(self) -> str:
        return self.segment_sha256


def _validate_shadow_campaign_segment_authority(
    segment: ShadowCampaignSegment,
) -> None:
    """Validate exact slot/container types without invoking injected behavior."""

    if type(segment) is not ShadowCampaignSegment:
        raise TypeError("segment must use the exact ShadowCampaignSegment type")
    for name in ("segment_id", "regime"):
        if type(object.__getattribute__(segment, name)) is not str:
            raise TypeError(f"segment {name} must be exact text")
    for name in ("segment_index", "start_event_index", "event_count", "seed"):
        if type(object.__getattribute__(segment, name)) is not int:
            raise TypeError(f"segment {name} must be an exact integer")
    parameters = object.__getattribute__(segment, "generator_parameters")
    if not _is_sealed_canonical_mapping(parameters):
        raise TypeError(
            "segment generator_parameters must be a sealed canonical mapping"
        )


@dataclass(frozen=True, slots=True)
class ShadowCampaignSpec:
    """Complete deterministic campaign specification, not a runtime checkpoint."""

    campaign_id: str
    campaign_version: str
    corpus_generator_version: str
    corpus_generator_sha256: str
    instrument: str
    instrument_type: str
    timeframe: str
    start_at_utc: datetime
    event_count: int
    events_per_segment: int
    equivalent_duration_days: int
    segments: tuple[ShadowCampaignSegment, ...]
    window_labels: tuple[str, ...]
    window_event_counts: tuple[int, ...]
    repository_owned: bool = True
    network_access_allowed: bool = False
    credential_access_allowed: bool = False
    user_file_access_allowed: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "campaign_id", _text(self.campaign_id, "campaign_id"))
        object.__setattr__(
            self, "campaign_version", _text(self.campaign_version, "campaign_version")
        )
        object.__setattr__(
            self,
            "corpus_generator_version",
            _text(self.corpus_generator_version, "corpus_generator_version"),
        )
        _digest(self.corpus_generator_sha256, "corpus_generator_sha256")
        object.__setattr__(self, "instrument", _text(self.instrument, "instrument").upper())
        object.__setattr__(
            self, "instrument_type", _text(self.instrument_type, "instrument_type").lower()
        )
        object.__setattr__(self, "timeframe", _text(self.timeframe, "timeframe").lower())
        object.__setattr__(
            self,
            "start_at_utc",
            _utc_datetime(self.start_at_utc, "start_at_utc"),
        )
        _integer(self.event_count, "event_count", positive=True)
        _integer(self.events_per_segment, "events_per_segment", positive=True)
        _integer(self.equivalent_duration_days, "equivalent_duration_days", positive=True)
        if (self.instrument, self.instrument_type, self.timeframe) != (
            "BTC-USDT",
            "spot",
            "5m",
        ):
            raise ValueError("the historical shadow corpus is fixed to BTC-USDT Spot 5m")

        if type(self.segments) is not tuple:
            raise ValueError("segments must use an exact tuple")
        segments = self.segments
        if not segments or any(
            type(item) is not ShadowCampaignSegment for item in segments
        ):
            raise ValueError("segments must contain exact ShadowCampaignSegment values")
        for segment in segments:
            _validate_shadow_campaign_segment_authority(segment)
        expected_start = 0
        for expected_index, segment in enumerate(segments):
            if segment.segment_index != expected_index:
                raise ValueError("segment indexes must be contiguous and zero-based")
            if segment.start_event_index != expected_start:
                raise ValueError("segment event ranges must be contiguous")
            if segment.event_count != self.events_per_segment:
                raise ValueError("every segment must use events_per_segment")
            expected_start = segment.end_event_index_exclusive
        if expected_start != self.event_count:
            raise ValueError("segment ranges must cover the exact campaign event count")
        if len({item.segment_id for item in segments}) != len(segments):
            raise ValueError("segment IDs must be unique")
        object.__setattr__(self, "segments", segments)

        if type(self.window_labels) is not tuple or type(
            self.window_event_counts
        ) is not tuple:
            raise ValueError("window labels and counts must use exact tuples")
        labels = tuple(_text(item, "window label").lower() for item in self.window_labels)
        counts = self.window_event_counts
        if not labels or len(labels) != len(counts) or len(set(labels)) != len(labels):
            raise ValueError("window labels and counts must be unique aligned tuples")
        for count in counts:
            _integer(count, "window event count", positive=True)
            if count > self.event_count:
                raise ValueError("window event count exceeds the campaign")
        if tuple(sorted(counts)) != counts or len(set(counts)) != len(counts):
            raise ValueError("window event counts must be strictly increasing")
        object.__setattr__(self, "window_labels", labels)
        object.__setattr__(self, "window_event_counts", counts)

        if (
            self.repository_owned is not True
            or self.network_access_allowed is not False
            or self.credential_access_allowed is not False
            or self.user_file_access_allowed is not False
        ):
            raise PermissionError("campaign corpus safety flags are immutable")

    @property
    def segment_count(self) -> int:
        return len(self.segments)

    @property
    def fixed_seeds(self) -> tuple[int, ...]:
        return tuple(segment.seed for segment in self.segments)

    @property
    def windows(self) -> Mapping[str, int]:
        return MappingProxyType(dict(zip(self.window_labels, self.window_event_counts)))

    @property
    def canonical_payload(self) -> Mapping[str, object]:
        return MappingProxyType(
            {
                "campaign_id": self.campaign_id,
                "campaign_version": self.campaign_version,
                "corpus_generator_version": self.corpus_generator_version,
                "corpus_generator_sha256": self.corpus_generator_sha256,
                "instrument": self.instrument,
                "instrument_type": self.instrument_type,
                "timeframe": self.timeframe,
                "start_at_utc": self.start_at_utc,
                "event_count": self.event_count,
                "events_per_segment": self.events_per_segment,
                "equivalent_duration_days": self.equivalent_duration_days,
                "segments": tuple(segment.canonical_payload for segment in self.segments),
                "window_labels": self.window_labels,
                "window_event_counts": self.window_event_counts,
                "repository_owned": self.repository_owned,
                "network_access_allowed": self.network_access_allowed,
                "credential_access_allowed": self.credential_access_allowed,
                "user_file_access_allowed": self.user_file_access_allowed,
            }
        )

    @property
    def spec_sha256(self) -> str:
        return sha256_payload(self.canonical_payload)

    @property
    def canonical_hash(self) -> str:
        return self.spec_sha256


@dataclass(frozen=True, slots=True)
class ShadowCampaignEvent:
    """One generated market event and its public decision-input projection."""

    campaign_id: str
    campaign_spec_sha256: str
    corpus_generator_version: str
    corpus_generator_sha256: str
    event_index: int
    event_id: str
    segment_id: str
    segment_index: int
    segment_event_index: int
    scheduled_at_utc: datetime
    market_timestamp_utc: datetime
    provider: str
    instrument: str
    instrument_type: str
    timeframe: str
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal
    bid_price: Decimal
    ask_price: Decimal
    volume: Decimal
    instrument_status: str
    settlement_asset: str
    tick_size: Decimal
    lot_size: Decimal
    minimum_quantity: Decimal
    maximum_quantity: Decimal
    direction: str
    quantity: Decimal
    limit_price: Decimal
    order_type: str
    quality_flags: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "campaign_id", _text(self.campaign_id, "campaign_id"))
        _digest(self.campaign_spec_sha256, "campaign_spec_sha256")
        object.__setattr__(
            self,
            "corpus_generator_version",
            _text(self.corpus_generator_version, "corpus_generator_version"),
        )
        _digest(self.corpus_generator_sha256, "corpus_generator_sha256")
        _integer(self.event_index, "event_index")
        object.__setattr__(self, "event_id", _text(self.event_id, "event_id"))
        object.__setattr__(self, "segment_id", _text(self.segment_id, "segment_id"))
        _integer(self.segment_index, "segment_index")
        _integer(self.segment_event_index, "segment_event_index")
        object.__setattr__(
            self,
            "scheduled_at_utc",
            _utc_datetime(self.scheduled_at_utc, "scheduled_at_utc"),
        )
        object.__setattr__(
            self,
            "market_timestamp_utc",
            _utc_datetime(self.market_timestamp_utc, "market_timestamp_utc"),
        )
        if self.market_timestamp_utc > self.scheduled_at_utc:
            raise ValueError("market_timestamp_utc cannot be later than scheduled_at_utc")
        object.__setattr__(self, "provider", _text(self.provider, "provider").lower())
        object.__setattr__(self, "instrument", _text(self.instrument, "instrument").upper())
        object.__setattr__(
            self, "instrument_type", _text(self.instrument_type, "instrument_type").lower()
        )
        object.__setattr__(self, "timeframe", _text(self.timeframe, "timeframe").lower())
        object.__setattr__(
            self, "instrument_status", _text(self.instrument_status, "instrument_status").lower()
        )
        object.__setattr__(
            self, "settlement_asset", _text(self.settlement_asset, "settlement_asset").upper()
        )
        object.__setattr__(self, "direction", _text(self.direction, "direction").lower())
        object.__setattr__(self, "order_type", _text(self.order_type, "order_type").lower())
        if self.direction not in {"long", "short"}:
            raise ValueError("campaign direction must be long or short")
        if self.order_type != "limit":
            raise ValueError("campaign decision input supports limit orders only")
        if (self.instrument, self.instrument_type, self.timeframe) != (
            "BTC-USDT",
            "spot",
            "5m",
        ):
            raise ValueError("campaign events are fixed to BTC-USDT Spot 5m")

        for name in (
            "open_price",
            "high_price",
            "low_price",
            "close_price",
            "bid_price",
            "ask_price",
            "tick_size",
            "lot_size",
            "minimum_quantity",
            "maximum_quantity",
            "quantity",
            "limit_price",
        ):
            _decimal(getattr(self, name), name, positive=True)
        _decimal(self.volume, "volume", nonnegative=True)
        if self.high_price < max(self.open_price, self.close_price):
            raise ValueError("high_price is below the event open/close")
        if self.low_price > min(self.open_price, self.close_price):
            raise ValueError("low_price is above the event open/close")
        if self.bid_price > self.ask_price:
            raise ValueError("campaign bid cannot exceed ask")
        if self.minimum_quantity > self.maximum_quantity:
            raise ValueError("instrument quantity bounds are inverted")
        if not self.minimum_quantity <= self.quantity <= self.maximum_quantity:
            raise ValueError("campaign quantity is outside instrument bounds")

        if type(self.quality_flags) is not tuple:
            raise ValueError("quality_flags must use an exact tuple")
        flags = tuple(sorted({_text(item, "quality flag").lower() for item in self.quality_flags}))
        object.__setattr__(self, "quality_flags", flags)
        expected_id = campaign_event_id(event_index=self.event_index)
        if self.event_id != expected_id:
            raise ValueError("event_id does not match the deterministic event identity")

    @property
    def last_price(self) -> Decimal:
        return self.close_price

    @property
    def runtime_payload(self) -> Mapping[str, object]:
        """Decision inputs only; regime and expected-result metadata are excluded."""

        return MappingProxyType(
            {
                "provider": self.provider,
                "instrument": self.instrument,
                "instrument_type": self.instrument_type,
                "timeframe": self.timeframe,
                "bid": self.bid_price,
                "ask": self.ask_price,
                "last_price": self.last_price,
                "public_timestamp_utc": self.market_timestamp_utc,
                "decision_at_utc": self.scheduled_at_utc,
                "instrument_status": self.instrument_status,
                "settlement_asset": self.settlement_asset,
                "tick_size": self.tick_size,
                "lot_size": self.lot_size,
                "minimum_quantity": self.minimum_quantity,
                "maximum_quantity": self.maximum_quantity,
                "direction": self.direction,
                "quantity": self.quantity,
                "limit_price": self.limit_price,
                "order_type": self.order_type,
                "quality_flags": self.quality_flags,
            }
        )

    @property
    def canonical_payload(self) -> Mapping[str, object]:
        """Canonical point-in-time data identity, independent of campaign lineage."""

        return MappingProxyType(
            {
                "operation": "phase8b-shadow-campaign-data-event-v1",
                "event_index": self.event_index,
                "event_id": self.event_id,
                "scheduled_at_utc": self.scheduled_at_utc,
                "market_timestamp_utc": self.market_timestamp_utc,
                "open_price": self.open_price,
                "high_price": self.high_price,
                "low_price": self.low_price,
                "close_price": self.close_price,
                "volume": self.volume,
                "runtime_payload": self.runtime_payload,
            }
        )

    @property
    def event_sha256(self) -> str:
        return sha256_payload(self.canonical_payload)

    @property
    def event_hash(self) -> str:
        return self.event_sha256

    @property
    def canonical_hash(self) -> str:
        return self.event_sha256


def _validate_shadow_campaign_event_authority(
    event: ShadowCampaignEvent,
) -> None:
    """Validate event slot types before any generated-event property is read."""

    if type(event) is not ShadowCampaignEvent:
        raise TypeError("event must use the exact ShadowCampaignEvent type")
    for name in (
        "campaign_id",
        "campaign_spec_sha256",
        "corpus_generator_version",
        "corpus_generator_sha256",
        "event_id",
        "segment_id",
        "provider",
        "instrument",
        "instrument_type",
        "timeframe",
        "instrument_status",
        "settlement_asset",
        "direction",
        "order_type",
    ):
        if type(object.__getattribute__(event, name)) is not str:
            raise TypeError(f"event {name} must be exact text")
    for name in ("event_index", "segment_index", "segment_event_index"):
        if type(object.__getattribute__(event, name)) is not int:
            raise TypeError(f"event {name} must be an exact integer")
    for name in ("scheduled_at_utc", "market_timestamp_utc"):
        if type(object.__getattribute__(event, name)) is not datetime:
            raise TypeError(f"event {name} must be an exact datetime")
    for name in (
        "open_price", "high_price", "low_price", "close_price",
        "bid_price", "ask_price", "volume", "tick_size", "lot_size",
        "minimum_quantity", "maximum_quantity", "quantity", "limit_price",
    ):
        if type(object.__getattribute__(event, name)) is not Decimal:
            raise TypeError(f"event {name} must be an exact Decimal")
    flags = object.__getattribute__(event, "quality_flags")
    if type(flags) is not tuple or any(type(item) is not str for item in flags):
        raise TypeError("event quality_flags must be an exact tuple of exact text")


def synthetic_timeline_snapshot_id(
    *,
    state_name: str,
    effective_start_event_index: int,
    effective_end_event_index: int,
    runtime_payload: Mapping[str, object],
) -> str:
    state_name = _text(state_name, "state_name").lower()
    effective_start_event_index = _integer(
        effective_start_event_index, "effective_start_event_index"
    )
    effective_end_event_index = _integer(
        effective_end_event_index, "effective_end_event_index", positive=True
    )
    if effective_end_event_index <= effective_start_event_index:
        raise ValueError("synthetic snapshot effective range is empty")
    frozen_payload = _freeze(runtime_payload)
    if type(frozen_payload) is not _MAPPING_PROXY_TYPE:
        raise ValueError("runtime_payload must be an exact canonical mapping")
    digest = sha256_payload(
        {
            "state_name": state_name,
            "effective_start_event_index": effective_start_event_index,
            "effective_end_event_index": effective_end_event_index,
            "runtime_payload_sha256": sha256_payload(frozen_payload),
        }
    )
    return f"synthetic-account-{effective_start_event_index:05d}-{digest[:16]}"


@dataclass(frozen=True, slots=True)
class SyntheticAccountTimelineSnapshot:
    """Synthetic risk input whose expectation metadata cannot enter runtime hashes."""

    snapshot_id: str
    state_name: str
    effective_start_event_index: int
    effective_end_event_index: int
    runtime_payload: Mapping[str, object]
    expected_account_blockers: tuple[str, ...]
    synthetic_account: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "snapshot_id", _text(self.snapshot_id, "snapshot_id"))
        object.__setattr__(self, "state_name", _text(self.state_name, "state_name").lower())
        _integer(self.effective_start_event_index, "effective_start_event_index")
        _integer(
            self.effective_end_event_index,
            "effective_end_event_index",
            positive=True,
        )
        if self.effective_end_event_index <= self.effective_start_event_index:
            raise ValueError("synthetic snapshot effective range is empty")
        if self.synthetic_account is not True:
            raise PermissionError("campaign account snapshots must be explicitly synthetic")

        frozen_payload = _freeze(self.runtime_payload)
        if not _is_sealed_canonical_mapping(frozen_payload):
            raise ValueError("runtime_payload must be a mapping")
        if frozen_payload.get("synthetic_account") is not True:
            raise PermissionError("runtime_payload must classify the account as synthetic")
        classification = frozen_payload.get("account_classification")
        if type(classification) is not str or not classification.startswith("synthetic_"):
            raise PermissionError("runtime account classification must be synthetic")
        forbidden_expectation_keys = frozenset(
            {
                "expected_blockers",
                "expected_account_blockers",
                "expected_result",
                "regime",
                "segment_label",
            }
        )
        if _contains_key(frozen_payload, forbidden_expectation_keys):
            raise PermissionError("expectation metadata cannot enter runtime_payload")
        object.__setattr__(self, "runtime_payload", frozen_payload)
        if type(self.expected_account_blockers) is not tuple:
            raise ValueError(
                "expected_account_blockers must use an exact tuple"
            )
        blockers = tuple(
            sorted(
                {
                    _text(item, "expected account blocker").lower()
                    for item in self.expected_account_blockers
                }
            )
        )
        object.__setattr__(self, "expected_account_blockers", blockers)
        expected_id = synthetic_timeline_snapshot_id(
            state_name=self.state_name,
            effective_start_event_index=self.effective_start_event_index,
            effective_end_event_index=self.effective_end_event_index,
            runtime_payload=self.runtime_payload,
        )
        if self.snapshot_id != expected_id:
            raise ValueError("snapshot_id does not match deterministic runtime identity")

    @property
    def runtime_payload_sha256(self) -> str:
        return sha256_payload(self.runtime_payload)

    @property
    def expected_metadata_sha256(self) -> str:
        return sha256_payload(
            {
                "snapshot_id": self.snapshot_id,
                "expected_account_blockers": self.expected_account_blockers,
            }
        )

    @property
    def snapshot_sha256(self) -> str:
        """Runtime account hash; deliberately excludes expected blocker metadata."""

        return sha256_payload(
            {
                "snapshot_id": self.snapshot_id,
                "state_name": self.state_name,
                "effective_start_event_index": self.effective_start_event_index,
                "effective_end_event_index": self.effective_end_event_index,
                "runtime_payload_sha256": self.runtime_payload_sha256,
                "synthetic_account": self.synthetic_account,
            }
        )

    @property
    def canonical_hash(self) -> str:
        return self.snapshot_sha256

    @property
    def timeline_entry_sha256(self) -> str:
        return sha256_payload(
            {
                "snapshot_sha256": self.snapshot_sha256,
                "expected_metadata_sha256": self.expected_metadata_sha256,
            }
        )


def _validate_synthetic_account_snapshot_authority(
    snapshot: SyntheticAccountTimelineSnapshot,
) -> None:
    """Reject a forged exact snapshot before any comparison or payload traversal."""

    if type(snapshot) is not SyntheticAccountTimelineSnapshot:
        raise TypeError(
            "snapshot must use the exact SyntheticAccountTimelineSnapshot type"
        )
    for name in ("snapshot_id", "state_name"):
        if type(object.__getattribute__(snapshot, name)) is not str:
            raise TypeError(f"snapshot {name} must be exact text")
    for name in (
        "effective_start_event_index",
        "effective_end_event_index",
    ):
        if type(object.__getattribute__(snapshot, name)) is not int:
            raise TypeError(f"snapshot {name} must be an exact integer")
    payload = object.__getattribute__(snapshot, "runtime_payload")
    if not _is_sealed_canonical_mapping(payload):
        raise TypeError("snapshot runtime_payload must be a sealed canonical mapping")
    blockers = object.__getattribute__(snapshot, "expected_account_blockers")
    if type(blockers) is not tuple or any(type(item) is not str for item in blockers):
        raise TypeError("snapshot blockers must be an exact tuple of exact text")
    if object.__getattribute__(snapshot, "synthetic_account") is not True:
        raise PermissionError("snapshot must remain explicitly synthetic")


# Explicit campaign-prefixed name for callers that want to avoid the existing
# one-scenario SyntheticAccountSnapshot contract in shadow_models.py.
ShadowCampaignSyntheticAccountSnapshot = SyntheticAccountTimelineSnapshot


@dataclass(frozen=True, slots=True)
class ShadowCampaignCorpusHashes:
    """Bounded aggregate hashes produced by one streaming corpus traversal."""

    event_count: int
    event_sequence_sha256: str
    segment_result_hashes: tuple[tuple[str, str], ...]
    window_result_hashes: tuple[tuple[str, str], ...]
    campaign_result_sha256: str
    complete: bool

    def __post_init__(self) -> None:
        _integer(self.event_count, "event_count", positive=True)
        _digest(self.event_sequence_sha256, "event_sequence_sha256")
        _digest(self.campaign_result_sha256, "campaign_result_sha256")
        for name, values in (
            ("segment_result_hashes", self.segment_result_hashes),
            ("window_result_hashes", self.window_result_hashes),
        ):
            if type(values) is not tuple or any(
                type(item) is not tuple
                or len(item) != 2
                or type(item[0]) is not str
                or type(item[1]) is not str
                for item in values
            ):
                raise ValueError(
                    f"{name} must contain exact text pairs in an exact tuple"
                )
            normalized = tuple(
                (_text(key, f"{name} key"), _digest(value, f"{name} value"))
                for key, value in values
            )
            if len({key for key, _ in normalized}) != len(normalized):
                raise ValueError(f"{name} keys must be unique")
            object.__setattr__(self, name, normalized)
        if type(self.complete) is not bool:
            raise ValueError("complete must be a boolean")

    @property
    def segment_hashes(self) -> Mapping[str, str]:
        return MappingProxyType(dict(self.segment_result_hashes))

    @property
    def window_hashes(self) -> Mapping[str, str]:
        return MappingProxyType(dict(self.window_result_hashes))

    def as_dict(self) -> Mapping[str, object]:
        return MappingProxyType(
            {
                "event_count": self.event_count,
                "event_sequence_sha256": self.event_sequence_sha256,
                "segment_result_hashes": self.segment_hashes,
                "window_result_hashes": self.window_hashes,
                "campaign_result_sha256": self.campaign_result_sha256,
                "complete": self.complete,
            }
        )


def _validate_shadow_campaign_corpus_hashes_authority(
    value: ShadowCampaignCorpusHashes,
) -> None:
    """Validate aggregate result slots before properties or comparisons are used."""

    if type(value) is not ShadowCampaignCorpusHashes:
        raise TypeError(
            "corpus result must use the exact ShadowCampaignCorpusHashes type"
        )
    if type(object.__getattribute__(value, "event_count")) is not int:
        raise TypeError("corpus result event_count must be an exact integer")
    for name in ("event_sequence_sha256", "campaign_result_sha256"):
        if type(object.__getattribute__(value, name)) is not str:
            raise TypeError(f"corpus result {name} must be exact text")
    for name in ("segment_result_hashes", "window_result_hashes"):
        pairs = object.__getattribute__(value, name)
        if type(pairs) is not tuple or any(
            type(item) is not tuple
            or len(item) != 2
            or type(item[0]) is not str
            or type(item[1]) is not str
            for item in pairs
        ):
            raise TypeError(f"corpus result {name} must contain exact text pairs")
    if type(object.__getattribute__(value, "complete")) is not bool:
        raise TypeError("corpus result complete must be an exact boolean")


__all__ = [
    "ShadowCampaignCorpusHashes",
    "ShadowCampaignEvent",
    "ShadowCampaignSegment",
    "ShadowCampaignSpec",
    "ShadowCampaignSyntheticAccountSnapshot",
    "SyntheticAccountTimelineSnapshot",
    "campaign_event_id",
    "synthetic_timeline_snapshot_id",
]
