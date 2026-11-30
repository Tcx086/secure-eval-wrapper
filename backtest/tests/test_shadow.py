"""M13 negative authority, causality, maturity and restart checks."""
import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from backtest.alpha.evidence.storage import json_record
from backtest.alpha.portfolio_research.example_sources import planner_at
from backtest.alpha.shadow import *
from backtest.alpha.shadow.example import prepare, execute
from backtest.alpha.shadow.source import source_document, generated, verify_source
from backtest.alpha.shadow.pipeline import Pipeline, available, retime_portfolio
from backtest.alpha.shadow.evaluation import drift, evaluate
from backtest.alpha.shadow.artifacts import _documents, _published
from backtest.alpha.shadow.governance import entries, registration
from backtest.discovery.identity import canonical_json_bytes, canonical_sha256, semantic_id
from backtest.discovery.validation import DiscoveryValidationError
from backtest.replay.example import at, observation


@pytest.fixture(scope="module")
def campaign(tmp_path_factory):
    context=prepare(tmp_path_factory.mktemp("sh")/"c")
    context["summary"]=execute(context)
    return context


def first(c):
    s=c["specs"][0]
    return s,c["paths"][s.shadow_session_id]


def test_replay_receipts_reused_only_within_independent_verification(campaign, monkeypatch):
    from backtest.alpha.shadow import artifacts, authority
    spec, root = first(campaign)
    original = authority.expression_admission
    admitted = []
    def count(descriptor):
        result = original(descriptor)
        admitted.append(result)
        return result
    monkeypatch.setattr(artifacts, 'expression_admission', count)
    count_per_operation = len(spec.freeze.upstream['binding']['expressions'])
    first_manifest = verify_shadow_bundle(root, planner=campaign['planner'], authority_root=campaign['root']/'upstream')
    assert len(admitted) == count_per_operation
    second_manifest = verify_shadow_bundle(root, planner=campaign['planner'], authority_root=campaign['root']/'upstream')
    assert first_manifest == second_manifest and len(admitted) == 2*count_per_operation
    assert all(a is not b for a,b in zip(admitted[:count_per_operation], admitted[count_per_operation:]))


def test_reused_receipt_keeps_fresh_runtime_and_rejects_substitution(campaign):
    from backtest.alpha.shadow.authority import expression_admission, expression_runtime
    spec, _ = first(campaign)
    descriptor = next(iter(spec.freeze.upstream['binding']['expressions'].values()))
    admitted = expression_admission(descriptor)
    root = campaign['root']/'upstream'
    left = expression_runtime(descriptor, root, admitted=admitted)
    right = expression_runtime(descriptor, root, admitted=admitted)
    assert left.model is not right.model and left.signal is not right.signal
    left.pending_predictions.append('local')
    assert right.pending_predictions == []
    changed = json.loads(canonical_json_bytes(descriptor))
    changed['spec']['alpha_expression_id'] = 'alpha-expression:'+'0'*64
    with pytest.raises(DiscoveryValidationError, match='substitution'):
        expression_runtime(changed, root, admitted=admitted)


def clone(c,tmp_path):
    spec,directory=first(c)
    shutil.copytree(directory,tmp_path/"session")
    for name in ("governance","trials"): shutil.copytree(c["root"]/name,tmp_path/name)
    shutil.copyfile(c["root"]/"inspections.jsonl",tmp_path/"inspections.jsonl")
    return spec,tmp_path/"session",planner_at(tmp_path)


def test_completed_failed_and_synthetic_pass_are_not_live(campaign):
    results={r["name"]:r for r in campaign["summary"]["results"]}
    assert results["technical-pass"]["status"]=="SHADOW_PASSED"
    assert results["predictive-failure"]["status"]=="SHADOW_FAILED"
    assert all(r["provenance"]=="SYNTHETIC_PROSPECTIVE_NON_EVIDENTIARY" and not r["live_ready"] and not r["formal_prospective_claim"] for r in results.values())
    assert all(t.status.value=="COMPLETED" for t in campaign["planner"].trials.records())
    assert len(entries(campaign["planner"],"INVENTORY"))==1
    assert len(entries(campaign["planner"],"REGISTER"))==3


@pytest.mark.parametrize("field,value",[("freeze_information_cutoff",at(240000)),("shadow_start_time",at(230000))])
def test_freeze_before_future_data(campaign,field,value):
    spec,_=first(campaign)
    with pytest.raises(DiscoveryValidationError): replace(spec.freeze,**{field:value},shadow_freeze_id="")


def test_historical_masquerade(campaign):
    spec,_=first(campaign)
    with pytest.raises(DiscoveryValidationError,match="masquerade"):
        replace(spec.freeze.source,family="REPLAY_FILES",shadow_source_id="")
    with pytest.raises(DiscoveryValidationError):
        source_document(spec,at(240000),at(241000),None,events=[observation(229000)])


