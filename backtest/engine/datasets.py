from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Iterable

import pandas as pd
import numpy as np

from backtest.engine.contracts import MarketFrame, parse_utc, utc_text


CORE_COLUMNS = frozenset(
    {"open_time", "event_time", "open", "high", "low", "close", "volume"}
)
INTERVAL_PATTERN = re.compile(r"^(\d+)(m|h|d)$", re.IGNORECASE)


def interval_delta(value: str) -> pd.Timedelta:
    match = INTERVAL_PATTERN.fullmatch(str(value).strip())
    if match is None:
        raise ValueError(f"unsupported interval identity: {value}")
    count = int(match.group(1))
    unit = {"m": "minutes", "h": "hours", "d": "days"}[match.group(2).lower()]
    return pd.Timedelta(**{unit: count})


def import_duckdb():
    import duckdb  # type: ignore

    return duckdb


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class DatasetCatalog:
    def __init__(self, catalog_path: Path, data_root: Path | None = None) -> None:
        self.catalog_path = catalog_path.resolve()
        self.data_root = (data_root or self.catalog_path.parent).resolve()
        if not self.catalog_path.is_file():
            raise FileNotFoundError(f"dataset catalog does not exist: {self.catalog_path}")
        if not self.data_root.is_dir():
            raise FileNotFoundError(f"dataset root does not exist: {self.data_root}")

    def identities(self, dataset_ids: Iterable[str]) -> list[dict[str, Any]]:
        ids = list(dict.fromkeys(str(value) for value in dataset_ids))
        if not ids:
            return []
        duckdb = import_duckdb()
        connection = duckdb.connect(str(self.catalog_path), read_only=True)
        try:
            placeholders = ",".join("?" for _ in ids)
            rows = connection.execute(
                f"""
                SELECT dataset_id, venue, symbol, market_type, interval, start_ts, end_ts,
                       row_count, source, digest, schema_version, path, format, native_interval
                FROM datasets WHERE dataset_id IN ({placeholders})
                """,
                ids,
            ).fetchall()
        finally:
            connection.close()
        columns = [
            "dataset_id", "venue", "symbol", "market_type", "interval", "start", "end",
            "row_count", "source", "digest", "schema_version", "path", "format",
            "native_interval",
        ]
        found = {row[0]: dict(zip(columns, row)) for row in rows}
        missing = [value for value in ids if value not in found]
        if missing:
            raise KeyError(f"dataset IDs are not cataloged: {missing}")
        ordered = [found[value] for value in ids]
        for identity in ordered:
            identity["start"] = utc_text(identity["start"])
            identity["end"] = utc_text(identity["end"])
        return ordered

    def load_frames(self, dataset_ids: Iterable[str]) -> tuple[list[MarketFrame], list[dict[str, Any]]]:
        identities = self.identities(dataset_ids)
        frames: list[MarketFrame] = []
        for identity in identities:
            path = (self.data_root / str(identity["path"])).resolve()
            if self.data_root not in path.parents or not path.is_file():
                raise ValueError(f"catalog path escapes or is missing: {path}")
            if file_sha256(path) != identity["digest"]:
                raise ValueError(f"dataset digest mismatch: {identity['dataset_id']}")
            data_format = str(identity["format"]).lower()
            if data_format == "parquet":
                data = pd.read_parquet(path)
            elif data_format == "csv":
                data = pd.read_csv(path)
            elif data_format in {"json", "jsonl"}:
                data = pd.read_json(path, lines=data_format == "jsonl")
            else:
                raise ValueError(f"unsupported dataset format: {identity['format']}")
            if len(data) != int(identity["row_count"]):
                raise ValueError(f"dataset row-count mismatch: {identity['dataset_id']}")
            required = CORE_COLUMNS - set(data.columns)
            if required:
                raise ValueError(f"dataset {identity['dataset_id']} is missing {sorted(required)}")
            raw_event_times = pd.to_datetime(data["event_time"], errors="coerce", utc=False)
            raw_open_times = pd.to_datetime(data["open_time"], errors="coerce", utc=False)
            if raw_event_times.isna().any() or raw_open_times.isna().any():
                raise ValueError(f"dataset contains invalid timestamps: {identity['dataset_id']}")
            if raw_event_times.dt.tz is None or raw_open_times.dt.tz is None:
                raise ValueError(f"dataset timestamps must be timezone-aware: {identity['dataset_id']}")
            event_times = raw_event_times.dt.tz_convert("UTC")
            open_times = raw_open_times.dt.tz_convert("UTC")
            if event_times.duplicated().any() or not event_times.is_monotonic_increasing:
                raise ValueError(f"dataset event times must be unique and sorted: {identity['dataset_id']}")
            if (open_times >= event_times).any():
                raise ValueError(f"dataset contains non-causal candle bounds: {identity['dataset_id']}")
            expected_delta = interval_delta(str(identity["interval"]))
            if ((event_times - open_times) != expected_delta).any():
                raise ValueError(f"dataset period bounds disagree with interval: {identity['dataset_id']}")
            gaps = event_times.diff().dropna()
            if (gaps != expected_delta).any():
                raise ValueError(f"dataset contains missing intervals: {identity['dataset_id']}")
            numeric_frame = data[["open", "high", "low", "close", "volume"]].astype(float)
            if not np.isfinite(numeric_frame.to_numpy()).all():
                raise ValueError(f"dataset contains non-finite market values: {identity['dataset_id']}")
            if (numeric_frame["high"] < numeric_frame[["open", "close", "low"]].max(axis=1)).any():
                raise ValueError(f"dataset has inconsistent highs: {identity['dataset_id']}")
            if (numeric_frame["low"] > numeric_frame[["open", "close", "high"]].min(axis=1)).any():
                raise ValueError(f"dataset has inconsistent lows: {identity['dataset_id']}")
            for column in ("symbol", "market_type", "interval"):
                if column in data.columns and not (
                    data[column].astype(str) == str(identity[column])
                ).all():
                    raise ValueError(
                        f"dataset {column} identity mismatch: {identity['dataset_id']}"
                    )
            for row_number, (_, row) in enumerate(data.iterrows()):
                extras = {
                    key: value.item() if hasattr(value, "item") else value
                    for key, value in row.items()
                    if key not in CORE_COLUMNS and not pd.isna(value)
                }
                frames.append(
                    MarketFrame(
                        dataset_id=str(identity["dataset_id"]),
                        row_number=row_number,
                        open_time=utc_text(row["open_time"].to_pydatetime() if hasattr(row["open_time"], "to_pydatetime") else row["open_time"]),
                        event_time=utc_text(row["event_time"].to_pydatetime() if hasattr(row["event_time"], "to_pydatetime") else row["event_time"]),
                        symbol=str(identity["symbol"]),
                        market_type=str(identity["market_type"]),
                        interval=str(identity["interval"]),
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        volume=float(row["volume"]),
                        source=str(identity["source"]),
                        native_interval=bool(identity["native_interval"]),
                        extras=extras,
                    )
                )
        frames.sort(
            key=lambda frame: (
                parse_utc(frame.event_time), frame.symbol, frame.interval,
                frame.dataset_id, frame.row_number,
            )
        )
        return frames, identities
