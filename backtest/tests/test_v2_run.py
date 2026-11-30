import json

import pytest

from backtest.discovery.data.v2_run import create_contract, validate_contract, reconcile_run


def test_v2_contract_requires_four_live_sources_and_retains_deferred_l3(tmp_path):
    contract = create_contract("v2-fixture", "a"*40, 1, 3600001)
    validate_contract(contract)
    expected = contract["expected_segments"]
    assert {s["venue"] for s in expected} == {"binance", "okx", "deribit", "hyperliquid"}
    assert len(expected) == 32
    assert {p["capability"] for p in contract["manifest"]["products"]} >= {"MBO_L3"}
    (tmp_path/"v2-run-contract.json").write_text(json.dumps(contract))
    with pytest.raises(FileNotFoundError):
        reconcile_run(tmp_path)
    contract["manifest"]["products"][0]["required"] = False
    with pytest.raises(ValueError, match="identity mismatch"):
        validate_contract(contract)


def test_complete_required_set_reconciles_but_missing_product_and_owner_failure_do_not(tmp_path):
    from backtest.discovery.data import segment_certification as s
    from backtest.tests.test_segment_certification import valid
    contract = create_contract("reconcile-fixture", "a"*40, 1, 2)
    (tmp_path/"v2-run-contract.json").write_text(json.dumps(contract))
    products = {}
    for identity in contract["expected_segments"]:
        product = next(p for p in contract["manifest"]["products"] if all(p[k] == identity[k] for k in ("venue", "product", "instrument")))
        counts = dict(raw=1, normalized=1, persisted=1)
        products[product["id"]] = dict(result="PASS", counts=counts)
        artifacts = []
        for role in ("data", "marker", "coverage"):
            name = f"{s.digest(identity)}.{role}"
            (tmp_path/name).write_text(role)
            artifacts.append(s.artifact(tmp_path, name, role))
        s.freeze(tmp_path, identity, artifacts, barrier_ms=2, counts=counts, coverage_start_ms=1, coverage_end_ms=2)
        s.certify(tmp_path, identity, valid)
    terminal = dict(schema_version="v2-acquisition-terminal-v1", run_id=contract["run_id"], contract_hash=contract["contract_hash"],
                    result="PASS", source_before=contract["commit_sha"], source_after=contract["commit_sha"],
                    pending_spool=0, maintenance_quiescent=True, final_authority="PASS", products=products)
    terminal_path = tmp_path/"v2-acquisition-terminal.json"
    terminal_path.write_text(json.dumps(terminal))
    result = reconcile_run(tmp_path)
    assert result["result"] == "PASS" and len(result["segments"]) == 16
    assert len(result["deferred_products"]) == 2
    assert all(p["venue"] == "coinbase" and p["live_access_status"] == "DEFERRED_EXTERNAL_ACCESS"
               and p["live_qualification_status"] == "NOT_RUN" for p in result["deferred_products"])
    assert result["certificate_hash"] == s.digest({k: v for k, v in result.items() if k != "certificate_hash"})
    assert reconcile_run(tmp_path) == result
    for venue in ("binance", "okx", "deribit", "hyperliquid"):
        missing = next(key for key in products if key.startswith(venue+":"))
        terminal_path.write_text(json.dumps({**terminal, "products": {k:v for k,v in products.items() if k != missing}}))
        with pytest.raises(ValueError, match="missing/incomplete required product"):
            reconcile_run(tmp_path)
    for key, value, expected_error in (("products", {}, "missing/incomplete"), ("pending_spool", 1, "not quiescent"),
                                       ("final_authority", "FAIL", "authority unproven"), ("source_after", "b"*40, "source identity")):
        terminal_path.write_text(json.dumps({**terminal, key: value}))
        with pytest.raises(ValueError, match=expected_error):
            reconcile_run(tmp_path)
    terminal_path.write_text(json.dumps(terminal))
    (tmp_path/"terminal-failure.json").write_text('{"result":"FAIL"}')
    with pytest.raises(ValueError, match="terminal failure"):
        reconcile_run(tmp_path)
