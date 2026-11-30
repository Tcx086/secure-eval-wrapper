from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from backtest.discovery.identity import semantic_id

from .candidate_redundancy import AlphaCorrelationEvidence, CandidateRedundancyEvidence
from .information_coefficient import ICDecayProfile, InformationCoefficientEvidence
from .market_crowding import MarketCrowdingProxyEvidence


def _value(value: Any) -> str:
    if value is None:
        return "UNAVAILABLE"
    if isinstance(value, float):
        return format(value, ".12g")
    return str(value)


@dataclass(frozen=True)
class InformationDiagnosticsReport:
    markdown: str
    source_evidence_ids: tuple[str, ...]
    report_id: str

    @classmethod
    def build(
        cls,
        *,
        candidate_identity: str,
        dataset_snapshot_ids: Sequence[str],
        ic_evidence: Sequence[InformationCoefficientEvidence] = (),
        ic_decay_profile: ICDecayProfile | None = None,
        redundancy_evidence: CandidateRedundancyEvidence | None = None,
        crowding_evidence: MarketCrowdingProxyEvidence | None = None,
        alpha_correlation_evidence: AlphaCorrelationEvidence | None = None,
        eligibility: Mapping[str, Any] | None = None,
        warnings: Sequence[str] = (),
        selection_robustness_evidence=None,
    ) -> "InformationDiagnosticsReport":
        lines = [
            "# Information Diagnostics Report",
            "",
            "Synthetic-formatting capability only; this report is not a candidate verdict or trading signal.",
            "",
            "## Candidate identity",
            "",
            f"- candidate: {candidate_identity}",
            "",
            "## Dataset/Snapshot identity",
            "",
        ]
        for snapshot_id in sorted(dataset_snapshot_ids):
            lines.append(f"- {snapshot_id}")
        lines.extend(("", "## IC", ""))
        if not ic_evidence:
            lines.append("- no IC evidence supplied")
        for evidence in ic_evidence:
            lines.extend(
                (
                    f"- {evidence.ic_type.value} horizon={_value(evidence.horizon_seconds)}: "
                    f"status={evidence.status.value}, estimate={_value(evidence.estimate)}, "
                    f"n_valid={evidence.n_valid}",
                    f"  - raw ICIR: {_value(evidence.icir.raw_icir)} "
                    f"({evidence.icir.status.value})",
                    f"  - rolling windows: {len(evidence.rolling_estimates)}; "
                    f"blocks: {len(evidence.block_estimates)}",
                )
            )
        if ic_decay_profile is not None:
            vector = ", ".join(
                f"{item.horizon_seconds}s={_value(item.estimate)}[{item.status.value}]"
                for item in ic_decay_profile.estimates
            )
            lines.append(f"- registered decay vector: {vector}")
        lines.extend(("", "## Redundancy", ""))
        if redundancy_evidence is None:
            lines.append("- no candidate redundancy evidence supplied")
        else:
            lines.extend(
                (
                    f"- status: {redundancy_evidence.status.value}",
                    f"- Pearson matrix: {redundancy_evidence.raw_pearson_matrix.matrix_id}",
                    f"- Spearman matrix: {redundancy_evidence.raw_spearman_matrix.matrix_id}",
                    f"- residual correlation available: {redundancy_evidence.residual_corr_matrix is not None}",
                    f"- incremental overlap available: {redundancy_evidence.incremental_metric_overlap is not None}",
                )
            )
        lines.extend(("", "## Generalization dimensions", ""))
        lines.extend(("- asset", "- venue", "- registered regime", ""))
        lines.extend(("## Crowding proxies", ""))
        if crowding_evidence is None:
            lines.append("- no market-derived crowding proxy evidence supplied")
        else:
            lines.extend(
                (
                    f"- status: {crowding_evidence.status.value}",
                    f"- mean pairwise correlation: {_value(crowding_evidence.pairwise_summary.mean)}",
                    f"- stress correlation delta: {_value(None if crowding_evidence.stress_correlation_delta is None else crowding_evidence.stress_correlation_delta.delta)}",
                    f"- largest eigenvalue share: {_value(crowding_evidence.correlation_concentration.largest_eigenvalue_share)}",
                    f"- effective rank: {_value(crowding_evidence.correlation_concentration.effective_rank)}",
                    f"- cross-venue synchronization available: {crowding_evidence.cross_venue_synchronization is not None}",
                )
            )
        if selection_robustness_evidence is not None:
            selection = selection_robustness_evidence.payload
            if selection["selected_candidate"] != candidate_identity:
                raise ValueError("selection diagnostics candidate mismatch")
            lines.extend(("", "## Selection robustness", "",
                "Search-selection evidence; separate from predictive information, distinctness and crowding.",
                f"- scope: {selection['applicability']['scope_status']}",
                f"- DSR: {selection['dsr']['status']}; probability={_value(selection['dsr']['probability'])}",
                f"- PBO: {selection['pbo']['status']}; probability={_value(selection['pbo']['probability'])}",
                "- No promotion threshold or clean-OOS claim is implied."))
        lines.extend(("", "## Eligibility", ""))
        for key, value in sorted((eligibility or {}).items()):
            lines.append(f"- {key}: {value}")
        if not eligibility:
            lines.append("- no production eligibility asserted")
        lines.extend(("", "## Deferred metrics", ""))
        if alpha_correlation_evidence is not None:
            lines.append(
                f"- alpha-return correlation -> D7: {alpha_correlation_evidence.status.value}"
            )
        else:
            lines.append("- alpha-return correlation -> D7")
        lines.extend(
            (
                "- policy correlation -> F3B",
                "- Policy Beta / competition elasticity / self-play / crowding convexity -> F3B",
                "",
                "## Warnings",
                "",
            )
        )
        for warning in warnings:
            lines.append(f"- {warning}")
        if not warnings:
            lines.append("- none supplied")
        lines.extend(
            (
                "",
                "Candidate correlation is not alpha-return correlation and is not policy-response correlation.",
                "",
            )
        )
        sources = tuple(
            [value.evidence_id for value in ic_evidence]
            + ([] if ic_decay_profile is None else [ic_decay_profile.profile_id])
            + ([] if redundancy_evidence is None else [redundancy_evidence.evidence_id])
            + ([] if crowding_evidence is None else [crowding_evidence.evidence_id])
            + ([] if alpha_correlation_evidence is None else [alpha_correlation_evidence.evidence_id])
            + ([] if selection_robustness_evidence is None else [selection_robustness_evidence.evidence_id])
        )
        markdown = "\n".join(lines)
        report_id = semantic_id(
            "information-diagnostics-report",
            {
                "candidate_identity": candidate_identity,
                "dataset_snapshot_ids": sorted(dataset_snapshot_ids),
                "source_evidence_ids": list(sources),
                "markdown": markdown,
            },
        )
        return cls(markdown, sources, report_id)
