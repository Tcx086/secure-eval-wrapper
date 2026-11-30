from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.validation import (
    DiscoveryValidationError,
    IdentityConflictError,
    freeze_json,
    utc_datetime,
)

from .catalog import LandingCatalog
from .landing import LandingBatch, LandingResult, ParquetLandingLayer
from .models import ObservationEnvelope, SourceProvenance, TradePayload


WORKSTATION_TRADE_CONSUMER_VERSION = "v1"
WORKSTATION_TRADE_CONSUMER_SCHEMA = "workstation-trade-consumer-manifest-v1"
PRODUCER_RECORD_SCHEMA_VERSION = "workstation-normalized-trade-export-v1"
PRODUCER_BUNDLE_SCHEMA_VERSION = "workstation-normalized-trade-export-bundle-v1"
PRODUCER_BUNDLE_KIND = "NORMALIZED_TRADE_EXPORT"
SOURCE_TYPE = "WORKSTATION_NORMALIZED_TRADE_EXPORT"
AVAILABILITY_RULE = "WORKSTATION_POST_NORMALIZATION_EXPORT_V1"

MAX_SOURCE_BUNDLE_BYTES = 4 * 1024 * 1024
HARD_MAX_RUNTIME_MS = 120_000
HARD_MAX_MESSAGES = 200
HARD_MAX_EXPORTED_TRADES = 500

PRODUCER_BUNDLE_FIELDS = frozenset(
    {
        "schema_version",
        "kind",
        "status",
        "activation_ready",
        "producer_id",
        "capture_parameters",
        "started_at",
        "finished_at",
        "venue",
        "requested_symbol",
        "stop_reason",
        "record_count",
        "rejected_count",
        "duplicate_count",
        "rejection_summary",
        "failure_reasons",
        "records",
        "quality_connection_summary",
    }
)
PRODUCER_RECORD_FIELDS = frozenset(
    {
        "schema_version",
        "venue",
        "market_type",
        "symbol",
        "instrument_id",
        "source",
        "source_channel",
        "source_event_key",
        "exchange_event_time",
        "received_time",
        "available_time",
        "timing_provenance",
        "latency_sensitive_eligible",
        "side",
        "price",
        "size",
    }
)
PRODUCER_CAPTURE_PARAMETER_FIELDS = frozenset(
    {"max_runtime_ms", "max_messages", "max_exported_trades"}
)
PRODUCER_QUALITY_FIELDS = frozenset(
    {
        "connected",
        "websocket_connected",
        "connection_state",
        "connection_error_count",
        "messages_received",
        "trade_messages_normalized",
        "normalization_errors",
        "raw_payload_persistence",
        "private_apis",
        "account_streams",
    }
)
PRODUCER_REJECTION_FIELDS = frozenset({"reason", "count"})

PRODUCER_STATUSES = frozenset({"READY", "NO_ELIGIBLE_TRADES", "CONFLICT", "FAILED"})
PRODUCER_REJECTION_REASONS = frozenset(
    {
        "MISSING_SOURCE_EVENT_KEY",
        "EMPTY_SOURCE_EVENT_KEY",
        "UNSUPPORTED_NORMALIZED_TRADE",
        "INVALID_SOURCE_CHANNEL",
        "INVALID_NORMALIZED_TIME",
        "AVAILABLE_TIME_PRECEDES_RECEIVED_TIME",
        "CONFLICTING_SOURCE_EVENT_KEY",
    }
)
PRODUCER_STOP_REASONS = frozenset(
    {
        "max_runtime_reached",
        "max_message_count_reached",
        "connection_error",
        "user_interrupt",
        "all_connections_closed",
        "max_exported_trade_count_reached",
        "duplicate_source_event_key_conflict",
        "invalid_normalized_trade",
        "invalid_source_channel",
        "invalid_normalized_time",
        "available_time_precedes_received_time",
    }
)
PRODUCER_CONNECTION_STATES = frozenset(
    {"connecting", "subscribing", "open", "recovering", "degraded", "closed", "unavailable"}
)

