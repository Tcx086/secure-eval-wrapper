"""Public import, packaging and root research publication contracts."""
import json
from pathlib import Path
import subprocess
import tomllib

from backtest import api
from backtest.alpha import contracts
from backtest.discovery import DatasetSnapshot, FeatureSpec, HypothesisRecord, TrialLedger
from backtest.discovery.research.execution_plan import CampaignManifest, StudyExecutionPlan
from backtest.discovery.research.governance import GovernedStudySession
from backtest.engine.contracts import Decision, Strategy
from backtest.engine.runner import BacktestEngine


ROOT = Path(__file__).resolve().parents[2]
PROGRAM = ROOT / "examples" / "research-contracts"


def test_public_facade_preserves_existing_types_and_is_packaged():
    originals = [DatasetSnapshot, FeatureSpec, HypothesisRecord, TrialLedger, StudyExecutionPlan,
                 GovernedStudySession, Decision, Strategy, BacktestEngine]
    for original in originals:
        assert getattr(api, original.__name__) is original
    for name in ("FeatureSetSpec", "ModelSpec", "ModelArtifact", "SignalSpec", "DecisionPolicySpec",
                 "StrategySpec", "CandidateRecord"):
        assert getattr(api, name) is getattr(contracts, name)
    assert api.CampaignSpec is CampaignManifest
    assert set(api.__all__) <= set(vars(api))
    metadata = tomllib.loads((ROOT / "backtest/pyproject.toml").read_text())
    assert {"backtest.alpha", "backtest.api"} <= set(metadata["tool"]["setuptools"]["packages"])


def test_research_tree_and_marked_examples():
    examples = []
    for directory, cls in (("feature_sets", api.FeatureSetSpec), ("model_specs", api.ModelSpec),
                           ("signal_specs", api.SignalSpec), ("policy_specs", api.DecisionPolicySpec)):
        example = json.loads((PROGRAM / (directory + ".json")).read_text())
        assert example["classification"] == ["EXAMPLE_ONLY", "SYNTHETIC_ONLY", "NON_EVIDENTIARY"]
        examples.append(cls.from_record(example["specification"]))
    features, model, signal, policy = examples
    assert model.feature_set_id == features.feature_set_id
    assert signal.model_spec_id == model.model_spec_id
    assert policy.signal_ids == (signal.signal_id,)


def test_private_research_and_generated_artifacts_are_not_published():
    paths = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "research"], cwd=ROOT,
    ).decode().split("\0")
    assert not any(paths)
    for path in PROGRAM.glob("*.json"):
        assert path.stat().st_size < 100_000
        assert json.loads(path.read_text())["classification"] == ["EXAMPLE_ONLY", "SYNTHETIC_ONLY", "NON_EVIDENTIARY"]
    probes = ["research/strategies/private.py", "research/models/fitted.pt", "var/private/account.json", "runtime-state/capture.json"]
    ignored = subprocess.run(["git", "check-ignore", "--stdin", "-z"],
        input=("\0".join(probes)+"\0").encode(), cwd=ROOT, capture_output=True, check=True)
    assert set(filter(None, ignored.stdout.decode().split("\0"))) == set(probes)
