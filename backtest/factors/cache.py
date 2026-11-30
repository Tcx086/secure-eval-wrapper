"""Bounded ephemeral acceleration; corruption fails closed, absence recomputes."""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json

from backtest.alpha.contracts import _Record, _mapping
from backtest.discovery.identity import canonical_json_bytes
from backtest.discovery.validation import DiscoveryValidationError, require_text, validate_semantic_id
from .contracts import FactorObservation, integer


@dataclass(frozen=True)
class FactorCacheKey(_Record):
    schema_version: int
    version: str
    replay_input_id: str
    factor_graph_id: str
    observation_metadata: dict
    cache_key_id: str = ""
    _id_field = "cache_key_id"
    _prefix = "factor-cache"

    def __post_init__(self):
        require_text(self.replay_input_id, field="replay input identity")
        validate_semantic_id(self.factor_graph_id, prefix="factor-graph", field="factor graph")
        object.__setattr__(self, "observation_metadata", _mapping(self.observation_metadata, "metadata"))
        self._finish()


class FactorCache:
    def __init__(self, max_entries=1000):
        integer(max_entries, "max_entries", 1)
        self.max_entries = max_entries
        self._entries = OrderedDict()
        self.hits = self.misses = 0

    def get(self, key):
        entry = self._entries.get(key.cache_key_id)
        if entry is None:
            self.misses += 1
            return None
        payload, digest = entry
        if hashlib.sha256(payload).hexdigest() != digest:
            raise DiscoveryValidationError("factor cache digest mismatch")
        try:
            record = json.loads(payload)
            if record["key"] != key.to_record():
                raise DiscoveryValidationError("factor cache identity mismatch")
            result = FactorObservation.from_record(record["observation"])
            metadata = result.to_record()
            for field in ("factor_observation_id", "value", "missing_reason"):
                metadata.pop(field)
            if canonical_json_bytes(metadata) != canonical_json_bytes(key.observation_metadata):
                raise DiscoveryValidationError("factor cache provenance mismatch")
            if result.missing_reason not in {"AVAILABLE", "UNDEFINED"}:
                raise DiscoveryValidationError("unexpected cached result")
        except (TypeError, KeyError, ValueError) as exc:
            raise DiscoveryValidationError("invalid factor cache entry") from exc
        self._entries.move_to_end(key.cache_key_id)
        self.hits += 1
        return result

    def put(self, key, observation):
        payload = canonical_json_bytes({"key": key.to_record(), "observation": observation.to_record()})
        self._entries[key.cache_key_id] = (payload, hashlib.sha256(payload).hexdigest())
        # Validate the same boundary on writes; do not count this as a cache hit.
        self.get(key)
        self.hits -= 1
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