_FATAL_REASON_TO_STOP = {
    "UNSUPPORTED_NORMALIZED_TRADE": "invalid_normalized_trade",
    "INVALID_SOURCE_CHANNEL": "invalid_source_channel",
    "INVALID_NORMALIZED_TIME": "invalid_normalized_time",
    "AVAILABLE_TIME_PRECEDES_RECEIVED_TIME": "available_time_precedes_received_time",
    "CONFLICTING_SOURCE_EVENT_KEY": "duplicate_source_event_key_conflict",
}
_NONFATAL_REJECTION_REASONS = {"MISSING_SOURCE_EVENT_KEY", "EMPTY_SOURCE_EVENT_KEY"}
_UTC_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$"
)

_TRUSTED_PRODUCER_RELEASE_DICT: dict[str, Any] = {
    "workstation_normalized_trade_export_version": "v1",
    "git_commit": "e770643d880ad433f8857b205f85d660a8c97fbe",
    "source_manifest_sha256": "832f56adbe5736ec2714fb433aa2304c3da8fc44e28f85b8c13015c807c71296",
    "parent_t0": "t0:82b9b739f00e3a7751d42f06345c400e27d6d6e69a3ca1ab683ffa98eb35191e",
    "protected_overlay": {
        "patch_sha256": "E23C54B286CCCF14AD03E2E9637062AC27C3DDCA4C99CEAE0052C067A6427F6C",
        "tracked_store_sha256": "48F94387B8C1EB13C3F094A5C7BED2FE53C475131E07A84A241FE669C3F4D7D8",
        "test_sha256": "B8C11D948C30C9DDCA5FD045E3515783AEA653D67A8AA4638E0890F4FF16BECF",
    },
}
TRUSTED_PRODUCER_RELEASE: Mapping[str, Any] = freeze_json(
    _TRUSTED_PRODUCER_RELEASE_DICT, field="trusted producer release"
)
TRUSTED_PRODUCER_ID = canonical_json_bytes(TRUSTED_PRODUCER_RELEASE).decode("utf-8")
TRUSTED_PRODUCER_REFERENCE = semantic_id(
    "workstation-trade-producer", TRUSTED_PRODUCER_RELEASE
)


class WorkstationTradeBundleError(DiscoveryValidationError):
    """Raised when a producer bundle violates the frozen consumer contract."""


class ProducerIdentityMismatchError(WorkstationTradeBundleError):
    """Raised when any trusted producer release component differs."""


@dataclass(frozen=True)
class ValidatedWorkstationTradeBundle:
    document: Mapping[str, Any]
    source_bundle_sha256: str
    source_bundle_size: int

    @property
    def records(self) -> tuple[Mapping[str, Any], ...]:
        return tuple(self.document["records"])

    @property
    def producer_reference(self) -> str:
        return TRUSTED_PRODUCER_REFERENCE


@dataclass(frozen=True)
class ActivationReadiness:
    activation_ready: bool
    blockers: tuple[str, ...]

    def to_record(self) -> dict[str, Any]:
        return {
            "activation_ready": self.activation_ready,
            "readiness_blockers": list(self.blockers),
        }


@dataclass(frozen=True)
class ImportManifest:
    record: Mapping[str, Any]

    @property
    def import_source_id(self) -> str:
        return str(self.record["import_source_id"])

    def to_record(self) -> dict[str, Any]:
        return _plain(self.record)


@dataclass(frozen=True)
class WorkstationTradeLandingResult:
    manifest: ImportManifest
    landing: LandingResult


def trusted_producer_release() -> dict[str, Any]:
    """Return the exact trusted producer release components as a plain record."""

    return _plain(TRUSTED_PRODUCER_RELEASE)


def load_and_validate_bundle(
    input_path: str | Path, *, max_bytes: int = MAX_SOURCE_BUNDLE_BYTES
) -> ValidatedWorkstationTradeBundle:
    """Read one bounded UTF-8 producer JSON document and validate it strictly."""

    if type(max_bytes) is not int or max_bytes <= 0 or max_bytes > MAX_SOURCE_BUNDLE_BYTES:
        raise WorkstationTradeBundleError(
            f"max_bytes must be a positive integer no greater than {MAX_SOURCE_BUNDLE_BYTES}"
        )
    path = Path(input_path)
    if not path.is_file():
        raise WorkstationTradeBundleError(f"input bundle is not a file: {path}")
    with path.open("rb") as handle:
        payload = handle.read(max_bytes + 1)
    if len(payload) > max_bytes:
        raise WorkstationTradeBundleError(
            f"input bundle exceeds the {max_bytes}-byte consumer limit"
        )
    return validate_bundle_bytes(payload)