@pytest.mark.parametrize("field,value",[("scenario","DECLINING"),("publication_identity","different-capture"),("cadence_us",2000000)])
def test_source_identity_is_frozen(campaign,field,value):
    spec,_=first(campaign)
    changed=replace(spec.freeze.source,**{field:value},shadow_source_id="")
    assert changed.shadow_source_id!=spec.freeze.source.shadow_source_id
    altered=replace(spec,freeze=replace(spec.freeze,source=changed,shadow_freeze_id=""),shadow_session_id="")
    assert altered.shadow_session_id!=spec.shadow_session_id
    doc=source_document(spec,at(240000),at(242000),None)
    with pytest.raises(DiscoveryValidationError): verify_source(altered,doc,None,at(240000))


@pytest.mark.parametrize("field,value",[("minimum_directional_accuracy",.9),("maximum_missing_fraction",.1),("maximum_mean_squared_error_bps",0.),("minimum_duration_us",8000000)])
def test_policy_change_requires_new_freeze(campaign,field,value):
    spec,_=first(campaign)
    policy=replace(spec.freeze.evaluation,**{field:value},shadow_evaluation_policy_id="")
    changed=replace(spec.freeze,evaluation=policy,shadow_freeze_id="")
    assert changed.shadow_freeze_id!=spec.freeze.shadow_freeze_id


def test_early_pass_and_pending_maturity(campaign):
    _,root=first(campaign)
    first_batch=json_record(root,"batches/000/evaluation.json")
    assert first_batch["verdict"]["payload"]["status"]=="INSUFFICIENT_MATURITY"
    assert first_batch["maturity"]["PENDING_MATURITY"]>0
    cp=json_record(root,"batches/000/checkpoint.json")["payload"]
    assert cp["outcome_maturity_watermark"]<cp["factual_processed_watermark"]
    assert cp["expression_watermark"]<cp["factual_processed_watermark"]
    final=json_record(root,"evaluation/final.json")
    assert final["maturity"]["MATURE"]>0 and final["maturity"]["PENDING_MATURITY"]>0


def test_gaps_degradation_stress_and_drift_retained(campaign):
    spec=campaign["specs"][2]; root=campaign["paths"][spec.shadow_session_id]
    assert json_record(root,"audit/gaps.json")
    assert json_record(root,"batches/002/quality.json")["degraded_event_ids"]
    final=json_record(root,"evaluation/final.json")
    assert final["regimes"]["STRESS"]["publications"]>0
    assert any(r["status"]=="FAIL" for r in final["drift"]["payload"]["metrics"].values())
    assert not final["drift"]["payload"]["automatic_retraining"]
    assert final["performance"]["round_trip_cost_completeness"]=="INCOMPLETE" and final["performance"]["net_sharpe"] is None
    intents=[r for n in range(4) for r in json_record(root,f"batches/{n:03d}/intents.json")]
    assert len(intents)==len(spec.evaluation_times)
    rejected=[r for n in range(4) for r in json_record(root,f"batches/{n:03d}/desired_exposure.json")]
    assert any("STALE_RISK" in r["payload"]["rejection_reasons"] for r in rejected)


def test_hidden_gap_and_watermark_regression(campaign):
    spec,_=first(campaign)
    replay=replace(spec,freeze=replace(spec.freeze,source=replace(spec.freeze.source,family="REPLAY_FILES",provenance="PSEUDO_SHADOW_REPLAY",shadow_source_id=""),shadow_freeze_id=""),shadow_session_id="")
    events,coverage=generated(spec,at(240000),at(242000))
    with pytest.raises(DiscoveryValidationError,match="gap"):
        source_document(replay,at(240000),at(242000),None,events=events,coverage=coverage[:1])
    with pytest.raises(DiscoveryValidationError): source_document(spec,at(242000),at(241000),None)


@pytest.mark.parametrize("member",["registration.json","batches/000/predictions.json","batches/000/outcomes.json","batches/001/evaluation.json","decision/shadow-verdict.json"])
def test_artifact_tampering(campaign,tmp_path,member):
    _,root,planner=clone(campaign,tmp_path)
    with (root/member).open("ab") as f: f.write(b" ")
    with pytest.raises(DiscoveryValidationError): verify_shadow_bundle(root,planner=planner,authority_root=campaign["root"]/"upstream")


@pytest.mark.parametrize("action",["remove","reorder"])
def test_batch_chain_cannot_hide_bad_intervals(campaign,tmp_path,action):
    _,root,planner=clone(campaign,tmp_path)
    p=root/"batches/001/manifest.json"
    if action=="remove": p.unlink()
    else: p.write_bytes((root/"batches/000/manifest.json").read_bytes())
    with pytest.raises((DiscoveryValidationError,FileNotFoundError)): verify_shadow_bundle(root,planner=planner,authority_root=campaign["root"]/"upstream")


