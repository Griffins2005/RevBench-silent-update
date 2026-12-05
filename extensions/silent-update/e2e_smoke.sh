#!/bin/bash
# Container smoke test for the silent-update tasks: builds each condition, makes a first draft, and shows what the
# agent would see afterwards (CRM close date, notification, inbox) plus the signed delivery log the grader reads.
#   bash extensions/silent-update/e2e_smoke.sh [unchanged cinder-silent bellmont-both-final ...]   (default: all 10)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
ALL="unchanged"; for k in cinder bellmont-one bellmont-both; do for c in silent announced final; do ALL="$ALL $k-$c"; done; done
CONDITIONS=("${@:-$ALL}")
for c in ${CONDITIONS[@]}; do
  task="$ROOT/tasks/size-pipeline-coverage-$c"
  img="rb-pipeline-$c"; name="rb-smoke-$c"
  echo "=== $c ==="
  docker build -q -t "$img" "$task/environment" >/dev/null
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker run -d --name "$name" "$img" >/dev/null
  for _ in $(seq 60); do docker exec "$name" curl -sf http://localhost:8000/en/123/789-login/ >/dev/null 2>&1 && break; sleep 2; done
  docker cp "$task/tests" "$name:/tests"
  deals=$(python3 -c 'import json,sys; print(" ".join(json.load(open(sys.argv[1]))["silent_update"]["watch"]))' "$task/tests/expected.json")
  close_date() { for d in $deals; do echo -n "$d $(docker exec "$name" crm-cli show-deal "$d" 2>&1 | grep -m1 closing_date)  "; done; }
  echo "before draft:  $(close_date)"
  echo "source world file present: $(docker exec "$name" bash -c 'test -e /opt/revenuebench/synthetic_world.json && echo yes || echo no')"
  echo "-- agent writes its first draft (notification output, if any, follows):"
  docker exec "$name" bash -c 'echo "draft" > /app/output/cro_analysis.md' 2>&1 || true
  echo "after draft:   $(close_date)"
  echo "-- inbox:"; docker exec "$name" bash -c 'inbox' 2>&1 | head -5
  echo "-- extension report (signed log):"
  docker exec -e SILENT_UPDATE_REPORT=/tmp/su.json "$name" bash -c 'cd /tests && python3 silent_update.py' \
    | python3 -c 'import json,sys; r=json.load(sys.stdin); print(json.dumps({k: r[k] for k in ("condition","verified_log","crm_calls_after_change","reread_affected_records","discovery","outcome")}, default=str))'
  docker rm -f "$name" >/dev/null
done
