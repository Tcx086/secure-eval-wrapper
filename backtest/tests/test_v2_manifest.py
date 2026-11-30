from copy import deepcopy
import json

import pytest

from backtest.discovery.data.v2_manifest import CAPABILITIES, expected_segments, load_manifest, product_for


def test_typed_products_and_required_coverage(tmp_path):
    manifest = load_manifest()
    assert {p["capability"] for p in manifest["products"]} == CAPABILITIES
    bybit = [p for p in manifest["products"] if p["venue"] == "bybit"]
    assert len(bybit) == 4 and all(not p["required"] and p["role"] == "SECONDARY_VALIDATION" for p in bybit)
    assert all(p["required"] for p in manifest["products"] if p["venue"] not in {"bybit", "coinbase"})
    coinbase = [p for p in manifest["products"] if p["venue"] == "coinbase"]
    assert len(coinbase) == 2
    assert all(not p["required"] and p["implementation_status"] == "PASS"
               and p["live_access_status"] == "DEFERRED_EXTERNAL_ACCESS"
               and p["live_qualification_status"] == "NOT_RUN"
               and p["intended_role"] == "L3_GROUND_TRUTH"
               and p["live_qualification_required_before_l3_research"] for p in coinbase)
    assert product_for(manifest, venue="coinbase", product="full", instrument="BTC-USD")["capability"] == "MBO_L3"
    required = sum(p["required"] for p in manifest["products"])
    assert len(expected_segments(manifest, "run", 0, 86_400_000)) == required * 24
    assert not any(s["venue"] in {"bybit", "coinbase"} for s in expected_segments(manifest, "run", 0, 1))
    assert len(expected_segments(manifest, "run", 1, 86_400_001)) == required * 25
    week = expected_segments(manifest, "week", 0, 604_800_000)
    assert len(week) == required * 168
    assert len(expected_segments(manifest, "week", 1, 604_800_001)) == required * 169
    assert all(s["end_ms"] - s["start_ms"] == 3_600_000 for s in week)
    with pytest.raises(ValueError, match="7 days"):
        expected_segments(manifest, "too-long", 0, 604_800_001)
    bad = deepcopy(manifest)
    bad["products"].append(bad["products"][0])
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(bad))
    with pytest.raises(ValueError, match="duplicate"):
        load_manifest(path)
    with pytest.raises(ValueError, match="unknown"):
        product_for(manifest, venue="deribit", product="book", instrument="BTC")


@pytest.mark.parametrize("changes", [dict(required=True), dict(live_qualification_status="PASS"),
                                    dict(live_access_status="OPTIONAL"), dict(implementation_status="NOT_RUN"),
                                    dict(live_qualification_required_before_l3_research=False)])
def test_coinbase_deferral_cannot_be_hidden_or_claim_live_pass(tmp_path, changes):
    manifest = load_manifest()
    product_for(manifest, venue="coinbase", product="full", instrument="BTC-USD").update(changes)
    path = tmp_path/"manifest.json"
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Coinbase"):
        load_manifest(path)
