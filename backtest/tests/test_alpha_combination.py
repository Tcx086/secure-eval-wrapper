"""M10 synthetic checks: no empirical alpha or portfolio claims."""
import json
import math
import hashlib
import shutil
from dataclasses import replace

import pytest

from backtest.alpha.combination import *
from backtest.alpha.combination.contracts import CombinationEligibilityPolicy
from backtest.alpha.combination.runtime import _vector
from backtest.alpha.expression.contracts import RawAlphaSpec,RawAlphaObservation
from backtest.alpha.expression.signal_graph import SignalNodeSpec
from backtest.discovery.identity import semantic_id,canonical_json_bytes
from backtest.discovery.validation import DiscoveryValidationError
from backtest.replay.example import at,instrument

ERROR=(ValueError,DiscoveryValidationError)


def identity(prefix,n=0): return semantic_id(prefix,{"synthetic_helper_only":n})


def spec(*,family="EQUAL_WEIGHT",weights=(),units=("DECIMAL_RETURN","DECIMAL_RETURN"),**kw):
    channels=[]
    for n,unit in enumerate(units):
        raw=RawAlphaSpec(model_spec_id=identity("model-spec",n),model_runtime_id=identity("model-runtime",n),instrument=instrument("BINANCE"),horizon_seconds=1.,
            units=unit,conversion="DECIMAL_TO_BPS" if unit=="BPS" else "IDENTITY")
        channels.append(AlphaChannelSpec(alpha_expression_id=identity("alpha-expression",n),candidate_v2_id=identity("candidate-v2",n),
            model_artifact_id=identity("model-artifact",n),model_runtime_id=raw.model_runtime_id,expression_bundle_id=identity("expression-bundle",n),
            source_authority_id=identity("combination-source-authority",n),raw_alpha=raw))
    ids=tuple(c.raw_alpha.raw_alpha_spec_id for c in channels)
    policy=CombinationInputPolicy(ordered_raw_alpha_spec_ids=ids,max_age_us=dict.fromkeys(ids,1000000))
    return AlphaCombinationSpec(channels=tuple(channels),input_policy=policy,family=family,weights=weights,eligibility=CombinationEligibilityPolicy(require_m9=False),**kw)


def rows(s,values=(.01,.02),when=1000,**kw):
    return tuple(RawAlphaObservation(raw_alpha_spec_id=c.raw_alpha.raw_alpha_spec_id,source_prediction_id=identity("prediction-observation",[n,when]),
        evaluation_time=at(when),available_time=at(when),instrument=c.raw_alpha.instrument,horizon_seconds=c.raw_alpha.horizon_seconds,units=c.raw_alpha.units,
        value=v,quality="HEALTHY",missing_reason="AVAILABLE" if v is not None else "UPSTREAM_MISSING",**kw) for n,(c,v) in enumerate(zip(s.channels,values)))


def evaluate(s,r,t=1000): return CombinationRuntime(s).evaluate(r,evaluation_time=at(t))


@pytest.mark.parametrize("family,weights,expected",[("EQUAL_WEIGHT",(),.015),("FIXED_WEIGHT",(.25,.75),.0175),("FIXED_WEIGHT",(1.,0.),.01)])
def test_frozen_weight_contributions(family,weights,expected):
    s=spec(family=family,weights=weights)
    result=evaluate(s,rows(s))
    assert result.value==pytest.approx(expected)
    assert result.value==math.fsum((*result.contributions,result.intercept))
    assert result.confidence is None and result.cost_semantics=="GROSS"
    assert result==evaluate(s,list(reversed(rows(s))))


@pytest.mark.parametrize("weights",[(1.,1.),(-1.,2.),(float("nan"),1.),(float("inf"),0.),(.5,)])
def test_invalid_weight_vectors(weights):
    with pytest.raises(ERROR): spec(family="FIXED_WEIGHT",weights=weights)


def test_explicit_bps_conversion():
    s=spec(units=("BPS","DECIMAL_RETURN"))
    result=evaluate(s,rows(s,(100.,.02)))
    assert result.value==.015 and result.channel_audit[0]["conversion"]=="BPS_TO_DECIMAL"


