"""Append-only selections around M6. No optimizer or alternative trial authority."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from backtest.alpha.search.contracts import require
from backtest.discovery.registry import AppendOnlyJournal
from backtest.replay.contracts import timestamp
from .contracts import SelectionRecord
from .storage import read_bytes


def selection_journal(path):
    return AppendOnlyJournal(path, record_type="m7-selection", identity_field="selection_record_id", loader=SelectionRecord.from_record)


def journals(planner):
    return {"programs": planner.programs.path, "bindings": planner.bindings.path, "results": planner.results.path,
        "lineages": planner.lineages.path, "fits": planner.fits.path, "fit_attempts": planner.fit_attempts.path,
        "trials": planner.trials.trials.path, "status_events": planner.trials.events.path,
        "inspections": planner.contamination.journal.path}


def visible(planner, graph, at=None):
    inspections = planner.relevant_inspections([graph.scope.snapshot.dataset_snapshot_id])
    if at is not None:
        inspections = [i for i in inspections if timestamp(i.inspected_at_utc) <= timestamp(at)]
    family = graph.search_space.campaign.family
    spaces = {e.payload["space"]["search_space_id"] for e in planner.programs.records() if e.payload["space"]["campaign"]["family"] == family}
    results = [e.payload for e in planner.results.records() if e.payload["search_space_id"] in spaces and e.payload.get("detail") and
        (at is None or timestamp(planner.trials.get(e.payload["trial_id"]).completed_at_utc) <= timestamp(at))]
    return sorted(i.inspection_id for i in inspections), sorted(r["detail"]["result_id"] for r in results)


def record_selection(planner, graph, policy, *, selected_at, path):
    selected_at = timestamp(selected_at)
    program = planner.program(graph.search_space.search_space_id).payload
    require(any(v["search_variant_id"] == graph.variant.search_variant_id for v in program["variants"].values()), "unknown selected variant")
    require(selected_at >= timestamp(graph.search_space.created_at_utc), "selection predates registration")
    prior, results = visible(planner, graph)
    require((prior, results) == visible(planner, graph, selected_at), "selection backdates known exposure/results")
    # The official gateway seals actual journal prefixes before returning a selection.
    prefixes = {}
    for name, p in journals(planner).items():
        data = read_bytes(p.parent, p.name) if p.exists() else b""
        prefixes[name] = dict(byte_size=len(data), sha256=hashlib.sha256(data).hexdigest())
    record = SelectionRecord(policy=policy, component_graph_id=graph.component_graph_id,
        search_space_id=graph.search_space.search_space_id, search_variant_id=graph.variant.search_variant_id,
        selected_at=selected_at, visible_inspection_ids=tuple(prior), visible_result_ids=tuple(results), journal_prefixes=prefixes,
        rationale_class="POST_RESULT" if policy.method == "MANUAL_POST_RESULT_SELECTION" else "PREDECLARED")
    if record.rationale_class == "PREDECLARED":
        require(not prior and not results, "predeclared selection cannot follow overlapping exposure")
    journal = selection_journal(path)
    require(len(journal.records()) < 256, "selection journal capacity")
    journal.append(record)
    return record


def verify_selection(planner, graph, selection, path):
    require(selection.component_graph_id == graph.component_graph_id and selection.search_space_id == graph.search_space.search_space_id and
        selection.search_variant_id == graph.variant.search_variant_id, "selection composition mismatch")
    require(selection in selection_journal(path).records(), "selection missing from retained journal")
    require(timestamp(selection.selected_at) >= timestamp(graph.search_space.created_at_utc), "selection predates registration")
    require((list(selection.visible_inspection_ids), list(selection.visible_result_ids)) == visible(planner, graph, selection.selected_at), "omitted known inspection/result")
    require(set(selection.journal_prefixes) == set(journals(planner)), "selection anchors incomplete")
    for name, p in journals(planner).items():
        anchor = selection.journal_prefixes[name]
        require(set(anchor) == {"byte_size", "sha256"} and type(anchor["byte_size"]) is int and anchor["byte_size"] >= 0, "invalid selection prefix")
        data = read_bytes(p.parent, p.name) if p.exists() else b""
        size = anchor["byte_size"]
        require(size <= len(data) and (size == 0 or data[size - 1:size] == b"\n") and
            hashlib.sha256(data[:size]).hexdigest() == anchor["sha256"], "selection prefix missing/tampered")
        # A forged old timestamp cannot hide later records already in the sealed prefix.
        for line in data[:size].splitlines():
            record = json.loads(line)["record"]
            times = [record.get(k) for k in ("registered_at_utc", "started_at_utc", "completed_at_utc", "occurred_at_utc", "inspected_at_utc")]
            if name == "programs":
                times.append(record["payload"]["space"]["created_at_utc"])
            require(all(timestamp(at) <= timestamp(selection.selected_at) for at in times if at), "selection timestamp backdates anchored journal prefix")
    if selection.rationale_class == "PREDECLARED":
        require(not selection.visible_inspection_ids and not selection.visible_result_ids, "predeclared selection exposed")
    if selection.policy.method == "ALL_VARIANTS_TO_EVIDENCE":
        selected = {r.search_variant_id for r in selection_journal(path).records() if r.policy.selection_policy_id == selection.policy.selection_policy_id}
        require(selected == {v["search_variant_id"] for v in planner.program(selection.search_space_id).payload["variants"].values()}, "all-variant policy omits a variant")
    return "DESIGN_CONTAMINATED" if selection.rationale_class == "POST_RESULT" else (
        "PREVIOUSLY_SEEN" if graph.search_space.prior_inspection_ids else "EXTERNAL_VALIDATION")
