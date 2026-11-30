"""Exact external M7/M8/M9 authorities, fully verified before formal consumption."""
from pathlib import Path, PurePosixPath
from functools import lru_cache
import json

import backtest
from backtest.discovery.code_provenance import research_operation
from backtest.alpha.evidence.storage import hashes,json_record,verify_files,write_json
from backtest.alpha.expression.artifacts import verify_expression_bundle
from backtest.alpha.expression.runtime import AlphaExpressionSpec
from backtest.alpha.expression.contracts import RawAlphaObservation,factor_record
from backtest.alpha.diagnostics import verify_m9_bundle
from backtest.alpha.diagnostics.panels import factual_lineage
from backtest.alpha.search.governance import SearchPlanner
from backtest.alpha.search.contracts import require
from backtest.discovery.data.models import ObservationEnvelope
from backtest.discovery.identity import canonical_json_bytes,semantic_id
from backtest.discovery.trial_ledger import TrialLedger,ContaminationLedger
from backtest.factors.registry import FactorRegistry
from backtest.discovery.code_provenance import runtime_code
from backtest.replay.contracts import SimulationEvent,timestamp
from backtest.replay.sources import EventReplaySource
from .contracts import LABELS


def path(root,reference):
    require(isinstance(reference,str) and bool(reference) and "\\" not in reference and ":" not in reference and
        not PurePosixPath(reference).is_absolute() and (reference=="." or all(v not in {".",".."} for v in reference.split("/"))),"unsafe authority reference")
    base=Path(root).resolve()
    result=(base/reference).resolve()
    require(result.is_relative_to(base) and result.exists(),"authority escapes root or is missing")
    return result


def planner_at(root,locations):
    return SearchPlanner(path(root,locations["governance"]),trial_ledger=TrialLedger(path(root,locations["trials"])),
        contamination_ledger=ContaminationLedger(path(root,locations["inspections"])))


def write_source_authority(root,locations,*,kind):
    """Seal an explicit bounded synthetic upstream root; no facts are copied."""
    root=Path(root)
    require(kind in {"M8_EXPRESSION","M9_DIAGNOSTICS"},"unknown upstream authority")
    members=[p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]
    body=dict(kind=kind,labels=LABELS,locations=locations,files=hashes(root,members))
    body["source_authority_id"]=semantic_id("combination-source-authority",body)
    write_json(root/"authority.json",body)
    return body


def _open(root,reference):
    target=path(root,reference)
    doc=json_record(target.parent,target.name)
    require(set(doc)=={"kind","labels","locations","files","source_authority_id"} and tuple(doc["labels"])==LABELS and
        doc["source_authority_id"]==semantic_id("combination-source-authority",{k:v for k,v in doc.items() if k!="source_authority_id"}),"upstream authority identity mismatch")
    inventory={p.relative_to(target.parent).as_posix() for p in target.parent.rglob("*") if p.is_file() and p!=target}
    require(inventory==set(doc["files"]),"source seal must bind the complete authority inventory")
    verify_files(target.parent,doc["files"])
    return target.parent,doc


@lru_cache(maxsize=16)
def _verified_expression(base,authority_id,code_digest,locations):
    """Cache expensive replay only after every sealed member is rehashed by _open.

    A changed byte, authority or installed implementation never hits this entry.
    Return immutable JSON bytes so callers cannot mutate verified cache state.
    """
    loc=json.loads(locations)
    factual=json_record(base,loc["events"])
    source=EventReplaySource.synthetic([SimulationEvent(ObservationEnvelope.from_record(v["fact"]),v["quality"],tuple(v["quality_reasons"])) for v in factual])
    manifest=verify_expression_bundle(path(base,loc["expression"]),source=source,registry=FactorRegistry(path(base,loc["registry"]),Path(backtest.__file__).parent),
        promotion_root=path(base,loc["promotion"]),artifact_roots={k:path(base,v) for k,v in loc["evidence_roots"].items()},
        model_fit_root=path(base,loc["model_fit"]),planner=planner_at(base,loc))
    return canonical_json_bytes(manifest)


@lru_cache(maxsize=16)
def _verified_diagnostics(base,authority_id,code_digest,locations):
    loc=json.loads(locations)
    return canonical_json_bytes(verify_m9_bundle(path(base,loc["bundle"]),planner=planner_at(base,loc)))