@pytest.mark.parametrize("change",[dict(horizon_seconds=5.),dict(instrument=instrument("BINANCE","ETHUSDT"))])
def test_incompatible_scope(change):
    s=spec()
    c=replace(s.channels[1],raw_alpha=replace(s.channels[1].raw_alpha,**change,raw_alpha_spec_id=""),alpha_channel_id="")
    ids=(s.channels[0].raw_alpha.raw_alpha_spec_id,c.raw_alpha.raw_alpha_spec_id)
    policy=CombinationInputPolicy(ordered_raw_alpha_spec_ids=ids,max_age_us=dict.fromkeys(ids,1000000))
    with pytest.raises(ERROR): replace(s,channels=(s.channels[0],c),input_policy=policy,combination_spec_id="")


@pytest.mark.parametrize("kind",["missing","null","future","stale","degraded","ambiguous"])
def test_unavailable_inputs_do_not_renormalize(kind):
    s=spec(family="FIXED_WEIGHT",weights=(1.,0.))
    r=list(rows(s))
    t=1000
    if kind=="missing": r.pop()
    if kind=="null": r=list(rows(s,(.01,None)))
    if kind=="future": r[1]=replace(r[1],available_time=at(1001),raw_alpha_observation_id="")
    if kind=="stale": t=2001
    if kind=="degraded": r[1]=replace(r[1],quality="DEGRADED",raw_alpha_observation_id="")
    if kind=="ambiguous": r.append(replace(r[1],value=.04,raw_alpha_observation_id=""))
    result=evaluate(s,r,t)
    assert result.value is None and result.contributions==(None,None) and result.effective_weights==(1.,0.)
    assert result.missing_reason!="AVAILABLE"
    assert result==evaluate(s,list(reversed(r)),t)


def test_degraded_policy_never_upgrades():
    s=spec()
    s=replace(s,input_policy=replace(s.input_policy,quality_policy="CONSERVATIVE_ALLOW_DEGRADED",combination_input_policy_id=""),combination_spec_id="")
    r=list(rows(s))
    r[1]=replace(r[1],quality="DEGRADED",raw_alpha_observation_id="")
    assert evaluate(s,r).quality=="DEGRADED" and evaluate(s,r).value is not None


def test_hidden_or_nested_input_rejected():
    s=spec()
    result=evaluate(s,rows(s))
    with pytest.raises(ERROR): evaluate(s,[*rows(s),result])
    stranger=replace(rows(s)[0],raw_alpha_spec_id=identity("raw-alpha-spec",100),raw_alpha_observation_id="")
    with pytest.raises(ERROR): evaluate(s,[*rows(s),stranger])


def test_delay_restart_and_prefix_invariance():
    s=spec(delay_us=500000)
    r=tuple(v for i in range(1,6) for v in rows(s,(i*.01,i*.02),i*1000))
    times=tuple(at(i*1000) for i in range(1,6))
    full=CombinationRuntime(s)
    full.run(r,times)
    partial=CombinationRuntime(s)
    partial.run(r,times,stop_after=at(3000))
    restarted=CombinationRuntime(s)
    assert restarted.run(r,times,resume_boundary=partial.checkpoint())==tuple(full.observations)
    assert len(full.pending)==1 and all(v.available_time>v.evaluation_time for v in full.observations)
    mutated=[replace(v,value=999.,raw_alpha_observation_id="") if v.available_time>at(3000) else v for v in r]
    changed=CombinationRuntime(s)
    changed.run(mutated,times)
    assert [v for v in full.observations if v.available_time<=at(3000)]==[v for v in changed.observations if v.available_time<=at(3000)]


def test_identity_audit_exclusions_and_semantics():
    s=spec()
    c=replace(s.channels[0],source_authority_id=identity("combination-source-authority",99),expression_bundle_id=identity("expression-bundle",99),alpha_channel_id="")
    assert replace(s,channels=(c,s.channels[1]),combination_spec_id="").combination_spec_id==s.combination_spec_id
    assert replace(s,delay_us=1,combination_spec_id="").combination_spec_id!=s.combination_spec_id
    with pytest.raises(ERROR): replace(s,channels=tuple(reversed(s.channels)),combination_spec_id="")


def test_no_fit_fallback_or_optimizer():
    s=spec(family="TRAIN_FITTED_LINEAR",normalization="UNCONSTRAINED_FORECAST_LINEAR",ridge_lambda=.1)
    with pytest.raises(ERROR): CombinationRuntime(s)
    assert not any(hasattr(CombinationRuntime,name) for name in ("fit","train","partial_fit","recalibrate","best"))


