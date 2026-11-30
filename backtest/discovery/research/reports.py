from __future__ import annotations

from typing import Any, Mapping


def build_research_report(
    *, hypothesis: Mapping[str, Any], dataset: Mapping[str, Any], assumptions: Mapping[str, Any],
    trial: Mapping[str, Any], feature: Mapping[str, Any], outcomes: Mapping[str, Any],
    distributions: Mapping[str, Any], monotonicity: Mapping[str, Any], stability: Mapping[str, Any],
    oos: Mapping[str, Any], falsification: Mapping[str, Any], multiple_testing: Mapping[str, Any],
    quality: Mapping[str, Any], verdict: Mapping[str, Any],
) -> str:
    """Render a concise, deterministic human companion to machine-readable artifacts."""

    sections = (
        ("Hypothesis and mechanism", hypothesis), ("Dataset", dataset), ("Assumptions", assumptions),
        ("Trial", trial), ("Feature definition", feature), ("Outcomes and sample counts", outcomes),
        ("Effect distributions", distributions), ("Monotonicity", monotonicity),
        ("Stability", stability), ("Out-of-sample evidence", oos),
        ("Falsification", falsification), ("Multiple testing", multiple_testing),
        ("Quality limitations", quality), ("Research verdict", verdict),
    )
    lines = ["# Discovery research result", ""]
    for title, values in sections:
        lines.extend((f"## {title}", ""))
        if not values:
            lines.extend(("No pre-registered evidence was available.", ""))
        else:
            for key in sorted(values):
                lines.append(f"- {key}: {values[key]}")
            lines.append("")
    lines.extend(("This report describes statistical information. It does not establish a tradable strategy.", ""))
    return "\n".join(lines)