@research_operation
def authenticate_sources(spec,*,root,source_references,m9_references):
    require(set(source_references)=={c.source_authority_id for c in spec.channels},"source authority inventory mismatch")
    require(set(m9_references)=={v for c in spec.channels for v in c.m9_bundle_ids},"M9 evidence inventory mismatch")
    require(len(source_references)<=8 and len(m9_references)<=16,"source authority capacity")
    rows,ancestry,events,factors=[],{"PREDICTION":{},"FACTOR":{}},{},{}
    inspections,lineages={},{}
    expressions={}
    manifests={}
    for aid,reference in sorted(source_references.items()):
        base,authority=_open(root,reference)
        require(authority["kind"]=="M8_EXPRESSION" and authority["source_authority_id"]==aid,"source authority substitution")
        loc=authority["locations"]
        require(set(loc)=={"expression","promotion","evidence_roots","model_fit","governance","trials","inspections","registry","events"},"M8 authority location schema")
        planner=planner_at(base,loc)
        factual=json_record(base,loc["events"])
        require(0<len(factual)<=10000,"bounded synthetic replay required")
        source=EventReplaySource.synthetic([SimulationEvent(ObservationEnvelope.from_record(v["fact"]),v["quality"],tuple(v["quality_reasons"])) for v in factual])
        expression_root=path(base,loc["expression"])
        sm=json.loads(_verified_expression(str(base.resolve()),aid,runtime_code(),canonical_json_bytes(loc)))
        expression=AlphaExpressionSpec.from_record(json_record(expression_root,"inputs/alpha-expression.json"))
        expressions[aid]=expression
        manifests[aid]=sm
        wanted={c.raw_alpha.raw_alpha_spec_id for c in spec.channels if c.source_authority_id==aid}
        rows.extend(RawAlphaObservation.from_record(v) for v in json_record(expression_root,"outputs/raw-alpha.json") if v["raw_alpha_spec_id"] in wanted)
        for layer,name,key in (("PREDICTION","outputs/predictions.json","prediction_observation_id"),("FACTOR","inputs/factor-observations.json","factor_observation_id")):
            for v in json_record(expression_root,name): ancestry[layer][v[key]]=v
        events.update({e.event_id:e for e in source})
        for row in json_record(expression_root,"inputs/factor-observations.json"): factors[row["factor_observation_id"]]=factor_record(row)
        inspections.update({v.inspection_id:v for v in planner.contamination.records()})
        lineages.update({v.entry_id:v for v in planner.lineages.records()})
    for channel in spec.channels:
        expression=expressions[channel.source_authority_id]
        require(channel.expression_bundle_id==manifests[channel.source_authority_id]["expression_bundle_id"] and
            channel.alpha_expression_id==expression.alpha_expression_id and channel.candidate_v2_id==expression.candidate_v2_id and
            channel.model_artifact_id==expression.model_runtime.model_artifact_id and channel.model_runtime_id==expression.model_runtime.model_runtime_id and
            channel.raw_alpha in expression.signal_graph.raw_alpha_specs,"channel M7/M8 authority substitution")
    diagnostics={}
    from backtest.alpha.diagnostics.contracts import M9ResearchPlan
    for bid,reference in sorted(m9_references.items()):
        base,authority=_open(root,reference)
        require(authority["kind"]=="M9_DIAGNOSTICS","M9 authority required")
        loc=authority["locations"]
        require(set(loc)=={"bundle","governance","trials","inspections"},"M9 authority location schema")
        planner=planner_at(base,loc)
        bundle=path(base,loc["bundle"])
        manifest=json.loads(_verified_diagnostics(str(base.resolve()),authority["source_authority_id"],runtime_code(),canonical_json_bytes(loc)))
        require(manifest["m9_bundle_id"]==bid,"M9 bundle substitution")
        plan=M9ResearchPlan.from_record(json_record(bundle,"inputs/diagnostic-plan.json"))
        require(plan.panel.family=="RAW_ALPHA" and plan.panel.regime_interpretation=="CAUSAL_ONLINE","M10 requires causal RawAlpha diagnostic scope")
        data=json_record(bundle,"inputs/panel-data.json")
        actual={r.raw_alpha_observation_id:r.to_record() for r in rows}
        require(all(v["raw_alpha_observation_id"] in actual and canonical_json_bytes(v)==canonical_json_bytes(actual[v["raw_alpha_observation_id"]]) for v in data["observations"]),"M9 evidence is not from authenticated source expressions")
        decision=json_record(bundle,"decision/distinctness.json")["payload"]
        diagnostics[bid]=dict(plan=plan.to_record(),decision=decision,decision_id=manifest["decision_id"])
        inspections.update({v.inspection_id:v for v in planner.contamination.records()})
        lineages.update({v.entry_id:v for v in planner.lineages.records()})
    for channel in spec.channels:
        require(not spec.eligibility.require_m9 or channel.m9_bundle_ids,"required M9 channel evidence missing")
        for bid,did in zip(channel.m9_bundle_ids,channel.m9_decision_ids):
            doc=diagnostics[bid]
            require(doc["decision_id"]==did and doc["decision"]["candidate_id"]==channel.raw_alpha.raw_alpha_spec_id and all(v["classification"] in spec.eligibility.allowed_distinctness for v in doc["decision"]["scopes"].values()),"M9 candidate/eligibility mismatch")
    return dict(rows=tuple(sorted({r.raw_alpha_observation_id:r for r in rows}.values(),key=lambda r:(r.evaluation_time,r.raw_alpha_spec_id,r.raw_alpha_observation_id))),
        ancestry={k:list(v.values()) for k,v in ancestry.items()},events=tuple(sorted(events.values(),key=lambda e:(e.available_time,e.event_id))),factors=tuple(factors.values()),
        diagnostics=diagnostics,inspections=tuple(inspections.values()),lineages=tuple(lineages.values()),manifests=manifests)


def inherit_exposure(planner,authenticated):
    # Only existing ancestry/inspection authorities are imported; upstream trial
    # sequences remain owned by their original, independently verified ledgers.
    for row in sorted(authenticated["lineages"],key=lambda r:r.entry_id): planner.lineages.append(row)
    for row in sorted(authenticated["inspections"],key=lambda r:r.inspection_id): planner.contamination.record(row)


def lineage(authenticated,rows,outcomes):
    return factual_lineage(dict(family="RAW_ALPHA",observations=[r.to_record() for r in rows],ancestry=authenticated["ancestry"],regimes=[],outcomes=[o.to_record() for o in outcomes]))
