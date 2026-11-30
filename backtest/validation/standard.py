from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

from backtest.engine.artifacts import TEST_STATUSES, VERDICTS


STANDARD_PATH = Path(__file__).with_name("strategy-test-standard.yaml")


@dataclass(frozen=True)
class TestDefinition:
    test_id: str
    level: str
    title: str
    requirement: str
    hard_fail: bool
    not_applicable_when: str | None
    artifacts: tuple[str, ...]

    @property
    def required(self) -> bool:
        return self.requirement == "REQUIRED"

    @property
    def conditional(self) -> bool:
        return self.requirement == "CONDITIONAL"


class ValidationStandard:
    def __init__(self, path: Path = STANDARD_PATH) -> None:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("validation standard must be a mapping")
        self.path = path
        self.version = str(payload["version"])
        definitions: dict[str, TestDefinition] = {}
        for level, tests in payload["levels"].items():
            if level not in {"correctness", "robustness", "conditional_research"}:
                raise ValueError(f"unknown validation level: {level}")
            for test_id, item in tests.items():
                if test_id in definitions:
                    raise ValueError(f"duplicate validation test: {test_id}")
                requirement = str(item["requirement"])
                if requirement not in {"REQUIRED", "CONDITIONAL"}:
                    raise ValueError(f"invalid requirement for {test_id}: {requirement}")
                definitions[test_id] = TestDefinition(
                    test_id=test_id,
                    level=level,
                    title=str(item["title"]),
                    requirement=requirement,
                    hard_fail=bool(item.get("hard_fail", False)),
                    not_applicable_when=item.get("not_applicable_when"),
                    artifacts=tuple(map(str, item.get("artifacts", []))),
                )
        if not definitions:
            raise ValueError("validation standard contains no tests")
        self.tests = definitions

    def new_ledger(self, applicability: Mapping[str, bool] | None = None) -> "StatusLedger":
        ledger = StatusLedger(self)
        for test_id, applicable in (applicability or {}).items():
            if test_id not in self.tests:
                raise KeyError(f"unknown test applicability: {test_id}")
            if not applicable:
                ledger.record(
                    test_id,
                    "NOT_APPLICABLE",
                    detail=self.tests[test_id].not_applicable_when or "declared not applicable",
                )
        return ledger


class StatusLedger:
    """Complete four-state ledger; every standard test is present from creation."""

    def __init__(self, standard: ValidationStandard) -> None:
        self.standard = standard
        self._status: dict[str, dict[str, Any]] = {
            test_id: {
                "status": "NOT_RUN",
                "level": definition.level,
                "requirement": definition.requirement,
                "hard_fail": definition.hard_fail,
                "detail": "not executed",
                "artifacts": list(definition.artifacts),
            }
            for test_id, definition in standard.tests.items()
        }

    def record(
        self,
        test_id: str,
        status: str,
        *,
        detail: str,
        artifacts: list[str] | None = None,
    ) -> None:
        if test_id not in self.standard.tests:
            raise KeyError(f"unknown validation test: {test_id}")
        if test_id in {"dsr", "pbo"}:
            if "machine_evidence_id" in self._status[test_id]:
                raise ValueError("selection machine evidence cannot be overridden")
            if status in {"PASS", "FAIL"}:
                raise ValueError("DSR/PBO require machine artifacts; no universal PASS/FAIL policy")
        if status not in TEST_STATUSES:
            raise ValueError(f"invalid validation status: {status}")
        definition = self.standard.tests[test_id]
        if status == "NOT_APPLICABLE" and not definition.conditional:
            raise ValueError(f"required test cannot be NOT_APPLICABLE: {test_id}")
        self._status[test_id] = {
            "status": status,
            "level": definition.level,
            "requirement": definition.requirement,
            "hard_fail": definition.hard_fail,
            "detail": str(detail),
            "artifacts": list(artifacts if artifacts is not None else definition.artifacts),
        }

    def consume_selection_artifacts(self, root: Path, *, planner) -> None:
        """Recompute against retained authority, preserving conditional applicability."""
        from backtest.discovery.research.selection_robustness import verify_selection_artifacts
        from backtest.discovery.validation import thaw_json
        evidence = verify_selection_artifacts(root, planner=planner)
        for test_id in ("dsr", "pbo"):
            result = evidence.payload[test_id]
            self._status[test_id] = {
                **self._status[test_id],
                "status": "PASS" if result["status"] == "MEASURED" else "NOT_APPLICABLE",
                "detail": result["reason"] or "PASS = verified computation only; no performance acceptance threshold applied",
                "artifacts": list(self.standard.tests[test_id].artifacts),
                "machine_status": result["status"], "machine_evidence_id": evidence.evidence_id,
                "result": thaw_json(result),
            }

    def as_dict(self) -> dict[str, dict[str, Any]]:
        if set(self._status) != set(self.standard.tests):
            raise AssertionError("a validation test silently disappeared")
        from copy import deepcopy
        return {test_id: deepcopy(value) for test_id, value in sorted(self._status.items())}

    def verdict(self, proposed: str | None = None) -> str:
        if proposed is not None and proposed not in VERDICTS:
            raise ValueError(f"unsupported proposed verdict: {proposed}")
        values = self.as_dict()
        correctness = [
            value for value in values.values() if value["level"] == "correctness"
        ]
        if any(
            value["requirement"] == "REQUIRED" and value["status"] != "PASS"
            for value in correctness
        ) or any(value["hard_fail"] and value["status"] == "FAIL" for value in correctness):
            return "INVALID"
        effective_sample = values.get("effective_sample_size")
        if effective_sample and effective_sample["status"] == "FAIL":
            return "INSUFFICIENT_SAMPLE"
        if any(
            value["level"] != "correctness"
            and value["requirement"] == "REQUIRED"
            and value["status"] == "FAIL"
            for value in values.values()
        ):
            return "REJECTED"
        incomplete = any(
            value["requirement"] == "REQUIRED" and value["status"] == "NOT_RUN"
            for value in values.values()
        )
        if incomplete:
            return "RESEARCH_ONLY"
        if proposed == "SHADOW_ELIGIBLE" and any(
            value["status"] == "NOT_RUN" for value in values.values()
        ):
            return "RESEARCH_ONLY"
        return proposed or "RESEARCH_ONLY"