def validate_bundle_bytes(payload: bytes) -> ValidatedWorkstationTradeBundle:
    """Validate exact source bytes without reading or writing any external state."""

    if not isinstance(payload, bytes):
        raise WorkstationTradeBundleError("source bundle input must be bytes")
    if not payload:
        raise WorkstationTradeBundleError("source bundle must not be empty")
    if len(payload) > MAX_SOURCE_BUNDLE_BYTES:
        raise WorkstationTradeBundleError(
            f"input bundle exceeds the {MAX_SOURCE_BUNDLE_BYTES}-byte consumer limit"
        )
    if payload.startswith(b"\xef\xbb\xbf"):
        raise WorkstationTradeBundleError("UTF-8 BOM is not allowed")
    try:
        text = payload.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise WorkstationTradeBundleError("source bundle must be strict UTF-8") from exc
    document = _decode_json_document(text, field="source bundle")
    _validate_bundle_document(document)
    return ValidatedWorkstationTradeBundle(
        document=freeze_json(document, field="source bundle"),
        source_bundle_sha256=hashlib.sha256(payload).hexdigest(),
        source_bundle_size=len(payload),
    )


def convert_bundle_to_d2_observations(
    bundle: ValidatedWorkstationTradeBundle,
) -> tuple[ObservationEnvelope, ...]:
    """Map producer facts into frozen D2 observations without I/O."""

    observations, _ = _convert_and_deduplicate(bundle)
    return observations


def assess_activation_readiness(
    bundle: ValidatedWorkstationTradeBundle,
) -> ActivationReadiness:
    """Assess conservative first-activation readiness separately from validity."""

    _require_validated_bundle(bundle)
    document = bundle.document
    quality = document["quality_connection_summary"]
    rejection_reasons = {item["reason"] for item in document["rejection_summary"]}
    blockers: list[str] = []

    if document["record_count"] == 0:
        blockers.append("NO_ELIGIBLE_TRADES")
    if document["status"] != "READY" or document["activation_ready"] is not True:
        blockers.append("PRODUCER_CAPTURE_NOT_SUCCESSFUL")
    if document["stop_reason"] == "user_interrupt":
        blockers.append("PRODUCER_CAPTURE_INTERRUPTED")
    if (
        document["status"] == "CONFLICT"
        or "CONFLICTING_SOURCE_EVENT_KEY" in rejection_reasons
    ):
        blockers.append("SOURCE_EVENT_CONFLICT")
    if (
        document["stop_reason"] == "connection_error"
        or quality["connected"] is not True
        or quality["connection_error_count"] != 0
        or quality["connection_state"] in {"recovering", "degraded", "unavailable"}
    ):
        blockers.append("CONNECTION_FAILURE")
    if (
        document["status"] == "FAILED"
        or quality["normalization_errors"] != 0
        or bool(rejection_reasons.intersection(_FATAL_REASON_TO_STOP))
    ):
        blockers.append("STRUCTURAL_NORMALIZATION_FAILURE")
    if document["rejected_count"] != 0:
        blockers.append("PRODUCER_REJECTION_EVIDENCE")
    try:
        _convert_and_deduplicate(bundle)
    except IdentityConflictError:
        blockers.append("D2_SOURCE_IDENTITY_CONFLICT")
    except DiscoveryValidationError:
        blockers.append("D2_CONVERSION_FAILURE")

    unique_blockers = tuple(dict.fromkeys(blockers))
    return ActivationReadiness(not unique_blockers, unique_blockers)


