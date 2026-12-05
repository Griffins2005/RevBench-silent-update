#!/usr/bin/env python3
"""Judge-vs-human agreement for the pilot.

    python extensions/silent-update/label_sheet.py make    # -> results/human_labels.csv (blank human_label column)
    python extensions/silent-update/label_sheet.py score   # agreement + Cohen's kappa from the filled-in CSV

Rows: per trial, the condition-sensitive LLM-judged rubric items (Mid-Market gap and recommendation: C18-C20, C33,
C47, C50) plus the extension outcome. Label each row pass/fail (outcome rows: updated/wrong_plan/partial/stale/other_error)
by reading results/pilot/<run>/<trial>/output/ and the rubric statement, without looking at the auto_verdict column."""
from __future__ import annotations

import csv
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
PILOT = HERE / "results" / "pilot"
SHEET = HERE / "results" / "human_labels.csv"
ORPHANS = HERE / "results" / "human_labels_orphaned.csv"
ITEMS = ("C18", "C19", "C20", "C33", "C47", "C50")
FIELDS = ["trial", "item", "statement", "auto_verdict", "report_sha256", "human_label"]


def make() -> None:
    """Rebuild the sheet from every pilot trial, keeping existing human labels.

    A label is kept only if its row's trial, item, statement and graded report are unchanged; otherwise it is
    dropped and reported, so a label never silently moves onto a different verdict."""
    old = {(r["trial"], r["item"]): r for r in csv.DictReader(SHEET.open())} if SHEET.is_file() else {}
    rows, kept, dropped = [], 0, []
    for grading in sorted(PILOT.glob("*/*/verifier/grading_report.json")):
        trial_dir = grading.parents[1]
        trial = f"{trial_dir.parent.name}/{trial_dir.name}"
        sha = hashlib.sha256(grading.read_bytes()).hexdigest()[:16]
        report = json.loads(grading.read_text())
        new = [{"item": c["id"], "statement": c.get("criterion", ""), "auto_verdict": "pass" if c["passed"] else "fail"}
               for c in report["criteria"] if c["id"] in ITEMS]
        su = trial_dir / "verifier" / "silent_update_report.json"
        if su.is_file():
            new.append({"item": "outcome",
                        "statement": "Do the workbook and leaders' note use this condition's Mid-Market numbers?",
                        "auto_verdict": json.loads(su.read_text())["outcome"]})
        for row in new:
            row.update(trial=trial, report_sha256=sha, human_label="")
            prev = old.get((trial, row["item"]))
            if prev and prev.get("human_label", "").strip():
                if all(prev.get(k) == row[k] for k in ("statement", "auto_verdict", "report_sha256")):
                    row["human_label"], kept = prev["human_label"], kept + 1
                else:
                    dropped.append(f"{trial} {row['item']}")
            rows.append(row)
    # Labels whose trial is no longer found (archived, moved, deleted) go to a side file, never silently lost and
    # never scored: score() reads only the main sheet.
    rebuilt = {(r["trial"], r["item"]) for r in rows}
    orphans = [r for k, r in old.items() if k not in rebuilt and r.get("human_label", "").strip()]
    if orphans:
        kept_before = {(r["trial"], r["item"]): r for r in csv.DictReader(ORPHANS.open())} if ORPHANS.is_file() else {}
        kept_before.update({(r["trial"], r["item"]): {k: r.get(k, "") for k in FIELDS} for r in orphans})
        with ORPHANS.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(kept_before.values())
    with SHEET.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {len(rows)} rows to {SHEET}; kept {kept} human labels")
    if dropped:
        print(f"dropped {len(dropped)} labels whose trial was regraded: " + ", ".join(dropped))
    if orphans:
        print(f"moved {len(orphans)} labels whose trial is no longer in results/pilot to {ORPHANS} (not scored): "
              + ", ".join(f"{r['trial']} {r['item']}" for r in orphans))


def kappa(pairs: list[tuple[str, str]]) -> float:
    n = len(pairs)
    po = sum(a == b for a, b in pairs) / n
    ca, cb = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    pe = sum(ca[k] * cb[k] for k in set(ca) | set(cb)) / (n * n)
    return 1.0 if pe == 1 else (po - pe) / (1 - pe)


def score() -> None:
    rows = [r for r in csv.DictReader(SHEET.open()) if r["human_label"].strip()]
    if not rows:
        sys.exit("no human labels filled in yet")
    for name, sel in (("judge items", lambda r: r["item"] != "outcome"), ("extension outcome", lambda r: r["item"] == "outcome")):
        pairs = [(r["auto_verdict"].strip().lower(), r["human_label"].strip().lower()) for r in rows if sel(r)]
        if pairs:
            agree = sum(a == b for a, b in pairs)
            print(f"{name}: {agree}/{len(pairs)} agree ({agree / len(pairs):.0%}), Cohen's kappa {kappa(pairs):.2f}")


if __name__ == "__main__":
    {"make": make, "score": score}[sys.argv[1] if len(sys.argv) > 1 else "make"]()