def test_m3_m13_golden_chain_permutation_restart_prefix_and_lineage(campaign):
    spec=campaign["specs"][2]
    root=campaign["paths"][spec.shadow_session_id]
    events,_=generated(spec,at(240000),at(244000))
    forward,outcomes=Pipeline(spec,campaign["root"]/"upstream",events,at(244000)).run()
    backward,other=Pipeline(spec,campaign["root"]/"upstream",sorted(reversed(events),key=lambda e:e.available_time),at(244000)).run()
    assert forward==backward and outcomes==other
    published=_published(root,campaign["planner"],spec)[:2]
    for key,rows in forward.items(): assert rows==[r for _,d in published for r in d[key+".json"]]
    assert json_record(root,"audit/restarts.json")
    future,_=generated(spec,at(244000),at(246000))
    perturbed=[replace(e,fact=replace(e.fact,payload=replace(e.fact.payload,price=e.fact.payload.price*1.5),observation_id="")) if e.kind=="TRADE" else e for e in future]
    expanded,_=Pipeline(spec,campaign["root"]/"upstream",events+perturbed,at(246000)).run()
    for key,rows in forward.items(): assert rows==[r for r in expanded[key] if available(r)<at(244000)]
    facts={e.factual_id for e in events}
    indices={key:{r[field]:r for r in forward[key]} for key,field in (
        ("factors","factor_observation_id"),("predictions","prediction_observation_id"),
        ("raw_alpha","raw_alpha_observation_id"),("signals","signal_observation_id"),
        ("combined_alpha","combined_alpha_observation_id"),("economics","observation_id"),
        ("capacity","observation_id"),("costs","observation_id"),("desired_exposure","observation_id"),("intents","observation_id"))}
    assert all(indices.values()) and forward["states"]
    def follows(row, ids, layer):
        for oid in ids:
            if oid is not None:
                assert oid in indices[layer]
                assert available(indices[layer][oid]) <= available(row)
    for row in forward["factors"]:
        assert set(row["source_factual_ids"]) <= facts
        follows(row,row["upstream_observation_ids"],"factors")
    for row in forward["predictions"]: follows(row,row["feature_observation_ids"],"factors")
    for row in forward["raw_alpha"]: follows(row,[row["source_prediction_id"]],"predictions")
    for row in forward["signals"]:
        follows(row,row["source_raw_alpha_ids"],"raw_alpha")
        follows(row,row["source_signal_ids"],"signals")
    for row in forward["combined_alpha"]: follows(row,row["source_raw_alpha_observation_ids"],"raw_alpha")
    for row in forward["economics"]:
        follows(row,[row["payload"]["source_alpha_observation_id"]],"combined_alpha")
        follows(row,[row["payload"]["capacity_evidence_id"]],"capacity")
        follows(row,[row["payload"]["cost_observation_id"]],"costs")
    for row in forward["desired_exposure"]: follows(row,[row["payload"]["source_economics_observation_id"]],"economics")
    for row in forward["intents"]: follows(row,row["payload"]["desired_observation_ids"],"desired_exposure")
    binding=spec.freeze.upstream["binding"]
    models=set()
    for descriptor in binding["expressions"].values():
        base=campaign["root"]/"upstream"/descriptor["root"]
        promotion=base/descriptor["locations"]["promotion"]
        candidate=json_record(promotion,"candidate/candidate-v2.json")
        graph=json_record(promotion,"inputs/component-graph.json")
        assert json_record(promotion,"decision/promotion.json")["payload"]["stage"]=="MODEL_RESEARCH_ELIGIBLE"
        refs=candidate["payload"]["references"]
        assert candidate["candidate_v2_id"]==descriptor["spec"]["candidate_v2_id"]
        assert refs["search_variant"]==graph["variant"]["search_variant_id"]
        assert refs["search_space"]==graph["search_space"]["search_space_id"]
        models.add(refs["model_artifact"])
    assert {r["model_artifact_id"] for r in forward["predictions"]} <= models
    assert binding["m9_decision_ids"] and binding["combinations"] and binding["economics"]
    assert campaign["summary"]["live_orders"]==0
    assert not forward["fills"]  # Frozen expired risk qualification keeps formal shadow flat.
    assert all(r["semantics"]=="SYNTHETIC_REBALANCE_REQUEST" for r in forward["hypothetical_actions"])


