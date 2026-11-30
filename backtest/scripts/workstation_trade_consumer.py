from __future__ import annotations

import sys
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT.parent))

from backtest.discovery.data.workstation_trade_export import run_cli  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(run_cli())
