"""D2 normalized factual microstructure observations and immutable landing contracts."""

from importlib import import_module

from .identity import instrument_identity, resolve_relative_path, safe_partition_value
from .landing import LandedFile, LandingBatch, LandingResult, ParquetLandingLayer
from .models import (
    BookLevel,
    BookSide,
    BookUpdate,
    FundingPayload,
    LiquidationPayload,
    MarketType,
    ObservationEnvelope,
    ObservationKind,
    OpenInterestPayload,
    OrderBookDeltaPayload,
    OrderBookSnapshotPayload,
    QuantityUnit,
    ReferencePricePayload,
    ReferenceType,
    Side,
    SourceProvenance,
    TimingProvenance,
    TradePayload,
    Venue,
)
from .quality import (
    BatchQualityReport,
    LaneQualitySummary,
    QualityAnalysis,
    QualityStatus,
    QualitySummary,
    analyze_observations,
)
from .schema import (
    OBSERVATION_SCHEMA_IDENTITY,
    canonical_observation_order,
    observation_arrow_schema,
    observations_to_table,
    table_to_observations,
)


_LAZY_EXPORTS = {
    "LandingCatalog": ".catalog",
    "ShardRoute": ".sharded_catalog",
    "ShardedLandingCatalog": ".sharded_catalog",
    "route_available_time": ".sharded_catalog",
    "route_landing_batch": ".sharded_catalog",
    "freeze_dataset_snapshot": ".snapshot",
    "verify_dataset_snapshot": ".snapshot",
    "verify_landed_file": ".snapshot",
    **{
        name: ".workstation_trade_export"
        for name in (
            "AVAILABILITY_RULE", "PRODUCER_BUNDLE_FIELDS", "PRODUCER_BUNDLE_KIND",
            "PRODUCER_BUNDLE_SCHEMA_VERSION", "PRODUCER_RECORD_FIELDS",
            "PRODUCER_RECORD_SCHEMA_VERSION", "TRUSTED_PRODUCER_ID",
            "TRUSTED_PRODUCER_REFERENCE", "WORKSTATION_TRADE_CONSUMER_VERSION",
            "ActivationReadiness", "ImportManifest", "ProducerIdentityMismatchError",
            "ValidatedWorkstationTradeBundle", "WorkstationTradeBundleError",
            "WorkstationTradeLandingResult", "assess_activation_readiness",
            "build_import_manifest", "build_landing_batch", "convert_bundle_to_d2_observations",
            "land_validated_bundle", "load_and_validate_bundle", "trusted_producer_release",
            "validate_bundle_bytes",
        )
    },
}


def __getattr__(name: str):
    module = _LAZY_EXPORTS.get(name)
    if module is None:
        raise AttributeError(name)
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value


__all__ = [
    "BookLevel",
    "BookSide",
    "BookUpdate",
    "BatchQualityReport",
    "AVAILABILITY_RULE",
    "ActivationReadiness",
    "FundingPayload",
    "ImportManifest",
    "LandedFile",
    "LandingBatch",
    "LandingCatalog",
    "LandingResult",
    "LaneQualitySummary",
    "LiquidationPayload",
    "MarketType",
    "OBSERVATION_SCHEMA_IDENTITY",
    "ObservationEnvelope",
    "ObservationKind",
    "OpenInterestPayload",
    "OrderBookDeltaPayload",
    "OrderBookSnapshotPayload",
    "ParquetLandingLayer",
    "PRODUCER_BUNDLE_FIELDS",
    "PRODUCER_BUNDLE_KIND",
    "PRODUCER_BUNDLE_SCHEMA_VERSION",
    "PRODUCER_RECORD_FIELDS",
    "PRODUCER_RECORD_SCHEMA_VERSION",
    "ProducerIdentityMismatchError",
    "QualityAnalysis",
    "QualityStatus",
    "QualitySummary",
    "QuantityUnit",
    "ReferencePricePayload",
    "ReferenceType",
    "Side",
    "ShardRoute",
    "ShardedLandingCatalog",
    "SourceProvenance",
    "TimingProvenance",
    "TradePayload",
    "TRUSTED_PRODUCER_ID",
    "TRUSTED_PRODUCER_REFERENCE",
    "ValidatedWorkstationTradeBundle",
    "Venue",
    "WORKSTATION_TRADE_CONSUMER_VERSION",
    "WorkstationTradeBundleError",
    "WorkstationTradeLandingResult",
    "analyze_observations",
    "assess_activation_readiness",
    "build_import_manifest",
    "build_landing_batch",
    "canonical_observation_order",
    "convert_bundle_to_d2_observations",
    "freeze_dataset_snapshot",
    "instrument_identity",
    "land_validated_bundle",
    "load_and_validate_bundle",
    "observation_arrow_schema",
    "observations_to_table",
    "resolve_relative_path",
    "route_available_time",
    "route_landing_batch",
    "safe_partition_value",
    "table_to_observations",
    "trusted_producer_release",
    "validate_bundle_bytes",
    "verify_dataset_snapshot",
    "verify_landed_file",
]