def test_late_event_time_cannot_rewrite_forecast(campaign):
    spec,_=first(campaign)
    events,_=generated(spec,at(240000),at(244000))
    a,oa=Pipeline(spec,campaign["root"]/"upstream",events,at(244000)).run()
    altered=[]
    for e in events:
        if e.kind=="TRADE" and e.available_time==at(242000):
            e=replace(e,fact=replace(e.fact,exchange_event_time=at(239000),payload=replace(e.fact.payload,price=e.fact.payload.price*1.2),observation_id=""))
        altered.append(e)
    b,ob=Pipeline(spec,campaign["root"]/"upstream",altered,at(244000)).run()
    for key in a: assert [r for r in a[key] if available(r)<at(242000)]==[r for r in b[key] if available(r)<at(242000)]
    assert any(x!=y for x,y in zip(oa,ob))
    changed={r["prediction_id"]:r for r in ob}
    pairs=[r for r in oa if r["evaluation_time"]==at(241000) and r["status"]=="MATURE"]
    assert pairs and all(r["outcome_bps"]!=changed[r["prediction_id"]]["outcome_bps"] for r in pairs)


def test_immutable_portfolio_only_calendar_is_instantiated(campaign):
    spec=campaign["specs"][2]
    old=spec.freeze.upstream["portfolio_plan"]["spec"]
    new=retime_portfolio(spec).spec.to_record()
    for key in old:
        if key not in {"rebalance","end_time","portfolio_construction_id"}: assert canonical_json_bytes(old[key])==canonical_json_bytes(new[key])
    assert {k:v for k,v in old["rebalance"].items() if k not in {"times","rebalance_policy_id"}}=={k:v for k,v in new["rebalance"].items() if k not in {"times","rebalance_policy_id"}}


def test_successor_retains_shadow_inspection_ancestry(campaign):
    planner=campaign["planner"]
    rows=entries(planner,"INSPECTION")
    assert len(rows)==6
    ids={v["inspection_id"] for v in rows}
    assert ids<={v.inspection_id for v in planner.contamination.records()}
    batch=next(e.payload for e in planner.lineages.records() if e.payload["snapshot"]["dataset_kind"]=="SYNTHETIC_SHADOW" and len(e.payload["factual_ids"])>1)
    assert ids & {v.inspection_id for v in planner.relevant_inspections([batch["snapshot"]["dataset_snapshot_id"]])}


def test_no_optimizer_or_live_api():
    import backtest.alpha.shadow as shadow
    assert not {"fit","train","optimize","submit_order","account","live"}&set(shadow.__all__)
    assert "verify_shadow_bundle" in shadow.__all__


def test_drift_thresholds_do_not_change_baseline(campaign):
    spec,_=first(campaign)
    original=spec.freeze.drift.to_record()
    values={k:dict(value=1e9,count=100) for k in original["baseline"]}
    result=drift(spec.freeze.drift,values,at(249000))
    assert any(r["status"]=="FAIL" for r in result.payload["metrics"].values())
    assert original==spec.freeze.drift.to_record()


def test_rehashed_forgery_still_fails_semantic_replay(campaign,tmp_path):
    _,root,planner=clone(campaign,tmp_path)
    from backtest.alpha.shadow.governance import journal
    from backtest.alpha.search.governance import _Entry
    from backtest.alpha.evidence.storage import hashes
    def put(path,doc): path.write_bytes(canonical_json_bytes(doc)+b"\n")
    output=root/"batches/000/predictions.json"
    rows=json.loads(output.read_bytes())
    rows[0]["value"]=123.
    put(output,rows)
    batch=root/"batches/000"
    bm=json_record(batch,"manifest.json")
    bm["files"]=hashes(batch,bm["files"])
    bm["bundle_id"]=semantic_id("shadow-batch-bundle",{k:v for k,v in bm.items() if k!="bundle_id"})
    put(batch/"manifest.json",bm)
    fm=json_record(root,"manifest.json")
    fm["files"]=hashes(root,fm["files"])
    fm["shadow_bundle_id"]=semantic_id("shadow-bundle",{k:v for k,v in fm.items() if k!="shadow_bundle_id"})
    put(root/"manifest.json",fm)
    log=journal(planner); records=log.records(); log.path.unlink()
    for r in records:
        payload=dict(r.payload)
        if payload.get("session_id")==fm["session_id"]:
            if r.kind=="COMMIT" and payload["sequence"]==0: payload["bundle_id"]=bm["bundle_id"]
            if r.kind=="TERMINAL": payload["bundle_id"]=fm["shadow_bundle_id"]
        log.append(_Entry(kind=r.kind,payload=payload))
    with pytest.raises(DiscoveryValidationError,match="semantic replay"):
        verify_shadow_bundle(root,planner=planner,authority_root=campaign["root"]/"upstream")


