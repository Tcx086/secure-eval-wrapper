"""Shared artifact security and public API compatibility checks."""
import importlib
import os
from types import SimpleNamespace

import pytest

from backtest.alpha.evidence.storage import hashes, read_bytes, verify_files, write_evidence_manifest, write_json
from backtest.discovery.validation import DiscoveryValidationError


@pytest.mark.parametrize("reference", ["../escape.json", "/escape.json", "C" + ":/escape.json", "C:escape.json",
    "..\\escape.json", "a\\b.json", "a//b.json", "./a.json", "a/../b.json", "a\0.json"])
def test_evidence_output_reference_containment(tmp_path, reference):
    with pytest.raises(DiscoveryValidationError, match="unsafe"):
        write_evidence_manifest(tmp_path, reference, family="TEST", component_id="test", scope=None, claims=(), payload={}, members=[])
    assert not list(tmp_path.iterdir())


def test_complete_inventory_and_no_overwrite(tmp_path):
    write_json(tmp_path/"member.json", {"value": 1})
    files = hashes(tmp_path, ["member.json"])
    write_json(tmp_path/"manifest.json", {"files": files})
    verify_files(tmp_path, files, complete=True)
    with pytest.raises(FileExistsError): write_json(tmp_path/"member.json", {})
    write_json(tmp_path/"hidden.json", {})
    # An evidence index can anchor a subset; a finished bundle must be exact.
    verify_files(tmp_path, files)
    with pytest.raises(DiscoveryValidationError, match="complete inventory"):
        verify_files(tmp_path, files, complete=True)


def test_directory_link_cannot_escape_artifact_root(tmp_path):
    root, outside = tmp_path/"bundle", tmp_path/"outside"
    root.mkdir(); outside.mkdir()
    write_json(outside/"member.json", {})
    link = root/"linked"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        with pytest.raises(DiscoveryValidationError, match="escaping"):
            read_bytes(root, "linked/member.json")
        with pytest.raises(DiscoveryValidationError, match="escapes"):
            write_evidence_manifest(root,"linked/new.json",family="TEST",component_id="test",scope=SimpleNamespace(to_record=lambda:{}),claims=(),payload={},members=[])
        write_json(root/"manifest.json", {})
        with pytest.raises(DiscoveryValidationError, match="symlink/junction"):
            verify_files(root, {}, complete=True)
        assert not (outside/"new.json").exists()
    finally:
        link.rmdir() if os.name == "nt" else link.unlink()


def test_public_exports_unique_and_preserve_original_authorities():
    import backtest.api as api
    from backtest.alpha.contracts import CandidateRecord
    from backtest.discovery.trial_ledger import TrialLedger
    from backtest.engine.runner import BacktestEngine
    assert api.CandidateRecord is CandidateRecord
    assert api.TrialLedger is TrialLedger
    assert api.BacktestEngine is BacktestEngine
    packages = ["backtest.api", "backtest.alpha", "backtest.factors", "backtest.replay"]
    packages += ["backtest.alpha."+p for p in ("search","evidence","expression","diagnostics","combination","economics","portfolio_research","shadow")]
    for name in packages:
        module = importlib.import_module(name)
        assert len(module.__all__) == len(set(module.__all__))
        assert all(not key.startswith("_") and hasattr(module,key) for key in module.__all__)
