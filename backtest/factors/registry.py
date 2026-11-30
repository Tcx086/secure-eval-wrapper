"""Exact, append-only definitions; verified callables are a separate runtime cache."""
from __future__ import annotations

import ast
import hashlib
import sys
from pathlib import Path
from types import ModuleType, MappingProxyType

import backtest
from backtest.alpha.architecture import FactorGraphSpec
from backtest.alpha.bridge import _contained_file, _verified_bytes
from backtest.discovery.identity import canonical_sha256
from backtest.discovery.models import FeatureSpec
from backtest.discovery.registry import AppendOnlyJournal
from backtest.discovery.validation import DiscoveryValidationError
from .contracts import FactorBinding, FactorStatusEvent, FactSourceSpec

from backtest.discovery.code_provenance import runtime_code

GOVERNED_PACKAGES = frozenset({"alpha", "api", "discovery", "engine", "execution", "factors",
                              "metrics", "portfolio", "replay", "validation"})


def runtime_sha256():
    """Legacy/offline V1 source attestation; never called by normal V2 execution.

    Source paths are package-relative: source and isolated wheel have the same ID.
    No data/artifact directories are scanned. Third-party packages are not factor
    implementation authorities; V1 evaluator imports allow stdlib/backtest only.
    """
    root = Path(backtest.__file__).resolve().parent
    paths = list(root.glob("*.py"))
    for package in sorted(GOVERNED_PACKAGES):
        paths.extend((root / package).rglob("*.py"))
    manifest = {}
    for path in sorted(paths):
        reference = path.relative_to(root).as_posix()
        checked = _contained_file(root, reference)
        manifest[reference] = hashlib.sha256(checked.read_bytes()).hexdigest()
    for name, module in tuple(sys.modules.items()):
        if name == "backtest" or name.startswith("backtest."):
            source = getattr(module, "__file__", None)
            if source and not Path(source).resolve().is_relative_to(root):
                raise DiscoveryValidationError("loaded backtest module escapes package authority")
    return canonical_sha256(manifest)