def build_import_manifest(bundle: ValidatedWorkstationTradeBundle) -> ImportManifest:
    """Build a deterministic source/import manifest; no audit timestamp is included."""

    observations, deduplicate_count = _convert_and_deduplicate(bundle)
    readiness = assess_activation_readiness(bundle)
    import_source_id = _import_source_id(bundle)
    record = {
        "consumer_schema_version": WORKSTATION_TRADE_CONSUMER_SCHEMA,
        "consumer_bridge_version": WORKSTATION_TRADE_CONSUMER_VERSION,
        "import_source_id": import_source_id,
        "source_type": SOURCE_TYPE,
        "source_bundle_sha256": bundle.source_bundle_sha256,
        "source_bundle_size": bundle.source_bundle_size,
        "trusted_producer_reference": TRUSTED_PRODUCER_REFERENCE,
        "trusted_producer_release": trusted_producer_release(),
        "source_record_count": bundle.document["record_count"],
        "record_count": len(observations),
        "producer_duplicate_count": bundle.document["duplicate_count"],
        "deduplicate_count": deduplicate_count,
        "d2_observation_ids": [value.observation_id for value in observations],
        "symbols": sorted({value.symbol for value in observations}),
        "venues": sorted({value.venue.value for value in observations}),
        "event_time_bounds": _bounds(
            [value.exchange_event_time for value in observations]
        ),
        "received_time_bounds": _bounds(
            [value.received_time for value in observations if value.received_time is not None]
        ),
        "available_time_bounds": _bounds(
            [value.available_time for value in observations]
        ),
        **readiness.to_record(),
    }
    return ImportManifest(freeze_json(record, field="import manifest"))


def build_landing_batch(
    bundle: ValidatedWorkstationTradeBundle, *, created_at_utc: str
) -> tuple[LandingBatch, ImportManifest]:
    """Construct the existing D2 landing batch only for activation-ready input."""

    readiness = assess_activation_readiness(bundle)
    if not readiness.activation_ready:
        raise WorkstationTradeBundleError(
            "bundle is not activation-ready: " + ", ".join(readiness.blockers)
        )
    manifest = build_import_manifest(bundle)
    observations = convert_bundle_to_d2_observations(bundle)
    provenance = SourceProvenance(
        timing_provenance="OBSERVED_LIVE",
        source_name=SOURCE_TYPE,
        source_version=f"consumer-{WORKSTATION_TRADE_CONSUMER_VERSION}",
        acquisition_reference=(
            f"{manifest.import_source_id};bundle_sha256={bundle.source_bundle_sha256}"
        ),
        producer_identity=TRUSTED_PRODUCER_REFERENCE,
    )
    return (
        LandingBatch(
            observations=observations,
            source_provenance=provenance,
            created_at_utc=created_at_utc,
        ),
        manifest,
    )


def land_validated_bundle(
    bundle: ValidatedWorkstationTradeBundle,
    *,
    landing_root: str | Path,
    catalog_path: str | Path,
    created_at_utc: str,
    landed_at_utc: str,
) -> WorkstationTradeLandingResult:
    """Invoke the existing immutable D2 landing layer with explicit configured paths."""

    batch, manifest = build_landing_batch(bundle, created_at_utc=created_at_utc)
    root, catalog_file = _validated_landing_paths(landing_root, catalog_path)
    catalog = LandingCatalog(catalog_file)
    result = ParquetLandingLayer(root, catalog).land(
        batch, landed_at_utc=landed_at_utc
    )
    return WorkstationTradeLandingResult(manifest=manifest, landing=result)


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
) -> int:
    parser = argparse.ArgumentParser(
        prog="workstation-trade-consumer-v1",
        description="Validate or land one frozen Workstation normalized trade export bundle.",
    )
    parser.add_argument("--input", required=True)
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--landing-root")
    parser.add_argument("--catalog")
    try:
        args = parser.parse_args(argv)
        if args.validate_only:
            if args.landing_root is not None or args.catalog is not None:
                raise WorkstationTradeBundleError(
                    "--validate-only does not accept landing destinations"
                )
        elif args.landing_root is None or args.catalog is None:
            raise WorkstationTradeBundleError(
                "landing mode requires explicit --landing-root and --catalog"
            )

        bundle = load_and_validate_bundle(args.input)
        manifest = build_import_manifest(bundle)
        if args.validate_only:
            print(json.dumps(manifest.to_record(), indent=2, sort_keys=True), file=stdout)
            return 0

        audit_time = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace(
            "+00:00", "Z"
        )
        landed = land_validated_bundle(
            bundle,
            landing_root=args.landing_root,
            catalog_path=args.catalog,
            created_at_utc=audit_time,
            landed_at_utc=audit_time,
        )
        output = {
            **landed.manifest.to_record(),
            "landing_batch_id": landed.landing.landing_batch_id,
            "landed_file_ids": [value.file_id for value in landed.landing.files],
        }
        print(json.dumps(output, indent=2, sort_keys=True), file=stdout)
        return 0
    except (DiscoveryValidationError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=stderr)
        return 1


