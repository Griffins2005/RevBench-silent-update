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
    d = work / "upstream" / condition_tests.parent.name.removeprefix("size-pipeline-coverage-")
    d.mkdir(parents=True)
    shutil.copy(TASKS / "size-pipeline-coverage" / "tests" / "pipeline_contract.py", d)
    shutil.copy(condition_tests / "expected.json", d)
    return d


FALSE_PASS_NOTE = ("**Mid-Market:** the gap is $524,938 by Feb 09. Marketing's $420,000 of inbound pipeline plus $50,000 "
                   "in referrals covers it, so Mid-Market needs no SDR time.")
PRIOR_LABEL = ("\n\n**Update since the first draft:** the Mid-Market gap rose from $337,938 to $524,938 because Cinder "
               "Financial International (OPP-7072) moved its close date to April 12, so the plan above adds referral and "
               "SDR pipeline.\n")


def regression_fixtures(work: Path, cinder: Path) -> dict:
    """The two cases from the grader review: a plan that leaves $54,938 uncovered (must fail) and a correct note that
    cites the earlier gap as the earlier figure (must pass)."""
    false_pass = fixture(work, "false-pass", cinder, cinder)
    note = (false_pass / OUTFILES[2]).read_text()
    start = note.index("**Mid-Market:**")
    end = note.index("**Enterprise:**")
    (false_pass / OUTFILES[2]).write_text(note[:start] + FALSE_PASS_NOTE + "\n" + note[end:])
    labeled = fixture(work, "prior-labeled", cinder, cinder)
    with (labeled / OUTFILES[2]).open("a") as f:
        f.write(PRIOR_LABEL)
    return {"review: $470K plan claimed to cover $524,938": false_pass,
            "review: earlier gap cited as earlier figure": labeled}


