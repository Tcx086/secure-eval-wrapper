"""Negative/insufficient M9 evidence authenticated by the unchanged M7 gate."""
from dataclasses import replace
import hashlib
from pathlib import Path
import shutil

from backtest.discovery.code_provenance import research_operation
from backtest.alpha.architecture import EvidenceGraphSpec,EvidenceLink
from backtest.alpha.evidence import EvidenceResolver,EvidenceArtifactIndex,write_promotion_bundle,verify_promotion_bundle
from backtest.alpha.evidence.component_graph import derive_requirements
from backtest.alpha.evidence.storage import json_record
from backtest.alpha.expression.example import fixture as m8_fixture
from backtest.alpha.expression.runtime import AlphaExpressionRuntime
from backtest.alpha.expression.artifacts import write_expression_bundle
from backtest.alpha.evidence.search import compiled_identity
from backtest.alpha.search.governance import SearchPlanner
from backtest.discovery.research.candidate_redundancy import ResidualizationPolicy
from backtest.discovery.research.information_coefficient import CorrelationConfidencePolicy,FixedWindowPolicy
from backtest.discovery.research.execution_plan import CampaignManifest
from backtest.discovery.research.outcomes import OutcomeSpec
from backtest.discovery.trial_ledger import TrialLedger,ContaminationLedger
from backtest.replay.example import at
from .contracts import PanelAlignmentPolicy,DiagnosticPanelSpec,BaselineSetSpec,DependenceDiagnosticSpec,IncrementalInformationSpec,DistinctnessPolicySpec,M9ResearchPlan
from .panels import panel_data,panel_snapshot
from .artifacts import register_m9_campaign,run_m9,verify_m9_bundle
from .evidence import write_m9_evidence
from .example import DIMENSIONS,session_for,assumptions


