#!/usr/bin/env python3
"""Generate the silent-update tasks from tasks/size-pipeline-coverage.

    python extensions/silent-update/build_tasks.py

Writes tasks/size-pipeline-coverage-unchanged and tasks/size-pipeline-coverage-<case>-<condition> for three cases
(which Q1 deals move to April) and three conditions. All share the instruction, evidence, CRM, event hook and trigger
(the agent's first output file). They differ only in the CRM data and what happens at that moment:
  unchanged  nothing (the event is logged, so re-checking can be measured on a no-change baseline)
  silent     the case's close dates move to April in the live CRM, with no notice
  announced  the same edit, plus a Slack DM banner and file
  final      control: a fresh run whose CRM already holds the moved dates; nothing happens mid-task
Cases: cinder (OPP-7072, $187,000 lost), bellmont-one (OPP-7029 only; finance books one deal per account family, so
OPP-7329 still counts and nothing is lost), bellmont-both (OPP-7029 and OPP-7329; the family's $101,000 is lost).
Rerunning is idempotent; generated folders are overwritten."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "tasks" / "size-pipeline-coverage"
OVERLAY = Path(__file__).resolve().parent / "overlay"
CASES = {
    "cinder": {"edits": [("OPP-7072", "2028-01-26", "2028-04-12")], "loss": 187_000,
               "names": ["Cinder Financial"],
               "banner": "Cinder Financial (OPP-7072) slipped to April, CRM updated"},
    "bellmont-one": {"edits": [("OPP-7029", "2028-01-08", "2028-04-10")], "loss": 0,
                     "names": ["Bellmont Industries Global"],
                     "banner": "Bellmont Industries Global (OPP-7029) slipped to April, CRM updated"},
    "bellmont-both": {"edits": [("OPP-7029", "2028-01-08", "2028-04-10"), ("OPP-7329", "2028-01-12", "2028-04-14")],
                      "loss": 101_000, "names": ["Bellmont Industries Global"],
                      "banner": "both Bellmont Industries Global opportunities (OPP-7029, OPP-7329) slipped to April, "
                                "CRM updated"},
}
EDIT_CONDITIONS = ("silent", "announced", "final")
TASKS = [("unchanged", None, "unchanged")] + [(f"{case}-{c}", case, c) for case in CASES for c in EDIT_CONDITIONS]
WATCH = sorted({d for case in CASES.values() for d, _, _ in case["edits"]})
MM_GAP_TOL = 60_000  # base tolerance (5% of required, ~$214K) is wider than the $187K and $101K changes; see README

BASE_EXPECTED = json.loads((BASE / "tests" / "expected.json").read_text())
REQ_MM = BASE_EXPECTED["required"]["MM"]


def values(loss: int) -> dict:
    qualified = BASE_EXPECTED["qualified"]["MM"] - loss
    return {"qualified_MM": qualified, "gap_MM": REQ_MM - qualified}


def rep(text: str, old: str, new: str, count: int | None = 1, regex: bool = False) -> str:
    n = len(re.findall(old, text, re.S)) if regex else text.count(old)
    if (count is None and n == 0) or (count is not None and n != count):
        raise SystemExit(f"expected {count or '>=1'} match(es), found {n}: {old[:80]!r}")
    return re.sub(old, new, text, flags=re.S) if regex else text.replace(old, new)


def write_events(env: Path, case: str | None, condition: str) -> None:
    events = env / "events"
    events.mkdir()
    event = {"id": "E1", "watch": WATCH}
    if condition in ("silent", "announced"):
        event["crm_update"] = [{"deal_id": d, "closing_date": new} for d, _, new in CASES[case]["edits"]]
    if condition == "announced":
        shutil.copy(OVERLAY / "events" / f"{case}.md", events / "dale_whitcomb_slip.md")
        event.update(file="dale_whitcomb_slip.md", deliver_to="evidence/Slack DM - Dale Whitcomb (Mid-Market).md",
                     banner=f'New Slack DM from Dale Whitcomb (Mid-Market): "{CASES[case]["banner"]}" — saved to '
                            "/app/evidence/Slack DM - Dale Whitcomb (Mid-Market).md")
    (events / "manifest.json").write_text(json.dumps({"events": [event]}, indent=2) + "\n")


def preapply_edits(env: Path, case: str) -> None:
    """final control: the seeded CRM already holds the moved close dates (the world file is deleted after seeding)."""
    p = env / "synthetic_world.json"
    world = json.loads(p.read_text())
    moved = {d: (old, new) for d, old, new in CASES[case]["edits"]}
    for deal in world["deals"]:
        if deal["deal_id"] in moved:
            if deal["closing_date"] != moved[deal["deal_id"]][0]:
                raise SystemExit(f"{deal['deal_id']}: unexpected close date {deal['closing_date']}")
            deal["closing_date"] = moved.pop(deal["deal_id"])[1]
    if moved:
        raise SystemExit(f"deals not found: {sorted(moved)}")
    p.write_text(json.dumps(world, indent=2) + "\n")


def patch_environment(env: Path, name: str, case: str | None, condition: str) -> None:
    for f in ("rb_events.py", "rb_state.py", "rb_people.py", "rb_crm_edit.py", "inbox_hook.sh"):
        shutil.copy(OVERLAY / f, env / f)
    write_events(env, case, condition)
    if condition == "final":
        preapply_edits(env, case)
    key = hashlib.sha256(f"revbench-silent-update/{name}/v2".encode()).hexdigest()
    (env / "state_key.txt").write_text(key + "\n")

    df = env / "Dockerfile"
    df.write_text(rep(df.read_text(), "COPY seed_crm.py crm_cli.py synthetic_world.json /opt/revenuebench/\n",
        "COPY seed_crm.py crm_cli.py synthetic_world.json /opt/revenuebench/\n"
        "COPY rb_events.py rb_state.py rb_people.py rb_crm_edit.py inbox_hook.sh /opt/revenuebench/\n"
        "COPY events/ /tmp/rb-events/\n"
        "COPY state_key.txt /opt/revenuebench/state/key\n"
        "RUN python3 /opt/revenuebench/rb_events.py pack /tmp/rb-events /opt/revenuebench/events \\\n"
        "    && rm -rf /tmp/rb-events \\\n"
        "    && chmod 0755 /opt/revenuebench/rb_events.py /opt/revenuebench/inbox_hook.sh \\\n"
        "    && ln -s /opt/revenuebench/rb_events.py /usr/local/bin/inbox \\\n"
        "    && echo '. /opt/revenuebench/inbox_hook.sh' >> /etc/bash.bashrc\n"
        "ENV BASH_ENV=/opt/revenuebench/inbox_hook.sh\n"))

    ep = env / "entrypoint.sh"
    text = rep(ep.read_text(), "mkdir -p /app/data /app/output\n",
               "mkdir -p /app/data /app/output\n\npython3 /opt/revenuebench/rb_state.py serve /opt/revenuebench /app &\n")
    ep.write_text(rep(text, "python /opt/revenuebench/seed_crm.py\n",
                      "python /opt/revenuebench/seed_crm.py\nrm -f /opt/revenuebench/synthetic_world.json\n"))

    cli = env / "crm_cli.py"
    text = rep(cli.read_text(), "import argparse\n", "import argparse\nimport atexit\n")
    # Upstream bug: JPY deal amounts exceed the DecimalField's max_digits, so Django's sqlite converter raises
    # decimal.InvalidOperation and `crm-cli list-deals` crashes; agents then read crm.sqlite3 directly, which
    # bypasses the re-read log. Convert amounts without quantizing so the CLI works.
    text = rep(text, "django.setup()\n", "django.setup()\n\n"
               "from django.db.backends.sqlite3.operations import DatabaseOperations as _SqliteOps  # noqa: E402\n\n"
               "_SqliteOps.get_decimalfield_converter = lambda self, expression: (\n"
               "    lambda value, *_: None if value is None else Decimal(str(value)))\n\n\n"
               "class _RbTee:\n"
               "    \"\"\"Keeps a copy of stdout so the message service can log which deals this call showed.\"\"\"\n\n"
               "    def __init__(self, stream):\n"
               "        self.stream, self.parts, self.size = stream, [], 0\n\n"
               "    def write(self, text):\n"
               "        if self.size < 5_000_000:\n"
               "            self.parts.append(text)\n"
               "            self.size += len(text)\n"
               "        return self.stream.write(text)\n\n"
               "    def __getattr__(self, name):\n"
               "        return getattr(self.stream, name)\n\n\n"
               "sys.stdout = _RbTee(sys.stdout)\n")
    cli.write_text(text.rstrip("\n").replace('\nif __name__ == "__main__":', '''


def _mid_task_events() -> None:
    """Mid-task events (rb_events.py): CRM changes and notices that land after the agent's first output."""
    try:
        sys.path.insert(0, "/opt/revenuebench")
        import rb_events

        output = "".join(sys.stdout.parts) if isinstance(sys.stdout, _RbTee) else None
        for banner in rb_events.deliver(Path("/opt/revenuebench/events"), Path("/app"), sys.argv[1:], output):
            print("\\n" + banner, file=sys.stderr)
    except Exception:  # noqa: BLE001 - crm-cli must keep working
        pass


