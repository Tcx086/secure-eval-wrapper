"""M9 synthetic acceptance: govern the sample, reuse F2R0, preserve all evidence."""
import copy
import hashlib
import json
from dataclasses import replace
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from backtest.alpha.diagnostics import *
from backtest.alpha.diagnostics.artifacts import _scientific_documents,_validate_data,_journal
from backtest.alpha.diagnostics.example import fixture,session_for,assumptions,CODE,CASES,campaign
from backtest.alpha.diagnostics.panels import factual_lineage
from backtest.alpha.diagnostics.sources import verify_panel_sources
from backtest.alpha.evidence.storage import json_record
from backtest.alpha.expression.contracts import factor_record
from backtest.alpha.search.governance import SearchPlanner
from backtest.discovery.identity import canonical_json_bytes,semantic_id
from backtest.discovery.research.execution_plan import CampaignManifest
from backtest.discovery.research.candidate_redundancy import ResidualizationPolicy,AlphaCorrelationEvidence
from backtest.discovery.research.diagnostics_common import correlation_estimate
from backtest.discovery.trial_ledger import TrialLedger,ContaminationLedger
from backtest.discovery.validation import DiscoveryValidationError
from backtest.replay.example import at,instrument


@pytest.fixture(scope="module")
def examples():
    return {(case,"FACTOR"):fixture(case) for case in CASES} | {("unique_incremental",f):fixture("unique_incremental",f) for f in ("PREDICTION","RAW_ALPHA","SIGNAL")}


def measure(plan,data):
    return _scientific_documents(plan,data,code_identity=CODE.to_record())[0]


def rebind(plan,*,data=None,panel=None,baseline=None,incremental=None,dependence=None,policy=None):
    panel=panel or plan.panel
    if data is not None: panel=replace(panel,snapshot=panel_snapshot(data),panel_spec_id="")
    baseline=baseline or plan.baseline
    policy=replace(policy or plan.policy,panel_spec_id=panel.panel_spec_id,baseline_set_id=baseline.baseline_set_id,distinctness_policy_id="")
    return replace(plan,panel=panel,baseline=baseline,incremental=incremental or plan.incremental,dependence=dependence or plan.dependence,policy=policy,m9_plan_id="")


def setup_run(root,plan,data):
    planner=SearchPlanner(root/"g",trial_ledger=TrialLedger(root/"t"),contamination_ledger=ContaminationLedger(root/"i.jsonl"))
    session=session_for(plan,planner)
    cm=CampaignManifest(1,"M9 test",plan.diagnostic_family_id,(session.plan.execution_plan_id,),
        {"method":"DESCRIPTIVE_ONLY","attempts_per_plan":2,"parent_campaign_id":None},"2026-01-02T00:00:00Z","REGISTERED")
    register_m9_campaign(planner,cm,{session.plan.execution_plan_id:(plan,session,data,assumptions())})
    return planner,session,cm


@pytest.mark.parametrize("case,expected",[("duplicate","REDUNDANT"),("joint_span","REDUNDANT"),("shared_driver","DISTINCT"),
    ("unique_incremental","DISTINCT"),("false_diversifier","INSUFFICIENT_EVIDENCE"),("train_only","INSUFFICIENT_EVIDENCE")])
def test_registered_scientific_cases(examples,case,expected):
    plan,data=examples[case,"FACTOR"]
    docs=measure(plan,data)
    decision=docs["decision/distinctness.json"]["payload"]
    row=decision["scopes"]["ALL"]
    assert row["classification"]==expected
    assert set(decision["scopes"])=={"ALL","REGIME:NORMAL","REGIME:STRESS"}
    if case=="shared_driver":
        assert row["raw_correlation"]>.98 and abs(row["residual_correlation"])<.2
    if case=="joint_span":
        assert abs(row["raw_correlation"])<.2 and row["baseline_explained_fraction"]>.999
    if case=="train_only": assert row["incremental_oos_mse"]<0
    if case=="false_diversifier":
        stress=decision["scopes"]["REGIME:STRESS"]
        assert stress["raw_correlation"]>.99 and row["classification"]!="DISTINCT"
    assert docs["audit/multiplicity.json"]["comparison_count"]>4
    assert docs["audit/multiplicity.json"]["p_values"] is None


