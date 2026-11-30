"""Bounded explicit artifact index. Digests authenticate bytes, not their author's honesty."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Mapping

from backtest.alpha.bridge import _contained_file
from backtest.alpha.contracts import _Record, _mapping
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.validation import validate_sha256, validate_semantic_id
from .contracts import LABELS

MAX_FILE = 64 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024


def read_bytes(root, reference, digest=None):
    path = _contained_file(Path(root), reference)
    require(path.stat().st_size <= MAX_FILE, "artifact member size limit")
    data = path.read_bytes()
    require(len(data) <= MAX_FILE, "artifact member size limit")
    if digest is not None:
        validate_sha256(digest, field="member SHA256")
        require(hashlib.sha256(data).hexdigest() == digest, "artifact SHA256 mismatch: " + reference)
    return data


def json_record(root, reference, digest=None):
    return json.loads(read_bytes(root, reference, digest))


def write_json(path, record):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as handle:
        handle.write(canonical_json_bytes(record) + b"\n")


def hashes(root, names):
    require(len(names) <= 8192, "artifact member count limit")
    result, size = {}, 0
    for name in sorted(set(names)):
        data = read_bytes(root, name)
        size += len(data)
        require(size <= MAX_TOTAL, "artifact total size limit")
        result[name] = hashlib.sha256(data).hexdigest()
    return result


def verify_files(root, files, *, complete=False):
    for _ in _verified_members(root, files, complete=complete):
        pass


def load_verified_files(root, files, *, complete=False):
    """Operation-local bytes, bounded by the same limits as verification alone."""
    return dict(_verified_members(root, files, complete=complete))


def _verified_members(root, files, *, complete):
    require(isinstance(files, Mapping) and len(files) <= 8192, "artifact member count limit")
    size = 0
    for name, digest in sorted(files.items()):
        require(digest is not None, "artifact member SHA256 required")
        data = read_bytes(root, name, digest)
        size += len(data)
        require(size <= MAX_TOTAL, "artifact total size limit")
        yield name, data
    if complete:
        base = Path(root).resolve()
        inventory = set()
        for directory, children, members in os.walk(base, followlinks=False,
                onerror=lambda error: require(False, "artifact inventory unreadable: " + str(error))):
            for name in (*children, *members):
                path = Path(directory) / name
                require(path.resolve() == path.absolute(), "artifact inventory contains a symlink/junction")
            inventory.update((Path(directory) / name).relative_to(base).as_posix() for name in members)
            require(len(inventory) <= 8193, "artifact member count limit")
        require(inventory == set(files) | {"manifest.json"}, "artifact complete inventory mismatch")


def write_evidence_manifest(root, reference, *, family, component_id, scope, claims, payload, members):
    relative = PurePosixPath(reference)
    require(bool(reference) and not any(c in reference for c in ("\\", ":", "\0")) and
        not relative.is_absolute() and ".." not in relative.parts and relative.as_posix() == reference,
        "unsafe evidence output reference")
    base = Path(root).resolve()
    target = (base / reference).resolve()
    require(base in target.parents, "evidence output escapes root")
    body = dict(schema_version=1, family=family, labels=LABELS, component_id=component_id,
        scope=scope.to_record(), claims=sorted(set(claims)), payload=payload, files=hashes(root, members))
    body["artifact_id"] = semantic_id("evidence-artifact", body)
    write_json(target, body)
    return body


@dataclass(frozen=True, kw_only=True)
class EvidenceArtifactIndex(_Record):
    entries: Mapping  # artifact ID -> {root, manifest, sha256, family}; no latest alias
    schema_version: int = 1
    version: str = "1"
    artifact_index_id: str = ""
    _id_field = "artifact_index_id"
    _prefix = "evidence-artifact-index"

    def __post_init__(self):
        require(len(self.entries) <= 4096, "artifact index capacity")
        for aid, row in self.entries.items():
            validate_semantic_id(aid, field="artifact ID")
            require(set(row) == {"root", "manifest", "sha256", "family"}, "artifact index entry schema")
            require(isinstance(row["root"], str) and bool(row["root"]), "explicit root name required")
            validate_sha256(row["sha256"], field="manifest digest")
        object.__setattr__(self, "entries", _mapping(self.entries, "artifact index", empty=True))
        self._finish()

    def open(self, artifact_id, roots):
        require(0 < len(roots) <= 8, "explicit artifact root capacity")
        row = self.entries[artifact_id]
        root = Path(roots[row["root"]]).resolve()
        manifest = json_record(root, row["manifest"], row["sha256"])
        require(set(manifest) == {"schema_version", "family", "labels", "component_id", "scope", "claims", "payload", "files", "artifact_id"}, "evidence manifest schema")
        require(manifest["schema_version"] == 1 and tuple(manifest["labels"]) == LABELS, "unsupported evidence schema/labels")
        require(manifest["artifact_id"] == artifact_id == semantic_id("evidence-artifact", {k: v for k, v in manifest.items() if k != "artifact_id"}), "artifact semantic identity mismatch")
        require(row["family"] == manifest["family"], "artifact family substitution")
        verify_files(root, manifest["files"])
        return root, manifest
