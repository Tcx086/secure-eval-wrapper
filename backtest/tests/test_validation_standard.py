from __future__ import annotations

import pytest

from backtest.validation.standard import ValidationStandard


CORRECTNESS_REQUIRED = {
    "dataset_integrity",
    "explicit_data_availability",
    "no_lookahead",
    "resampling_causality",
    "intrabar_semantics",
    "deterministic_replay",
    "accounting_reconciliation",
    "strategy_semantics",
}


def standard() -> ValidationStandard:
    return ValidationStandard()


def pass_required(ledger) -> None:
    for test_id, definition in ledger.standard.tests.items():
        if definition.required:
            ledger.record(test_id, "PASS", detail="synthetic proof")


def test_every_required_correctness_gate_is_represented() -> None:
    subject = standard()
    actual = {
        test_id
        for test_id, definition in subject.tests.items()
        if definition.level == "correctness" and definition.required
    }
    assert actual == CORRECTNESS_REQUIRED
    assert subject.tests["reference_live_parity"].conditional


def test_ledger_starts_complete_with_no_silent_disappearance() -> None:
    subject = standard()
    statuses = subject.new_ledger().as_dict()
    assert set(statuses) == set(subject.tests)
    assert len(statuses) == 27
    assert {record["status"] for record in statuses.values()} == {"NOT_RUN"}


@pytest.mark.parametrize("test_id", sorted(CORRECTNESS_REQUIRED))
def test_required_correctness_failure_forces_invalid(test_id: str) -> None:
    ledger = standard().new_ledger()
    pass_required(ledger)
    ledger.record(test_id, "FAIL", detail="synthetic hard failure")
    assert ledger.verdict("SHADOW_ELIGIBLE") == "INVALID"


def test_unproved_required_correctness_is_invalid() -> None:
    ledger = standard().new_ledger()
    assert ledger.verdict() == "INVALID"


def test_conditional_tests_can_be_not_applicable_with_reason() -> None:
    ledger = standard().new_ledger({"block_bootstrap": False, "dsr": False, "pbo": False})
    statuses = ledger.as_dict()
    assert statuses["block_bootstrap"]["status"] == "NOT_APPLICABLE"
    assert statuses["dsr"]["status"] == "NOT_APPLICABLE"
    assert statuses["pbo"]["status"] == "NOT_APPLICABLE"
    assert statuses["pbo"]["detail"]


def test_required_test_cannot_be_not_applicable() -> None:
    ledger = standard().new_ledger()
    with pytest.raises(ValueError, match="required test"):
        ledger.record("no_lookahead", "NOT_APPLICABLE", detail="not allowed")


def test_failed_effective_sample_forces_insufficient_sample_after_correctness() -> None:
    ledger = standard().new_ledger()
    pass_required(ledger)
    ledger.record("effective_sample_size", "FAIL", detail="too few independent episodes")
    assert ledger.verdict("SHADOW_ELIGIBLE") == "INSUFFICIENT_SAMPLE"


def test_standard_declares_predictable_artifact_for_every_test() -> None:
    subject = standard()
    assert all(definition.artifacts for definition in subject.tests.values())


@pytest.mark.parametrize("test_id", ["dsr", "pbo"])
def test_selection_statistics_cannot_be_self_declared_pass(test_id):
    ledger = standard().new_ledger()
    with pytest.raises(ValueError, match="machine artifacts"):
        ledger.record(test_id, "PASS", detail="unverified declaration")
    ledger.record(test_id, "NOT_APPLICABLE", detail="no comparable returns")
    assert ledger.as_dict()[test_id]["status"] == "NOT_APPLICABLE"