@pytest.mark.parametrize("operation,parameters,representation,units",[("IDENTITY",{},"EXPECTED_RETURN","DECIMAL_RETURN"),
    ("DEADBAND",{"threshold":.02},"EXPECTED_RETURN","DECIMAL_RETURN"),("SIGN",{},"DIRECTION","DIRECTION"),
    ("CONFIDENCE_GATE",{"threshold":.5},"EXPECTED_RETURN","DECIMAL_RETURN"),("PERSISTENCE_GATE",{"publications":2},"EXPECTED_RETURN","DECIMAL_RETURN")])
def test_combined_signal_port_preserves_lineage(operation,parameters,representation,units):
    s=spec()
    node=SignalNodeSpec(name="out",operation=operation,inputs=(s.combination_spec_id,),representation=representation,units=units,parameters=parameters)
    graph=CombinationSignalGraphSpec(combination=s,nodes=(node,),output_names=("out",))
    combined=[evaluate(s,rows(s,when=t),t) for t in (1000,2000,3000)]
    outputs=CombinationSignalRuntime(graph).run(combined,[at(t) for t in (1000,2000,3000)])
    assert len(outputs)==3
    assert outputs==CombinationSignalRuntime(graph).run(combined,[at(t) for t in (1000,2000,3000)])
    assert all(not v.signal.source_raw_alpha_ids and v.source_combined_alpha_ids for v in outputs)
    if operation=="CONFIDENCE_GATE": assert all(v.signal.value is None for v in outputs)
    elif operation=="PERSISTENCE_GATE": assert outputs[0].signal.value is None and outputs[-1].signal.value is not None


def test_bounds_and_cycles():
    s=spec()
    node=SignalNodeSpec(name="out",operation="IDENTITY",inputs=("out",),representation="EXPECTED_RETURN",units="DECIMAL_RETURN")
    with pytest.raises(ERROR): CombinationSignalGraphSpec(combination=s,nodes=(node,),output_names=("out",))
    with pytest.raises(ERROR): evaluate(s,rows(s)*2049)
    with pytest.raises(ERROR): replace(s,family="RISK_PARITY",combination_spec_id="")


def test_observation_reconciliation_and_nan():
    s=spec()
    result=evaluate(s,rows(s))
    with pytest.raises(ERROR): replace(result,value=.03,combined_alpha_observation_id="")
    with pytest.raises(ERROR): replace(result,confidence=.99,combined_alpha_observation_id="")
    with pytest.raises(ERROR): rows(s,(float("nan"),.1))


@pytest.fixture(scope="module")
def official(tmp_path_factory):
    from backtest.alpha.combination.example import prepare,execute
    c=prepare(tmp_path_factory.mktemp("m10")/"campaign")
    c["summary"]=execute(c)
    return c


def cloned_planner(c,root):
    from backtest.alpha.combination.example_sources import planner_at
    for name in ("governance","trials"): shutil.copytree(c["root"]/name,root/name)
    shutil.copy2(c["root"]/"inspections.jsonl",root/"inspections.jsonl")
    return planner_at(root)


def fit_registration(c):
    return next(v for v in c["registrations"].values() if isinstance(v[0],CombinationFitPlan))


def test_official_campaign_and_m7_authentication(official):
    c=official
    assert c["summary"]["attempts"]==5 and c["summary"]["orders"]==0
    audit=search_audit(c["planner"],c["space"].search_space_id)
    assert len(audit["registered_variants"])==5 and audit["attempt_slots"]==10
    assert all(r["status"]=="COMPLETED" for r in audit["attempts"])
    assert audit["selection"]=="ALL_REGISTERED_VARIANTS_NO_BEST_HELPER" and audit["p_values"] is None
    assert c["m7_run"].decision.payload["stage"]=="MODEL_RESEARCH_ELIGIBLE"
    from backtest.alpha.evidence import verify_promotion_bundle
    verify_promotion_bundle(c["root"]/"m7-combination",artifact_roots={"evidence":c["contexts"][0]["root"],"combination":c["root"]})
    for n in range(4):
        evidence=json.loads((c["root"]/f"apply-{n}/evidence/combination.json").read_text())
        assert evidence["evaluation"]["n_common"]==38 and len(evidence["evaluation"]["channels"])==4
        assert evidence["evaluation"]["selection"]=="NONE"
    fitted=json.loads((c["root"]/"apply-3/evidence/combination.json").read_text())["evaluation"]["channels"]
    assert fitted["COMBINED"]["squared_error"]["mean"]<min(v["squared_error"]["mean"] for k,v in fitted.items() if k!="COMBINED")
    outputs=json.loads((c["root"]/"apply-3/outputs/combined-alpha.json").read_text())
    assert sum(v["value"] is None for v in outputs)==2
    m9=json.loads((c["root"]/"apply-3/inputs/m9-evidence.json").read_text())
    scopes=[v for d in m9.values() for v in d["decision"]["scopes"].values()]
    assert len(m9)==3 and max(v["raw_correlation"] for v in scopes)>.999
    assert all(v["classification"] in {"DISTINCT","PARTIALLY_REDUNDANT","REDUNDANT","INSUFFICIENT_EVIDENCE"} for v in scopes)


