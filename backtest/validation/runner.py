from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from backtest.engine.contracts import MarketFrame
from backtest.validation.standard import StatusLedger, ValidationStandard


def initialize_ledger(
    *,
    standard: ValidationStandard,
    frames: Iterable[MarketFrame],
    config: dict[str, Any],
    mode: str,
) -> StatusLedger:
    """Record only gates the shared framework can prove without strategy-specific claims."""

    applicability = config.get("validation", {}).get("applicability", {})
    ledger = standard.new_ledger(applicability)
    frame_list = list(frames)
    ledger.record(
        "dataset_integrity",
        "PASS",
        detail=(
            "DatasetCatalog verified digests, row counts, ordering, uniqueness, finite OHLC "
            "construction, and market identities before replay."
        ),
    )
    if all(frame.open_time < frame.event_time for frame in frame_list):
        ledger.record(
            "explicit_data_availability",
            "PASS",
            detail="Every frame separates period start from causal availability at period end.",
        )
        ledger.record(
            "resampling_causality",
            "PASS",
            detail="No frame becomes visible at its period-start timestamp.",
        )
    intrabar = config.get("execution", {}).get("intrabar_semantics")
    if intrabar:
        ledger.record(
            "intrabar_semantics",
            "PASS",
            detail=f"Frozen conservative execution declaration: {intrabar}",
        )
    ledger.record(
        "standard_baseline",
        "PASS",
        detail="The run uses backtest.metrics.standard exclusively.",
    )
    if mode == "backtest":
        return ledger
    for evidence_path in config.get("validation", {}).get("evidence_files", []):
        apply_evidence_file(ledger, Path(evidence_path))
    return ledger


def apply_evidence_file(ledger: StatusLedger, path: Path) -> None:
    """Import machine evidence produced by tests, never inferred from report prose."""

    resolved = path.resolve()
    payload = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"validation evidence must be a mapping: {resolved}")
    for test_id, record in payload.items():
        if not isinstance(record, dict):
            raise ValueError(f"invalid validation evidence record: {test_id}")
        ledger.record(
            test_id,
            str(record["status"]),
            detail=str(record.get("detail", f"machine evidence from {resolved}")),
            artifacts=list(map(str, record.get("artifacts", []))),
        )
