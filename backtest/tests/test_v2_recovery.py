import json
import os
from pathlib import Path
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from backtest.discovery.data import l2_persistence as p, segment_certification as s
from backtest.discovery.data.v2_pipeline import publish, prepare_hour, recover
from backtest.discovery.data.v2_run import create_contract
from backtest.discovery.data.v2_worker import validate
from backtest.tests.test_l2_persistence import _frame, _spool


def hours(root, delay_next=False):
    contract = create_contract("recovery", "7"*40, 0, 2*s.HOUR_MS)
    publish(root, "v2-run-contract.json", contract)
    dataset = "l2-data/recovery/parquet"
    # N+1 is persisted before N has a certificate; one physical file spans both.
    records=[_frame("1", event="snapshot", available_time=1)]
    if not delay_next:
        records.append(_frame("2", available_time=s.HOUR_MS+1, prev_seq_id="10", seq_id="11"))
    p.write_spool(_spool(root/"input.json", records), root/dataset)
    plans=[]
    for hour in (0,s.HOUR_MS):
        receipt=f"producer-{hour}.json"
        publish(root,receipt,dict(schema_version="v2-producer-barrier-v1", producer="okx:MBP_L2", run_id="recovery",
                                 through_ms=hour+s.HOUR_MS,published_ms=hour+s.HOUR_MS,result="PASS",durable_barrier="PASS"))
        products=[]
        for identity in contract["expected_segments"]:
            if identity["start_ms"] != hour: continue
            good=identity["venue"]=="okx" and identity["capability"]=="MBP_L2" and identity["instrument"]=="BTC-USDT-SWAP"
            products.append(dict(identity=identity,result="PASS" if good else "FAIL",reason="required source missing",
                                 counts=dict.fromkeys(("raw","normalized","persisted"),1 if good else 0),
                                 producer_receipt=receipt,artifacts=[]))
        plan=dict(contract_hash=contract["contract_hash"],hour_start=hour,products=products,l2_dataset=dataset)
        publish(root,f"hours/{hour}/plan.json",plan)
        plans.append(plan)
    return plans


def certify(root, job):
    previous = None if job["previous_identity"] is None else json.loads((root/"certification"/s.digest(job["previous_identity"])/"certificate.json").read_text())
    return s.certify(root,job["identity"],lambda frozen,prior:validate(root,frozen,prior),previous=previous)


@pytest.mark.parametrize("fault", ["certificate-publication", "disk-pressure", "checkpoint"])
def test_publication_and_checkpoint_failures_keep_single_recoverable_authority(tmp_path, monkeypatch, fault):
    import errno
    plans = hours(tmp_path)
    job = prepare_hour(tmp_path, plans[0])["jobs"][0]
    folder = tmp_path/"certification"/s.digest(job["identity"])
    original = s._publish
    if fault == "checkpoint":
        # A corrupt predecessor cannot silently initialize Hour N+1.
        first = certify(tmp_path,job)
        next_job = prepare_hour(tmp_path,plans[1])["jobs"][0]
        first["evidence"]["end_state"]["frontier"] = "unproven"
        (folder/"certificate.json").write_text(json.dumps(first))
        with pytest.raises(ValueError,match="certificate hash"):
            certify(tmp_path,next_job)
        assert not (tmp_path/"certification"/s.digest(next_job["identity"])/"seal.json").exists()
        return
    def failure(target,value):
        if target.name == "certificate.json":
            raise OSError(errno.ENOSPC if fault == "disk-pressure" else errno.EACCES, fault)
        return original(target,value)
    with monkeypatch.context() as context:
        context.setattr(s,"_publish",failure)
        with pytest.raises(OSError,match=fault):
            certify(tmp_path,job)
    assert not (folder/"certificate.json").exists() and not (folder/"seal.json").exists()
    assert (folder/"freeze.json").exists()
    assert certify(tmp_path,job) == certify(tmp_path,job)
    assert len(list(folder.glob("certificate.json"))) == 1


