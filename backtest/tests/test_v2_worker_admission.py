import json

import pytest

from backtest.discovery.data import segment_certification as s
from backtest.discovery.data.v2_pipeline import prepare_hour
from backtest.discovery.data.v2_worker import eligibility, inspect_job
from backtest.tests.test_v2_recovery import hours, certify


def test_missing_invalid_and_valid_exact_predecessor_are_distinct(tmp_path):
    plans = hours(tmp_path)
    first = prepare_hour(tmp_path, plans[0])["jobs"][0]
    second = prepare_hour(tmp_path, plans[1])["jobs"][0]
    status, previous = eligibility(tmp_path, second)
    assert status["state"] == "BLOCKED_PREDECESSOR" and previous is None
    assert status["reason"]["predecessor"] == first["identity"]
    assert status["reason"]["predecessor_state"] == "UNAVAILABLE"
    assert not list((tmp_path/"certification").glob("*/certificate.json"))
    with pytest.raises(ValueError, match="predecessor differs"):
        eligibility(tmp_path, {**second, "previous_identity": None})
    certificate = certify(tmp_path, first)
    assert eligibility(tmp_path, second)[0]["state"] == "READY"
    assert inspect_job(tmp_path, first) == dict(state="COMPLETED", certificate_hash=certificate["certificate_hash"])
    file = tmp_path/"certification"/s.digest(first["identity"])/"certificate.json"
    certificate["evidence"]["end_state"]["frontier"] = "corrupt"
    file.write_text(json.dumps(certificate))
    assert eligibility(tmp_path, second)[0]["reason"]["predecessor_state"] == "INVALID_OR_FAILED"
    with pytest.raises(ValueError, match="certificate hash"):
        inspect_job(tmp_path, first)
    assert not (tmp_path/"certification"/s.digest(second["identity"])/"seal.json").exists()
