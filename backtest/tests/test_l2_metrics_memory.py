import ctypes
import json
import os
import subprocess
import sys
import pytest

from backtest.discovery.data import l2_persistence as persistence


def sample_metrics(calls):
    start = persistence._process_metrics()
    cache = len(ctypes._pointer_type_cache)
    identities = set()
    peak = start["rss_bytes"]
    for _ in range(calls):
        end = persistence._process_metrics()
        peak = max(peak, end["rss_bytes"])
        if os.name == "nt":
            identities.add(id(persistence._WindowsProcessMemoryCounters))
            assert persistence._GET_PROCESS_MEMORY_INFO.argtypes[1]._type_ is persistence._WindowsProcessMemoryCounters
    delta = len(ctypes._pointer_type_cache) - cache
    if os.name == "nt":
        assert len(identities) == 1
        assert delta == 0
    return dict(calls=calls, class_identity_count=len(identities), pointer_cache_delta=delta,
                rss_start=start["rss_bytes"], rss_end=end["rss_bytes"], rss_peak=peak)


def test_metrics_reuses_windows_types():
    print(json.dumps(sample_metrics(10_000)))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux fork/exec RSS accounting")
def test_metrics_excludes_preexec_parent_memory():
    parent_allocation = bytearray(b"x") * (256 * 1024**2)
    code = "import json,resource; from backtest.discovery.data.l2_persistence import _process_metrics; print(json.dumps(dict(_process_metrics(), inherited_peak=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024)))"
    report = json.loads(subprocess.check_output([sys.executable, "-c", code], text=True))
    assert len(parent_allocation) == 256 * 1024**2
    assert report["peak_rss_bytes"] >= report["rss_bytes"] > 0
    assert report["peak_rss_bytes"] < report["inherited_peak"] - 128 * 1024**2


if __name__ == "__main__":
    print(json.dumps(sample_metrics(100_000)))
