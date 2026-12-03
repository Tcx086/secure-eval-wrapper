"""Read-only renewal storage admission under the existing collector identity."""
import json


def storage_admission(config, runner, repo):
    # service_user supplies the selected COLLECTOR_CONFIG, drops to the native
    # account, and removes the owner's watchdog/notification environment.
    result = runner(config, str(repo / 'backtest/discovery/data/linux_storage.py'), timeout=15)
    if result['returncode'] != 0:
        raise ValueError('renewal storage identity failed: ' + result['stdout'].strip()[:1000])
    report = json.loads(result['stdout'])
    if not isinstance(report, dict) or report.get('result') != 'PASS':
        raise ValueError('renewal storage identity failed: storage admission did not PASS')
    return report