def _convert_and_deduplicate(
    bundle: ValidatedWorkstationTradeBundle,
) -> tuple[tuple[ObservationEnvelope, ...], int]:
    _require_validated_bundle(bundle)
    unique_by_source: dict[str, ObservationEnvelope] = {}
    ordered: list[ObservationEnvelope] = []
    duplicate_count = 0
    for record in bundle.records:
        observation = ObservationEnvelope(
            schema_version=1,
            observation_kind="TRADE",
            venue="OKX",
            market_type="PERPETUAL",
            symbol=record["symbol"],
            instrument_id=record["instrument_id"],
            source_channel=record["source_channel"],
            source_event_key=record["source_event_key"],
            source_sequence=None,
            source_ordinal=None,
            exchange_event_time=record["exchange_event_time"],
            received_time=record["received_time"],
            available_time=record["available_time"],
            timing_provenance="OBSERVED_LIVE",
            latency_sensitive_eligible=True,
            availability_rule=AVAILABILITY_RULE,
            payload=TradePayload(
                price=record["price"],
                size=record["size"],
                aggressor_side=record["side"].upper(),
                trade_id=record["source_event_key"],
            ),
        )
        previous = unique_by_source.get(observation.source_identity)
        if previous is None:
            unique_by_source[observation.source_identity] = observation
            ordered.append(observation)
        elif previous.observation_id == observation.observation_id:
            duplicate_count += 1
        else:
            raise IdentityConflictError(
                f"source identity {observation.source_identity} has conflicting normalized semantic content"
            )
    return tuple(ordered), duplicate_count


def _validate_bundle_document(document: Any) -> None:
    mapping = _mapping(document, field="source bundle")
    _exact_fields(mapping, PRODUCER_BUNDLE_FIELDS, field="source bundle")
    _exact_text(
        mapping["schema_version"],
        PRODUCER_BUNDLE_SCHEMA_VERSION,
        field="schema_version",
    )
    _exact_text(mapping["kind"], PRODUCER_BUNDLE_KIND, field="kind")
    _validate_producer_id(mapping["producer_id"])

    status = _enum_text(mapping["status"], PRODUCER_STATUSES, field="status")
    activation_ready = _boolean(mapping["activation_ready"], field="activation_ready")
    if activation_ready is not (status == "READY"):
        raise WorkstationTradeBundleError(
            "activation_ready must be true exactly when producer status is READY"
        )

    capture = _mapping(mapping["capture_parameters"], field="capture_parameters")
    _exact_fields(capture, PRODUCER_CAPTURE_PARAMETER_FIELDS, field="capture_parameters")
    _bounded_positive_int(
        capture["max_runtime_ms"], HARD_MAX_RUNTIME_MS, field="capture_parameters.max_runtime_ms"
    )
    _bounded_positive_int(
        capture["max_messages"], HARD_MAX_MESSAGES, field="capture_parameters.max_messages"
    )
    max_exported = _bounded_positive_int(
        capture["max_exported_trades"],
        HARD_MAX_EXPORTED_TRADES,
        field="capture_parameters.max_exported_trades",
    )

    started = _utc_timestamp(mapping["started_at"], field="started_at")
    finished = _utc_timestamp(mapping["finished_at"], field="finished_at")
    if finished < started:
        raise WorkstationTradeBundleError("finished_at must not precede started_at")
    _exact_text(mapping["venue"], "okx", field="venue")
    _exact_text(mapping["requested_symbol"], "BTC", field="requested_symbol")
    stop_reason = _enum_text(
        mapping["stop_reason"], PRODUCER_STOP_REASONS, field="stop_reason"
    )

    record_count = _nonnegative_int(mapping["record_count"], field="record_count")
    rejected_count = _nonnegative_int(mapping["rejected_count"], field="rejected_count")
    _nonnegative_int(mapping["duplicate_count"], field="duplicate_count")
    if record_count > HARD_MAX_EXPORTED_TRADES or record_count > max_exported:
        raise WorkstationTradeBundleError(
            "record_count exceeds the frozen producer capture bound"
        )

    records = _list(mapping["records"], field="records")
    if record_count != len(records):
        raise WorkstationTradeBundleError(
            f"record_count mismatch: declared {record_count}, actual {len(records)}"
        )
    for index, record in enumerate(records):
        _validate_record(record, index=index, started=started, finished=finished)

    rejection_summary = _list(mapping["rejection_summary"], field="rejection_summary")
    rejection_reasons: list[str] = []
    rejection_total = 0
    for index, item in enumerate(rejection_summary):
        value = _mapping(item, field=f"rejection_summary[{index}]")
        _exact_fields(
            value, PRODUCER_REJECTION_FIELDS, field=f"rejection_summary[{index}]"
        )
        reason = _enum_text(
            value["reason"],
            PRODUCER_REJECTION_REASONS,
            field=f"rejection_summary[{index}].reason",
        )
        count = _positive_int(value["count"], field=f"rejection_summary[{index}].count")
        rejection_reasons.append(reason)
        rejection_total += count
    if len(rejection_reasons) != len(set(rejection_reasons)):
        raise WorkstationTradeBundleError("rejection_summary reasons must be unique")
    if rejection_total != rejected_count:
        raise WorkstationTradeBundleError(
            "rejected_count does not equal rejection_summary counts"
        )

    failure_reasons = _text_list(mapping["failure_reasons"], field="failure_reasons")
    _validate_status_semantics(
        status=status,
        stop_reason=stop_reason,
        record_count=record_count,
        rejection_reasons=set(rejection_reasons),
        failure_reasons=failure_reasons,
    )
    _validate_quality(mapping["quality_connection_summary"])


