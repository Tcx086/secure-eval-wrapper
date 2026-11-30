import json
import subprocess
import sys

import pytest

from backtest.discovery.data import l2_persistence as p, segment_certification as s
from backtest.discovery.data.v2_pipeline import prepare_hour
from backtest.discovery.data.v2_preparation import turn, checked
from backtest.discovery.data.v2_worker import validate
from backtest.tests.support.l2 import _frame, _spool
from backtest.tests.support.v2_preparation import fixture


def test_independent_scopes_use_existing_seals_without_unrelated_input_or_duplicate_certification(tmp_path):
    from backtest.discovery.data.v2_pipeline import plan_folder, recovery_plans, read
    plan = fixture(tmp_path)
    selected = next(entry for entry in plan["products"] if entry["result"] == "PASS")
    scoped = {**plan, "products": [selected], "plan_scope": s.digest([s.digest(selected["identity"])])}
    result = complete(tmp_path, scoped)
    assert len(result["jobs"]) == 1 and not result["failures"]
    assert complete(tmp_path, scoped)["checkpoint_hash"] == result["checkpoint_hash"]
    from backtest.discovery.data.compaction_work import preparation_cutoff
    assert preparation_cutoff(tmp_path / plan["l2_dataset"])["pending"] == ["1970-01-01T00"]
    cert = s.certify(tmp_path, selected["identity"], lambda frozen, prior: validate(tmp_path, frozen, prior))
    assert cert["verdict"] == "PASS"
    s.verify_certificate(tmp_path, cert)
    folder = plan_folder(scoped)
    assert (tmp_path / folder / "convergence.json").exists()
    from backtest.discovery.data.v2_pipeline import publish
    publish(tmp_path, f"{folder}/plan.json", scoped)
    # The fixture's legacy plan is not an authority for this independent run.
    (tmp_path / "hours/0/plan.json").unlink()
    recovered = recovery_plans(tmp_path, read(tmp_path, "v2-run-contract.json"), 0)
    assert len(recovered) == 2
    assert all(e["result"] == "FAIL" for e in recovered[1]["products"])
    assert len(recovery_plans(tmp_path, read(tmp_path, "v2-run-contract.json"), 0)) == 2
    assert len(list((tmp_path / "certification").glob("*/certificate.json"))) == 1
    changed = {**scoped, "products": [*scoped["products"], plan["products"][0]]}
    with pytest.raises(ValueError, match="scope|set mismatch|input disagreement"):
        complete(tmp_path, changed)


def complete(root, plan):
    for _ in range(128):
        result = turn(root, plan)
        if result["state"] == "COMPLETED":
            return result
    raise AssertionError("preparation did not terminate")


def close_frontier(root, plan):
    for _ in range(5):
        result = turn(root, plan)
        if result["state"] == "COMPACTION":
            return result
        assert result["state"] == "FRONTIER" and result["jobs"] == []
    raise AssertionError("frontier did not converge")


def test_finite_frontier_identity_turns_resume_and_factual_equivalence(tmp_path):
    before, after = tmp_path/"before", tmp_path/"after"
    baseline_plan, plan = fixture(before), fixture(after)
    baseline = prepare_hour(before, baseline_plan)
    first = close_frontier(after, plan)
    assert first["state"] == "COMPACTION" and first["turn"] == 0
    first = turn(after, plan)
    assert first["state"] == "FREEZE" and first["turn"] == 1
    assert first["jobs"] == []
    # New landing is deliberately from this same closed hour. It must not expand
    # the frozen workset or retire its files through ordinary maintenance.
    future = p.write_spool(_spool(after/"late.json", [_frame("99", available_time=20)]), after/plan["l2_dataset"])
    for _ in range(3):
        p.compact_dataset(after/plan["l2_dataset"], force=True)
    result = complete(after, plan)
    assert result["turn"] == 17 and len(result["jobs"]) == 1 and len(result["failures"]) == 15
    assert complete(after, plan)["checkpoint_hash"] == result["checkpoint_hash"]
    assert p._sha256_file(after/plan["l2_dataset"]/future["files"][0]["relative_path"]) == future["files"][0]["sha256"]
    original_job, new_job = baseline["jobs"][0], result["jobs"][0]
    old = s.certify(before, original_job["identity"], lambda frozen, prior: validate(before, frozen, prior))
    new = s.certify(after, new_job["identity"], lambda frozen, prior: validate(after, frozen, prior))
    assert old == new  # Includes identities, counts, causal frontiers, hashes and predecessor semantics.
    assert new["verdict"] == "PASS"
    assert not (after/"v2-run-certificate.json").exists()  # Partial products never imply run PASS.


@pytest.mark.parametrize("point", ["compaction_after_commit_before_retirement", "preparation_before_checkpoint"])
def test_interrupted_turn_never_acknowledges_uncommitted_work_and_recovers(tmp_path, point):
    plan = fixture(tmp_path)
    close_frontier(tmp_path, plan)
    def crash(stage):
        if stage == point:
            raise RuntimeError("CRASH")
    with pytest.raises(RuntimeError, match="CRASH"):
        turn(tmp_path, plan, fault_hook=crash)
    assert checked(tmp_path, "hours/0/preparation-checkpoint.json")["turn"] == 0
    assert not list(tmp_path.glob("certification/*/seal.json"))
    result = complete(tmp_path, plan)
    assert result["state"] == "COMPLETED" and len(result["jobs"]) == 1


