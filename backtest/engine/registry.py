from __future__ import annotations

import importlib.util
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class LoadedStrategy:
    strategy_id: str
    strategy_version: str
    instance: Any
    manifest: dict[str, Any]
    params: dict[str, Any]
    module_path: Path
    manifest_path: Path
    params_path: Path
    source_hashes: dict[str, str]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_yaml(path: Path) -> dict[str, Any]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"expected a mapping in {path}")
    return payload


def load_registry(path: Path) -> dict[str, Any]:
    registry_path = path.resolve()
    if not registry_path.is_file():
        raise FileNotFoundError(f"strategy registry does not exist: {registry_path}")
    registry = _read_yaml(registry_path)
    active = registry.get("active", {})
    if not isinstance(active, dict):
        raise ValueError("registry active section must be a mapping")
    for strategy_id, entry in active.items():
        if not isinstance(entry, dict):
            raise ValueError(f"registry entry must be a mapping: {strategy_id}")
        version = str(entry.get("strategy_version", ""))
        if not version:
            raise ValueError(f"strategy version is missing: {strategy_id}")
        if "legacy" in version.lower() or "lookahead" in version.lower():
            raise ValueError(f"legacy strategy cannot be active: {strategy_id}/{version}")
        if not bool(entry.get("simulation_eligible", False)):
            raise ValueError(f"active strategy is not simulation eligible: {strategy_id}")
    return registry


def _contained_file(root: Path, value: str, *, field: str) -> Path:
    candidate = (root / value).resolve()
    if root not in candidate.parents or not candidate.is_file():
        raise ValueError(f"invalid {field} path below strategy root: {value}")
    return candidate


def load_strategy(
    strategy_id: str,
    registry_path: Path,
    strategy_root: Path | None = None,
) -> LoadedStrategy:
    registry_path = registry_path.resolve()
    root = (strategy_root or registry_path.parent).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"strategy root does not exist: {root}")
    registry = load_registry(registry_path)
    entry = registry["active"].get(strategy_id)
    if entry is None:
        raise KeyError(f"unknown strategy_id={strategy_id}")
    module_path = _contained_file(root, str(entry["module"]), field="module")
    manifest_path = _contained_file(root, str(entry["manifest"]), field="manifest")
    params_path = _contained_file(root, str(entry["params"]), field="parameters")

    module_name = f"external_{strategy_id}_{entry['strategy_version'].replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manifest = _read_yaml(manifest_path)
    params = _read_yaml(params_path)
    instance = module.create_strategy(params)
    description = dict(instance.describe())
    if description.get("strategy_id") != strategy_id:
        raise ValueError(f"strategy identity mismatch for {strategy_id}")
    if description.get("strategy_version") != entry["strategy_version"]:
        raise ValueError(f"strategy version mismatch for {strategy_id}")
    if manifest.get("strategy_version") != entry["strategy_version"]:
        raise ValueError(f"manifest version mismatch for {strategy_id}")
    return LoadedStrategy(
        strategy_id=strategy_id,
        strategy_version=str(entry["strategy_version"]),
        instance=instance,
        manifest=manifest,
        params=params,
        module_path=module_path,
        manifest_path=manifest_path,
        params_path=params_path,
        source_hashes={
            str(module_path.relative_to(root)).replace("\\", "/"): _sha256(module_path),
            str(manifest_path.relative_to(root)).replace("\\", "/"): _sha256(manifest_path),
            str(params_path.relative_to(root)).replace("\\", "/"): _sha256(params_path),
        },
    )
