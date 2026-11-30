from __future__ import annotations

from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def test_framework_tree_and_purpose_markers() -> None:
    required = {
        "engine",
        "execution",
        "portfolio",
        "metrics",
        "validation",
        "discovery",
        "configs",
        "tests",
    }
    assert required <= {path.name for path in REPOSITORY_ROOT.iterdir() if path.is_dir()}
    assert (REPOSITORY_ROOT.parent / "README.md").is_file()
    assert (REPOSITORY_ROOT / "run.py").is_file()
    assert (REPOSITORY_ROOT / "pyproject.toml").is_file()


def test_generated_output_has_one_authority() -> None:
    forbidden = {"runs", "reports", "validation-output", "audit-output"}
    assert forbidden.isdisjoint(
        {path.name for path in REPOSITORY_ROOT.iterdir() if path.is_dir()}
    )
    assert "artifacts/**" in (REPOSITORY_ROOT / ".gitignore").read_text()


def test_gitignore_contains_private_data_and_artifact_guards() -> None:
    rules = (REPOSITORY_ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in (
        "artifacts/**",
        ".vendor/",
        "*.parquet",
        "*.duckdb",
        "*.sqlite",
        "*.zip",
        "*.pickle",
    ):
        assert pattern in rules
    assert "!artifacts/_PURPOSE.md" in rules


def test_required_documentation_exists() -> None:
    names = {
        "OPERATIONS.md",
        "PUBLIC_BOUNDARY.md",
        "MIGRATION.md",
        "IMPLEMENTATION_STATUS.md",
    }
    assert names <= {
        path.name for path in (REPOSITORY_ROOT.parent / "docs").iterdir() if path.is_file()
    }