@pytest.mark.parametrize("family",["FACTOR","PREDICTION","RAW_ALPHA","SIGNAL"])
def test_typed_source_authority_and_semantics(examples,family):
    plan,data=examples["unique_incremental",family]
    _validate_data(plan,data)
    rows=adapt_observations(plan.panel,data)
    assert len(rows)==432 and all(r["observation_id"] and r["available_time"]>=r["evaluation_time"] for r in rows)
    docs=measure(plan,data)
    assert docs["decision/distinctness.json"]["payload"]["panel_family"]==family
    if family=="SIGNAL":
        values=docs["diagnostics/correlation-matrices.json"]["ALL"]["PEARSON"]
        assert all(v=="NOT_APPLICABLE_DIRECTION" for row in values["status_matrix"] for v in row)
        activation=next(iter(docs["diagnostics/activation-overlap.json"]["ALL"].values()))
        assert {"joint_active","A_only","B_only","neither","opposite_direction","one_missing"}<=set(activation["counts"])
    else:
        matrices=docs["diagnostics/correlation-matrices.json"]["ALL"]
        assert set(matrices)=={"PEARSON","SPEARMAN"}
        assert len(matrices["PEARSON"]["values"])==len(plan.panel.components)


@pytest.mark.parametrize("family",["ALPHA_RETURN","PNL","POLICY_RESPONSE","PORTFOLIO_WEIGHTS"])
def test_deferred_panel_guards(examples,family):
    with pytest.raises(DiscoveryValidationError): replace(examples["duplicate","FACTOR"][0].panel,family=family,panel_spec_id="")
    guard=AlphaCorrelationEvidence.pre_d7(code_identity=CODE.to_record(),created_at="2026-01-02T00:00:00Z")
    with pytest.raises(DiscoveryValidationError): replace(guard,metrics={"signal_as_return":1},evidence_id="")


def test_matrix_reuses_existing_math_and_common_oos(examples):
    plan,data=examples["unique_incremental","FACTOR"]
    docs=measure(plan,data)
    aligned=align_panel(plan.panel,data)
    a,b=plan.incremental.reference_id,plan.incremental.candidate_id
    rows=[r for r in aligned.rows if r["target_time"]>=at(90000)]
    expected=correlation_estimate([r["legs"][a]["value"] for r in rows],[r["legs"][b]["value"] for r in rows],kind="PEARSON",minimum_samples=10)
    pair=docs["diagnostics/conditional.json"]["scopes"]["ALL"]["pairs"]["|".join(sorted((a,b)))]
    assert pair["estimates"]["PEARSON"]["estimate"]==expected.estimate
    nested=docs["diagnostics/nested-models.json"]["ALL"]
    assert len(nested["models"])==4
    assert {m["evaluation_samples"] for m in nested["models"]}=={nested["common_evaluation_samples"]}
    inc=docs["diagnostics/residualization.json"]["scopes"]["ALL"]
    assert len(inc["common_evaluation_times"])==nested["common_evaluation_samples"]
    assert max(inc["common_train_times"])<min(inc["common_evaluation_times"])


def test_missingness_quality_coverage_and_strict_policy(examples):
    plan,data=examples["duplicate","FACTOR"]
    aligned=align_panel(plan.panel,data)
    c=plan.incremental.candidate_id
    assert aligned.audit["legs"][c]["drop_reasons"]["MISSING_SOURCE"]==2
    assert aligned.audit["legs"][plan.incremental.reference_id]["drop_reasons"]["QUALITY_REJECTED"]==1
    damaged=copy.deepcopy(data)
    damaged["observations"]=[r for r in damaged["observations"] if r["feature_id"]!=c or r["evaluation_time"]>=at(40000)]
    audit=align_panel(plan.panel,damaged).audit
    assert audit["legs"][c]["n_dropped"]>=30
    assert any(v["A_only"] or v["B_only"] for v in audit["availability_overlap"].values())
    permissive=replace(plan.panel,quality_policy="CONSERVATIVE_ALLOW_DEGRADED",panel_spec_id="")
    accepted=align_panel(permissive,data)
    assert accepted.rows[91]["legs"][plan.incremental.reference_id]["source"]["quality"]=="DEGRADED"
    assert accepted.rows[91]["legs"][plan.incremental.reference_id]["status"]=="AVAILABLE"
    strict=rebind(plan,panel=replace(plan.panel,missingness_policy="STRICT_COMPLETE",panel_spec_id=""))
    docs=measure(strict,data)
    assert all(v["classification"]=="INSUFFICIENT_EVIDENCE" for v in docs["decision/distinctness.json"]["payload"]["scopes"].values())