class FactorRegistry:
    def __init__(self, journal_root: Path, implementation_root: Path):
        self.implementation_root = Path(implementation_root).resolve()
        root = Path(journal_root)
        self.features = AppendOnlyJournal(root / "features.jsonl", record_type="feature",
            identity_field="feature_id", loader=FeatureSpec.from_record)
        self.bindings = AppendOnlyJournal(root / "bindings.jsonl", record_type="factor-binding",
            identity_field="binding_id", loader=FactorBinding.from_record)
        self.statuses = AppendOnlyJournal(root / "status.jsonl", record_type="factor-status",
            identity_field="status_event_id", loader=FactorStatusEvent.from_record)
        self._runtime = {}
        self.code_version = runtime_code()

    def _load(self, binding):
        if binding.runtime_code != self.code_version:
            raise DiscoveryValidationError("research code version mismatch")
        path = _contained_file(self.implementation_root, binding.implementation.code_reference)
        payload = _verified_bytes(path, binding.implementation_sha256)
        if binding.binding_id not in self._runtime:
            # Trusted Python, not a sandbox. This rejects accidental ungoverned
            # helper imports; deliberate dynamic I/O is outside the trust model.
            tree = ast.parse(payload)
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    names = [v.name for v in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                    if getattr(node, "level", 0) or any(n.split(".")[0] not in sys.stdlib_module_names | {"backtest"} for n in names):
                        raise DiscoveryValidationError("undeclared implementation module dependency")
                    if any(n.startswith("backtest.") and n.split(".")[1] not in GOVERNED_PACKAGES for n in names):
                        raise DiscoveryValidationError("implementation helper outside governed packages")
            module = ModuleType("verified_factor_" + binding.implementation_sha256)
            module.__file__ = str(path)
            exec(compile(payload, str(path), "exec"), module.__dict__)
            factory, evaluator = getattr(module, "feature_spec", None), getattr(module, "evaluate", None)
            if not callable(factory) or not callable(evaluator):
                raise DiscoveryValidationError("implementation requires feature_spec and evaluate")
            expected = factory(binding.feature.name, binding.feature.version, binding.recipe())
            if expected != binding.feature:
                raise DiscoveryValidationError("semantic/implementation mismatch")
            self._runtime[binding.binding_id] = evaluator
        return self._runtime[binding.binding_id]

    def register(self, binding: FactorBinding, *, recorded_at: str):
        existing = self.bindings.records()
        if any(b.feature.feature_id == binding.feature.feature_id and
               b.implementation.implementation_id == binding.implementation.implementation_id for b in existing):
            raise DiscoveryValidationError("duplicate or ambiguous implementation binding")
        self._load(binding)
        self.features.append(binding.feature)
        self.bindings.append(binding)
        self.set_status(binding.binding_id, "REGISTERED", recorded_at=recorded_at)
        return binding

    def lifecycle(self):
        known = {b.binding_id for b in self.bindings.records()}
        latest = {}
        allowed = {None: {"REGISTERED"}, "REGISTERED": {"ACTIVE", "DEPRECATED", "RETIRED"},
                   "ACTIVE": {"DEPRECATED", "RETIRED"}, "DEPRECATED": {"RETIRED"}, "RETIRED": set()}
        for event in self.statuses.records():
            previous = latest.get(event.binding_id)
            if event.binding_id not in known or event.previous_event_id != (previous.status_event_id if previous else None):
                raise DiscoveryValidationError("broken lifecycle predecessor")
            if event.status not in allowed[previous.status if previous else None]:
                raise DiscoveryValidationError("invalid lifecycle transition")
            if previous and event.recorded_at < previous.recorded_at:
                raise DiscoveryValidationError("lifecycle time moved backward")
            latest[event.binding_id] = event
        return latest

    def set_status(self, binding_id, status, *, recorded_at):
        self.bindings.get(binding_id)
        previous = self.lifecycle().get(binding_id)
        event = FactorStatusEvent(1, "1", binding_id, status,
            previous.status_event_id if previous else None, recorded_at)
        allowed = {None: {"REGISTERED"}, "REGISTERED": {"ACTIVE", "DEPRECATED", "RETIRED"},
                   "ACTIVE": {"DEPRECATED", "RETIRED"}, "DEPRECATED": {"RETIRED"}, "RETIRED": set()}
        if status not in allowed[previous.status if previous else None] or (previous and event.recorded_at < previous.recorded_at):
            raise DiscoveryValidationError("invalid lifecycle transition/time")
        self.statuses.append(event)
        return event

    def resolve(self, feature_id, implementation_id, expected_sha256):
        try:
            feature = self.features.get(feature_id)
        except KeyError as exc:
            raise DiscoveryValidationError("unknown feature") from exc
        candidates = [b for b in self.bindings.records() if b.feature == feature and
                      b.implementation.implementation_id == implementation_id]
        if len(candidates) != 1:
            raise DiscoveryValidationError("unknown or ambiguous implementation")
        binding = candidates[0]
        if binding.implementation_sha256 != expected_sha256:
            raise DiscoveryValidationError("graph implementation SHA256 mismatch")
        return binding, self._load(binding)

    def resolve_graph(self, graph: FactorGraphSpec, sources):
        # Revalidate deserialized/frozen records at the executable boundary.
        graph = FactorGraphSpec.from_record(graph.to_record())
        sources = tuple(FactSourceSpec.from_record(s.to_record()) for s in sources)
        facts = {s.fact_source_id: s for s in sources}
        if len(facts) != len(sources) or set(facts) != set(graph.factual_source_ids):
            raise DiscoveryValidationError("missing/extra/duplicate factual source")
        resolved = {}
        for feature, impl in zip(graph.feature_set.features, graph.feature_set.implementations):
            binding, evaluator = self.resolve(feature.feature_id, impl.implementation_id,
                                               graph.implementation_sha256[feature.feature_id])
            if binding.feature != feature or binding.implementation != impl:
                raise DiscoveryValidationError("resolved graph differs from frozen graph")
            for port in feature.inputs:
                target = graph.input_bindings[feature.feature_id][port.source]
                field = "trades" if target in facts and facts[target].field == "trades" else "value"
                if port.fields != (field,):
                    raise DiscoveryValidationError("input port type mismatch")
                if field == "trades" and binding.window_kind == "NONE":
                    raise DiscoveryValidationError("trade stream requires a bounded window")
                if field != "trades" and binding.window_kind != "NONE":
                    raise DiscoveryValidationError("V1 windows require factual trade ports")
            resolved[feature.feature_id] = (binding, evaluator)
        return graph.topological_order(), MappingProxyType(resolved), MappingProxyType(facts)