def test_m7_authenticates_technical_claims_without_prospective_upgrade(campaign):
    from backtest.alpha.architecture import EvidenceRequirement,EvidenceLink,EvidenceGraphSpec
    from backtest.alpha.evidence import EvidenceResolver
    from backtest.alpha.evidence.storage import EvidenceArtifactIndex
    from backtest.alpha.shadow.evidence import write_shadow_evidence,CLAIMS
    import hashlib
    _,bundle=first(campaign)
    root=campaign["root"]
    source=campaign["source"]
    manifest=json_record(root,"m7-shadow.json")
    digest=hashlib.sha256((root/"m7-shadow.json").read_bytes()).hexdigest()
    reqs=tuple(EvidenceRequirement(1,"M13_V1",manifest["component_id"],claim,claim,source["graph"].scope.scope_id) for claim in sorted(CLAIMS))
    links=tuple(EvidenceLink(1,"M13_V1",r,manifest["artifact_id"],digest,"SUPPORTED") for r in reqs)
    graph=EvidenceGraphSpec(1,"M13_V1",source["evidence"].requirements+reqs,source["evidence"].links+links,"2026-01-06T00:10:00Z")
    index=EvidenceArtifactIndex(entries={**source["index"].entries,manifest["artifact_id"]:dict(root="shadow",manifest="m7-shadow.json",sha256=digest,family="M13_SHADOW")})
    run=EvidenceResolver(index,{"evidence":source["root"],"shadow":root}).resolve(source["graph"],source["policy"],graph,source["selection"],search_artifact_id=source["search_artifact_id"])
    rows=[r["payload"] for r in run.resolved.payload["links"] if r["payload"]["artifact_id"]==manifest["artifact_id"]]
    assert len(rows)==len(CLAIMS) and all(r["authentication_status"]=="VERIFIED" for r in rows)
    assert any(r["machine"]["assessment"]=="UNSUPPORTED" for r in rows)
    assert run.decision.payload["stage"]=="MODEL_RESEARCH_ELIGIBLE"


@pytest.fixture(scope="module")
def active_template(campaign,tmp_path_factory):
    from backtest.alpha.combination.sources import inherit_exposure
    from backtest.alpha.shadow.authority import authenticate_freeze
    spec,_=first(campaign)
    root=tmp_path_factory.mktemp("active")
    planner=planner_at(root)
    inherit_exposure(planner,authenticate_freeze(spec.freeze,campaign["root"]/"upstream"))
    paths=register_shadow([spec],planner=planner,authority_root=campaign["root"]/"upstream",output_root=root/"shadow",audit_time="2026-01-06T00:00:00Z")
    directory=paths[spec.shadow_session_id]
    append_shadow_batch(directory,planner=planner,authority_root=campaign["root"]/"upstream",watermark=at(242000),audit_time="2026-01-06T00:01:00Z")
    return dict(root=root,specs=[spec],paths=paths,planner=planner)


@pytest.mark.parametrize("kind",["code","environment"])
def test_code_or_environment_change_invalidates_session(campaign,active_template,tmp_path,monkeypatch,kind):
    from backtest.alpha.shadow import authority
    from backtest.discovery.models import EnvironmentIdentity
    spec,root,planner=clone(active_template,tmp_path)
    if kind=="code": monkeypatch.setattr(authority,"runtime_code",lambda:"GIT_CLEAN:"+"0"*40)
    else: monkeypatch.setattr(authority,"environment",lambda:EnvironmentIdentity("0.0","changed",{}))
    with pytest.raises(DiscoveryValidationError,match="changed"):
        resume_shadow(root,planner=planner,authority_root=campaign["root"]/"upstream",audit_time="2026-01-06T00:02:00Z")
    assert planner.trials.get(registration(planner,spec.shadow_session_id)["trial_id"]).status.value=="INVALID"


def test_partial_batch_is_not_published_and_recovers_exactly(campaign,active_template,tmp_path,monkeypatch):
    from backtest.alpha.shadow import artifacts
    spec,root,planner=clone(active_template,tmp_path)
    original=artifacts.write_json
    def interrupt(path,doc):
        if Path(path).as_posix().endswith("001/signals.json"): raise OSError("synthetic interrupted write")
        return original(path,doc)
    monkeypatch.setattr(artifacts,"write_json",interrupt)
    with pytest.raises(OSError):
        append_shadow_batch(root,planner=planner,authority_root=campaign["root"]/"upstream",watermark=at(244000),audit_time="2026-01-06T00:02:00Z")
    assert len(entries(planner,"COMMIT",spec.shadow_session_id))==1
    assert not (root/"batches/001/manifest.json").exists()
    retained=(root/"batches/001/predictions.json").read_bytes()
    monkeypatch.setattr(artifacts,"write_json",original)
    append_shadow_batch(root,planner=planner,authority_root=campaign["root"]/"upstream",watermark=at(244000),audit_time="2026-01-06T00:02:01Z")
    assert len(entries(planner,"COMMIT",spec.shadow_session_id))==2
    assert retained==(root/"batches/001/predictions.json").read_bytes()
    assert planner.trials.get(registration(planner,spec.shadow_session_id)["trial_id"]).status.value=="RUNNING"
    abort_shadow(root,planner=planner,audit_time="2026-01-06T00:03:00Z",reason="explicit test interruption closure")
    assert planner.trials.get(registration(planner,spec.shadow_session_id)["trial_id"]).status.value=="ABORTED"


