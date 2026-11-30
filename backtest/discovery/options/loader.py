from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from backtest.discovery.data.landing import LandedFile
from backtest.discovery.data.quality import QualitySummary
from backtest.discovery.data.snapshot import verify_dataset_snapshot, verify_landed_file
from backtest.discovery.models import DatasetSnapshot
from backtest.discovery.research.loader import ReadOnlySnapshotCatalog
from backtest.discovery.validation import DiscoveryValidationError

from .facts import OptionObservation
from .schema import OPTION_OBSERVATION_SCHEMA_IDENTITY


@dataclass(frozen=True)
class LoadedOptionSnapshot:
    snapshot: DatasetSnapshot
    files: tuple[LandedFile, ...]
    observations: tuple[OptionObservation, ...]
    quality_reports: tuple[QualitySummary, ...]
    verified: bool = True


def load_verified_option_snapshot(
    *, catalog_path: Path, landing_root: Path, dataset_snapshot_id: str
) -> LoadedOptionSnapshot:
    """Expose option facts only after the frozen file set and every byte are verified."""

    catalog = ReadOnlySnapshotCatalog(catalog_path)
    snapshot = catalog.load_snapshot(dataset_snapshot_id)
    if snapshot.schema_identity != OPTION_OBSERVATION_SCHEMA_IDENTITY or snapshot.market_type != "OPTION":
        raise DiscoveryValidationError("requested snapshot is not a D4 option-observation snapshot")
    verify_dataset_snapshot(snapshot, catalog=catalog, landing_root=landing_root)  # type: ignore[arg-type]
    files = catalog.snapshot_files(snapshot.dataset_snapshot_id)
    observations: list[OptionObservation] = []
    for file in files:
        values = verify_landed_file(file, landing_root=landing_root)
        if any(not isinstance(value, OptionObservation) for value in values):
            raise DiscoveryValidationError("option snapshot resolved to a non-option observation")
        observations.extend(values)
    ordered = tuple(sorted(observations, key=lambda value: (value.available_time, value.observation_id)))
    return LoadedOptionSnapshot(snapshot, files, ordered, catalog.quality_for_files(files))
