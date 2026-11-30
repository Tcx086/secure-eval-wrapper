"""Re-read exact upstream contracts/bytes. No model or signal fitting occurs here."""
from backtest.alpha.contracts import FeatureSetSpec, ModelArtifact
from backtest.alpha.expression.contracts import ModelRuntimeBinding, PredictionObservation, RawAlphaObservation, RawAlphaSpec, SignalObservation
from backtest.alpha.expression.model_runtime import FrozenModelRuntime
from backtest.alpha.expression.raw_alpha import interpret_prediction
from backtest.alpha.expression.signal_graph import SignalGraphSpec, SignalRuntime
from backtest.alpha.search.contracts import RegimeObservation, require
from backtest.discovery.identity import canonical_json_bytes
from backtest.factors.contracts import FactorBinding
from .panels import _load, _verify_source


def verify_panel_sources(spec,data):
    authorities=data["authorities"]
    require(set(authorities)=={"factors","models","raw_alpha","signal_graphs"},"formal panels require exact upstream source authority")
    require(len(authorities["factors"])<=256 and all(len(authorities[k])<=16 for k in ("models","raw_alpha","signal_graphs")),"source authority capacity")
    objects={}
    for layer,records in [(data["family"],data["observations"]),*data["ancestry"].items()]:
        for record in records:
            obj=_load(layer,record)
            objects[getattr(obj,obj._id_field)]=obj
    factors={fid:(FactorBinding.from_record(v["binding"]),v["factor_graph_id"]) for fid,v in authorities["factors"].items()}
    models={}
    for aid,value in authorities["models"].items():
        artifact=ModelArtifact.from_record(value["artifact"])
        require(artifact.model_artifact_id==aid,"source model artifact ID mismatch")
        models[aid]=FrozenModelRuntime(artifact,FeatureSetSpec.from_record(value["feature_set"]),
            ModelRuntimeBinding.from_record(value["runtime"]),value["model_bytes"].encode("utf-8"))
    alphas={aid:RawAlphaSpec.from_record(v) for aid,v in authorities["raw_alpha"].items()}
    graphs={gid:SignalGraphSpec.from_record(v["graph"]) for gid,v in authorities["signal_graphs"].items()}
    require(all(aid==v.raw_alpha_spec_id for aid,v in alphas.items()) and all(gid==g.signal_graph_id for gid,g in graphs.items()),"source spec ID substitution")
    for obj in objects.values():
        if hasattr(obj,"factor_observation_id"):
            require(obj.feature_id in factors,"factor source definition missing")
            binding,gid=factors[obj.feature_id]
            require(binding.feature.feature_id==obj.feature_id and binding.binding_id==obj.binding_id and
                binding.implementation.implementation_id==obj.implementation_id and gid==obj.factor_graph_id and binding.output_instrument==obj.instrument,"factor source definition substituted")
        elif isinstance(obj,PredictionObservation):
            require(obj.model_artifact_id in models,"exact source ModelArtifact/bytes required")
            inputs=[objects[oid] for oid in obj.feature_observation_ids if oid is not None]
            require(models[obj.model_artifact_id].predict(inputs,evaluation_time=obj.evaluation_time)==obj,"prediction does not reproduce frozen model")
        elif isinstance(obj,RawAlphaObservation):
            require(obj.raw_alpha_spec_id in alphas and obj.source_prediction_id in objects,"raw-alpha definition/lineage missing")
            require(interpret_prediction(alphas[obj.raw_alpha_spec_id],objects[obj.source_prediction_id])==obj,"raw-alpha economic source mismatch")
        else:
            require(obj.signal_graph_id in graphs,"signal graph authority missing")
    # Signal publication is reproduced using the exact existing M8 runtime. No
    # replacement signal math, pickle restore or direction-from-PnL inference.
    regimes=[RegimeObservation.from_record(v) for v in data["regimes"]]
    for gid,graph in graphs.items():
        expected=[v for v in objects.values() if isinstance(v,SignalObservation) and v.signal_graph_id==gid]
        if not expected:
            continue
        runtime=SignalRuntime(graph)
        raw=[v for v in objects.values() if isinstance(v,RawAlphaObservation) and v.raw_alpha_spec_id in {s.raw_alpha_spec_id for s in graph.raw_alpha_specs}]
        from backtest.replay.contracts import timestamp
        times=tuple(timestamp(t) for t in authorities["signal_graphs"][gid]["evaluation_times"])
        require(0<len(times)<=2048 and times==tuple(sorted(set(times))) and times[-1]<=data["end"],"signal replay requires bounded exact callback times")
        previous=None
        for at in times:
            runtime.evaluate(evaluation_time=at,raw_alphas=[v for v in raw if v.available_time<=at and (previous is None or v.available_time>previous)],
                regimes=[r for r in regimes if r.regime_runtime_id in runtime.regimes and r.available_time<=at and (previous is None or r.available_time>previous)])
            previous=at
        actual={v.signal_observation_id:v for v in runtime.observations}
        require(all(actual.get(v.signal_observation_id)==v for v in expected),"signal panel differs from frozen graph replay")
    # Descriptive headers must agree with the definitions, not only observations.
    for cid,c in spec.components.items():
        source=c["source"]
        if spec.family=="RAW_ALPHA":
            require(cid in alphas,"raw-alpha component missing")
            a=alphas[cid]
            require(all(getattr(a,k)==v for k,v in source.items()),"raw-alpha header changed economic definition")
        elif spec.family=="PREDICTION":
            require(cid in models and models[cid].binding.model_runtime_id==source["model_runtime_id"] and
                models[cid].artifact.model_spec.model_spec_id==source["model_spec_id"],"prediction header/model authority mismatch")
        elif spec.family=="SIGNAL":
            require(source["signal_graph_id"] in graphs and cid in {n.signal_node_id for n in graphs[source["signal_graph_id"]].nodes},"signal header/node authority mismatch")
    return objects