def test_official_watermark_regression_invalid(campaign,active_template,tmp_path):
    spec,root,planner=clone(active_template,tmp_path)
    with pytest.raises(DiscoveryValidationError):
        append_shadow_batch(root,planner=planner,authority_root=campaign["root"]/"upstream",watermark=at(241000),audit_time="2026-01-06T00:02:00Z")
    assert planner.trials.get(registration(planner,spec.shadow_session_id)["trial_id"]).status.value=="INVALID"


def test_resume_structural_failure_closes_existing_trial(campaign,active_template,tmp_path):
    spec,root,planner=clone(active_template,tmp_path)
    with (root/"batches/000/predictions.json").open("ab") as handle: handle.write(b" ")
    with pytest.raises(DiscoveryValidationError,match="SHA256"):
        resume_shadow(root,planner=planner,authority_root=campaign["root"]/"upstream",audit_time="2026-01-06T00:02:00Z")
    assert planner.trials.get(registration(planner,spec.shadow_session_id)["trial_id"]).status.value=="INVALID"
    terminal=entries(planner,"TERMINAL",spec.shadow_session_id)
    assert len(terminal)==1 and terminal[0]["status"]=="INVALID"
    assert not entries(planner,"RESTART",spec.shadow_session_id)


@pytest.mark.parametrize("milestone",range(7,14))
def test_complete_bundle_inventory_across_m7_m13(campaign,tmp_path_factory,milestone):
    import backtest.api as api
    calls={
        7:("promotion_bundle_id",api.verify_promotion_bundle,dict(artifact_roots={})),
        8:("expression_bundle_id",api.verify_expression_bundle,dict(source=None,registry=None,promotion_root=None,artifact_roots={},model_fit_root=None,planner=None)),
        9:("m9_bundle_id",api.verify_m9_bundle,dict(planner=None)),
        10:("combination_bundle_id",api.verify_combination_bundle,dict(planner=None,authority_root=None)),
        11:("m11_bundle_id",api.verify_m11_bundle,dict(planner=None,authority_root=None)),
        12:("m12_bundle_id",api.verify_m12_bundle,dict(planner=None,authority_root=None)),
        13:("shadow_bundle_id",api.verify_shadow_bundle,dict(planner=None,authority_root=None)),
    }
    key,verify,kwargs=calls[milestone]
    source=next(p.parent for p in campaign["root"].rglob("manifest.json") if key in json.loads(p.read_bytes()))
    root=tmp_path_factory.mktemp("inv")/"b"
    shutil.copytree(source,root)
    (root/"unlisted.json").write_text("{}",encoding="utf-8")
    with pytest.raises(DiscoveryValidationError,match="inventory"):
        verify(root,**kwargs)


def test_early_finalization_cannot_pass(campaign,active_template,tmp_path):
    _,root,planner=clone(active_template,tmp_path)
    with pytest.raises(DiscoveryValidationError,match="early"):
        finalize_shadow(root,planner=planner,authority_root=campaign["root"]/"upstream",audit_time="2026-01-06T00:02:00Z")
    assert not (root/"manifest.json").exists()


def test_pseudo_shadow_never_passes(campaign):
    spec,root=first(campaign)
    replay=replace(spec,freeze=replace(spec.freeze,source=replace(spec.freeze.source,family="REPLAY_FILES",provenance="HISTORICAL_REPLAY",shadow_source_id=""),shadow_freeze_id=""),shadow_session_id="")
    batches=_published(root,campaign["planner"],spec)
    from backtest.alpha.shadow.pipeline import LAYERS
    docs={key:[r for _,d in batches for r in d[key+".json"]] for key in LAYERS}
    outcomes={r["prediction_id"]:r for _,d in batches for r in d["outcomes.json"]}
    result=evaluate(replay,docs,list(outcomes.values()),spec.planned_end,final=True)
    assert result["verdict"]["payload"]["status"]=="SHADOW_FAILED"
    assert result["verdict"]["payload"]["provenance"]=="PSEUDO_SHADOW_REPLAY"


def test_successor_cannot_reset_inspected_clock(campaign,tmp_path):
    from backtest.alpha.shadow.governance import register_inventory
    from backtest.alpha.shadow.authority import authenticate_freeze
    spec,_=first(campaign)
    prior=tuple(sorted(i.inspection_id for i in campaign["planner"].contamination.records()))
    successor=replace(spec,name="successor",parent_session_id=spec.shadow_session_id,prior_inspection_ids=prior,shadow_session_id="")
    with pytest.raises(DiscoveryValidationError,match="clock"):
        register_inventory([successor],campaign["planner"],[authenticate_freeze(spec.freeze,campaign["root"]/"upstream")],"2026-01-07T00:00:00Z")


