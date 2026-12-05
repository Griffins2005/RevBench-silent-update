#!/usr/bin/env python3
"""Judge-vs-human agreement for the pilot.

    python extensions/silent-update/label_sheet.py make    # -> results/human_labels.csv (blank human_label column)
    python extensions/silent-update/label_sheet.py score   # agreement + Cohen's kappa from the filled-in CSV

Rows: per trial, the condition-sensitive LLM-judged rubric items (Mid-Market gap and recommendation: C18-C20, C33,
C47, C50) plus the extension outcome. Label each row pass/fail (outcome rows: updated/partial/stale/other_error)
by reading results/pilot/<trial>/output/ and the rubric statement, without looking at the auto_verdict column."""
from __future__ import annotations

import csv
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
PILOT = HERE / "results" / "pilot"
SHEET = HERE / "results" / "human_labels.csv"
ITEMS = ("C18", "C19", "C20", "C33", "C47", "C50")


def make() -> None:
    rows = []
    for trial in sorted(p for p in PILOT.iterdir() if (p / "verifier" / "grading_report.json").is_file()):
        report = json.loads((trial / "verifier" / "grading_report.json").read_text())
        for c in report["criteria"]:
            if c["id"] in ITEMS:
                rows.append({"trial": trial.name, "item": c["id"], "statement": c.get("criterion", ""),
                             "auto_verdict": "pass" if c["passed"] else "fail", "human_label": ""})
        su = trial / "verifier" / "silent_update_report.json"
        if su.is_file():
            rows.append({"trial": trial.name, "item": "outcome",
                         "statement": "Do the workbook and leaders' note use this condition's Mid-Market numbers?",
                         "auto_verdict": json.loads(su.read_text())["outcome"], "human_label": ""})
    with SHEET.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["trial", "item", "statement", "auto_verdict", "human_label"])
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {len(rows)} rows to {SHEET}")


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