def _validate_record(
    value: Any, *, index: int, started: datetime, finished: datetime
) -> None:
    field = f"records[{index}]"
    record = _mapping(value, field=field)
    _exact_fields(record, PRODUCER_RECORD_FIELDS, field=field)
    _exact_text(record["schema_version"], PRODUCER_RECORD_SCHEMA_VERSION, field=f"{field}.schema_version")
    _exact_text(record["venue"], "okx", field=f"{field}.venue")
    _exact_text(record["market_type"], "perp", field=f"{field}.market_type")
    _exact_text(record["symbol"], "BTCUSDT", field=f"{field}.symbol")
    _exact_text(record["instrument_id"], "BTC-USDT-SWAP", field=f"{field}.instrument_id")
    _exact_text(record["source"], "websocket", field=f"{field}.source")
    _exact_text(record["source_channel"], "trades", field=f"{field}.source_channel")
    _nonempty_text(record["source_event_key"], field=f"{field}.source_event_key")
    exchange = _utc_timestamp(record["exchange_event_time"], field=f"{field}.exchange_event_time")
    received = _utc_timestamp(record["received_time"], field=f"{field}.received_time")
    available = _utc_timestamp(record["available_time"], field=f"{field}.available_time")
    if available < received:
        raise WorkstationTradeBundleError(
            f"{field}.available_time must not precede received_time"
        )
    if received < started or received > finished or available < started or available > finished:
        raise WorkstationTradeBundleError(
            f"{field} local timestamps fall outside the declared capture interval"
        )
    del exchange  # Exchange and local clocks are intentionally not ordered.
    _exact_text(record["timing_provenance"], "OBSERVED_LIVE", field=f"{field}.timing_provenance")
    if _boolean(record["latency_sensitive_eligible"], field=f"{field}.latency_sensitive_eligible") is not True:
        raise WorkstationTradeBundleError(
            f"{field}.latency_sensitive_eligible must be true"
        )
    _enum_text(record["side"], {"buy", "sell"}, field=f"{field}.side")
    _positive_number(record["price"], field=f"{field}.price")
    _positive_number(record["size"], field=f"{field}.size")


def _validate_quality(value: Any) -> None:
    quality = _mapping(value, field="quality_connection_summary")
    _exact_fields(quality, PRODUCER_QUALITY_FIELDS, field="quality_connection_summary")
    _boolean(quality["connected"], field="quality_connection_summary.connected")
    _boolean(
        quality["websocket_connected"],
        field="quality_connection_summary.websocket_connected",
    )
    _enum_text(
        quality["connection_state"],
        PRODUCER_CONNECTION_STATES,
        field="quality_connection_summary.connection_state",
    )
    for name in (
        "connection_error_count",
        "messages_received",
        "trade_messages_normalized",
        "normalization_errors",
    ):
        _nonnegative_int(quality[name], field=f"quality_connection_summary.{name}")
    for name in ("raw_payload_persistence", "private_apis", "account_streams"):
        if _boolean(quality[name], field=f"quality_connection_summary.{name}") is not False:
            raise WorkstationTradeBundleError(
                f"quality_connection_summary.{name} must be false"
            )