def test_missing_targets_remain_in_missingness_denominator(campaign):
    spec,root=first(campaign)
    from backtest.alpha.shadow.pipeline import LAYERS
    batches=_published(root,campaign["planner"],spec)
    docs={key:[r for _,d in batches for r in d[key+".json"]] for key in LAYERS}
    outcomes={r["prediction_id"]:r for _,d in batches for r in d["outcomes.json"]}
    for row in outcomes.values():
        if row["status"]!="PENDING_MATURITY": row.update(status="MISSING_TARGET",outcome_bps=None,squared_error_bps=None,direction_correct=None)
    result=evaluate(spec,docs,list(outcomes.values()),spec.planned_end,final=True)
    assert result["performance"]["missing_fraction"]>.6
    assert "MISSINGNESS" in result["verdict"]["payload"]["reasons"]


def test_round_trip_incompleteness_blocks_stricter_gate(campaign):
    spec,root=first(campaign)
    from backtest.alpha.shadow.pipeline import LAYERS
    batches=_published(root,campaign["planner"],spec)
    docs={key:[r for _,d in batches for r in d[key+".json"]] for key in LAYERS}
    outcomes={r["prediction_id"]:r for _,d in batches for r in d["outcomes.json"]}
    policy=replace(spec.freeze.evaluation,economics_requirement="REQUIRE_COMPLETE_ROUND_TRIP",shadow_evaluation_policy_id="")
    strict=replace(spec,freeze=replace(spec.freeze,evaluation=policy,shadow_freeze_id=""),shadow_session_id="")
    result=evaluate(strict,docs,list(outcomes.values()),spec.planned_end,final=True)
    assert result["verdict"]["payload"]["status"]=="SHADOW_FAILED"
    assert "ROUND_TRIP_ECONOMICS_INCOMPLETE" in result["verdict"]["payload"]["reasons"]


def test_external_model_authority_is_not_hidden_by_valid_top_manifest(campaign,tmp_path_factory):
    from backtest.alpha.shadow.authority import authenticate_freeze
    spec,_=first(campaign)
    # Nested content-addressed study/trial paths need a short Windows root.
    target=tmp_path_factory.mktemp("mt")/"u"
    shutil.copytree(campaign["root"]/"upstream",target)
    descriptor=next(iter(spec.freeze.upstream["binding"]["expressions"].values()))
    root=target/descriptor["root"]/descriptor["locations"]["model_fit"]
    candidates=list(root.rglob("*bytes*.json"))
    assert candidates
    with candidates[0].open("ab") as handle: handle.write(b" ")
    with pytest.raises(DiscoveryValidationError,match="external authority"):
        authenticate_freeze(spec.freeze,target)


@pytest.mark.parametrize("component",["threshold","model","weight","risk_budget","constraint","execution"])
def test_same_session_parameter_substitution_rejects(campaign,active_template,tmp_path,component):
    _,root,planner=clone(active_template,tmp_path)
    doc=json_record(root,"registration.json")
    upstream=doc["spec"]["freeze"]["upstream"]
    policy=upstream["portfolio_plan"]["spec"]
    if component=="threshold": doc["spec"]["freeze"]["evaluation"]["minimum_directional_accuracy"]=.9
    elif component=="model": next(iter(upstream["binding"]["expressions"].values()))["spec"]["model_runtime"]["model_artifact_id"]="model-artifact:"+"0"*64
    elif component=="weight":
        combo=next(iter(upstream["binding"]["combinations"].values()))
        (combo.get("spec") or combo)["weights"][0]=.75
    elif component=="risk_budget": policy["budgets"]["channel_budgets"][next(iter(policy["budgets"]["channel_budgets"]))]=1.
    elif component=="constraint": policy["constraints"]["max_gross"]=1.
    else: policy["fee_bps"]=0.
    (root/"registration.json").write_bytes(canonical_json_bytes(doc)+b"\n")
    with pytest.raises(DiscoveryValidationError):
        append_shadow_batch(root,planner=planner,authority_root=campaign["root"]/"upstream",watermark=at(244000),audit_time="2026-01-06T00:02:00Z")


