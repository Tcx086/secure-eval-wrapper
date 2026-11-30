from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


REPOSITORY = Path(__file__).resolve().parents[1]
if REPOSITORY.name == "backtest":
    root = REPOSITORY.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
else:
    # Git worktrees need to test their own checkout even when the directory is
    # not literally named ``backtest``.  Bind that checkout as the package
    # before test modules are imported instead of falling through to a sibling
    # clone on sys.path.
    spec = importlib.util.spec_from_file_location(
        "backtest",
        REPOSITORY / "__init__.py",
        submodule_search_locations=[str(REPOSITORY)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load backtest package from {REPOSITORY}")
    package = importlib.util.module_from_spec(spec)
    sys.modules["backtest"] = package
    spec.loader.exec_module(package)
