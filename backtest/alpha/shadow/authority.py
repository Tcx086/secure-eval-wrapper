"""Admit research once; retain corruption checks at each Shadow operation boundary."""
import json
import platform
from importlib.metadata import version
from functools import lru_cache
from pathlib import Path

import backtest
from backtest.discovery.code_provenance import research_operation
from backtest.alpha.combination.contracts import CombinationResearchPlan
from backtest.alpha.combination.sources import path, planner_at
from backtest.alpha.economics.contracts import EconomicsResearchPlan
from backtest.alpha.evidence.storage import hashes, json_record
from backtest.alpha.expression.runtime import AlphaExpressionRuntime, AlphaExpressionSpec, AdmittedAlphaExpression, admit_alpha_expression
from backtest.alpha.portfolio_research.artifacts import verify_m12_bundle
from backtest.alpha.portfolio_research.contracts import PortfolioResearchPlan
from backtest.alpha.portfolio_research.sources import authenticate
from backtest.alpha.portfolio_research.governance import registration as portfolio_registration
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.models import EnvironmentIdentity
from backtest.factors.registry import FactorRegistry
from backtest.discovery.code_provenance import runtime_code
from .evaluation import measurements


def environment():
    return EnvironmentIdentity(platform.python_version(),platform.system()+"-"+platform.machine(),
        {name:version(name) for name in ("numpy","pandas","pyarrow","duckdb","PyYAML","pytz")})


def seal(root):
    root = Path(root)
    body = dict(files=hashes(root,[p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]))
    return dict(**body, authority_id=semantic_id("shadow-upstream-authority",body))


@lru_cache(maxsize=4)
def _verified(root, authority_id, code, bundle, locations):
    return canonical_json_bytes(verify_m12_bundle(path(root,bundle),planner=planner_at(root,json.loads(locations)),authority_root=root))


@research_operation
def read_upstream(root, *, bundle, locations, expected_seal=None):
    root = Path(root).resolve()
    current = seal(root)
    require(expected_seal is None or canonical_json_bytes(current) == canonical_json_bytes(expected_seal), "frozen external authority changed")
    manifest = json.loads(_verified(str(root),current["authority_id"],runtime_code(),bundle,canonical_json_bytes(locations)))
    directory = path(root,bundle)
    plan = PortfolioResearchPlan.from_record(json_record(directory,"inputs/portfolio-plan.json"))
    refs = json_record(directory,"inputs/alpha-authority.json")
    auth = authenticate(plan,root=root,references=refs)
    parent_planner=planner_at(root,locations)
    auth["inspections"]+=tuple(parent_planner.contamination.records())
    auth["lineages"]+=tuple(parent_planner.lineages.records())
    provenance=json_record(directory,"audit/search-lineage.json")
    _,registered=portfolio_registration(parent_planner,provenance["search_space_id"],provenance["execution_plan_id"])
    expressions, combinations, economics = {}, {}, {}
    baseline_docs = {}
    latest = max(e.available_time for e in auth["events"])
    rel = lambda p:p.resolve().relative_to(root).as_posix()
    for c in plan.spec.universe.channels:
        ref = refs["channels"][c.portfolio_channel_id]
        m11base = path(root,ref["authority"]).parent
        m11dir = path(m11base,ref["economics"])
        ep = EconomicsResearchPlan.from_record(json_record(m11dir,"inputs/economics-plan.json"))
        erefs = json_record(m11dir,"inputs/alpha-authority.json")
        m10base = path(m11base,erefs["upstream"]).parent
        m10dir = path(m10base,erefs["combination_bundle"])
        cp = CombinationResearchPlan.from_record(json_record(m10dir,"inputs/research-plan.json"))
        combinations[cp.spec.combination_spec_id] = dict(spec=cp.spec.to_record(),artifact=json_record(m10dir,"fit/combination-artifact.json"),
            signal_graph=cp.signal_graph.to_record() if cp.signal_graph else None)
        latest=max(latest,ep.information_cutoff,cp.information_cutoff,auth["authorities"][c.portfolio_channel_id]["risk"]["payload"]["available_time"])
        crefs = json_record(m10dir,"inputs/input-authorities.json")
        market = path(m11base,erefs["market"]).parent
        economics[c.portfolio_channel_id] = dict(plan=ep.to_record(),registry=rel(market/"registry"),qualification=auth["authorities"][c.portfolio_channel_id])
        for channel in cp.spec.channels:
            source = path(m10base,crefs["source_references"][channel.source_authority_id]).parent
            loc = json_record(source,"authority.json")["locations"]
            expression = AlphaExpressionSpec.from_record(json_record(path(source,loc["expression"]),"inputs/alpha-expression.json"))
            eid = expression.alpha_expression_id
            if eid not in expressions:
                admitted = admit_alpha_expression(promotion_root=path(source,loc["promotion"]),
                    artifact_roots={k:path(source,v) for k,v in loc["evidence_roots"].items()},
                    model_fit_root=path(source,loc["model_fit"]),planner=planner_at(source,loc),
                    binding=expression.model_runtime,signal_graph=expression.signal_graph)
                require(admitted.spec == expression, "shadow admission expression substitution")
                expressions[eid] = dict(root=rel(source),locations=loc,spec=expression.to_record(),admitted=admitted.to_record())
            latest = max(latest, *(v["fact"]["available_time"] for v in json_record(source,loc["events"])))
            if eid not in baseline_docs:
                base = path(source,loc["expression"])
                baseline_docs[eid] = {key:json_record(base,name) for key,name in (("factors","inputs/factor-observations.json"),("predictions","outputs/predictions.json"),("raw_alpha","outputs/raw-alpha.json"),("signals","outputs/signals.json"))}
    binding = dict(expressions=expressions,combinations=combinations,economics=economics,
        last_upstream_available_time=latest, candidate_v2_ids=sorted({cid for c in plan.spec.universe.channels for cid in c.candidate_v2_ids}),
        m9_decision_ids=sorted({did for c in plan.spec.universe.channels for did in c.m9_decision_ids}),
        m7_graph_id=plan.m7_graph_id,m7_scope_id=plan.m7_scope_id,
        hypothesis_id=json_record(directory,"inputs/study.json")["hypothesis_id"],primary_expression_id=sorted(expressions)[0],assumptions=registered["assumptions"])
    primary = sorted(expressions)[0]
    docs = baseline_docs[primary]
    chosen = next(c for c in plan.spec.universe.channels if primary in c.alpha_expression_ids)
    binding["primary_economics_channel_id"] = chosen.portfolio_channel_id
    q = auth["authorities"][chosen.portfolio_channel_id]
    docs.update(economics=q["economics"],capacity=list(q["capacity"].values()),states=json_record(directory,"portfolio/states.json"))
    # One registered component per metric: no pooling unlike units/instruments.
    fid = expressions[primary]["spec"]["model_runtime"]["input_policy"]["ordered_feature_ids"][0]
    docs["factors"] = [r for r in docs["factors"] if r["feature_id"] == fid]
    baseline = measurements(docs)
    # Immutable JSON records only: no factor windows, pending predictions or clocks.
    admission = dict(schema_version=2, factual_ids=auth["factual_ids"],
        inspection_ids=sorted({r.inspection_id for r in auth["inspections"]}),
        lineage_ids=sorted({r.entry_id for r in auth["lineages"]}))
    require(set(admission["inspection_ids"]) <= {r.inspection_id for r in parent_planner.contamination.records()} and
        set(admission["lineage_ids"]) <= {r.entry_id for r in parent_planner.lineages.records()}, "upstream admission lineage not retained")
    require(all(e.factual_id for e in auth["events"]), "missing upstream factual authority")
    upstream = dict(seal=current,bundle=bundle,locations=locations,m12_bundle_id=manifest["m12_bundle_id"],portfolio_plan=plan.to_record(),binding=binding,baseline=baseline,admission=admission)
    return upstream, auth


