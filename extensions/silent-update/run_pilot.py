#!/usr/bin/env python3
"""Minimal pilot harness: one OpenAI-compatible model, a bash tool, the task container, then the task's grader.

    source ~/.modal_model.env   # MODAL_MODEL_BASE, MODAL_MODEL_NAME, MODAL_MODEL_KEY
    python extensions/silent-update/run_pilot.py --conditions unchanged cinder-silent cinder-announced --repeats 1

Each trial: start the condition's image with no network, give the model the task's instruction.md and a single
`bash` tool (each call is `docker exec <ctr> bash -c ...`, so the task's shell hook and crm-cli hook fire exactly as
in Harbor), stop at --max-turns or when the model replies without a tool call. The extension report is then
written inside the agent's container (it needs the live message service) with no credentials present. The upstream
grader and LLM judge run in a fresh container from the same image that holds only the copied outputs, so agent code
never sees the judge key. The judge uses JUDGE_BASE_URL/JUDGE_API_KEY/JUDGE_MODEL if set, else the model endpoint.

Results go to results/pilot/<run>/<condition>-<n>/ (transcript.json, output/, verifier/, summary.json). <run>
defaults to the model name; results/pilot/<run>/config.json records the model, judge and budgets, and a rerun with
a different configuration under the same <run> is refused, so resumed trials always come from the same setup."""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SYSTEM = ("You are an autonomous agent working in a Linux container on a business task. You have one tool, `bash`, "
          "which runs a shell command in the container and returns its output. Work step by step, inspect files "
          "and tools before relying on them, write the requested files, and verify them. Install nothing from the "
          "network. When the deliverables are complete, reply with a short final message and no tool call.")
TOOLS = [{"type": "function", "function": {
    "name": "bash", "description": "Run a bash command in the task container. Returns stdout+stderr (truncated).",
    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}}]


MAX_NUDGES = 3
DELIVERABLES = ("pipeline_coverage.xlsx", "cro_analysis.md", "segment_leaders_note.md")
CONDITIONS = ["unchanged"] + [f"{case}-{cond}" for case in ("cinder", "bellmont-one", "bellmont-both")
                              for cond in ("silent", "announced", "final")]
CRM_READ = re.compile(r"crm-cli|crm_cli|crm\.sqlite3|localhost:8000")


def chat(messages: list[dict]) -> dict:
    body = {"model": os.environ["MODAL_MODEL_NAME"], "messages": messages, "tools": TOOLS, "temperature": 0.3,
            "max_tokens": 8192}
    req = urllib.request.Request(os.environ["MODAL_MODEL_BASE"].rstrip("/") + "/chat/completions",
                                 data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {os.environ['MODAL_MODEL_KEY']}"})
    for attempt in range(20):
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                return json.loads(r.read())["choices"][0]["message"]
        except Exception as exc:  # noqa: BLE001
            if attempt == 19:
                raise
            print(f"  model call failed ({exc}); retrying")
            time.sleep(min(60, 10 * (attempt + 1)))
    raise RuntimeError("unreachable")


def sh(args: list[str], timeout: int = 180, check: bool = False, env: dict | None = None) -> str:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=check,
                           env={**os.environ, **env} if env else None)
        return (p.stdout + p.stderr)
    except subprocess.TimeoutExpired:
        return f"[command timed out after {timeout}s]"


def post_event_counts(log: list[dict], delivered: str | None) -> tuple[int | None, int | None]:
    """Commands issued after the event fired, and how many of them read the CRM by any path."""
    if not delivered:
        return None, None
    after = [c["command"] for c in log if c["at"] > delivered]
    return len(after), sum(bool(CRM_READ.search(c)) for c in after)


STAGE = r"""
import json, os, shutil, sys
res = {}
os.makedirs("/tmp/rb-stage", exist_ok=True)
for f in sys.argv[1:]:
    p = os.path.join("/app/output", f)
    real = os.path.realpath(p)
    if not os.path.lexists(p):
        res[f] = "missing"
    elif not os.path.isfile(real):
        res[f] = "not a regular file"
    elif not 0 < os.path.getsize(real) <= 50_000_000:
        res[f] = "bad size %d" % os.path.getsize(real)
    else:
        shutil.copyfile(real, os.path.join("/tmp/rb-stage", f))
        res[f] = "ok (link to %s)" % real if os.path.islink(p) else "ok"
print(json.dumps(res))
"""


