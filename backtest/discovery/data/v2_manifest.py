"""One source/product manifest; capability semantics are intentionally separate."""
import json
from pathlib import Path

from .segment_certification import HOUR_MS, integer, segment_identity

MANIFEST_PATH = Path(__file__).resolve().parents[3] / "runtime/config/microstructure-v2-sources.json"
CAPABILITIES = {"MBP_L2", "TRADE_TAPE", "MBO_L3", "DERIVATIVES_STATE", "LEVERAGE_STATE"}


def load_manifest(path=MANIFEST_PATH):
    manifest = json.loads(Path(path).read_text(encoding="utf8"))
    if manifest.get("schema_version") != "microstructure-v2-source-manifest-v1":
        raise ValueError("unsupported V2 manifest")
    products = manifest["products"]
    keys = []
    for item in products:
        for key in ("id", "source", "venue", "product", "instrument", "schema_version", "source_contract_version", "certification_contract", "role"):
            if not isinstance(item.get(key), str) or not item[key]:
                raise ValueError(f"missing product {key}")
        if item["capability"] not in CAPABILITIES or type(item["required"]) is not bool:
            raise ValueError("invalid capability/status")
        if item["venue"] == "coinbase":
            if (item.get("implementation_status") not in {"PASS", "FAIL"}
                    or item.get("live_access_status") not in {"AVAILABLE", "DEFERRED_EXTERNAL_ACCESS"}
                    or item.get("live_qualification_status") not in {"PASS", "NOT_RUN", "FAIL"}
                    or item.get("required_for_live_v2_current_environment") is not item["required"]
                    or item.get("intended_role") != "L3_GROUND_TRUTH"
                    or item.get("live_qualification_required_before_l3_research") is not True
                    or (item["live_access_status"] == "DEFERRED_EXTERNAL_ACCESS"
                        and (item["required"] or item["live_qualification_status"] != "NOT_RUN"))):
                raise ValueError("invalid Coinbase implementation/access/qualification contract")
        if item["assignment"] != "available_time" or item["semantics"] not in {"event_driven", "periodic", "lifecycle_and_snapshot"}:
            raise ValueError("invalid product time semantics")
        if item["semantics"] == "periodic" and (type(item.get("cadence_ms")) is not int or item["cadence_ms"] <= 0):
            raise ValueError("periodic product needs cadence")
        keys.append(item["id"])
    if not products or len(set(keys)) != len(keys):
        raise ValueError("empty/duplicate products")
    identities = [(p["source"], p["capability"], p["venue"], p["product"], p["instrument"]) for p in products]
    if len(set(identities)) != len(identities):
        raise ValueError("duplicate product identities")
    return manifest


def expected_segments(manifest, run_id, start_ms, end_ms):
    integer(start_ms, "run start")
    integer(end_ms, "run end")
    if not run_id or not 0 < end_ms - start_ms <= 604_800_000:
        raise ValueError("V2 window must be positive and no longer than 7 days")
    return [segment_identity({**p, "run_id": run_id}, hour)
            for p in manifest["products"] if p["required"]
            for hour in range(start_ms // HOUR_MS * HOUR_MS, end_ms, HOUR_MS)]


def product_for(manifest, *, venue, product, instrument):
    matches = [p for p in manifest["products"] if (p["venue"], p["product"], p["instrument"]) == (venue, product, instrument)]
    if len(matches) != 1:
        raise ValueError("unknown/ambiguous source product")
    return matches[0]