@research_operation
def authenticate_freeze(freeze, root):
    require(freeze.runtime_code == runtime_code(), "shadow semantic runtime code changed; new freeze required")
    require(freeze.environment_identity == environment(), "shadow runtime environment changed; new freeze required")
    require(canonical_json_bytes(seal(root)) == canonical_json_bytes(freeze.upstream["seal"]), "frozen external authority changed")
    require(freeze.upstream["binding"]["last_upstream_available_time"] <= freeze.freeze_information_cutoff, "freeze predates already-visible research facts")
    admitted = freeze.upstream["admission"]
    require(set(admitted) == {"schema_version","factual_ids","inspection_ids","lineage_ids"} and
        admitted["schema_version"] == 2 and bool(admitted["factual_ids"]), "missing V2 factual admission")
    planner = planner_at(root,freeze.upstream["locations"])
    inspections = {r.inspection_id:r for r in planner.contamination.records()}
    lineages = {r.entry_id:r for r in planner.lineages.records()}
    require(set(admitted["inspection_ids"]) <= inspections.keys() and set(admitted["lineage_ids"]) <= lineages.keys(), "admitted research lineage missing")
    return dict(factual_ids=tuple(admitted["factual_ids"]),
        inspections=tuple(inspections[k] for k in admitted["inspection_ids"]),
        lineages=tuple(lineages[k] for k in admitted["lineage_ids"]))


def expression_admission(descriptor):
    admitted = AdmittedAlphaExpression.from_record(descriptor["admitted"])
    require(admitted.spec == AlphaExpressionSpec.from_record(descriptor["spec"]), "frozen expression substitution")
    return admitted


def expression_runtime(descriptor, root, *, admitted=None):
    base = path(root,descriptor["root"])
    loc = descriptor["locations"]
    admitted = expression_admission(descriptor) if admitted is None else admitted
    require(canonical_json_bytes(admitted.spec.to_record()) == canonical_json_bytes(descriptor["spec"]), "frozen expression substitution")
    return AlphaExpressionRuntime.from_admitted(admitted,
        FactorRegistry(path(base,loc["registry"]),Path(backtest.__file__).parent))