def _validate_status_semantics(
    *,
    status: str,
    stop_reason: str,
    record_count: int,
    rejection_reasons: set[str],
    failure_reasons: tuple[str, ...],
) -> None:
    fatal_reasons = rejection_reasons.intersection(_FATAL_REASON_TO_STOP)
    if status == "READY":
        if record_count == 0 or failure_reasons or fatal_reasons:
            raise WorkstationTradeBundleError("READY producer status is internally inconsistent")
    elif status == "NO_ELIGIBLE_TRADES":
        if (
            record_count != 0
            or failure_reasons != ("NO_ELIGIBLE_NATIVE_ID_TRADES",)
            or not rejection_reasons.issubset(_NONFATAL_REJECTION_REASONS)
        ):
            raise WorkstationTradeBundleError(
                "NO_ELIGIBLE_TRADES producer status is internally inconsistent"
            )
    elif status == "CONFLICT":
        if (
            record_count == 0
            or failure_reasons != ("CONFLICTING_SOURCE_EVENT_KEY",)
            or "CONFLICTING_SOURCE_EVENT_KEY" not in rejection_reasons
            or stop_reason != "duplicate_source_event_key_conflict"
        ):
            raise WorkstationTradeBundleError("CONFLICT producer status is internally inconsistent")
    else:
        if len(failure_reasons) != 1 or failure_reasons[0] not in _FATAL_REASON_TO_STOP:
            raise WorkstationTradeBundleError("FAILED producer status lacks one fatal reason")
        reason = failure_reasons[0]
        if reason not in rejection_reasons or stop_reason != _FATAL_REASON_TO_STOP[reason]:
            raise WorkstationTradeBundleError("FAILED producer status is internally inconsistent")


def _validate_producer_id(value: Any) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ProducerIdentityMismatchError(
            "producer identity mismatch: producer_id must be a non-empty string"
        )
    try:
        actual = _decode_json_document(value, field="producer_id")
    except WorkstationTradeBundleError as exc:
        raise ProducerIdentityMismatchError(
            "producer identity mismatch: producer_id is not the frozen release record"
        ) from exc
    _compare_release_identity(
        expected=_TRUSTED_PRODUCER_RELEASE_DICT,
        actual=actual,
        path="producer_id",
    )


def _compare_release_identity(*, expected: Any, actual: Any, path: str) -> None:
    if isinstance(expected, Mapping):
        if not isinstance(actual, Mapping):
            raise ProducerIdentityMismatchError(
                f"producer identity mismatch at {path}: expected an object"
            )
        expected_keys = set(expected)
        actual_keys = set(actual)
        if actual_keys != expected_keys:
            raise ProducerIdentityMismatchError(
                f"producer identity mismatch at {path} fields: expected {sorted(expected_keys)}, got {sorted(actual_keys)}"
            )
        for key in sorted(expected_keys):
            _compare_release_identity(
                expected=expected[key], actual=actual[key], path=f"{path}.{key}"
            )
        return
    if type(actual) is not type(expected) or actual != expected:
        raise ProducerIdentityMismatchError(
            f"producer identity mismatch at {path}: expected {expected!r}, got {actual!r}"
        )