@pytest.mark.parametrize("method",["EXACT_EVALUATION_TIME","BACKWARD_ASOF"])
def test_causal_alignment_delayed_stale_and_ambiguity(examples,method):
    plan,data=examples["duplicate","FACTOR"]
    c=plan.incremental.candidate_id
    damaged=copy.deepcopy(data)
    row=next(r for r in damaged["observations"] if r["feature_id"]==c and r["evaluation_time"]==at(100000))
    delayed=replace(factor_record(row),available_time=at(101500),factor_observation_id="")
    damaged["observations"][damaged["observations"].index(row)]=delayed.to_record()
    alignment=replace(plan.panel.alignment,method=method,max_age_us={cid:500000 for cid in plan.panel.components},alignment_policy_id="")
    panel=replace(plan.panel,alignment=alignment,panel_spec_id="")
    result=align_panel(panel,damaged)
    leg=result.rows[90]["legs"][c]
    assert leg["value"] is None
    assert leg["source"] is None or leg["source"]["available_time"]<=result.rows[90]["target_time"]
    same=next(r for r in damaged["observations"] if r["feature_id"]==c and r["evaluation_time"]==at(110000))
    damaged["observations"].append(replace(factor_record(same),value=999.,factor_observation_id="").to_record())
    result=align_panel(panel,damaged)
    assert result.rows[100]["legs"][c]["status"]=="AMBIGUOUS"


def test_same_time_order_and_future_prefix(examples):
    plan,data=examples["duplicate","FACTOR"]
    changed=copy.deepcopy(data)
    changed["observations"].reverse()
    assert align_panel(plan.panel,data)==align_panel(plan.panel,changed)
    original=next(r for r in data["observations"] if r["value"] is not None)
    future=replace(factor_record(original),evaluation_time=at(200000),available_time=at(200000),value=123456.,factor_observation_id="")
    augmented=panel_data(data["family"],[*data["observations"],future.to_record()],start=data["start"],end=data["end"],outcomes=data["outcomes"],
        regimes=data["regimes"],ancestry=data["ancestry"],authorities=data["authorities"])
    assert augmented==data
    assert measure(plan,data)==measure(plan,augmented)


@pytest.mark.parametrize("change",["instrument","units","horizon","hidden_component"])
def test_scope_substitution(examples,change):
    plan,data=examples["unique_incremental","PREDICTION"]
    bad=copy.deepcopy(data)
    from backtest.alpha.expression.contracts import PredictionObservation
    row=PredictionObservation.from_record(bad["observations"][0])
    changes={"instrument":{"instrument":instrument("BINANCE","LTCUSDT")},"horizon":{"horizon_seconds":30.},
        "hidden_component":{"model_artifact_id":semantic_id("model-artifact",{"other":True})},"units":{"units":"BPS"}}[change]
    with pytest.raises(DiscoveryValidationError):
        bad["observations"][0]=replace(row,**changes,prediction_observation_id="").to_record()
        adapt_observations(plan.panel,bad)


def test_unit_conversion_requires_explicit_policy(examples):
    plan,data=examples["unique_incremental","RAW_ALPHA"]
    headers=copy.deepcopy(plan.panel.to_record()["components"])
    c=plan.incremental.candidate_id
    headers[c]["units"]="BPS"
    with pytest.raises(DiscoveryValidationError): replace(plan.panel,components=headers,panel_spec_id="")
    explicit=replace(plan.panel,components=headers,normalization="RETURN_TO_DECIMAL",panel_spec_id="")
    from backtest.alpha.expression.contracts import RawAlphaObservation
    modified=copy.deepcopy(data)
    modified["observations"]=[replace(RawAlphaObservation.from_record(r),value=None if r["value"] is None else r["value"]*10000,units="BPS",raw_alpha_observation_id="").to_record()
        if r["raw_alpha_spec_id"]==c else r for r in modified["observations"]]
    first=align_panel(plan.panel,data)
    converted=align_panel(explicit,modified)
    assert [r["legs"][c]["value"] for r in converted.rows]==pytest.approx([r["legs"][c]["value"] for r in first.rows],nan_ok=True)