@pytest.mark.parametrize("crash", ["before_receipt", "after_receipt", "certificate_temp", "certificate_before_seal", "certificate_before_queue_ack"])
def test_restart_preserves_every_required_hour_and_single_authority(tmp_path,monkeypatch,crash):
    plans=hours(tmp_path)
    if crash=="before_receipt":
        (tmp_path/"hours/0/plan.json").unlink()
    elif crash!="after_receipt":
        job=prepare_hour(tmp_path,plans[0])["jobs"][0]
        folder=tmp_path/"certification"/s.digest(job["identity"])
        if crash=="certificate_temp":
            (folder/".certificate.dead.tmp").write_text("partial")
        elif crash=="certificate_before_seal":
            original=s._publish
            def death(target,value):
                if target.name=="seal.json": raise RuntimeError("crash before seal")
                original(target,value)
            with monkeypatch.context() as context:
                context.setattr(s,"_publish",death)
                with pytest.raises(RuntimeError):certify(tmp_path,job)
        else:
            certify(tmp_path,job)
    work=recover(tmp_path)
    for job in work["jobs"]:
        if crash=="before_receipt" and job["previous_identity"] is not None:
            with pytest.raises(FileNotFoundError):certify(tmp_path,job)
        else:
            assert certify(tmp_path,job)["verdict"]=="PASS"
    again=recover(tmp_path)
    assert len(list(tmp_path.glob("hours/*/plan.json")))==2
    assert len(work["failures"]) == 30 + (crash == "before_receipt")
    if crash!="before_receipt":
        assert not again["jobs"]
        assert len(list(tmp_path.glob("certification/*/seal.json")))==2


def test_future_hour_and_duplicate_workers_converge(tmp_path):
    plans=hours(tmp_path)
    future=prepare_hour(tmp_path,plans[1])["jobs"][0]
    with pytest.raises(FileNotFoundError):certify(tmp_path,future)
    first=prepare_hour(tmp_path,plans[0])["jobs"][0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:certify(tmp_path,first),range(2)))
    assert results[0]==results[1]
    assert certify(tmp_path,future)["verdict"]=="PASS"
    assert len(list(tmp_path.glob("certification/*/seal.json")))==2


def test_closed_hour_drain_leaves_future_landing_eligible_and_checkpoint_can_arrive_late(tmp_path):
    from backtest.tests.test_l2_persistence import _checkpoint
    from backtest.discovery.data.v2_pipeline import drain_hour
    dataset="l2-data/recovery/parquet"
    root=tmp_path/dataset
    first=_frame("1",event="snapshot",available_time=1000)
    p.write_spool(_spool(tmp_path/"one.json",[first]),root)
    p.write_spool(_spool(tmp_path/"two.json",[_frame("2",available_time=1001,prev_seq_id="10",seq_id="11")]),root)
    future=p.write_spool(_spool(tmp_path/"three.json",[_frame("3",available_time=s.HOUR_MS+1,prev_seq_id="11",seq_id="12")],[_checkpoint()]),root)
    hashes={f["relative_path"]:p._sha256_file(root/f["relative_path"]) for f in future["files"]}
    result=drain_hour(tmp_path,dataset,s.HOUR_MS)
    assert result["maintenance_quiescent"] and result["compactions"]==1
    assert all(p._sha256_file(root/name)==value for name,value in hashes.items())
    # The delayed native checkpoint is derived acceleration. It cannot replace
    # the preceding certificate's exact book/frontier or move factual hour assignment.
    assert all(f["row_count"]==1 for f in future["files"])


def test_empty_required_state_hour_cannot_seal(tmp_path):
    plans=hours(tmp_path)
    identity=next(e["identity"] for e in plans[0]["products"] if e["identity"]["capability"]=="LEVERAGE_STATE")
    plan=plans[0]
    for entry in plan["products"]:
        if entry["identity"]==identity:
            entry.update(result="PASS",counts=dict(raw=0,normalized=0,persisted=0),producer_receipt="empty-state.json")
    publish(tmp_path,"empty-state.json",dict(schema_version="v2-producer-barrier-v1",producer="hyperliquid",run_id="recovery",
                                            through_ms=s.HOUR_MS,published_ms=s.HOUR_MS,result="PASS",durable_barrier="PASS"))
    result=prepare_hour(tmp_path,plan)
    job=next(j for j in result["jobs"] if j["identity"]==identity)
    with pytest.raises(ValueError,match="missing periodic"):
        certify(tmp_path,job)
    assert not (tmp_path/"certification"/s.digest(identity)/"seal.json").exists()