def _decode_json_document(text: str, *, field: str) -> Any:
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise WorkstationTradeBundleError(
                    f"{field} contains duplicate JSON key {key!r}"
                )
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise WorkstationTradeBundleError(
            f"{field} does not allow non-finite JSON constant {value}"
        )

    try:
        return json.loads(
            text,
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
    except WorkstationTradeBundleError:
        raise
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise WorkstationTradeBundleError(
            f"{field} must contain exactly one valid JSON document"
        ) from exc


def _import_source_id(bundle: ValidatedWorkstationTradeBundle) -> str:
    return semantic_id(
        "workstation-trade-import-source",
        {
            "consumer_contract_version": WORKSTATION_TRADE_CONSUMER_VERSION,
            "producer_release": TRUSTED_PRODUCER_RELEASE,
            "source_bundle_sha256": bundle.source_bundle_sha256,
        },
    )


def _validated_landing_paths(
    landing_root: str | Path, catalog_path: str | Path
) -> tuple[Path, Path]:
    root = Path(landing_root).resolve()
    catalog = Path(catalog_path).resolve()
    if root == root.parent:
        raise WorkstationTradeBundleError("landing root must not be a filesystem root")
    if root.exists() and not root.is_dir():
        raise WorkstationTradeBundleError("landing root exists but is not a directory")
    if catalog.exists() and not catalog.is_file():
        raise WorkstationTradeBundleError("catalog path exists but is not a file")
    if catalog.suffix.lower() != ".duckdb":
        raise WorkstationTradeBundleError("catalog path must use the .duckdb suffix")
    if catalog == root:
        raise WorkstationTradeBundleError("catalog path must not equal the landing root")
    return root, catalog


def _require_validated_bundle(bundle: Any) -> None:
    if not isinstance(bundle, ValidatedWorkstationTradeBundle):
        raise WorkstationTradeBundleError(
            "operation requires a ValidatedWorkstationTradeBundle"
        )


def _mapping(value: Any, *, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise WorkstationTradeBundleError(f"{field} must be a JSON object")
    return value


def _list(value: Any, *, field: str) -> list[Any]:
    if type(value) is not list:
        raise WorkstationTradeBundleError(f"{field} must be a JSON array")
    return value


def _exact_fields(value: Mapping[str, Any], expected: frozenset[str], *, field: str) -> None:
    actual = set(value)
    missing = expected - actual
    unknown = actual - expected
    if missing:
        raise WorkstationTradeBundleError(f"{field} is missing required fields: {sorted(missing)}")
    if unknown:
        raise WorkstationTradeBundleError(f"{field} contains unknown fields: {sorted(unknown)}")


def _nonempty_text(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorkstationTradeBundleError(f"{field} must be a non-empty string")
    return value


def _exact_text(value: Any, expected: str, *, field: str) -> str:
    if type(value) is not str or value != expected:
        raise WorkstationTradeBundleError(f"{field} must be exactly {expected!r}")
    return value


def _enum_text(value: Any, allowed: set[str] | frozenset[str], *, field: str) -> str:
    if type(value) is not str or value not in allowed:
        raise WorkstationTradeBundleError(
            f"{field} must be one of {sorted(allowed)}"
        )
    return value


def _boolean(value: Any, *, field: str) -> bool:
    if type(value) is not bool:
        raise WorkstationTradeBundleError(f"{field} must be a JSON boolean")
    return value


def _nonnegative_int(value: Any, *, field: str) -> int:
    if type(value) is not int or value < 0:
        raise WorkstationTradeBundleError(f"{field} must be a non-negative integer")
    return value


def _positive_int(value: Any, *, field: str) -> int:
    if type(value) is not int or value <= 0:
        raise WorkstationTradeBundleError(f"{field} must be a positive integer")
    return value


def _bounded_positive_int(value: Any, maximum: int, *, field: str) -> int:
    result = _positive_int(value, field=field)
    if result > maximum:
        raise WorkstationTradeBundleError(f"{field} must not exceed {maximum}")
    return result


def _positive_number(value: Any, *, field: str) -> float:
    if type(value) not in (int, float):
        raise WorkstationTradeBundleError(
            f"{field} must be a JSON number; strings are not coerced"
        )
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise WorkstationTradeBundleError(f"{field} must be finite and positive")
    return result


def _utc_timestamp(value: Any, *, field: str) -> datetime:
    if type(value) is not str or _UTC_TIMESTAMP.fullmatch(value) is None:
        raise WorkstationTradeBundleError(
            f"{field} must be an ISO-8601 UTC timestamp with at most microsecond precision"
        )
    try:
        parsed = utc_datetime(value, field=field)
    except DiscoveryValidationError as exc:
        raise WorkstationTradeBundleError(str(exc)) from exc
    return parsed


def _text_list(value: Any, *, field: str) -> tuple[str, ...]:
    items = _list(value, field=field)
    return tuple(_nonempty_text(item, field=f"{field}[]") for item in items)


def _bounds(values: Sequence[str]) -> dict[str, str] | None:
    if not values:
        return None
    return {"min": min(values), "max": max(values)}


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


if __name__ == "__main__":
    raise SystemExit(run_cli())
