"""Grades one finished Harness-Bench workspace with the task's own hidden tests.

    python -I harnessbench_grader.py CHECKOUT TASK START FINISHED

`START` is the task's folder as the agent got it, `FINISHED` the same folder afterwards. The
result is printed as one line of JSON. It is computed by the benchmark's own code in the
checkout, called the way its grading container calls it (docker/grader/grade_entrypoint.py).

bench/harnessbench.py starts this inside Elamness's sandbox: the hidden tests run what the
agent wrote, so they get no network and can write nowhere but a scratch folder. It needs
PyYAML and nothing of Elamness.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

import yaml


def grade(checkout: Path, task_id: str, start: Path, finished: Path) -> dict[str, Any]:
    sys.path.insert(0, str(checkout / "src"))
    from harnessbench.grading import oracle_contract
    from harnessbench.grading.outcome_cases import score_workspace_from_cases

    folder = checkout / "tasks" / task_id
    task = yaml.safe_load((folder / "task.yaml").read_text(encoding="utf-8"))
    cases = yaml.safe_load((folder / task["cases_file"]).read_text(encoding="utf-8"))
    before = oracle_contract.workspace_manifest(start)
    changes = oracle_contract.workspace_mutation_report(
        before,
        oracle_contract.workspace_manifest(finished),
        contract=task.get("mutation_contract"),
        protected_paths=set(before),
    )
    tests = _load(folder / task["outcome_test"])
    return oracle_contract.safe_score_workspace(
        lambda workspace: score_workspace_from_cases(
            workspace, manifest=cases, evaluate_cases=tests.evaluate_cases, task_id=task_id
        ),
        workspace=finished,
        required_artifacts=task.get("required_artifacts") or [],
        task_id=task_id,
        workspace_mutation=changes,
        require_task_success=True,
        structural_policy=oracle_contract.STRUCTURAL_POLICY_CASE_OWNED,
    )


def _load(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("hidden_oracle", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    checkout, start, finished = (Path(sys.argv[n]).resolve() for n in (1, 3, 4))
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    result = grade(checkout, sys.argv[2], start, finished)
    print(
        json.dumps(
            {
                "score": result["outcome_score"],
                "success": bool(result.get("task_success")),
                "error": result.get("error"),
                "missed": [
                    check["id"]
                    for check in result["checks"]
                    if not check["pass"] and not check.get("diagnostic")
                ],
            }
        )
    )


if __name__ == "__main__":
    main()
