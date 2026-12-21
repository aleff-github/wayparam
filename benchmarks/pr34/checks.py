"""Run the requested checks without aborting at the first failure."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", required=True)
    p.add_argument("--python", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--tests-only", action="store_true")
    a = p.parse_args()
    repo, python, out = Path(a.repo).resolve(), Path(a.python).absolute(), Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    commands = [
        ["pytest", "-q"],
        ["pytest", "-q", "--cov=wayparam", "--cov-report=term-missing", "--cov-fail-under=88"],
    ]
    if not a.tests_only:
        commands = [
            ["ruff", "check", "."],
            ["ruff", "format", "--check", "."],
            ["mypy", "src/wayparam"],
        ] + commands
    env = dict(
        os.environ,
        PYTHONPATH=str(repo / "src"),
        PATH=str(python.parent) + os.pathsep + os.environ["PATH"],
    )
    results = []
    for i, command in enumerate(commands):
        proc = subprocess.run(
            [str(python), "-m", *command],
            cwd=repo,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        (out / f"{i}.log").write_text(proc.stdout)
        results.append(dict(command=" ".join(command), code=proc.returncode))
        print(
            repo.name,
            python.parent.parent.name,
            command,
            proc.returncode,
            proc.stdout[-200:],
            flush=True,
        )
    freeze = subprocess.run(
        [
            str(python),
            "-c",
            'import importlib.metadata as m,json,sys; print(json.dumps({"python":sys.version,"packages":{d.metadata["Name"]:d.version for d in m.distributions()}},indent=2))',
        ],
        capture_output=True,
        text=True,
    )
    (out / "environment.json").write_text(freeze.stdout)
    (out / "results.json").write_text(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