def test_repeated_fit_new_trial_same_coefficients(official,tmp_path):
    from backtest.alpha.combination.example import session_for
    c=official
    planner=cloned_planner(c,tmp_path)
    plan,_,_,r,y,_,_=fit_registration(c)
    original=CombinationArtifact.from_record(json.loads((c["root"]/"fit/fit/combination-artifact.json").read_text()))
    result=fit_combination(plan,r,y,planner=planner,session=session_for(plan,planner),search_space_id=c["space"].search_space_id,
        authority_root=c["root"],output_root=tmp_path/"retry",audit_time="2026-01-04T00:00:00Z")
    assert result.fit_trial_id!=original.fit_trial_id and result.fit_plan==original.fit_plan
    assert result.weights==original.weights and result.intercept==original.intercept
    assert result.artifact_sha256==original.artifact_sha256
    verify_combination_fit(tmp_path/"retry",planner=planner,authority_root=c["root"])
    with pytest.raises(ERROR,match="budget"):
        fit_combination(plan,r,y,planner=planner,session=session_for(plan,planner),search_space_id=c["space"].search_space_id,
            authority_root=c["root"],output_root=tmp_path/"third",audit_time="2026-01-04T00:01:00Z")


def test_future_evaluation_does_not_refit(official):
    from backtest.alpha.combination.training import coefficients
    plan,_,_,r,y,_,_=fit_registration(official)
    before=coefficients(plan,r,y)
    future=tuple(v for v in official["auth"]["rows"] if v.evaluation_time>=plan.evaluation_start)
    perturbed=tuple(replace(v,value=1000.,missing_reason="AVAILABLE",raw_alpha_observation_id="") for v in future)
    assert coefficients(plan,(*r,*future),y)==before==coefficients(plan,(*r,*perturbed),y)
    artifact=CombinationArtifact.from_record(json.loads((official["root"]/"fit/fit/combination-artifact.json").read_text()))
    with pytest.raises(ERROR,match="cutoff"):
        CombinationRuntime(plan.spec,artifact).evaluate(r,evaluation_time=plan.training_times[-1])


@pytest.mark.parametrize("failure",["structural","environment"])
def test_failure_accounting(official,tmp_path,monkeypatch,failure):
    import backtest.alpha.combination.sources as sources
    from backtest.alpha.combination.example import session_for
    c=official
    planner=cloned_planner(c,tmp_path)
    plan,_,_,r,y,_,_=fit_registration(c)
    session=session_for(plan,planner)
    if failure=="environment":
        def fail(*args,**kw): raise OSError("synthetic unavailable environment")
        monkeypatch.setattr(sources,"authenticate_sources",fail)
    else: r=r[:-1]
    with pytest.raises((OSError,*ERROR)):
        fit_combination(plan,r,y,planner=planner,session=session,search_space_id=c["space"].search_space_id,
            authority_root=c["root"],output_root=tmp_path/"failed",audit_time="2026-01-04T00:00:00Z")
    assert session.trial.status.value==("ABORTED" if failure=="environment" else "INVALID")
    assert len(search_audit(planner,c["space"].search_space_id)["attempts"])==6