def test_delayed_native_checkpoint_does_not_change_the_sealed_boundary(tmp_path):
    from backtest.tests.test_l2_persistence import _checkpoint
    plans=hours(tmp_path,delay_next=True)
    first=certify(tmp_path,prepare_hour(tmp_path,plans[0])["jobs"][0])
    source=_frame("1",event="snapshot",available_time=1)
    checkpoint={**_checkpoint(),"source_frame_id":source["source_frame_id"],"source_fact_content_hash":source["fact_content_hash"],
                "checkpoint_time":1,"latest_available_time":1,"latest_received_time":0}
    p.write_spool(_spool(tmp_path/"late-checkpoint.json",[_frame("2",available_time=s.HOUR_MS+1,prev_seq_id="10",seq_id="11")],
                        [checkpoint],created_at=s.HOUR_MS+2),tmp_path/"l2-data/recovery/parquet")
    second=certify(tmp_path,prepare_hour(tmp_path,plans[1])["jobs"][0])
    assert second["evidence"]["start_checkpoint"]==first["evidence"]["end_checkpoint"]
    assert second["evidence"]["sequence_end"]=="2"
    s.verify_certificate(tmp_path,first)


@pytest.mark.parametrize("boundary", ["temp", "certificate"])
def test_real_process_exit_between_atomic_publications_recovers(tmp_path, boundary):
    plans=hours(tmp_path)
    job=prepare_hour(tmp_path,plans[0])["jobs"][0]
    job_path=tmp_path/"job.json"
    job_path.write_text(json.dumps(job))
    script = """
import json,os,sys
from pathlib import Path
from backtest.discovery.data import segment_certification as s
from backtest.discovery.data.v2_worker import validate
job=json.loads(Path(sys.argv[1]).read_text()); root=Path(job['root'])
original=s._publish
def interrupted(target,value):
    if target.name=='certificate.json':
        if sys.argv[2]=='temp':
            with target.with_suffix('.dead.tmp').open('w') as f:
                f.write('{partial'); f.flush(); os.fsync(f.fileno())
        else: original(target,value)
        if os.name=='nt':
            # CRT exit unloads Arrow/DuckDB DLLs and can crash in detach. Kill
            # without cleanup to inject the intended abrupt process loss.
            import ctypes
            if not ctypes.windll.kernel32.TerminateProcess(ctypes.c_void_p(-1),23):
                raise ctypes.WinError()
        os._exit(23)
    original(target,value)
s._publish=interrupted
s.certify(root,job['identity'],lambda frozen,prior:validate(root,frozen,prior))
"""
    process=subprocess.run([sys.executable,"-B","-c",script,str(job_path),boundary],
                           cwd=Path(__file__).resolve().parents[2],env=os.environ.copy(),capture_output=True,timeout=30)
    assert process.returncode==23,process.stderr.decode()
    assert not list(tmp_path.glob("certification/*/seal.json"))
    for pending in recover(tmp_path)["jobs"]:
        assert certify(tmp_path,pending)["verdict"]=="PASS"
    assert not recover(tmp_path)["jobs"]


def test_offline_equivalence_checks_input_identity_and_path_scope(tmp_path,monkeypatch):
    import runpy
    verify = runpy.run_path(str(Path(__file__).resolve().parents[2]/"runtime/scripts/validate-v2-equivalence.py"))["verify_inputs"]
    (tmp_path/"fact").write_bytes(b"a")
    (tmp_path/"marker").write_bytes(b"m")
    ref=dict(path="fact",sha256=p._sha256_file(tmp_path/"fact"),marker="marker",marker_hash=p._sha256_file(tmp_path/"marker"))
    verify(tmp_path,dict(artifacts=[ref]))
    monkeypatch.chdir(tmp_path)
    verify(Path("."),dict(artifacts=[ref]))
    (tmp_path/"fact").write_bytes(b"b")
    with pytest.raises(ValueError,match="changed during equivalence"):
        verify(tmp_path,dict(artifacts=[ref]))
    with pytest.raises(ValueError):
        verify(tmp_path,dict(artifacts=[{**ref,"path":"../outside"}]))