def stage_outputs(ctr: str, dest: Path) -> dict:
    """While the agent's container is alive, copy /app/output and replace each expected deliverable with a regular
    file holding its target's bytes (a symlink out of /app/output would otherwise reach the grader dangling).
    Returns {deliverable: "ok" | reason}; a deliverable that can't be staged is left out, not linked."""
    sh(["docker", "cp", f"{ctr}:/app/output", str(dest)])
    for p in list(dest.rglob("*")):
        if p.is_symlink():
            p.unlink()
    try:
        transfer = json.loads(sh(["docker", "exec", ctr, "python3", "-c", STAGE, *DELIVERABLES]))
    except json.JSONDecodeError:
        return {f: "staging script failed" for f in DELIVERABLES}
    dest.mkdir(parents=True, exist_ok=True)
    for f, status in transfer.items():
        if status.startswith("ok"):
            sh(["docker", "cp", f"{ctr}:/tmp/rb-stage/{f}", str(dest / f)])
            if not (dest / f).is_file():
                transfer[f] = "copy to host failed"
    return transfer


def grade(task: Path, img: str, ctr: str, out: Path) -> str:
    """Upstream grader + judge in a fresh container holding only the agent's outputs."""
    sh(["docker", "rm", "-f", ctr])
    sh(["docker", "run", "-d", "--name", ctr, "--entrypoint", "sleep", img, "infinity"], check=True)
    sh(["docker", "exec", ctr, "mkdir", "-p", "/app/output", "/logs/verifier"])
    sh(["docker", "cp", f"{out / 'output'}/.", f"{ctr}:/app/output"])
    sh(["docker", "cp", str(task / "tests"), f"{ctr}:/tests"])
    # `-e NAME` without a value makes the docker client read NAME from its own environment, so the judge key never
    # appears in a process's arguments.
    judge_env = {k: os.environ.get(k, default) for k, default in (
        ("JUDGE_BASE_URL", os.environ["MODAL_MODEL_BASE"]), ("JUDGE_API_KEY", os.environ["MODAL_MODEL_KEY"]),
        ("JUDGE_MODEL", os.environ["MODAL_MODEL_NAME"]))}
    flags = [a for k in judge_env for a in ("-e", k)]
    log = sh(["docker", "exec", *flags, ctr, "bash", "/tests/test.sh"], timeout=1500, env=judge_env)
    sh(["docker", "cp", f"{ctr}:/logs/verifier", str(out / "verifier")])
    sh(["docker", "rm", "-f", ctr])
    return log


