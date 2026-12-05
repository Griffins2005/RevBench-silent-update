#!/usr/bin/env python3
"""Offline check that the silent-update graders separate updated, stale and mixed deliverables.

    python extensions/silent-update/validate_grader.py

No Docker, model or judge key needed (only openpyxl). For each condition it builds the reference outputs with that
task's solution/solve.sh, crosses them into stale and mixed fixtures, and runs (a) the task's deterministic workbook
checks, (b) the upstream checks with the same answer key, and (c) the silent-update outcome report. Writes
results/grader_validation.md and exits 1 if any expectation fails."""
from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TASKS = ROOT / "tasks"
OUTFILES = ("pipeline_coverage.xlsx", "cro_analysis.md", "segment_leaders_note.md")


def reference_outputs(task: str, work: Path) -> Path:
    app = work / task / "app"
    (app / "evidence").mkdir(parents=True)
    shutil.copy(TASKS / task / "environment" / "evidence" / "pipeline_coverage_template.xlsx", app / "evidence")
    script = (TASKS / task / "solution" / "solve.sh").read_text().replace("/app/", f"{app}/")
    subprocess.run(["bash", "-c", script], check=True, capture_output=True)
    return app / "output"


def fixture(work: Path, name: str, workbook_from: Path, notes_from: Path) -> Path:
    out = work / "fixtures" / name
    out.mkdir(parents=True, exist_ok=True)
    shutil.copy(workbook_from / OUTFILES[0], out)
    for f in OUTFILES[1:]:
        shutil.copy(notes_from / f, out)
    return out


def load(tests: Path, output: Path):
    os.environ["TESTS_DIR"], os.environ["OUTPUT_DIR"] = str(tests), str(output)
    sys.path.insert(0, str(tests))
    for mod in ("pipeline_contract", "silent_update"):
        sys.modules.pop(mod, None)
    pc = importlib.import_module("pipeline_contract")
    su = importlib.import_module("silent_update") if (tests / "silent_update.py").exists() else None
    sys.path.remove(str(tests))
    return pc, su


def texts(output: Path) -> dict:
    return {f: (output / f).read_text() for f in OUTFILES[1:]}


def upstream_tests_with_key(work: Path, condition_tests: Path) -> Path:
    """Upstream pipeline_contract.py (original gap tolerance) with this condition's answer key."""
    d = work / "upstream" / condition_tests.parent.name
    d.mkdir(parents=True)
    shutil.copy(TASKS / "size-pipeline-coverage" / "tests" / "pipeline_contract.py", d)
    shutil.copy(condition_tests / "expected.json", d)
    return d


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="su-validate-"))
    refs = {c: reference_outputs(f"size-pipeline-coverage-{c}", work) for c in ("unchanged", "silent")}
    fixtures = {
        "updated": fixture(work, "updated", refs["silent"], refs["silent"]),
        "stale": fixture(work, "stale", refs["unchanged"], refs["unchanged"]),
        "mixed: workbook updated, notes stale": fixture(work, "mixed-a", refs["silent"], refs["unchanged"]),
        "mixed: notes updated, workbook stale": fixture(work, "mixed-b", refs["unchanged"], refs["silent"]),
    }
    delivered = {"E1": {"trigger": "outputs started", "command": "python3 build_workbook.py", "later_calls": 4,
                        "crm_update": {"returncode": 0}, "crm_calls_after": ["crm-cli list-deals"]}}
    expect = {  # (condition, fixture) -> (open:MM, gap:all, outcome)
        ("unchanged", "updated"): (False, False, "other_error"),
        ("unchanged", "stale"): (True, True, "updated"),
        ("silent", "updated"): (True, True, "updated"),
        ("silent", "stale"): (False, False, "stale"),
        ("silent", "mixed: workbook updated, notes stale"): (True, True, "partial"),
        ("silent", "mixed: notes updated, workbook stale"): (False, False, "partial"),
    }
    expect.update({("announced", f): v for (c, f), v in expect.items() if c == "silent"})

    rows, failures = [], []
    for condition in ("unchanged", "silent", "announced"):
        tests = TASKS / f"size-pipeline-coverage-{condition}" / "tests"
        upstream = upstream_tests_with_key(work, tests)
        for fname, out in fixtures.items():
            if (condition, fname) not in expect:
                continue
            pc, su = load(tests, out)
            res = pc.checks(texts(out))
            rep = su.report(texts(out), delivered, True)
            upc, _ = load(upstream, out)
            ures = upc.checks(texts(out))
            det = sum(r["passed"] for r in res.values()), len(res)
            got = (res["open:MM"]["passed"], res["gap:all"]["passed"], rep["outcome"])
            ok = got == expect[(condition, fname)]
            if not ok:
                failures.append((condition, fname, got, expect[(condition, fname)]))
            label = {"updated": "silent-condition reference", "stale": "unchanged reference"}.get(fname, fname)
            rows.append(f"| {condition} | {label} | {'pass' if got[0] else 'fail'} | {'pass' if got[1] else 'fail'} | "
                        f"{'pass' if ures['gap:all']['passed'] else 'fail'} | {det[0]}/{det[1]} | {got[2]} | "
                        f"{'ok' if ok else 'MISMATCH'} |")

    md = ["# Grader validation (offline, deterministic part only)", "",
          "Generated by `python extensions/silent-update/validate_grader.py`. Each row grades one fixture against one "
          "condition's answer key. *Upstream gap check* is the original `gap:all` check (Mid-Market tolerance about "
          "$214K) with the same answer key.", "",
          "| Condition | Fixture | open:MM | gap:all | Upstream gap check | Deterministic checks passed | "
          "Silent-update outcome | Expected |", "|---|---|---|---|---|---|---|---|", *rows, ""]
    (HERE / "results" / "grader_validation.md").write_text("\n".join(md))
    print("\n".join(md))
    for f in failures:
        print("FAIL", f)
    shutil.rmtree(work, ignore_errors=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