def test_checkpoint_and_frontier_corruption_fail_closed(tmp_path):
    plan = fixture(tmp_path)
    close_frontier(tmp_path, plan)
    target = tmp_path/"hours/0/preparation-checkpoint.json"
    original = target.read_text()
    value = json.loads(original); value["phase"] = "COMPLETED"
    target.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="checkpoint hash"):
        turn(tmp_path, plan)
    target.write_text(original)
    frontier = tmp_path/"hours/0/frontier.json"
    value = json.loads(frontier.read_text()); value["products"] = {}
    frontier.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="checkpoint hash"):
        turn(tmp_path, plan)


def test_closed_protection_corruption_cannot_enable_source_retirement(tmp_path):
    plan = fixture(tmp_path)
    turn(tmp_path, plan)
    target = tmp_path/plan["l2_dataset"]/"compaction/closed-preparation.json"
    value = json.loads(target.read_text()); value["through_hour"] = "1970-01-01T01"
    target.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="closed preparation protection"):
        p.compact_dataset(tmp_path/plan["l2_dataset"], force=True)


@pytest.mark.parametrize("point", ["between_turns", "frontier_after_seal_before_publication", "compaction_after_publish", "compaction_after_commit_before_retirement"])
def test_abrupt_process_death_resumes_only_verified_progress(tmp_path, point):
    plan = fixture(tmp_path)
    if point not in {"between_turns", "frontier_after_seal_before_publication"}:
        close_frontier(tmp_path, plan)
    code = '''import json,os,sys
from pathlib import Path
from backtest.discovery.data.v2_preparation import turn
root=Path(sys.argv[1]);point=sys.argv[2]
def die(stage):
    if stage==point:os._exit(97)
plan=json.loads((root/'hours/0/plan.json').read_text())
result=turn(root,plan,fault_hook=die)
while point=='between_turns' and result['state']=='FRONTIER':result=turn(root,plan)
os._exit(97)
'''
    result = subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path), point], timeout=30)
    assert result.returncode == 97
    if point == "frontier_after_seal_before_publication":
        assert (tmp_path/"frontier-index/state.sqlite").exists()
        assert not (tmp_path/"hours/0/frontier.json").exists()
        assert not (tmp_path/"hours/0/preparation-checkpoint.json").exists()
    else:
        assert checked(tmp_path, "hours/0/preparation-checkpoint.json")["turn"] == 0
    assert not list(tmp_path.glob("certification/*/seal.json"))
    result = complete(tmp_path, plan)
    assert len(result["jobs"]) == 1 and len(result["failures"]) == 15


def test_unrelated_history_and_future_do_not_expand_scoped_metadata_work(tmp_path, monkeypatch):
    plan = fixture(tmp_path)
    close_frontier(tmp_path, plan)
    unrelated = set()
    for n in range(12):
        output = p.write_spool(_spool(tmp_path/f"future-{n}.json", [_frame(str(n+100), available_time=s.HOUR_MS+n+1)]), tmp_path/plan["l2_dataset"])
        unrelated.update(item["relative_path"] for item in output["files"])
    original = p._source_metadata
    visited = []
    def metadata(file, dataset):
        relative = file.relative_to(tmp_path/plan["l2_dataset"]).as_posix()
        assert relative not in unrelated
        visited.append(relative)
        return original(file, dataset)
    monkeypatch.setattr(p, "_source_metadata", metadata)
    result = turn(tmp_path, plan)
    assert result["state"] == "FREEZE"
    assert len(visited) <= 2
    assert result["maintenance"]["source_parts"] == 2


def test_receipt_with_previously_compacted_older_hour_checkpoint_is_time_scoped(tmp_path):
    plan = fixture(tmp_path, start=s.HOUR_MS, old_checkpoint=True)
    p.compact_dataset(tmp_path/plan["l2_dataset"], force=True, through_hour="1970-01-01T00")
    close_frontier(tmp_path, plan)
    frontier = checked(tmp_path, f"hours/{s.HOUR_MS}/frontier.json")
    assert len(frontier["sources"]) == 2
    assert all(item["descriptor"]["dataset"] == "frames" for item in frontier["sources"].values())
    assert len(complete(tmp_path, plan)["jobs"]) == 1


def test_sealed_frontier_and_closed_producer_receipt_cannot_change(tmp_path):
    plan = fixture(tmp_path)
    assert turn(tmp_path, plan)["state"] == "COMPACTION"
    part = tmp_path/"hours/0/frontier.json"
    original = part.read_bytes(); part.write_bytes(original.replace(b'"plan_hash":', b'"changed_plan_hash":'))
    with pytest.raises(ValueError, match="checkpoint hash"):
        turn(tmp_path, plan)
    part.write_bytes(original)
    producer = tmp_path/"producer.json"
    value = json.loads(producer.read_text()); value["published_ms"] += 1
    producer.write_text(json.dumps(value))
    result = complete(tmp_path, plan)
    assert result["jobs"] == []
    assert any("closed producer receipt changed" in failure["reason"] for failure in result["failures"])


def test_selected_compaction_source_changed_after_frontier_fails_closed(tmp_path):
    plan = fixture(tmp_path)
    close_frontier(tmp_path, plan)
    frontier = checked(tmp_path, "hours/0/frontier.json")
    source = tmp_path/plan["l2_dataset"]/next(iter(frontier["sources"]))
    source.write_bytes(source.read_bytes()+b"changed")
    with pytest.raises(ValueError):
        turn(tmp_path, plan)
    assert checked(tmp_path, "hours/0/preparation-checkpoint.json")["turn"] == 0
    assert not list(tmp_path.glob("certification/*/seal.json"))
