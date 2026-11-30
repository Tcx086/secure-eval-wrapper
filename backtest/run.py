from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import yaml


BACKTEST_ROOT = Path(__file__).resolve().parent
from backtest.engine.datasets import DatasetCatalog
from backtest.engine.artifacts import ArtifactStore
from backtest.engine.registry import load_strategy
from backtest.engine.runner import BacktestEngine
from backtest.validation.runner import initialize_ledger
from backtest.validation.standard import ValidationStandard


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deterministic backtest and strategy-validation entrypoint"
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    for name in ("backtest", "validate"):
        command = subcommands.add_parser(name)
        command.add_argument("--strategy", required=True, help="strategy ID in the external registry")
        command.add_argument("--config", required=True, help="YAML run configuration")
        command.add_argument(
            "--strategy-registry",
            required=True,
            type=Path,
            help="external strategy registry YAML",
        )
        command.add_argument(
            "--strategy-root",
            type=Path,
            help="root containing strategy modules, manifests, and parameters; defaults to the registry directory",
        )
        command.add_argument(
            "--dataset-catalog",
            required=True,
            type=Path,
            help="external DuckDB dataset catalog",
        )
        command.add_argument(
            "--dataset-root",
            required=True,
            type=Path,
            help="root containing catalog-referenced datasets",
        )
        command.add_argument(
            "--artifact-root",
            type=Path,
            default=BACKTEST_ROOT / "artifacts",
            help="generated-output root (default: repository artifacts directory)",
        )
        command.add_argument(
            "--research-index",
            type=Path,
            help="optional DuckDB research index to update after a successful run",
        )
    return parser.parse_args(argv)


def _config_path(value: str) -> Path:
    supplied = Path(value)
    candidates = [supplied] if supplied.is_absolute() else [Path.cwd() / supplied, BACKTEST_ROOT / supplied]
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_file():
            return resolved
    raise FileNotFoundError(f"configuration does not exist: {value}")


def _load_config(path: Path) -> dict[str, Any]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("configuration must be a YAML mapping")
    return payload


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config_path = _config_path(args.config)
    config = _load_config(config_path)
    loaded = load_strategy(
        args.strategy,
        registry_path=args.strategy_registry,
        strategy_root=args.strategy_root,
    )
    dataset_ids = config.get("datasets", {}).get(args.strategy)
    if not dataset_ids:
        raise ValueError(f"config has no datasets for strategy={args.strategy}")
    frames, identities = DatasetCatalog(
        catalog_path=args.dataset_catalog,
        data_root=args.dataset_root,
    ).load_frames(dataset_ids)
    standard = ValidationStandard()
    ledger = initialize_ledger(
        standard=standard,
        frames=frames,
        config=config,
        mode=args.command,
    )
    verdict = "RESEARCH_ONLY" if args.command == "backtest" else ledger.verdict()
    run_dir, metrics = BacktestEngine(config).run(
        strategies=[loaded],
        frames=frames,
        dataset_identities=identities,
        run_type=args.command,
        validation_standard_version=standard.version,
        test_status=ledger.as_dict(),
        verdict=verdict,
        artifact_store=ArtifactStore(args.artifact_root),
        index_database=args.research_index,
    )
    print(
        json.dumps(
            {"run_dir": str(run_dir), "verdict": verdict, "metrics": metrics},
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