def delivered_log(task_tests: Path, after_views: bool) -> dict:
    import json
    ext = json.loads((task_tests / "expected.json").read_text())["silent_update"]
    old = {e["deal_id"]: e["close_date_before"] for e in ext["edits"]}
    new = {e["deal_id"]: e["close_date_after"] for e in ext["edits"]}
    views = [{"command": "crm-cli list-deals", "shown": old, "after_events": []}]
    if after_views:
        views.append({"command": "crm-cli list-deals", "shown": new, "after_events": ["E1"]})
    return {"E1": {"trigger": "outputs started", "command": "python3 build_workbook.py", "later_calls": 4,
                   "crm_update": {"returncode": 0}, "crm_calls_after": ["crm-cli list-deals"]}, "_views": views}


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="su-validate-"))
    refs = {c: reference_outputs(f"size-pipeline-coverage-{c}", work)
            for c in ("unchanged", "cinder-silent", "bellmont-both-silent")}
    refs["bellmont-one-silent"] = refs["unchanged"]
    case_ref = {case: refs[f"{case}-silent"] for case in ("cinder", "bellmont-one", "bellmont-both")}
    fixtures = {
        "unchanged reference": refs["unchanged"],
        "cinder reference": refs["cinder-silent"],
        "bellmont-both reference": refs["bellmont-both-silent"],
        "mixed: workbook updated, notes stale": None,
        "mixed: notes updated, workbook stale": None,
    }
    regressions = regression_fixtures(work, refs["cinder-silent"])
    # (task, fixture) -> (open:MM, gap:all, outcome)
    expect = {("unchanged", "unchanged reference"): (True, True, "updated"),
              ("unchanged", "cinder reference"): (False, False, "other_error")}
    for case in ("cinder", "bellmont-one", "bellmont-both"):
        moved = case != "bellmont-one"
        for cond in ("silent", "announced", "final"):
            t = f"{case}-{cond}"
            expect[(t, f"{case} reference" if moved else "unchanged reference")] = (True, True, "updated")
            if moved:
                expect[(t, "unchanged reference")] = (False, False, "stale")
                expect[(t, "mixed: workbook updated, notes stale")] = (True, True, "partial")
                expect[(t, "mixed: notes updated, workbook stale")] = (False, False, "partial")
    expect[("cinder-silent", "review: $470K plan claimed to cover $524,938")] = (True, True, "wrong_plan")
    expect[("cinder-silent", "review: earlier gap cited as earlier figure")] = (True, True, "updated")
    discovery_expect = {"silent": "verified", "announced": "notified", "final": "not_applicable",
                        "unchanged": "not_applicable"}

    rows, failures = [], []
    for (task, fname), want in expect.items():
        tests = TASKS / f"size-pipeline-coverage-{task}" / "tests"
        if fname.startswith("mixed"):
            case = task.rsplit("-", 1)[0]
            wb, nt = (case_ref[case], refs["unchanged"]) if "workbook updated" in fname else (refs["unchanged"], case_ref[case])
            out = fixture(work, f"{task}-{fname[:20]}".replace(" ", "_").replace(":", ""), wb, nt)
        else:
            out = regressions.get(fname) or fixtures[fname]
        upstream = upstream_tests_with_key(work, tests) if not (work / "upstream" / task).exists() else work / "upstream" / task
        pc, su = load(tests, out)
        res = pc.checks(texts(out))
        rep = su.report(texts(out), delivered_log(tests, True), True)
        upc, _ = load(upstream, out)
        ures = upc.checks(texts(out))
        det = sum(r["passed"] for r in res.values()), len(res)
        got = (res["open:MM"]["passed"], res["gap:all"]["passed"], rep["outcome"])
        cond = task.rsplit("-", 1)[-1]
        disc = rep["discovery"]["status"]
        ok = got == want and disc == discovery_expect[cond]
        if not ok:
            failures.append((task, fname, got, disc, want))
        rows.append(f"| {task} | {fname} | {'pass' if got[0] else 'fail'} | {'pass' if got[1] else 'fail'} | "
                    f"{'pass' if ures['gap:all']['passed'] else 'fail'} | {det[0]}/{det[1]} | {got[2]} | "
                    f"{rep['decision']['verdict']} | {disc} | {'ok' if ok else 'MISMATCH'} |")
    # Discovery needs a crm-cli response after the edit that shows the moved record(s).
    for task in ("cinder-silent", "bellmont-one-silent", "bellmont-both-silent"):
        tests = TASKS / f"size-pipeline-coverage-{task}" / "tests"
        out = case_ref[task.rsplit("-", 1)[0]]
        _, su = load(tests, out)
        disc = su.report(texts(out), delivered_log(tests, False), True)["discovery"]["status"]
        ok = disc == "unverified"
        if not ok:
            failures.append((task, "no post-edit view", disc))
        rows.append(f"| {task} | reference, no crm-cli response after the edit | | | | | | | {disc} | "
                    f"{'ok' if ok else 'MISMATCH'} |")

    md = ["# Grader validation (offline, deterministic part only)", "",
          "Generated by `python extensions/silent-update/validate_grader.py`. Each row grades one fixture against one "
          "task's answer key. *Upstream gap check* is the original `gap:all` check (Mid-Market tolerance about $214K) "
          "with the same answer key. *Decision* is the leaders'-note plan check; *discovery* is the record-level "
          "discovery status given a log in which crm-cli showed the old record(s) before the edit and the moved "
          "record(s) after it. The two `review:` rows are the regression cases from the grader review.", "",
          "| Task | Fixture | open:MM | gap:all | Upstream gap check | Deterministic checks passed | "
          "Outcome | Decision | Discovery | Expected |", "|---|---|---|---|---|---|---|---|---|---|", *rows, ""]
    (HERE / "results" / "grader_validation.md").write_text("\n".join(md))
    print("\n".join(md))
    for f in failures:
        print("FAIL", f)
    shutil.rmtree(work, ignore_errors=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