def test_immature_label_becomes_invalid(official,tmp_path):
    from backtest.alpha.architecture import SearchSpaceSpec
    from backtest.alpha.combination.example import session_for
    from backtest.alpha.search.example import assumptions
    from backtest.discovery.research.execution_plan import CampaignManifest
    c=official
    planner=cloned_planner(c,tmp_path)
    original,_,_,r,y,refs,m9refs=fit_registration(c)
    plan=replace(original,information_cutoff=original.training_end,combination_fit_plan_id="")
    session=session_for(plan,planner)
    vector=CombinationSearchVariant(spec=plan.spec,phase="FIT",plan_id=plan.combination_fit_plan_id).choices()
    campaign=CampaignManifest(1,"Deliberately immature label","M10_SYNTHETIC_V1",(session.plan.execution_plan_id,),
        {"method":"DESCRIPTIVE_ONLY","attempts_per_variant":1},"2026-01-04T00:00:00Z","REGISTERED")
    space=SearchSpaceSpec(1,"M10_V1",campaign,{k:(v,) for k,v in vector.items()},{session.plan.execution_plan_id:vector},"2026-01-04T00:00:00Z",
        parent_search_space_id=c["space"].search_space_id,prior_inspection_ids=tuple(v.inspection_id for v in planner.contamination.records()),expansion_reason="Synthetic invalid maturity guard")
    register_combination_search(planner,space,{session.plan.execution_plan_id:(plan,session,assumptions(),r,y,refs,m9refs)},authority_root=c["root"])
    with pytest.raises(ERROR,match="immature"):
        fit_combination(plan,r,y,planner=planner,session=session,search_space_id=space.search_space_id,authority_root=c["root"],output_root=tmp_path/"invalid",audit_time="2026-01-04T00:01:00Z")
    assert session.trial.status.value=="INVALID"


def test_cached_source_authority_tamper_is_not_hidden(official):
    from backtest.alpha.combination.sources import authenticate_sources
    plan,_,_,_,_,refs,m9refs=fit_registration(official)
    path=official["root"]/"sources/a/model.json"
    original=path.read_bytes()
    try:
        path.write_bytes(original+b" ")
        with pytest.raises(ERROR): authenticate_sources(plan.spec,root=official["root"],source_references=refs,m9_references=m9refs)
    finally: path.write_bytes(original)


@pytest.mark.parametrize("field,prefix",[("candidate_v2_id","candidate-v2"),("model_artifact_id","model-artifact"),("m9_decision_ids","distinctness-decision")])
def test_source_evidence_substitution(official,field,prefix):
    from backtest.alpha.combination.sources import authenticate_sources
    plan,_,_,_,_,refs,m9refs=fit_registration(official)
    value=(identity(prefix,999),) if field=="m9_decision_ids" else identity(prefix,999)
    c=replace(plan.spec.channels[0],**{field:value},alpha_channel_id="")
    s=replace(plan.spec,channels=(c,*plan.spec.channels[1:]),combination_spec_id="")
    with pytest.raises(ERROR): authenticate_sources(s,root=official["root"],source_references=refs,m9_references=m9refs)


def test_rehashed_forgery_fails_semantic_replay(official,tmp_path):
    from backtest.alpha.combination.governance import journal
    from backtest.alpha.search.governance import _Entry
    c=official
    planner=cloned_planner(c,tmp_path)
    root=tmp_path/"forged"
    shutil.copytree(c["root"]/"apply-0",root)
    output=root/"outputs/combined-alpha.json"
    data=json.loads(output.read_text())
    row=CombinedAlphaObservation.from_record(data[0])
    contributions=(row.contributions[0]+1.,*row.contributions[1:])
    data[0]=replace(row,contributions=contributions,value=math.fsum((*contributions,row.intercept)),combined_alpha_observation_id="").to_record()
    output.write_bytes(canonical_json_bytes(data))
    manifest=json.loads((root/"manifest.json").read_text())
    old_id=manifest.pop("combination_bundle_id")
    manifest["files"]["outputs/combined-alpha.json"]=hashlib.sha256(output.read_bytes()).hexdigest()
    manifest["combination_bundle_id"]=semantic_id("combination-bundle",manifest)
    (root/"manifest.json").write_bytes(canonical_json_bytes(manifest))
    ledger=journal(planner,"results")
    entries=ledger.records()
    ledger.path.unlink()  # This test owns only its copied journal.
    for entry in entries:
        payload=dict(entry.payload)
        if payload["bundle_id"]==old_id: payload["bundle_id"]=manifest["combination_bundle_id"]
        ledger.append(_Entry(kind=entry.kind,payload=payload))
    with pytest.raises(ERROR,match="semantic replay"):
        verify_combination_bundle(root,planner=planner,authority_root=c["root"])


