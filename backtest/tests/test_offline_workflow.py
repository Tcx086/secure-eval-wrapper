import json
from pathlib import Path

import pytest

from examples.workflow import run


def test_offline_workflow_persists_replays_and_reconciles(tmp_path):
    root = tmp_path / 'workflow'
    report = run(root)
    assert report['classification'] == 'SYNTHETIC_ONLY'
    assert report['rows'] == 60 and report['fills'] > 4
    assert len(report['accounting']) == 4
    assert all(a['status'] == 'PASS' for a in report['accounting'].values())
    assert report['metrics']['combined']['ending_equity'] == pytest.approx(
        10000 + sum(a['equity_from_fill_cash_flows'] - 10000 for a in report['accounting'].values()))
    index = json.loads((root / 'dashboard-index.json').read_text())
    assert (root / index['entries'][0]['path'] / 'manifest.json').is_file()
    with pytest.raises(FileExistsError):
        run(root)


def test_gap_and_safety_examples(tmp_path):
    from examples.gap_research import run as gaps
    from examples.safety_boundaries import run as safety
    assert gaps(tmp_path/'gaps')['coverage']['joint_certified_hours'] == 0
    assert safety()['lookahead_rejected']
