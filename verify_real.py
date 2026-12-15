#!/usr/bin/env python3
"""Prove fresh RAM and filesystem trigger transitions from real Linux readings."""
import json
from pathlib import Path
import subprocess
import signal
import sys
import tempfile
import time
from datetime import datetime, timezone

from agent import parse_meminfo
from zabbix_setup import Api, DISK, HOST, MEM, hosted, wait_state

MIB = 1024 ** 2

def command(*args, capture=False, timeout=70):
    return subprocess.run(args, check=True, text=True, capture_output=capture, timeout=timeout).stdout


def fresh(api, key, since, comparison, storage=0):
    (item,) = hosted(api, "item", output=["itemid"], filter={"key_": key})
    deadline = time.monotonic() + 55
    while time.monotonic() < deadline:
        rows = api.call("history.get", {"history": storage, "itemids": [item["itemid"]],
                        "output": ["clock", "ns", "value"], "time_from": since + 1,
                        "sortfield": "clock", "sortorder": "DESC", "limit": 16})
        for row in rows:
            if comparison(float(row["value"])):
                print(f"fresh {key} value={row['value']} clock={row['clock']}.{int(row['ns']):09d} stage_after={since}", flush=True)
                return
        time.sleep(2)
    raise RuntimeError(f"No qualifying fresh measurement for {key} after {since}")


def receipts(api, subject, since):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        lines = command("docker", "compose", "logs", "--since", since,
                        "--no-log-prefix", "receiver", capture=True).splitlines()
        events = {}
        for line in lines:
            if line.startswith("{"):
                row = json.loads(line)
                if row["subject"] == subject:
                    events.setdefault(row["event_id"], {})[row["status"]] = line
        for event_id, states in events.items():
            if {"PROBLEM", "RESOLVED"} <= states.keys():
                (problem,) = api.call("event.get", {"eventids": [event_id],
                                      "output": ["eventid", "clock", "value", "r_eventid"]})
                assert problem["value"] == "1"
                assert int(problem["clock"]) >= int(datetime.fromisoformat(since).timestamp())
                (recovery,) = api.call("event.get", {"eventids": [problem["r_eventid"]],
                                       "output": ["eventid", "clock", "value"]})
                assert recovery["value"] == "0" and int(recovery["clock"]) >= int(problem["clock"])
                print(f"API problem={event_id} recovery={recovery['eventid']}", flush=True)
                print(states["PROBLEM"], states["RESOLVED"], sep="\n", flush=True)
                print(f"PASS: fresh webhook pair event_id={event_id}", flush=True)
                return
        time.sleep(2)
    raise RuntimeError(f"no fresh webhook pair for {subject}")


def meminfo():
    return parse_meminfo(Path("/proc/meminfo").read_text())


def ram(api):
    row, = hosted(api, "trigger", output=["triggerid", "expression"],
                  filter={"description": MEM}, expandExpression=True)
    identity = row["triggerid"]
    memory = meminfo()
    total, before = memory["MemTotal"], memory["MemAvailable"]
    size = 192 * MIB
    if before < 3 * size:
        raise RuntimeError("Insufficient MemAvailable for controlled RAM test")
    percent = 100 * (1 - (before - size / 2) / total)
    print(f"before MemAvailable={before} B; allocation={size} B; temporary RAM-use threshold={percent:.2f}%", flush=True)
    api.call("trigger.update", {"triggerid": identity, "expression": f"last(/{HOST}/idz.mem.used_pct)>{percent:.2f}"})
    worker = None
    try:
        command("docker", "compose", "exec", "-T", "server", "zabbix_server", "-R", "config_cache_reload")
        threshold = round(percent, 2)
        fresh(api, "idz.mem.used_pct", int(time.time()), lambda value: value <= threshold)
        wait_state(api, MEM, "0", 50)
        since = datetime.now(timezone.utc).isoformat()
        worker = subprocess.Popen([sys.executable, "-c",
                                  "import sys,time; b=bytearray(int(sys.argv[1])); "
                                  "b[::4096]=b'x'*(len(b)//4096); print('RAM allocated',flush=True); time.sleep(75)",
                                  str(size)], stdout=subprocess.PIPE, text=True)
        if worker.stdout.readline().strip() != "RAM allocated":
            raise RuntimeError("worker failed to allocate pages")
        after = meminfo()["MemAvailable"]
        print(f"during MemAvailable={after} B", flush=True)
        assert before - after >= 100 * MIB, (before, after)
        fresh(api, "idz.mem.available_bytes", int(time.time()), lambda v: before-v >= 100*MIB, storage=3)
        fresh(api, "idz.mem.used_pct", int(datetime.fromisoformat(since).timestamp()), lambda value: value > threshold)
        wait_state(api, MEM, "1", 50)
        recovery_after = int(time.time())
        worker.terminate()
        worker.wait(timeout=10)
        print(f"released MemAvailable={meminfo()['MemAvailable']} B", flush=True)
        fresh(api, "idz.mem.used_pct", recovery_after, lambda value: value <= threshold)
        wait_state(api, MEM, "0", 50)
        receipts(api, MEM, since)
    finally:
        if worker is not None and worker.poll() is None:
            worker.terminate()
            worker.wait(timeout=10)
        api.call("trigger.update", {"triggerid": identity, "expression": row["expression"]})
        command("docker", "compose", "exec", "-T", "server", "zabbix_server", "-R", "config_cache_reload")
        print("Restored RAM trigger expression", row["expression"], flush=True)


def disk(api):
    mount = Path(tempfile.mkdtemp(prefix="idz37-test-", dir="/var/tmp"))
    mounted = stopped = False
    process = None
    try:
        command("sudo", "mount", "-t", "tmpfs", "-o", "size=64m,mode=1777,nodev,nosuid,noexec", "idz37-test", str(mount))
        mounted = True
        command("sudo", "systemctl", "stop", "idz37-agent")
        stopped = True
        process = subprocess.Popen([sys.executable, "agent.py", "--mount", str(mount)])
        key = "idz.fs.avail_pct"
        command("df", "-kP", str(mount))
        fresh(api, key, int(time.time()), lambda value: value == 100)
        wait_state(api, DISK, "0", 50)
        since = datetime.now(timezone.utc).isoformat()
        payload = mount / "controlled.bin"
        command("dd", "if=/dev/zero", f"of={payload}", "bs=1M", "count=60", "status=none")
        command("df", "-kP", str(mount))
        fresh(api, key, int(datetime.fromisoformat(since).timestamp()), lambda value: 6 <= value <= 7)
        wait_state(api, DISK, "1", 50)
        recovery_after = int(time.time())
        payload.unlink()
        command("df", "-kP", str(mount))
        fresh(api, key, recovery_after, lambda value: value == 100)
        wait_state(api, DISK, "0", 50)
        receipts(api, DISK, since)
    finally:
        try:
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=12)
        finally:
            try:
                if mounted:
                    command("sudo", "umount", str(mount))
                mount.rmdir()
            finally:
                if stopped:
                    command("sudo", "systemctl", "start", "idz37-agent")


def terminate(signum, _frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    api = Api()
    api.login()
    print(datetime.now(timezone.utc).isoformat(), flush=True)
    {"ram": ram, "disk": disk}[sys.argv[1]](api)