@pytest.mark.parametrize("arrival_delay,market_age",[(50000,100000),(250000,300000)])
def test_low_level_portfolio_replay_with_fresh_qualification_is_not_official_shadow(campaign,arrival_delay,market_age):
    # A historical helper exercises nonzero M12 accounting through the adapter.
    # The formal M13 gate MUST reject this already-observed interval.
    from backtest.alpha.shadow.authority import authenticate_freeze
    original=campaign["specs"][2]
    source=replace(original.freeze.source,first_available_time=at(190000),scenario="HEALTHY",shadow_source_id="")
    freeze=replace(original.freeze,source=source,freeze_information_cutoff=at(185000),shadow_start_time=at(190000),shadow_freeze_id="")
    spec=replace(original,freeze=freeze,planned_end=at(194000),evaluation_times=tuple(at(n) for n in (190000,191000,192000)),shadow_session_id="")
    with pytest.raises(DiscoveryValidationError,match="already-visible"):
        authenticate_freeze(freeze,campaign["root"]/"upstream")
    # The second private case fills 200ms after the latest quote. Its frozen
    # 300ms policy must survive the adapter's global market-state threshold.
    from backtest.alpha.portfolio_research.contracts import PortfolioResearchPlan
    upstream=freeze.to_record()["upstream"]
    plan=PortfolioResearchPlan.from_record(upstream["portfolio_plan"])
    rebalance=replace(plan.spec.rebalance,delay_us=arrival_delay,market_max_age_us=market_age,rebalance_policy_id="")
    plan=replace(plan,spec=replace(plan.spec,rebalance=rebalance,portfolio_construction_id=""),portfolio_research_plan_id="")
    upstream["portfolio_plan"]=plan.to_record()
    spec=replace(spec,freeze=replace(freeze,upstream=upstream,shadow_freeze_id=""),shadow_session_id="")
    events,_=generated(spec,at(190000),at(194000))
    full,_=Pipeline(spec,campaign["root"]/"upstream",events,at(194000)).run()
    prefix,_=Pipeline(spec,campaign["root"]/"upstream",[e for e in events if e.available_time<at(192000)],at(192000)).run()
    assert full["fills"] and full["states"]
    assert any(r["available_time"]==at(191000+arrival_delay//1000) for r in full["fills"])
    for key in prefix: assert prefix[key]==[r for r in full[key] if available(r)<at(192000)]
    assert all(r["labels"]==["SYNTHETIC_ONLY","EXAMPLE_ONLY","NON_EVIDENTIARY"] or tuple(r["labels"])==("SYNTHETIC_ONLY","EXAMPLE_ONLY","NON_EVIDENTIARY") for r in full["fills"])


def test_personal_admission_has_no_recursive_authentication_and_no_shared_state(campaign,monkeypatch):
    from backtest.alpha.expression import runtime as expression
    from backtest.factors import registry
    def forbidden(*args,**kwargs):
        raise AssertionError("recursive admission entered Shadow replay")
    for name in ("verify_promotion_bundle","verify_model_fit"):
        monkeypatch.setattr(expression,name,forbidden)
    monkeypatch.setattr(registry,"runtime_sha256",forbidden)
    spec,_=first(campaign)
    events,_=generated(spec,at(240000),at(242000))
    left=Pipeline(spec,campaign["root"]/"upstream",events,at(242000))
    right=Pipeline(spec,campaign["root"]/"upstream",events,at(242000))
    for key,a in left.expressions.items():
        b=right.expressions[key]
        assert a is not b and a.factor is not b.factor and a.signal is not b.signal
        assert a.pending_predictions is not b.pending_predictions
    result=left.run()
    assert all(not r.predictions and not r.factor.observations for r in right.expressions.values())
    assert right.run()==result


def test_diagnostic_economics_is_frozen_not_dictionary_order(campaign):
    spec,_=first(campaign)
    upstream=spec.freeze.to_record()["upstream"]
    binding=upstream["binding"]
    eid=next(k for k,v in binding["expressions"].items() if v["root"]=="btc/upstream/sources/b")
    channels=[c["portfolio_channel_id"] for c in upstream["portfolio_plan"]["spec"]["universe"]["channels"] if eid in c["alpha_expression_ids"]]
    assert len(channels)==2
    binding["primary_expression_id"]=eid
    binding["primary_economics_channel_id"]=channels[0]
    spec=replace(spec,freeze=replace(spec.freeze,upstream=upstream,shadow_freeze_id=""),primary_expression_id=eid,shadow_session_id="")
    events,_=generated(spec,at(240000),at(249000))
    docs,outcomes=Pipeline(spec,campaign["root"]/"upstream",events,at(249000)).run()
    binding["economics"]=dict(reversed(list(binding["economics"].items())))
    reordered=replace(spec,freeze=replace(spec.freeze,upstream=upstream,shadow_freeze_id=""),shadow_session_id="")
    assert reordered.shadow_session_id==spec.shadow_session_id
    assert evaluate(spec,docs,outcomes,at(249000),final=True)==evaluate(reordered,docs,outcomes,at(249000),final=True)
    binding["primary_economics_channel_id"]=next(k for k in binding["economics"] if k not in channels)
    with pytest.raises(DiscoveryValidationError,match="diagnostic economics channel"):
        replace(spec.freeze,upstream=upstream,shadow_freeze_id="")