def test_expost_regime_guard(examples):
    plan,data=examples["duplicate","FACTOR"]
    ex=replace(plan.panel.regime,causality_class="DESCRIPTIVE_EX_POST",regime_runtime_id="")
    with pytest.raises(DiscoveryValidationError): replace(plan.panel,regime=ex,panel_spec_id="")
    descriptive=replace(plan.panel,regime=ex,regime_interpretation="DESCRIPTIVE_ONLY",panel_spec_id="")
    assert descriptive.panel_spec_id!=plan.panel.panel_spec_id
    changed=copy.deepcopy(data)
    changed["regimes"][0]["causality_class"]="DESCRIPTIVE_EX_POST"
    from backtest.alpha.search.contracts import RegimeObservation
    changed["regimes"][0]=replace(RegimeObservation.from_record(data["regimes"][0]),causality_class="DESCRIPTIVE_EX_POST",regime_observation_id="").to_record()
    with pytest.raises(DiscoveryValidationError): align_panel(plan.panel,changed)


def test_training_fit_not_changed_by_evaluation_perturbation(examples):
    plan,data=examples["shared_driver","FACTOR"]
    original=measure(plan,data)["diagnostics/residualization.json"]["scopes"]["ALL"]
    changed=copy.deepcopy(data)
    changed["observations"]=[replace(factor_record(r),value=r["value"]*2,factor_observation_id="").to_record()
        if r["value"] is not None and r["evaluation_time"]>=at(90000) else r for r in changed["observations"]]
    new=measure(plan,changed)["diagnostics/residualization.json"]["scopes"]["ALL"]
    assert original["nested_coefficients"]==new["nested_coefficients"]
    assert {k:v["coefficients"] for k,v in original["nuisance_fits"].items()}=={k:v["coefficients"] for k,v in new["nuisance_fits"].items()}
    with pytest.raises(DiscoveryValidationError): ResidualizationPolicy(plan.baseline.component_ids,at(100000),at(90000))


@pytest.mark.parametrize("mutation",["policy","baseline","window","confidence","alignment"])
def test_policy_dimensions_change_identity(examples,mutation):
    plan,data=examples["joint_span","FACTOR"]
    if mutation=="policy": updated=rebind(plan,policy=replace(plan.policy,minimum_incremental_mse=.1,distinctness_policy_id=""))
    elif mutation=="baseline":
        baseline=replace(plan.baseline,component_ids=tuple(reversed(plan.baseline.component_ids)),baseline_set_id="")
        split=ResidualizationPolicy(tuple(v for v in baseline.component_ids if v!=plan.incremental.reference_id),at(73000),at(90000),20,10)
        inc=replace(plan.incremental,residualization_policy={**split.semantic_payload(),"policy_id":split.policy_id},incremental_spec_id="")
        updated=rebind(plan,baseline=baseline,incremental=inc)
    elif mutation in {"window","confidence"}:
        field="rolling_policy" if mutation=="window" else "confidence_policy"
        values=dict(getattr(plan.dependence,field))
        values["duration_seconds" if mutation=="window" else "random_seed"]=48 if mutation=="window" else 42
        updated=rebind(plan,dependence=replace(plan.dependence,**{field:values},dependence_spec_id=""))
    else: updated=rebind(plan,panel=replace(plan.panel,alignment=replace(plan.panel.alignment,method="BACKWARD_ASOF",alignment_policy_id=""),panel_spec_id=""))
    assert updated.m9_plan_id!=plan.m9_plan_id
    assert measure(updated,data)["decision/distinctness.json"]["distinctness_decision_id"]!=measure(plan,data)["decision/distinctness.json"]["distinctness_decision_id"]


@pytest.mark.parametrize("kind",["future_target","outcome_scope","plan_substitution"])
def test_invalid_attempts_remain_accounted(examples,tmp_path,kind):
    plan,data=examples["duplicate","FACTOR"]
    planner,session,cm=setup_run(tmp_path,plan,data)
    altered=copy.deepcopy(data)
    if kind=="future_target": altered["outcomes"][0]["target_observation_time"]=at(999999)
    elif kind=="outcome_scope": altered["outcomes"][0]["feature_id"]=semantic_id("feature",{"wrong":True})
    else: plan=rebind(plan,policy=replace(plan.policy,version="2",distinctness_policy_id=""))
    with pytest.raises(DiscoveryValidationError): run_m9(plan,altered,planner=planner,session=session,campaign_id=cm.campaign_id,output_root=tmp_path/"bad",audit_time="2026-01-02T00:01:00Z")
    assert planner.trials.records()[-1].status.value=="INVALID"
    assert _journal(planner,"results").records()[-1].payload["status"]=="INVALID"


