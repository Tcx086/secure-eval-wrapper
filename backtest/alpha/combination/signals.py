"""Explicit combined-forecast port into unchanged M8 signal processing.

No fake PredictionObservation or model-backed RawAlphaObservation is manufactured.
The envelope retains combined ancestry alongside the existing M8 signal result.
"""
from collections import deque
from dataclasses import dataclass
from types import SimpleNamespace

from backtest.alpha.contracts import _Record,_as
from backtest.alpha.expression.signal_graph import SignalGraphSpec,SignalNodeSpec,SignalRuntime,ConflictPolicySpec
from backtest.alpha.expression.contracts import SignalObservation
from backtest.alpha.search.contracts import require
from backtest.discovery.identity import semantic_id
from backtest.replay.contracts import timestamp
from .contracts import AlphaCombinationSpec,CombinedAlphaObservation,ordered


@dataclass(frozen=True,kw_only=True)
class CombinationSignalGraphSpec(_Record):
    combination: AlphaCombinationSpec
    nodes: tuple[SignalNodeSpec,...]
    output_names: tuple[str,...]
    max_observations: int = 4096
    schema_version: int = 1
    version: str = "1"
    combination_signal_graph_id: str = ""
    _id_field="combination_signal_graph_id"
    _prefix="combination-signal-graph"
    _references={"combination":"combination_spec_id"}

    def __post_init__(self):
        object.__setattr__(self,"combination",_as(self.combination,AlphaCombinationSpec,"combination"))
        object.__setattr__(self,"nodes",tuple(sorted((_as(v,SignalNodeSpec,"signal node") for v in self.nodes),key=lambda v:v.name)))
        object.__setattr__(self,"output_names",tuple(sorted(set(self.output_names))))
        require(1<=len(self.nodes)<=16 and len({n.name for n in self.nodes})==len(self.nodes) and type(self.max_observations) is int and 1<=self.max_observations<=4096,"combined signal bounds")
        self.semantics()
        self._finish()

    @property
    def raw_alpha_specs(self):
        # Compatibility view for M8's generic DAG semantic checker only. This is
        # not a RawAlphaSpec, is never serialized, and creates no model authority.
        return (SimpleNamespace(raw_alpha_spec_id=self.combination.combination_spec_id,economic_target="EXPECTED_RETURN",units="DECIMAL_RETURN",
            horizon_seconds=self.combination.horizon_seconds,instrument=self.combination.instrument),)

    @property
    def regimes(self): return ()

    @property
    def conflict_policy(self): return ConflictPolicySpec()

    @property
    def signal_graph_id(self): return semantic_id("signal-graph",{"combination_signal_graph_id":self.combination_signal_graph_id})

    def topological_order(self): return SignalGraphSpec.topological_order(self)

    def semantics(self): return SignalGraphSpec.semantics(self)


@dataclass(frozen=True,kw_only=True)
class CombinedSignalObservation(_Record):
    combination_signal_graph_id: str
    signal: SignalObservation
    source_combined_alpha_ids: tuple[str,...]
    schema_version: int = 1
    version: str = "1"
    combined_signal_observation_id: str = ""
    _id_field="combined_signal_observation_id"
    _prefix="combined-signal-observation"
    _references={"signal":"signal_observation_id"}

    def __post_init__(self):
        from backtest.alpha.expression.contracts import sid
        sid(self.combination_signal_graph_id,"combination-signal-graph")
        object.__setattr__(self,"signal",_as(self.signal,SignalObservation,"signal"))
        object.__setattr__(self,"source_combined_alpha_ids",ordered(sorted(set(self.source_combined_alpha_ids)),"combined-alpha-observation",4096,empty=True))
        require(self.signal.value is None or self.source_combined_alpha_ids,"combined signal lacks forecast lineage")
        self._finish()


class _PortRuntime(SignalRuntime):
    def __init__(self,graph):
        self.graph=CombinationSignalGraphSpec.from_record(graph.to_record())
        self.meta=self.graph.semantics()
        self.nodes={n.name:n for n in self.graph.nodes}
        self.raw,self.regimes={},{}
        self.capacity={key:max([1]+[n.parameters.get("publications",1) for n in self.graph.nodes if key in n.inputs]) for key in self.meta}
        self.reset()

    def reset(self):
        super().reset()
        self.combined_lineage={}

    def _flush(self):
        for name,row in self.pending:
            if row.signal_observation_id in self.combined_lineage: continue
            node=self.nodes[name]
            sources=[r for key in node.inputs for r in list(self.history[key])[-node.parameters.get("publications",1):]]
            ids={r.combined_alpha_observation_id for r in sources if isinstance(r,CombinedAlphaObservation)}
            ids.update(v for r in sources if isinstance(r,SignalObservation) for v in self.combined_lineage[r.signal_observation_id])
            self.combined_lineage[row.signal_observation_id]=tuple(sorted(ids))
        super()._flush()


class CombinationSignalRuntime:
    def __init__(self,spec):
        self.engine=_PortRuntime(spec)
        self.observations=[]

    def evaluate(self,combined,*,evaluation_time):
        at=timestamp(evaluation_time)
        graph=self.engine.graph
        require(self.engine.current_time is None or at>self.engine.current_time,"combined signal cohorts must advance")
        unique={r.combined_alpha_observation_id:r for r in combined}
        require(len({r.available_time for r in unique.values()})==len(unique),"ambiguous combined signal publication")
        for original in sorted(unique.values(),key=lambda r:r.available_time):
            row=CombinedAlphaObservation.from_record(original.to_record())
            require(row.combination_spec_id==graph.combination.combination_spec_id and row.available_time<=at and
                row.instrument==graph.combination.instrument and row.horizon_seconds==graph.combination.horizon_seconds,"combined signal source substitution/future input")
            self.engine._publish(graph.combination.combination_spec_id,row)
        published=self.engine.evaluate(evaluation_time=at)
        result=tuple(CombinedSignalObservation(combination_signal_graph_id=graph.combination_signal_graph_id,signal=s,
            source_combined_alpha_ids=self.engine.combined_lineage[s.signal_observation_id]) for s in published)
        self.observations.extend(result)
        return result

    def run(self,combined,times):
        previous=None
        for at in times:
            self.evaluate([r for r in combined if r.available_time<=at and (previous is None or r.available_time>previous)],evaluation_time=at)
            previous=at
        return tuple(self.observations)
