#!/bin/bash
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
cpu='IDZ37 CPU above 75 percent'
memory='IDZ37 Available RAM below 10 percent'
disk='IDZ37 Filesystem space below 10 percent'
silence='IDZ37 No data for 30 seconds'
state() { python3 zabbix_setup.py wait "$@"; }
stamp() { printf '%s %s\n' "$(date -Is)" "$*"; }
restore() { sudo systemctl start idz37-agent; }
sender() { zabbix_sender -z 127.0.0.1 -s debian-idz37 "$@"; }

check_delivery() {
  local since=$1 deadline=$((SECONDS + 30)) receipts
  shift
  while (( SECONDS < deadline )); do
    receipts=$(docker compose logs --since "$since" --no-log-prefix receiver)
    if printf '%s\n' "$receipts" | python3 -c '
import json
import sys

groups = {}
for line in sys.stdin:
    if not line.startswith("{"):
        continue
    event = json.loads(line)
    key = event["subject"], event["event_id"]
    groups.setdefault(key, {})[event["status"]] = line.rstrip()
complete = {key[0]: states for key, states in groups.items()
            if states.keys() >= {"PROBLEM", "RESOLVED"}}
if any(subject not in complete for subject in sys.argv[1:]):
    sys.exit(1)
for subject in sys.argv[1:]:
    for status in ("PROBLEM", "RESOLVED"):
        print(complete[subject][status])
' "$@"; then
      printf 'PASS: fresh webhook PROBLEM and RESOLVED share one event ID for each trigger\n'
      return 0
    fi
    sleep 2
  done
  printf 'No complete webhook pair received after %s\n' "$since" >&2
  return 1
}

case ${1:-} in
  cpu)
    pids=()
    cleanup() {
      if (( ${#pids[@]} )); then
        kill "${pids[@]}" 2>/dev/null || true
        wait "${pids[@]}" 2>/dev/null || true
      fi
    }
    trap cleanup EXIT
    state "$cpu" 0
    since=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)
    stamp 'Start real CPU load'
    for ((i=0;i<$(nproc);i++)); do sha1sum /dev/zero & pids+=("$!"); done
    printf 'Worker PIDs: %s\n' "${pids[*]}"
    state "$cpu" 1 --timeout 65
    python3 zabbix_setup.py latest | awk '/^idz.cpu.busy_pct /'
    cleanup
    pids=()
    stamp 'Workers stopped'
    state "$cpu" 0 --timeout 60
    check_delivery "$since" "$cpu"
    python3 zabbix_setup.py events
    ;;
  silence)
    state "$silence" 0
    trap restore EXIT
    since=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)
    sudo systemctl stop idz37-agent
    stamp 'Agent stopped; no new heartbeat'
    state "$silence" 1 --timeout 95
    restore
    trap - EXIT
    stamp 'Agent running again'
    state "$silence" 0 --timeout 70
    check_delivery "$since" "$silence"
    python3 zabbix_setup.py events
    ;;
  thresholds)
    state "$memory" 0
    state "$disk" 0
    trap restore EXIT
    since=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)
    sudo systemctl stop idz37-agent
    stamp 'Synthetic values for threshold validation: RAM used=99%, available disk=8%'
    printf '%s\n' '- idz.mem.used_pct 99' '- idz.fs.avail_pct 8' | sender -i -
    state "$memory" 1 --timeout 25
    state "$disk" 1 --timeout 25
    restore
    trap - EXIT
    stamp 'Normal measurements restored'
    state "$memory" 0 --timeout 60
    state "$disk" 0 --timeout 60
    check_delivery "$since" "$memory" "$disk"
    ;;
  persistence)
    # An already delivered CPU event is the control record in PostgreSQL.
    row() {
      docker compose exec -T db psql -U zabbix -d zabbix -At -v ON_ERROR_STOP=1 -c "
        SELECT e.eventid, e.clock, e.value, e.name
        FROM events e JOIN alerts a ON a.eventid=e.eventid
        WHERE e.value=1 AND a.status=1
          AND e.name='IDZ37 CPU above 75 percent'
        ORDER BY e.eventid LIMIT 1;"
    }
    reset_stack() {
      docker compose up -d db server web
      sudo systemctl start idz37-agent
    }
    before=$(row)
    test -n "$before"
    old=$(docker compose ps -q db)
    test -n "$old"
    docker volume inspect idz37_zabbix-db --format 'Volume={{.Name}}'
    printf 'Before: container=%s\nRow: %s\n' "$old" "$before"
    trap reset_stack EXIT
    sudo systemctl stop idz37-agent
    docker compose stop web server
    docker compose up -d --wait --wait-timeout 80 --force-recreate --no-deps db
    new=$(docker compose ps -q db)
    after=$(row)
    [[ -n $new && "$old" != "$new" && "$after" == "$before" ]]
    printf 'After:  container=%s\nRow: %s\n' "$new" "$after"
    printf 'PASS: different PostgreSQL container, same historical event in the named volume\n'
    reset_stack
    trap - EXIT
    ;;
  reject)
    rc=0
    sender -k idz.unregistered_test -o 1 || rc=$?
    [[ $rc == 2 ]]
    printf 'PASS: unknown item rejected with sender exit=%s\n' "$rc"
    ;;
  *)
    printf 'Usage: %s {cpu|silence|thresholds|persistence|reject}\n' "$0" >&2
    exit 64
    ;;
esac