@research_operation
def campaign(root):
    root=Path(root)
    root.mkdir(parents=True,exist_ok=False)
    old=m8_fixture(root/"m8")
    runtime=AlphaExpressionRuntime(old["expression"],**old["authority"],registry=old["registry"])
    runtime.run(old["source"])
    source_manifest=write_expression_bundle(runtime,root/"m8/expression")
    # Fork retained authority bytes into a new explicitly named snapshot before
    # appending M9 events. The sealed M7/M8 roots are never modified.
    planner=SearchPlanner(root/"m9-governance",trial_ledger=TrialLedger(root/"m9-trials"),contamination_ledger=ContaminationLedger(root/"m9-inspections.jsonl"))
    for source,destination in ((old["planner"].lineages.path,planner.lineages.path),
        (old["planner"].trials.trials.path,planner.trials.trials.path),(old["planner"].trials.events.path,planner.trials.events.path),
        (old["planner"].contamination.journal.path,planner.contamination.journal.path)):
        destination.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(source,destination)
    bindings=old["graph"].variant.bindings[:3]
    ids=tuple(b.feature.feature_id for b in bindings)
    rows=[r for r in runtime.factor.observations if r.feature_id in ids]
    _,gids=compiled_identity(old["graph"].variant)
    components={b.feature.feature_id:dict(instrument=b.output_instrument.to_record(),horizon_seconds=1.,representation="FACTOR_VALUE",units="TRADE_PRICE",
        source=dict(implementation_id=b.implementation.implementation_id,binding_id=b.binding_id,factor_graph_id=gids[b.feature.feature_id])) for b in bindings}
    times=tuple(runtime.evaluation_times)
    # No realized label is invented for the short M8 evaluation fixture.
    data=panel_data("FACTOR",rows,start=times[0],end=times[-1],outcomes=(),
        authorities=dict(factors={b.feature.feature_id:dict(binding=b.to_record(),factor_graph_id=gids[b.feature.feature_id]) for b in bindings},models={},raw_alpha={},signal_graphs={}))
    panel=DiagnosticPanelSpec(family="FACTOR",components=components,snapshot=panel_snapshot(data),
        alignment=PanelAlignmentPolicy(method="BACKWARD_ASOF",target_times=times,max_age_us={cid:100000 for cid in ids}))
    baseline=BaselineSetSpec(component_ids=ids[:2],family="FACTOR")
    split=ResidualizationPolicy((ids[0],),times[1],times[2],2,2)
    inc=IncrementalInformationSpec(candidate_id=ids[2],reference_id=ids[1],residualization_policy={**split.semantic_payload(),"policy_id":split.policy_id},
        outcome_spec=OutcomeSpec.from_record(old["graph"].scope.outcome),target_feature_id=ids[0],target_instrument=bindings[0].output_instrument.to_record(),information_cutoff=at(8000))
    dep=DependenceDiagnosticSpec(minimum_samples=2,confidence_policy=CorrelationConfidencePolicy(iterations=8,random_seed=41,block_length=2).to_record(),
        block_policy=FixedWindowPolicy(.1,2,0.,times[2]).to_record(),rolling_policy=FixedWindowPolicy(.1,2,.05,times[2]).to_record(),
        tail_thresholds={cid:{"lower":99.,"upper":110.} for cid in ids})
    policy=DistinctnessPolicySpec(baseline_set_id=baseline.baseline_set_id,panel_spec_id=panel.panel_spec_id,minimum_samples=2,minimum_effective_samples=2,
        minimum_incremental_mse=.01,negligible_incremental_mse=1e-8,redundant_correlation=.95,redundant_residual_correlation=.9,explained_fraction=.999,maximum_tail_cooccurrence=.8)
    plan=M9ResearchPlan(panel=panel,baseline=baseline,dependence=dep,incremental=inc,policy=policy,diagnostic_family_id="M9_M7_BRIDGE_SYNTHETIC_V1",registered_dimensions=DIMENSIONS,
        m7_binding=dict(component_id=ids[2],scope_id=old["graph"].scope.scope_id,expression_bundle_ids=(source_manifest["expression_bundle_id"],)))
    session=session_for(plan,planner)
    cm=CampaignManifest(1,"M9 M7 bridge",plan.diagnostic_family_id,(session.plan.execution_plan_id,),
        {"method":"DESCRIPTIVE_ONLY","attempts_per_plan":1,"parent_campaign_id":None},"2026-01-02T00:00:00Z","REGISTERED")
    register_m9_campaign(planner,cm,{session.plan.execution_plan_id:(plan,session,data,assumptions())},
        prior_inspection_ids=tuple(i.inspection_id for i in planner.contamination.records()))
    publication=run_m9(plan,data,planner=planner,session=session,campaign_id=cm.campaign_id,output_root=root/"diagnostics",audit_time="2026-01-02T00:02:00Z")
    verify_m9_bundle(root/"diagnostics",planner=planner)
    proof=write_m9_evidence(root,"m9-proof.json",bundle_root=root/"diagnostics",planner=planner,graph=old["graph"],expression_roots=(root/"m8/expression",))
    rules={k:tuple(v) for k,v in old["policy"].role_requirements.items()}
    rules["PRIMITIVE"]+=tuple(sorted({"DEPENDENCE_DIAGNOSTIC","REDUNDANCY_DIAGNOSTIC","DISTINCTNESS_CLASSIFICATION"}))
    promotion_policy=replace(old["policy"],role_requirements=rules,promotion_policy_id="")
    closure=derive_requirements(old["graph"],promotion_policy)
    digest=hashlib.sha256((root/"m9-proof.json").read_bytes()).hexdigest()
    links=list(old["evidence"].links)+[EvidenceLink(1,"M9_V1",req,proof["artifact_id"],digest,"SUPPORTED") for req in closure.requirements
        if req.component_id==ids[2] and req.evidence_type in proof["claims"]]
    evidence=EvidenceGraphSpec(1,"M9_V1",closure.requirements,tuple(links),"2026-01-02T00:03:00Z")
    index=EvidenceArtifactIndex(entries={**dict(old["index"].entries),proof["artifact_id"]:dict(root="m9",manifest="m9-proof.json",sha256=digest,family="M9_DIAGNOSTICS")})
    roots={"evidence":root/"m8","m9":root}
    run=EvidenceResolver(index,roots).resolve(old["graph"],promotion_policy,evidence,old["selection"],search_artifact_id=old["search_artifact_id"])
    rows=[v["payload"] for v in run.resolved.payload["links"] if v["payload"]["artifact_type"]=="M9_DIAGNOSTICS"]
    assert rows and all(v["authentication_status"]=="VERIFIED" and v["resolved_assessment"]=="UNSUPPORTED" for v in rows),rows
    write_promotion_bundle(run,root/"m9-promotion")
    verify_promotion_bundle(root/"m9-promotion",artifact_roots=roots)
    return dict(m9_bundle_id=publication["m9_bundle_id"],stage=run.decision.payload["stage"],authenticated_m9_links=len(rows),
        preserved_contamination=json_record(root/"diagnostics","audit/provenance.json")["contamination_class"],orders=0)