def test_no_overwrite_and_contained_paths(official):
    from backtest.alpha.combination.sources import path
    from backtest.alpha.combination.example import session_for
    c=official
    plan,_,_,r,y,_,_=fit_registration(c)
    with pytest.raises(ERROR,match="new output"):
        fit_combination(plan,r,y,planner=c["planner"],session=session_for(plan,c["planner"]),search_space_id=c["space"].search_space_id,
            authority_root=c["root"],output_root=c["root"]/"fit",audit_time="2026-01-04T00:00:00Z")
    for name in ("../outside","C:"+"/outside","/outside","sources/../../outside"):
        with pytest.raises(ERROR): path(c["root"],name)


def test_posthoc_unregistered_weight_cannot_enter_campaign(official,tmp_path):
    from backtest.alpha.combination.example import session_for
    c=official
    planner=cloned_planner(c,tmp_path)
    plan,_,_,r,y,_,_=next(v for v in c["registrations"].values() if isinstance(v[0],CombinationResearchPlan) and v[0].spec.family=="FIXED_WEIGHT")
    # A post-hoc researcher cannot substitute a different weight after seeing OOS.
    altered=replace(plan,spec=replace(plan.spec,weights=(.1,.8,.1),combination_spec_id=""),signal_graph=None,combination_research_plan_id="")
    session=session_for(plan,planner)
    with pytest.raises(ERROR,match="registered plan"):
        run_combination(altered,r,y,planner=planner,session=session,search_space_id=c["space"].search_space_id,authority_root=c["root"],
            output_root=tmp_path/"posthoc",audit_time="2026-01-04T00:00:00Z")
    assert session.trial.status.value=="INVALID"
    assert len(search_audit(planner,c["space"].search_space_id)["registered_variants"])==5


def test_no_m9_evidence_without_frozen_opt_out(official):
    from backtest.alpha.combination.sources import authenticate_sources
    plan,_,_,_,_,refs,_=fit_registration(official)
    channels=tuple(replace(c,m9_bundle_ids=(),m9_decision_ids=(),alpha_channel_id="") for c in plan.spec.channels)
    s=replace(plan.spec,channels=channels,combination_spec_id="")
    with pytest.raises(ERROR,match="required M9"):
        authenticate_sources(s,root=official["root"],source_references=refs,m9_references={})


def test_same_time_combined_port_ambiguity_rejected():
    s=spec()
    node=SignalNodeSpec(name="out",operation="IDENTITY",inputs=(s.combination_spec_id,),representation="EXPECTED_RETURN",units="DECIMAL_RETURN")
    graph=CombinationSignalGraphSpec(combination=s,nodes=(node,),output_names=("out",))
    a=evaluate(s,rows(s))
    b=evaluate(s,rows(s,(.03,.04)))
    for values in ((a,b),(b,a)):
        with pytest.raises(ERROR,match="ambiguous"):
            CombinationSignalRuntime(graph).evaluate(values,evaluation_time=at(1000))


def test_incomplete_seal_cannot_enable_verification_cache(tmp_path):
    from backtest.alpha.combination.sources import _open
    from backtest.alpha.combination.contracts import LABELS
    (tmp_path/"model.json").write_text("unsealed model")
    doc=dict(kind="M8_EXPRESSION",labels=LABELS,locations={},files={})
    doc["source_authority_id"]=semantic_id("combination-source-authority",doc)
    (tmp_path/"authority.json").write_bytes(canonical_json_bytes(doc))
    with pytest.raises(ERROR,match="complete authority inventory"):
        _open(tmp_path,"authority.json")


def test_example_permutation_preserves_chronology():
    from backtest.alpha.combination.example_sources import events
    normal,permuted=events(0,3),events(0,3,reverse=True)
    assert normal!=permuted and sorted(r.event_id for r in normal)==sorted(r.event_id for r in permuted)
    assert [r.available_time for r in permuted]==sorted(r.available_time for r in permuted)


def test_api_preserves_existing_search_authority():
    import backtest.api as api
    from backtest.alpha.search import search_audit as existing
    assert api.search_audit is existing
    assert api.combination_search_audit is search_audit
