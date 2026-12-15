#!/usr/bin/env python3
"""Verify stopped-server backlog and exact Zabbix history after a service restart."""
from datetime import datetime
from decimal import Decimal
import json
import subprocess
import time

from agent import ITEMS
from zabbix_setup import Api, hosted

DB = "/var/lib/idz37/outbox.sqlite3"


def run(*command, capture=False, timeout=100):
    return subprocess.run(command, check=True, text=True, capture_output=capture, timeout=timeout).stdout


def pending():
    data = run("sudo", "python3", "-c",
               "import json,sqlite3,sys; c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro', uri=True); "
               "print(json.dumps(c.execute('SELECT clock_ns,payload FROM samples ORDER BY clock_ns').fetchall()))",
               DB, capture=True)
    return json.loads(data)


def until(label, probe, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        if result is not None:
            return result
        time.sleep(2)
    raise RuntimeError(f"timeout: {label}")


def check_history(api, rows):
    items = hosted(api, "item", output=["itemid", "key_", "value_type"])
    types = {str(kind): {} for kind in (0, 3)}
    for item in items:
        if item["key_"] in ITEMS:
            types[item["value_type"]][item["itemid"]] = item["key_"]
    assert sum(map(len, types.values())) == len(ITEMS)
    expected = set()
    for clock_ns, payload in rows:
        clock, ns = divmod(clock_ns, 1_000_000_000)
        for line in payload.splitlines():
            _, key, value = line.split()
            expected.add((key, clock, ns, Decimal(value)))
    first, last = rows[0][0] // 1_000_000_000, rows[-1][0] // 1_000_000_000

    def lookup():
        actual = set()
        for kind, by_id in types.items():
            history = api.call("history.get", {"output": ["itemid", "clock", "ns", "value"],
                                               "history": int(kind), "itemids": list(by_id),
                                               "time_from": first, "time_till": last})
            actual.update((by_id[row["itemid"]], int(row["clock"]), int(row["ns"]),
                           Decimal(row["value"])) for row in history)
        return actual if expected <= actual else None

    actual = until("exact history values and timestamps", lookup, timeout=125)
    for clock_ns, _ in rows:
        clock, ns = divmod(clock_ns, 1_000_000_000)
        wanted = {row for row in expected if row[1:3] == (clock, ns)}
        print(f"clock={clock} ns={ns} SQLite={len(wanted)} Zabbix_exact={len(wanted & actual)}", flush=True)
    return len(expected)


def main():
    api = Api()
    api.login()
    since = datetime.now().astimezone().isoformat()
    print(f"test started={since}", flush=True)
    run("sudo", "systemctl", "is-active", "idz37-agent")
    until("empty initial queue", lambda: True if not pending() else None)
    print("Queue before outage: 0", flush=True)
    stopped = True
    try:
        run("docker", "compose", "stop", "server")
        assert not run("docker", "compose", "ps", "-q", "server", capture=True).strip()
        print("Zabbix Server stopped", flush=True)
        def backlog():
            rows = pending()
            return rows if len(rows) >= 3 else None
        before = until("at least three queued snapshots", backlog)
        print(f"Before agent restart: pending={len(before)}, first_ns={before[0][0]}", flush=True)
        run("sudo", "systemctl", "restart", "idz37-agent")
        run("sudo", "systemctl", "is-active", "idz37-agent")
        assert not run("docker", "compose", "ps", "-q", "server", capture=True).strip()
        def more():
            rows = pending()
            return rows if len(rows) > len(before) else None
        after = until("new snapshot after agent restart", more)
        assert before == after[:len(before)]
        print(f"After restart, server still stopped: pending={len(after)}, preserved={len(before)}", flush=True)
        # Freeze the set of outage snapshots. Restart with the same systemd StateDirectory.
        run("sudo", "systemctl", "stop", "idz37-agent")
        all_outage = pending()
        assert after == all_outage[:len(after)]
        print(f"Pending before recovery: {len(all_outage)} snapshots × {len(ITEMS)} values", flush=True)
        run("docker", "compose", "start", "server")
        stopped = False
        run("sudo", "systemctl", "start", "idz37-agent")
        until("queue drains after Zabbix restart", lambda: True if not pending() else None, timeout=180)
        print("Queue after recovery: 0", flush=True)
        count = check_history(api, all_outage)
        assert count == len(all_outage) * len(ITEMS)
        print(f"PASS: {len(all_outage)} snapshots, {count} values, original clock and ns verified in Zabbix", flush=True)
    finally:
        if stopped:
            run("docker", "compose", "start", "server")
        run("sudo", "systemctl", "start", "idz37-agent")
        run("sudo", "journalctl", "--unit=idz37-agent", "--since="+since, "-o", "short-iso", "--no-pager")


if __name__ == "__main__":
    main()