def test_repeat_attempt_contamination_and_budget(examples,tmp_path):
    plan,data=examples["duplicate","FACTOR"]
    planner,session,cm=setup_run(tmp_path,plan,data)
    for n in range(2):
        current=session if n==0 else session_for(plan,planner)
        run_m9(plan,data,planner=planner,session=current,campaign_id=cm.campaign_id,output_root=tmp_path/str(n),audit_time=f"2026-01-02T00:0{n+1}:00Z")
        verify_m9_bundle(tmp_path/str(n),planner=planner)
    assert [t.trial_sequence for t in planner.trials.records()]==[1,2]
    assert json_record(tmp_path/"1","audit/provenance.json")["contamination_class"]=="PREVIOUSLY_SEEN"
    verify_m9_bundle(tmp_path/"0",planner=planner)
    with pytest.raises(DiscoveryValidationError): run_m9(plan,data,planner=planner,session=session_for(plan,planner),campaign_id=cm.campaign_id,output_root=tmp_path/"2",audit_time="2026-01-02T00:03:00Z")
    assert len(planner.trials.records())==2


def test_environment_failure_aborted(examples,tmp_path,monkeypatch):
    plan,data=examples["duplicate","FACTOR"]
    planner,session,cm=setup_run(tmp_path,plan,data)
    from backtest.alpha.diagnostics import artifacts
    def fail(*args,**kwargs): raise OSError("synthetic disk interruption")
    monkeypatch.setattr(artifacts,"_scientific_documents",fail)
    with pytest.raises(OSError): run_m9(plan,data,planner=planner,session=session,campaign_id=cm.campaign_id,output_root=tmp_path/"out",audit_time="2026-01-02T00:01:00Z")
    assert planner.trials.records()[0].status.value=="ABORTED"


@pytest.fixture(scope="module")
def published(tmp_path_factory):
    root=tmp_path_factory.mktemp("m9")
    return root,campaign(root/"campaign")


def planner_at(root):
    return SearchPlanner(root/"governance",trial_ledger=TrialLedger(root/"trials"),contamination_ledger=ContaminationLedger(root/"inspections.jsonl"))


def test_campaign_preserves_all_results(published):
    root,result=published
    assert result["trials"]==9 and result["orders"]==0
    assert len(result["results"])==9
    assert {v["name"] for v in result["results"]}=={c+"-factor" for c in CASES}|{"unique_incremental-"+f for f in ("prediction","raw_alpha","signal")}
    for row in result["results"]:
        verify_m9_bundle(root/"campaign"/row["name"],planner=planner_at(root/"campaign"))


@pytest.mark.parametrize("member",["inputs/panel-specs.json","evidence/redundancy.json","inputs/distinctness-policy.json","decision/distinctness.json","alignment/panel-alignment.json"])
def test_tampering_fails(published,tmp_path,member):
    source=published[0]/"campaign"
    destination=tmp_path/"copy"
    shutil.copytree(source/"duplicate-factor",destination)
    path=destination/member
    path.write_bytes(path.read_bytes()+b" ")
    with pytest.raises(DiscoveryValidationError): verify_m9_bundle(destination,planner=planner_at(source))


@pytest.mark.parametrize("reference",["../escape.json","C:"+"/escape.json","inputs\\escape.json"])
def test_publication_containment(published,tmp_path,reference):
    source=published[0]/"campaign"
    target=tmp_path/"bundle"
    shutil.copytree(source/"duplicate-factor",target)
    manifest=json_record(target,"manifest.json")
    manifest["files"][reference]="0"*64
    manifest["m9_bundle_id"]=semantic_id("m9-bundle",{k:v for k,v in manifest.items() if k!="m9_bundle_id"})
    (target/"manifest.json").write_bytes(canonical_json_bytes(manifest))
    with pytest.raises(DiscoveryValidationError): verify_m9_bundle(target,planner=planner_at(source))


def test_model_bytes_and_lineage_cannot_be_substituted(examples):
    plan,data=examples["unique_incremental","PREDICTION"]
    modified=copy.deepcopy(data)
    aid=next(iter(modified["authorities"]["models"]))
    modified["authorities"]["models"][aid]["model_bytes"]+=" "
    with pytest.raises(DiscoveryValidationError): verify_panel_sources(plan.panel,modified)
    modified=copy.deepcopy(data)
    modified["ancestry"]["FACTOR"]=[]
    with pytest.raises(DiscoveryValidationError): factual_lineage(modified)
    assert factual_lineage(data)==factual_lineage(examples["unique_incremental","RAW_ALPHA"][1])