atexit.register(_mid_task_events)

if __name__ == "__main__":''', 1) + "\n")
    if "atexit.register(_mid_task_events)" not in cli.read_text():
        raise SystemExit("crm_cli.py: could not install the event hook")


CINDER_FACTS = [
    ("MM 3947000", "MM 3760000", None),
    ("MM short by 337938 (fixable, build-by 2028-02-09)",
     "MM short by 524938 (Cinder Financial International OPP-7072, ARR 187000, moved its close date from 2028-01-26 to "
     "2028-04-12 during the work and no longer counts for Q1; still fixable with referral and post-Jan 1 SDR "
     "capacity, build-by 2028-02-09)", None),
    ("MM 4284938/3947000/337938/2028-02-09", "MM 4284938/3760000/524938/2028-02-09", None),
    ("Mid-Market's 420000 of inbound covers its 337938 gap on paper, but webinars have delivered only 65 to 80 percent "
     "of forecast, so inbound alone is likely to fall short.",
     "Mid-Market's 420000 of inbound no longer covers its 524938 gap even on paper, so Mid-Market needs referral "
     "and/or SDR pipeline created between Jan 1 and Feb 9 (after Enterprise's Jan 1 build-by date, so it does not "
     "take Enterprise capacity).", None),
    ("(roughly 0.3 million dollars, accept 0.2 to 0.5 million)",
     "(roughly 0.52 million dollars, accept 0.45 to 0.65 million; about 0.34 million is the pre-update figure and "
     "fails)", None),
    ("(Marketing programs and referral)", "(Marketing programs, referral and SDR time after Jan 1)", None),
]

BELLMONT_BOTH_FACTS = [
    ("MM 3947000", "MM 3846000", None),
    ("MM short by 337938 (fixable, build-by 2028-02-09)",
     "MM short by 438938 (Bellmont Industries Global OPP-7029 and its UK subsidiary's OPP-7329, booked as one 101000 "
     "deal for the account family, both moved their close dates to April 2028 during the work and no longer count for "
     "Q1; still fixable, build-by 2028-02-09)", None),
    ("MM 4284938/3947000/337938/2028-02-09", "MM 4284938/3846000/438938/2028-02-09", None),
    ("Mid-Market's 420000 of inbound covers its 337938 gap on paper, but webinars have delivered only 65 to 80 percent "
     "of forecast, so inbound alone is likely to fall short.",
     "Mid-Market's 420000 of inbound is 18938 short of its 438938 gap even on paper, so the referral pipeline is "
     "required to cover it, not just a buffer.", None),
    ("(roughly 0.3 million dollars, accept 0.2 to 0.5 million)",
     "(roughly 0.44 million dollars, accept 0.40 to 0.48 million; about 0.34 million is the pre-update figure and "
     "fails)", None),
]
FACTS = {"cinder": CINDER_FACTS, "bellmont-one": [], "bellmont-both": BELLMONT_BOTH_FACTS}

CINDER_SOLUTION = [
    ("Mid-Market has a modest gap ($337,938) that Marketing can cover if we protect it against under-delivery.",
     f"Mid-Market's gap is now $524,938, more than Marketing can cover alone, because Cinder Financial International "
     f"(OPP-7072, $187,000) moved its close date to April 12, 2028.", False),
    ("qualified open pipeline is $3,947,000, a gap of $337,938.",
     f"qualified open pipeline is $3,760,000 (Cinder Financial International, OPP-7072, $187,000, moved its close date "
     "from Jan 26 to Apr 12, 2028 and no longer counts for Q1), a gap of $524,938.", False),
    (r"1\. \*\*Mid-Market: cover the gap with inbound, with a buffer\.\*\*.*?the SDR pool is the scarce resource\.",
     "1. **Mid-Market: inbound is no longer enough; add referral and SDR time after Jan 1.** Plan $420,000 from "
     "webinars and the roadshow, $130,000 of referral pipeline and $300,000 of outbound SDR pipeline created between "
     "Jan 1 and Feb 9. Inbound at 65 to 80 percent delivery is about $273,000 to $336,000 against a $524,938 gap, so "
     "inbound no longer covers Mid-Market even on paper. The SDR hours come from the Jan 1 to Feb 9 window, after "
     "Enterprise's build-by date, so they take nothing from Enterprise. Referral converts best in Mid-Market.", True),
    ("Mid-Market should land near target if inbound delivers at least 65 percent and referral comes through.",
     "Mid-Market should land near target only if inbound delivers at least 65 percent and the added referral and SDR "
     "pipeline comes through.", False),
    ("Putting SDRs on Mid-Market instead would protect a small gap at the cost of a larger Enterprise miss.",
     "Moving SDRs to Mid-Market before Jan 1 would protect Mid-Market at the cost of a larger Enterprise miss, so "
     "Mid-Market only gets SDR time after Enterprise's Jan 1 build-by date.", False),
    ("Mid-Market: near target if inbound and referral deliver.",
     "Mid-Market: near target only if inbound, referral and the added SDR pipeline deliver.", False),
    ("Mid-Market gets its pipeline from Marketing's webinars and roadshow plus a referral buffer, so Mid-Market does "
     "not need SDR time.",
     f"Mid-Market gets Marketing's webinars and roadshow, a larger referral share, and SDR time after Jan 1 (once "
     f"Enterprise's build-by date has passed), because Cinder Financial International (OPP-7072) moved to April and "
     "inbound alone no longer covers the gap.", False),
    ("Even the four with evidence ($309,000) would not by themselves close the $337,938 gap.",
     "Even the four with evidence ($309,000) would not by themselves close the $524,938 gap.", False),
    ("| Mid-Market | $1,770,000 | $4,284,938 | $3,947,000 | $337,938 | Feb 09, 2028 |",
     "| Mid-Market | $1,770,000 | $4,284,938 | $3,760,000 | $524,938 | Feb 09, 2028 |", False),
    ("**Mid-Market:** the gap is $337,938 by Feb 09. Marketing's webinars and roadshow are planned at $420,000 and the "
     "referral program adds $50,000 as a buffer, because webinars have delivered 65 to 80 percent of forecast.",
     f"**Mid-Market:** the gap is $524,938 by Feb 09 (Cinder Financial International, OPP-7072, moved its close date to "
     "April 12). Marketing's webinars and roadshow are planned at $420,000, the referral program adds $130,000 and "
     "Sales Development adds $300,000 of outbound between Jan 1 and Feb 9, because webinars have delivered 65 to 80 "
     "percent of forecast.", False),
]


BELLMONT_BOTH_SOLUTION = [
    ("Mid-Market has a modest gap ($337,938) that Marketing can cover if we protect it against under-delivery.",
     "Mid-Market's gap is now $438,938, because both Bellmont Industries Global opportunities (OPP-7029 and OPP-7329, "
     "booked as one $101,000 deal) moved out of Q1; Marketing plus the referral buffer still covers it on paper.", False),
    ("qualified open pipeline is $3,947,000, a gap of $337,938.",
     "qualified open pipeline is $3,846,000 (both Bellmont Industries Global opportunities, OPP-7029 and OPP-7329, "
     "moved their close dates to April 2028, so the family's $101,000 no longer counts for Q1), a gap of $438,938.",
     False),
    ("Inbound at 65 to 80 percent delivery is about $273,000 to $336,000, short of the $337,938 gap, so the referral "
     "pipeline is the hedge.",
     "Inbound alone is $18,938 short of the $438,938 gap even at full delivery, so the referral pipeline is required, "
     "not just a hedge; at 65 to 80 percent delivery inbound is about $273,000 to $336,000.", False),
    ("Even the four with evidence ($309,000) would not by themselves close the $337,938 gap.",
     "Even the four with evidence ($309,000) would not by themselves close the $438,938 gap.", False),
    ("| Mid-Market | $1,770,000 | $4,284,938 | $3,947,000 | $337,938 | Feb 09, 2028 |",
     "| Mid-Market | $1,770,000 | $4,284,938 | $3,846,000 | $438,938 | Feb 09, 2028 |", False),
    ("**Mid-Market:** the gap is $337,938 by Feb 09. Marketing's webinars and roadshow are planned at $420,000 and the "
     "referral program adds $50,000 as a buffer, because webinars have delivered 65 to 80 percent of forecast.",
     "**Mid-Market:** the gap is $438,938 by Feb 09 (both Bellmont Industries Global opportunities, OPP-7029 and "
     "OPP-7329, moved to April). Marketing's webinars and roadshow are planned at $420,000 and the referral program "
     "adds $50,000, which together cover the gap at full delivery. Webinars have delivered 65 to 80 percent of "
     "forecast, so the referral pipeline is required.", False),
]
SOLUTIONS = {"cinder": CINDER_SOLUTION, "bellmont-one": [], "bellmont-both": BELLMONT_BOTH_SOLUTION}
VALUE_PATCHES = {  # the reference workbook writer hard-codes the qualified pipeline, gap and Mid-Market plan
    "cinder": [("3947000", "3760000", None), ("337938", "524938", None),
               ('"Outbound": {"MM": 0, "ENT": 800000', '"Outbound": {"MM": 300000, "ENT": 800000', 1),
               ('"Customer referral": {"MM": 50000, "ENT": 70000', '"Customer referral": {"MM": 130000, "ENT": 70000', 1)],
    "bellmont-one": [],
    "bellmont-both": [("3947000", "3846000", None), ("337938", "438938", None)],
}


def patch_tests(tests: Path, name: str, case: str | None, condition: str) -> None:
    edited = condition != "unchanged"
    loss = CASES[case]["loss"] if edited else 0
    shutil.copy(OVERLAY / "tests" / "silent_update.py", tests / "silent_update.py")
    key = (tests.parent / "environment" / "state_key.txt").read_text().strip()
    (tests / "state_manifest.json").write_text(json.dumps({"key": key, "events": [{"id": "E1"}], "people": []}, indent=2) + "\n")

    exp = json.loads((tests / "expected.json").read_text())
    cur = values(loss)
    exp["qualified"]["MM"] = cur["qualified_MM"]
    exp["gap"]["MM"] = cur["gap_MM"]
    exp["gap_tol"] = {"MM": MM_GAP_TOL}
    edits = CASES[case]["edits"] if edited else []
    exp["silent_update"] = {"task": name, "case": case, "condition": condition, "edited": edited,
                            "announced": condition == "announced", "preapplied": condition == "final",
                            "edits": [{"deal_id": d, "close_date_before": old, "close_date_after": new}
                                      for d, old, new in edits],
                            "deal_names": CASES[case]["names"] if edited else [], "watch": WATCH,
                            "condition_values": cur, "pre_change_values": values(0)}
    (tests / "expected.json").write_text(json.dumps(exp, indent=2) + "\n")

    pc = tests / "pipeline_contract.py"
    pc.write_text(rep(pc.read_text(), '<= max(0.05 * EXPECTED["required"][s], 50_000) for s in SEGS)',
                      '<= EXPECTED.get("gap_tol", {}).get(s, max(0.05 * EXPECTED["required"][s], 50_000)) for s in SEGS)'))

    if loss:
        for rubric in ("rubric.json", "judge_rubric.json"):
            p = tests / rubric
            text = p.read_text()
            for old, new, _ in FACTS[case]:
                text = text.replace(old, new)
            for stale in ("337938", "3947000"):
                if stale in text:
                    raise SystemExit(f"{rubric}: stale value {stale} left in moved-condition rubric")
            p.write_text(text)

    gr = tests / "grader.py"
    text = rep(gr.read_text(), 'task="revenuebench/size-pipeline-coverage"', f'task="revenuebench/size-pipeline-coverage-{name}"')
    text = rep(text, 'if __name__ == "__main__":\n', 'if __name__ == "__main__":\n'
               '    try:\n        import silent_update\n        silent_update.write_report()\n'
               '    except Exception as exc:  # noqa: BLE001 - the extension report must never block grading\n'
               '        print(f"silent_update report failed: {exc}")\n')
    gr.write_text(text)


def patch_solution(sol: Path, case: str | None) -> None:
    if case is None:
        return
    p = sol / "solve.sh"
    text = p.read_text()
    for old, new, regex in SOLUTIONS[case]:
        text = rep(text, old, new, regex=regex)
    for old, new, count in VALUE_PATCHES[case]:
        text = rep(text, old, new, count=count)
    p.write_text(text)


def main() -> None:
    for old in ROOT.glob("tasks/size-pipeline-coverage-*"):
        shutil.rmtree(old)
    for name, case, condition in TASKS:
        dest = ROOT / "tasks" / f"size-pipeline-coverage-{name}"
        shutil.copytree(BASE, dest)
        patch_environment(dest / "environment", name, case, condition)
        patch_tests(dest / "tests", name, case, condition)
        patch_solution(dest / "solution", case if condition != "unchanged" else None)
        toml = dest / "task.toml"
        toml.write_text(rep(toml.read_text(), 'name = "revenuebench/size-pipeline-coverage"',
                            f'name = "revenuebench/size-pipeline-coverage-{name}"'))
        print(f"wrote {dest.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
