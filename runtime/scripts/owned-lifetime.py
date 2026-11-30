"""Owned Windows launch: wait for terminal evidence, with no capture-boundary deadline.

Run through start-owned-lifetime.ps1 so the agent command is only a dispatcher.
The observer is outside the wrapper/driver job. Its journal is forensic, not data authority.
"""
import argparse
import json
import os
from pathlib import Path
import re
import runpy
import subprocess

import psutil
from owned_lifetime_state import atomic_save, locked, read, utc


def path_preflight(node, repo, command, *args):
    # Dispatch preparation precedes Scheduler registration and acquisition.
    admission = subprocess.run([node, "--import", (repo / "runtime/node_modules/tsx/dist/loader.mjs").as_uri(),
        str(repo / "runtime/src/cli.ts"), command, *args], capture_output=True, text=True, timeout=30)
    if admission.returncode:
        raise ValueError((admission.stdout or admission.stderr)[:32768])
    if json.loads(admission.stdout).get("result") != "PASS":
        raise ValueError("capture path admission did not return PASS")


def plan(manifest):
    root = Path(manifest["evidence_root"]).resolve()
    if root.exists():
        raise ValueError("evidence root already exists")
    mode = manifest["mode"]
    repo = Path(__file__).resolve().parents[2]
    node = manifest["node"]
    if mode == "offline-finalization":
        data = Path(manifest["data_root"]).resolve()
        if root.is_relative_to(data) or data.is_relative_to(root):
            raise ValueError("data and evidence roots must be disjoint")
        command = [node, "--import", (repo / "runtime/node_modules/tsx/dist/loader.mjs").as_uri(),
                   str(Path(__file__).with_name("full-finalization-repro.ts")), str(data), str(root)]
        run_root = root
        run_id = "offline-lifetime"
    elif mode == "offline-fixture":
        data = Path(manifest["data_root"]).resolve()
        fixture = read(data / "fixture.json")
        if fixture.get("disposable") is not True or Path(fixture["root"]).resolve() != data:
            raise ValueError("requires a disposable offline fixture")
        if root.is_relative_to(data) or data.is_relative_to(root):
            raise ValueError("data and evidence roots must be disjoint")
        run_id = manifest["run_id"]
        fixture_fault = manifest.get("fixture_fault", "none")
        if fixture_fault not in ("none", "owner-wait"):
            raise ValueError("invalid offline fixture fault")
        command = [node, "--import", (repo / "runtime/node_modules/tsx/dist/loader.mjs").as_uri(),
                   str(Path(__file__).with_name("finalizer-repro.ts")), str(data), manifest["python"],
                   fixture_fault, str(root), run_id]
        run_root = root
    elif mode == "v2-capture":
        duration = manifest["duration_ms"]
        if type(duration) is not int or not 0 < duration <= 86_400_000:
            raise ValueError("invalid bounded V2 duration")
        run_id = manifest["run_id"]
        run_root = Path(manifest["run_root"]).resolve()
        path_preflight(node, repo, "microstructure-v2-path-preflight", "--root", str(run_root), "--run-id", run_id)
        if run_root.exists() or root.is_relative_to(run_root) or run_root.is_relative_to(root):
            raise ValueError("fresh disjoint V2 run/evidence roots required")
        command = [node, "--import", (repo / "runtime/node_modules/tsx/dist/loader.mjs").as_uri(),
                   str(repo / "runtime/src/cli.ts"), "microstructure-v2-capture", "--root", str(run_root),
                   "--run-id", run_id, "--duration-ms", str(duration)]
        if "producer_barrier_schema" in manifest:
            if manifest["producer_barrier_schema"] not in ("v2-producer-barrier-v1", "v2-producer-barrier-v2"):
                raise ValueError("invalid producer barrier schema")
            command += ["--producer-barrier-schema", manifest["producer_barrier_schema"]]
    elif mode == "capture":
        duration = manifest["duration_ms"]
        if type(duration) is not int or not 0 < duration <= 86_400_000:
            raise ValueError("invalid capture duration")
        profile_path = Path(manifest["profile"]).resolve()
        profile = json.loads(profile_path.read_text())
        config = json.loads((profile_path.parent / profile["l2_config"]).read_text())
        run_id = manifest["run_id"]
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", run_id):
            raise ValueError("invalid run id")
        run_root = Path(config["paths"]["state_root"]).parent / "microstructure-combined" / run_id
        path_preflight(node, repo, "microstructure-path-preflight", "--config", str(profile_path), "--run-id", run_id)
        if run_root.exists():
            raise ValueError("capture root already exists")
        command = [node, "--import", (repo / "runtime/node_modules/tsx/dist/loader.mjs").as_uri(),
                   str(repo / "runtime/src/cli.ts"), "microstructure-capture", "--config", str(profile_path),
                   "--run-id", run_id, "--duration-ms", str(duration)]
    else:
        raise ValueError("invalid lifetime mode")
    fault = manifest.get("offline_fault", "none")
    if fault not in ("none", "job-close") or (fault != "none" and mode != "offline-finalization"):
        raise ValueError("lifetime injection is offline-only")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", run_id):
        raise ValueError("invalid run id")
    return {"run_id": run_id, "run_root": str(run_root.resolve()), "evidence_root": str(root),
            "command": command, "fault": fault,
            "expected_terminal_artifact": str(run_root / ("v2-run-certificate.json" if mode == "v2-capture" else "driver-terminal.json" if mode == "offline-fixture" else "combined-report.json"))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dispatch", type=Path)
    args = parser.parse_args()
    dispatch = read(args.dispatch)
    state = Path(dispatch["state_root"])
    # Held for the entire owner lifetime, including native publication and cleanup.
    # Windows releases this lock even on TerminateProcess; reconciliation serializes here.
    with locked(state) as acquired:
        if not acquired or (state / "external-terminal.json").exists() or (state / "owner.json").exists():
            raise RuntimeError("dispatch is already owned or closed; use a fresh run identity")
        (state / "reconciliation.json").unlink(missing_ok=True)
        atomic_save(state / "owner.json", {"pid": os.getpid(), "created": psutil.Process().create_time(), "at": utc()})
        return run(dispatch)


def run(dispatch):
    manifest = dispatch["manifest"]
    if any(dispatch.get(key) != value for key, value in plan(manifest).items()):
        raise ValueError("dispatch plan changed before owner startup")
    root, run_root = Path(dispatch["evidence_root"]), Path(dispatch["run_root"])
    root.mkdir()  # Never mix process outcomes from different attempts.
    os.environ["MICROSTRUCTURE_OWNED_JOB_NAME"] = dispatch["job_name"]
    os.environ["MICROSTRUCTURE_OWNER_DISPATCH"] = dispatch["dispatch_path"]
    os.environ["MICROSTRUCTURE_RECONCILER_PYTHON"] = manifest["reconciler_python"]
    os.environ["MICROSTRUCTURE_DIAGNOSTICS"] = "1"
    helper = runpy.run_path(str(Path(__file__).with_name("finalizer-lifetime-repro.py")))
    outcome = helper["observe"](argparse.Namespace(powershell=Path(manifest["powershell"])), root, dispatch["fault"],
                                command=dispatch["command"], run_root=run_root, max_seconds=None)
    # A terminal FAIL is a known process outcome, never a successful data run.
    print(json.dumps({"terminal_observed": outcome["terminal_observed"], "result": outcome["result"],
                      "classification": outcome["classification"]}), flush=True)
    return outcome["wrapper_exit_code"] if outcome["terminal_observed"] or outcome["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