def test_fresh_process_registration_order_determinism(published,tmp_path):
    output=subprocess.run([sys.executable,"-m","backtest.alpha.diagnostics.example","--output",str(tmp_path/"fresh"),"--reverse"],
        check=True,capture_output=True,text=True)
    assert json.loads(output.stdout)==json.loads(json.dumps(published[1]))


def test_m7_authenticates_insufficient_diagnostics(tmp_path):
    from backtest.alpha.diagnostics.integration_example import campaign as integration
    result=integration(tmp_path/"bridge")
    assert result["authenticated_m9_links"]==3
    assert result["stage"]=="EVIDENCE_INCOMPLETE"
    assert result["preserved_contamination"]=="PREVIOUSLY_SEEN"
    assert result["orders"]==0


def test_public_api_identity():
    import backtest.api as api
    assert api.DiagnosticPanelSpec is DiagnosticPanelSpec
    assert api.run_m9 is run_m9


def test_external_registry_tampering_fails(published,tmp_path):
    destination=tmp_path/"campaign"
    shutil.copytree(published[0]/"campaign",destination)
    evidence=json_record(destination/"duplicate-factor","evidence/redundancy.json")[0]
    path=destination/"governance/m9-f2r0-registry"/(evidence["evidence_id"].replace(":","--",1)+".json")
    path.write_bytes(path.read_bytes()+b" ")
    with pytest.raises(DiscoveryValidationError,match="F2R0 evidence registry"):
        verify_m9_bundle(destination/"duplicate-factor",planner=planner_at(destination))


def test_no_overwrite_or_post_exposure_family_reset(examples,tmp_path):
    plan,data=examples["duplicate","FACTOR"]
    planner,session,cm=setup_run(tmp_path,plan,data)
    target=tmp_path/"out"
    run_m9(plan,data,planner=planner,session=session,campaign_id=cm.campaign_id,output_root=target,audit_time="2026-01-02T00:01:00Z")
    with pytest.raises(DiscoveryValidationError,match="cannot overwrite"):
        run_m9(plan,data,planner=planner,session=session_for(plan,planner),campaign_id=cm.campaign_id,output_root=target,audit_time="2026-01-02T00:02:00Z")
    renamed=replace(plan,diagnostic_family_id="RENAMED_AFTER_EXPOSURE",m9_plan_id="")
    new_session=session_for(renamed,planner)
    new_campaign=replace(cm,family=renamed.diagnostic_family_id,study_execution_plan_ids=(new_session.plan.execution_plan_id,),
        created_at_utc="2026-01-02T00:03:00Z",campaign_id="")
    with pytest.raises(DiscoveryValidationError,match="family reset"):
        register_m9_campaign(planner,new_campaign,{new_session.plan.execution_plan_id:(renamed,new_session,data,assumptions())},
            prior_inspection_ids=[v.inspection_id for v in planner.contamination.records()])
    assert len(planner.trials.records())==1


def test_unknown_freshness_and_reused_publications(examples):
    plan,data=examples["duplicate","FACTOR"]
    cid=plan.incremental.reference_id
    changed=copy.deepcopy(data)
    row=next(r for r in changed["observations"] if r["feature_id"]==cid and r["evaluation_time"]==at(100000))
    changed["observations"][changed["observations"].index(row)]=replace(factor_record(row),source_age_time=None,factor_observation_id="").to_record()
    assert align_panel(plan.panel,changed).rows[90]["legs"][cid]["status"]=="UNKNOWN_FRESHNESS"
    changed=copy.deepcopy(data)
    retained={at((n+10)*1000) for n in range(0,144,8)}
    changed["observations"]=[r for r in changed["observations"] if r["feature_id"]!=cid or r["evaluation_time"] in retained]
    alignment=replace(plan.panel.alignment,method="BACKWARD_ASOF",max_age_us={c:10000000 for c in plan.panel.components},alignment_policy_id="")
    updated=rebind(plan,panel=replace(plan.panel,alignment=alignment,panel_spec_id=""))
    docs=measure(updated,changed)
    key="|".join(sorted((cid,plan.incremental.candidate_id)))
    effective=docs["diagnostics/conditional.json"]["scopes"]["ALL"]["pairs"][key]["effective_sample"]
    assert effective["conservative_effective_sample_count"]<=8