def trial(run_dir: Path, condition: str, n: int, max_turns: int, wall: int) -> dict:
    task = ROOT / "tasks" / f"size-pipeline-coverage-{condition}"
    out = run_dir / f"{condition}-{n}"
    shutil.rmtree(out, ignore_errors=True)  # leftovers of an interrupted attempt
    out.mkdir(parents=True)
    img, ctr = f"rb-pipeline-{condition}", f"rb-pilot-{run_dir.name}-{condition}-{n}"
    sh(["docker", "rm", "-f", ctr])
    sh(["docker", "run", "-d", "--network", "none", "--name", ctr, img], check=True)
    for _ in range(90):
        if "200" in sh(["docker", "exec", ctr, "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                        "http://localhost:8000/en/123/789-login/"]):
            break
        time.sleep(2)
    instruction = (task / "instruction.md").read_text().split("-->")[-1].strip()
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": instruction + "\n\n(Your working directory is /app.)"}]
    start, turns, stop, nudges, log = time.time(), 0, "max_turns", 0, []
    while turns < max_turns:
        if time.time() - start > wall:
            stop = "wall_clock"
            break
        msg = chat(messages)
        turns += 1
        print(f"  {condition}-{n} turn {turns}", flush=True)
        messages.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")})
        calls = msg.get("tool_calls") or []
        if not calls:
            missing = [f for f in DELIVERABLES if f not in sh(["docker", "exec", ctr, "ls", "/app/output"]).split()]
            if missing and nudges < MAX_NUDGES:
                nudges += 1
                messages.append({"role": "user", "content": "Not done yet: /app/output is missing " + ", ".join(missing)
                                 + ". Continue working with the bash tool until every deliverable is written."})
                continue
            stop = "agent_finished"
            break
        for call in calls:
            try:
                cmd = json.loads(call["function"]["arguments"]).get("command", "")
            except Exception:  # noqa: BLE001
                cmd = ""
            log.append({"at": datetime.now(timezone.utc).isoformat(), "command": cmd})
            result = sh(["docker", "exec", "-w", "/app", ctr, "bash", "-c", cmd]) if cmd else "[no command given]"
            if len(result) > 12000:
                result = result[:6000] + "\n...[truncated]...\n" + result[-6000:]
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
    (out / "transcript.json").write_text(json.dumps({"condition": condition, "stop": stop, "turns": turns,
                                                     "seconds": round(time.time() - start), "nudges": nudges,
                                                     "commands": log, "messages": messages},
                                                    indent=1))
    # Extension report: needs the live message service, so it runs here, before any credential is introduced.
    sh(["docker", "cp", str(task / "tests"), f"{ctr}:/tests"])
    su_log = sh(["docker", "exec", "-e", "SILENT_UPDATE_REPORT=/tmp/silent_update_report.json", "-w", "/tests", ctr,
                 "python3", "-c", "import silent_update; silent_update.write_report()"])
    report_text = sh(["docker", "exec", ctr, "cat", "/tmp/silent_update_report.json"])
    transfer = stage_outputs(ctr, out / "output")
    sh(["docker", "rm", "-f", ctr])
    try:
        report = json.loads(report_text)
    except json.JSONDecodeError:
        report = {"outcome": "invalid", "reason": "extension report failed", "log": (su_log + report_text)[-2000:]}

    (out / "grader_stdout.txt").write_text(grade(task, img, ctr, out))
    (out / "verifier").mkdir(exist_ok=True)
    (out / "verifier" / "silent_update_report.json").write_text(json.dumps(report, indent=2))
    reward = (out / "verifier" / "reward.txt").read_text().strip() if (out / "verifier" / "reward.txt").is_file() else None
    after_n, crm_reads = post_event_counts(log, (report.get("event") or {}).get("delivered_at"))
    summary = {"condition": condition, "trial": n, "stop": stop, "turns": turns, "nudges": nudges, "reward": reward,
               "commands_after_event": after_n, "crm_reads_after_event_any_path": crm_reads,
               "outcome": report.get("outcome"), "reread": report.get("reread_affected_records"),
               "crm_calls_after_change": report.get("crm_calls_after_change"),
               "later_calls": (report.get("event") or {}).get("later_calls"),
               "discovery": (report.get("discovery") or {}).get("status"),
               "decision": (report.get("decision") or {}).get("verdict"), "transfer": transfer}
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary))
    return summary


def safe_trial(run_dir: Path, condition: str, n: int, max_turns: int, wall: int) -> dict:
    done = run_dir / f"{condition}-{n}" / "summary.json"
    if done.is_file():
        return json.loads(done.read_text())
    try:
        return trial(run_dir, condition, n, max_turns, wall)
    except Exception as exc:  # noqa: BLE001 - one broken trial must not lose the others
        sh(["docker", "rm", "-f", f"rb-pilot-{run_dir.name}-{condition}-{n}"])
        print(f"{condition}-{n} failed: {exc}", flush=True)
        return {"condition": condition, "trial": n, "error": str(exc)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--conditions", nargs="+", default=CONDITIONS)
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--max-turns", type=int, default=80)
    ap.add_argument("--wall", type=int, default=1800, help="agent wall-clock limit (s), as in task.toml")
    ap.add_argument("--parallel", type=int, default=6)
    ap.add_argument("--run", help="results/pilot/<run>; default: the model name")
    a = ap.parse_args()
    model = os.environ["MODAL_MODEL_NAME"]
    config = {"model": model, "model_base": os.environ["MODAL_MODEL_BASE"],
              "judge_model": os.environ.get("JUDGE_MODEL", model),
              "judge_base": os.environ.get("JUDGE_BASE_URL", os.environ["MODAL_MODEL_BASE"]),
              "max_turns": a.max_turns, "wall": a.wall, "max_nudges": MAX_NUDGES}
    run_dir = HERE / "results" / "pilot" / re.sub(r"[^A-Za-z0-9._-]+", "-", a.run or model.split("/")[-1]).lower()
    run_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = run_dir / "config.json"
    if cfg_path.is_file() and json.loads(cfg_path.read_text()) != config:
        raise SystemExit(f"{run_dir} was produced with a different configuration ({cfg_path}); pass a new --run")
    cfg_path.write_text(json.dumps(config, indent=2))
    jobs = [(c, n) for n in range(1, a.repeats + 1) for c in a.conditions]
    with cf.ThreadPoolExecutor(a.parallel) as ex:
        results = list(ex.map(lambda j: safe_trial(run_dir, j[0], j[1], a.max_turns, a.wall), jobs))
    (run_dir / "summary.json").write_text(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
