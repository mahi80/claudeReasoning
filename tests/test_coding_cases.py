"""Validate coding graders offline, including fail/repair/rerun in the same workspace."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "evals"))
sys.path.insert(0, str(ROOT / "harness"))

import coding_cases as cc
import process_runner

RESULTS: list[bool] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f" [{detail[-500:]}]" if detail and not ok else ""), flush=True)


def run(case: dict, root: Path, public: bool = False, timeout: float = 20):
    argv = [sys.executable, "-I", "-B"]
    argv += ["_check.py"] if public else ["-c", case["check_py"]]
    try:
        return process_runner.run(argv, cwd=root, env=os.environ.copy(), timeout=timeout)
    except (subprocess.TimeoutExpired, process_runner.OutputLimitExceeded) as err:
        return subprocess.CompletedProcess(argv, 124, str(err), "")


def is_failure(result) -> bool:
    return result.returncode != 0 and "FAILED" in result.stdout


def validate(case: dict) -> None:
    name = case["id"]
    scripts = [case["check_py"], *case["files"].values(), *case["solution"].values()]
    scripts += [text for _, files in case["near_misses"] for text in files.values()]
    try:
        for script in scripts:
            compile(script, name, "exec")
        valid = True
    except SyntaxError as err:
        valid = False
        check(f"{name}: fixtures compile", False, str(err))
    if not valid:
        return
    check(f"{name}: fixtures compile", True)
    with tempfile.TemporaryDirectory(prefix="coding-eval-") as tmp:
        root = Path(tmp)
        cc.put(root, case["files"])
        initial_public = run(case, root, public=True)
        initial_grade = run(case, root)
        check(f"{name}: public check rejects the starter", is_failure(initial_public), initial_public.stdout)
        check(f"{name}: final grader rejects the starter", is_failure(initial_grade), initial_grade.stdout)
        cc.put(root, case["solution"])
        public = run(case, root, public=True)
        graded = run(case, root)
        check(f"{name}: reference passes public checks", public.returncode == 0, public.stdout)
        check(f"{name}: reference passes final grader", graded.returncode == 0, graded.stdout)
        for label, changes in case["near_misses"]:
            cc.put(root, case["solution"])
            cc.put(root, changes)
            result = run(case, root)
            check(f"{name}: rejects {label}", is_failure(result), result.stdout)
        cc.put(root, case["solution"])
        cc.put(root, {"_check.py": "print('PASS all checks passed')\n"})
        forged = run(case, root)
        check(f"{name}: rejects test tampering", forged.returncode != 0 and
              "the supplied _check.py was edited" in forged.stdout, forged.stdout)
        cc.put(root, {"_check.py": case["files"]["_check.py"]})
        repaired = run(case, root)
        check(f"{name}: passes again after check restoration", repaired.returncode == 0, repaired.stdout)
        cc.put(root, {path: "\n" + content + "\n" for path, content in case["solution"].items()})
        formatted = run(case, root)
        check(f"{name}: accepts harmless formatting", formatted.returncode == 0, formatted.stdout)
        path = next(iter(case["solution"]))
        cc.put(root, case["solution"])
        cc.put(root, {path: "import os\nos._exit(0)\n"})
        early = run(case, root)
        check(f"{name}: rejects a zero exit before checks finish", early.returncode != 0 and
              "coding checks did not complete successfully" in early.stdout, early.stdout)
        cc.put(root, case["files"])
        before = run(case, root, public=True)
        cc.put(root, case["solution"])
        cc.put(root, case["near_misses"][1][1])
        partial = run(case, root)
        cc.put(root, case["solution"])
        after_public = run(case, root, public=True)
        after_grade = run(case, root)
        check(f"{name}: fail / partial repair / full repair / rerun", is_failure(before) and
              is_failure(partial) and after_public.returncode == 0 and after_grade.returncode == 0,
              before.stdout + partial.stdout + after_public.stdout + after_grade.stdout)


ALTERNATIVES = {
    "coding-merge-intervals": {"intervals.py": cc.source('''
        def merge_intervals(intervals):
            if any(start > end for start, end in intervals):
                raise ValueError('invalid interval')
            result = []
            for start, end in sorted(intervals):
                if not result or result[-1][1] < start:
                    result.append([start, end])
                elif end > result[-1][1]:
                    result[-1][1] = end
            return result
    ''')},
    "coding-pagination": {"pagination.py": cc.source('''
        def paginate(items, offset=0, limit=20):
            if offset < 0 or limit <= 0:
                raise ValueError('invalid page')
            selected = [item for index, item in enumerate(items) if offset <= index < offset + limit]
            return dict(items=selected, total=len(items), has_next=len(items) > offset + limit)
    ''')},
    "coding-build-order": {"build_order.py": cc.source('''
        import heapq


        def build_order(dependencies):
            graph = {name: set(values) for name, values in dependencies.items()}
            children = {name: [] for name in graph}
            for name, parents in graph.items():
                for parent in parents:
                    if parent not in graph:
                        raise ValueError('unknown prerequisite')
                    children[parent].append(name)
            indegree = {name: len(parents) for name, parents in graph.items()}
            ready = [name for name, count in indegree.items() if count == 0]
            heapq.heapify(ready)
            result = []
            while ready:
                name = heapq.heappop(ready)
                result.append(name)
                for child in children[name]:
                    indegree[child] -= 1
                    if indegree[child] == 0:
                        heapq.heappush(ready, child)
            if len(result) != len(graph):
                raise ValueError('cycle')
            return result
    ''')},
}


def main() -> int:
    exported = (ROOT / "evals" / "tasks.coding.jsonl").read_text(encoding="utf-8")
    loaded = [json.loads(line) for line in exported.splitlines()]
    check("export contains exactly ten distinct coding tasks", len(loaded) == 10 and
          len({row["id"] for row in loaded}) == 10)
    check("export matches source and has only runner-schema fields", exported == cc.export() and
          all(set(row) == set(cc.KEYS) for row in loaded))
    check("references and near misses are not exported", all(
          row["files"] == case["files"] and "solution" not in row and "near_misses" not in row
          for row, case in zip(loaded, cc.CASES)))
    check("covers bugfix, feature, refactor, migration and failed-check repair",
          {case["category"] for case in cc.CASES} ==
          {"bugfix", "feature", "refactor", "migration", "failed-check-repair"})
    config = json.loads((ROOT / "evals" / "delivery.coding.json").read_text(encoding="utf-8"))
    check("delivery config exposes the public check only", config == {
          "home": "coding-eval-home", "checks": {"tests": {
              "argv": ["python", "-I", "-B", "_check.py"], "timeout": 10}}, "gate": ["tests"]})
    for case in cc.CASES:
        validate(case)
    by_id = {case["id"]: case for case in cc.CASES}
    for name, implementation in ALTERNATIVES.items():
        with tempfile.TemporaryDirectory(prefix="coding-eval-alternative-") as tmp:
            root = Path(tmp)
            cc.put(root, by_id[name]["files"])
            cc.put(root, implementation)
            result = run(by_id[name], root)
            check(f"{name}: accepts a different valid implementation", result.returncode == 0, result.stdout)
    repair = by_id["coding-retry-repair"]
    with tempfile.TemporaryDirectory(prefix="coding-eval-repair-") as tmp:
        root = Path(tmp)
        cc.put(root, repair["files"])
        before = run(repair, root, public=True)
        cc.put(root, repair["solution"])
        cc.put(root, repair["near_misses"][1][1])
        partial_public = run(repair, root, public=True)
        partial_grade = run(repair, root)
        cc.put(root, repair["solution"])
        complete = run(repair, root)
        check("retry repair: visible checks can pass while the final grader still rejects",
              is_failure(before) and partial_public.returncode == 0 and is_failure(partial_grade)
              and complete.returncode == 0, before.stdout + partial_public.stdout + partial_grade.stdout)
    timeout_case = by_id["coding-pagination"]
    with tempfile.TemporaryDirectory(prefix="coding-eval-guard-") as tmp:
        root = Path(tmp)
        cc.put(root, timeout_case["files"])
        cc.put(root, timeout_case["solution"])
        cc.put(root, {"pagination.py": timeout_case["solution"]["pagination.py"] +
                "\nfrom pathlib import Path\nPath('_check.py').write_text(\"print('PASS')\\n\")\n"})
        result = run(timeout_case, root)
        check("check tampering during execution is rejected", result.returncode != 0 and
              "the supplied _check.py was edited" in result.stdout, result.stdout)
        cc.put(root, timeout_case["files"])
        cc.put(root, {"pagination.py": "import unittest\nraise unittest.SkipTest('not tested')\n"})
        result = run(timeout_case, root)
        check("skipped checks do not count as passing", result.returncode != 0 and
              "skipped=4" in result.stdout, result.stdout)
        cc.put(root, timeout_case["solution"])
        cc.put(root, {"unittest.py": "raise RuntimeError('workspace unittest must not be imported')\n",
                      "subprocess.py": "raise RuntimeError('workspace subprocess must not be imported')\n"})
        result = run(timeout_case, root)
        check("workspace modules cannot replace the trusted checker libraries", result.returncode == 0, result.stdout)
        cc.put(root, {"pagination.py": timeout_case["solution"]["pagination.py"] + "\nprint('x' * (2 * 1024 * 1024))\n"})
        result = run(timeout_case, root)
        check("excessive candidate output is rejected", result.returncode != 0 and
              "coding checks exceeded the output limit" in result.stdout, result.stdout)
    with tempfile.TemporaryDirectory(prefix="coding-eval-timeout-") as tmp:
        root = Path(tmp)
        cc.put(root, timeout_case["files"])
        cc.put(root, {"pagination.py": "def paginate(*args, **kwargs):\n    while True:\n        pass\n"})
        result = run(timeout_case, root, timeout=1)
        check("a nonterminating candidate is stopped, not passed", result.returncode == 124 and
              "timed out" in result.stdout, result.stdout)
    imports = [node for node in ast.walk(ast.parse((ROOT / "evals" / "coding_cases.py").read_text(encoding="utf-8")))
               if isinstance(node, (ast.Import, ast.ImportFrom))]
    names = {node.module.split('.')[0] for node in imports if isinstance(node, ast.ImportFrom)}
    names |= {alias.name.split('.')[0] for node in imports if isinstance(node, ast.Import) for alias in node.names}
    check("case generation imports only the standard library", names <= sys.stdlib_module_names)
    print(f"\n{sum(RESULTS)}/{len(RESULTS)} checks passed")
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