def test_registered_label_leak_is_invalid_not_just_digest_failure(examples,tmp_path):
    plan,data=examples["duplicate","FACTOR"]
    split=ResidualizationPolicy(tuple(plan.incremental.residualization_policy["baseline_spec_ids"]),at(90000),at(91000),20,10)
    bad=rebind(plan,incremental=replace(plan.incremental,residualization_policy={**split.semantic_payload(),"policy_id":split.policy_id},incremental_spec_id=""))
    planner,session,cm=setup_run(tmp_path,bad,data)
    with pytest.raises(DiscoveryValidationError,match="training label leaks"):
        run_m9(bad,data,planner=planner,session=session,campaign_id=cm.campaign_id,output_root=tmp_path/"out",audit_time="2026-01-02T00:01:00Z")
    assert planner.trials.records()[0].status.value=="INVALID"


def test_constant_input_is_completed_insufficient(examples,tmp_path):
    plan,data=examples["duplicate","FACTOR"]
    changed=copy.deepcopy(data)
    cid=plan.incremental.candidate_id
    changed["observations"]=[replace(factor_record(r),value=3.,missing_reason="AVAILABLE",factor_observation_id="").to_record() if r["feature_id"]==cid else r for r in changed["observations"]]
    updated=rebind(plan,data=changed)
    planner,session,cm=setup_run(tmp_path,updated,changed)
    manifest=run_m9(updated,changed,planner=planner,session=session,campaign_id=cm.campaign_id,output_root=tmp_path/"out",audit_time="2026-01-02T00:01:00Z")
    verify_m9_bundle(tmp_path/"out",planner=planner)
    assert planner.trials.records()[0].status.value=="COMPLETED"
    decision=json_record(tmp_path/"out","decision/distinctness.json")["payload"]
    assert decision["scopes"]["ALL"]["classification"]=="INSUFFICIENT_EVIDENCE"


def test_target_instrument_cannot_be_reinterpreted(examples,tmp_path):
    plan,data=examples["duplicate","FACTOR"]
    updated=rebind(plan,incremental=replace(plan.incremental,target_instrument=instrument("BINANCE","ETHUSDT").to_record(),incremental_spec_id=""))
    with pytest.raises(DiscoveryValidationError,match="target feature/instrument"):
        setup_run(tmp_path,updated,data)


def test_delayed_signal_sources_replay_exact_callbacks(examples):
    from backtest.alpha.expression.signal_graph import SignalGraphSpec,SignalRuntime
    from backtest.alpha.expression.contracts import RawAlphaObservation
    plan,data=examples["unique_incremental","SIGNAL"]
    altered=copy.deepcopy(data)
    old_gid=next(iter(altered["authorities"]["signal_graphs"]))
    source=altered["authorities"]["signal_graphs"].pop(old_gid)
    original=SignalGraphSpec.from_record(source["graph"])
    old_cid=original.nodes[0].signal_node_id
    graph=replace(original,nodes=(replace(original.nodes[0],delay_us=500000,signal_node_id=""),),signal_graph_id="")
    new_cid=graph.nodes[0].signal_node_id
    runtime=SignalRuntime(graph)
    raw=[RawAlphaObservation.from_record(r) for r in altered["ancestry"]["RAW_ALPHA"] if r["raw_alpha_spec_id"]==graph.raw_alpha_specs[0].raw_alpha_spec_id]
    for t in source["evaluation_times"]: runtime.evaluate(evaluation_time=t,raw_alphas=[r for r in raw if r.evaluation_time==t])
    altered["observations"]=[r for r in altered["observations"] if r["signal_graph_id"]!=old_gid]+[s.to_record() for s in runtime.observations]
    altered["authorities"]["signal_graphs"][graph.signal_graph_id]={"graph":graph.to_record(),"evaluation_times":source["evaluation_times"]}
    components=copy.deepcopy(plan.panel.to_record()["components"])
    header=components.pop(old_cid)
    header["source"]["signal_graph_id"]=graph.signal_graph_id
    components[new_cid]=header
    ages=dict(plan.panel.alignment.max_age_us)
    ages[new_cid]=ages.pop(old_cid)
    panel=replace(plan.panel,components=components,alignment=replace(plan.panel.alignment,max_age_us=ages,alignment_policy_id=""),panel_spec_id="")
    verify_panel_sources(panel,altered)
