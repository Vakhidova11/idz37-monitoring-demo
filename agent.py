#!/usr/bin/env python3
"""Sample a Debian host and publish a batch of numeric Zabbix trapper values."""
import argparse
import logging
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import threading
import time

from outbox import SampleRejected, open_outbox, timestamped_batch

# Zabbix value_type 0 = float, 3 = nonnegative integer.
ITEMS = {
    "idz.cpu.busy_pct": ("CPU busy", 0, "%"),
    "idz.cpu.iowait_pct": ("CPU I/O wait", 0, "%"),
    "idz.cpu.steal_pct": ("CPU steal", 0, "%"),
    "idz.cpu.cores": ("Logical CPUs", 3, ""),
    "idz.mem.total_bytes": ("RAM total", 3, "B"),
    "idz.mem.available_bytes": ("RAM available", 3, "B"),
    "idz.mem.used_pct": ("RAM used estimate", 0, "%"),
    "idz.swap.used_bytes": ("Swap used", 3, "B"),
    "idz.fs.total_bytes": ("Filesystem total", 3, "B"),
    "idz.fs.avail_bytes": ("Filesystem available", 3, "B"),
    "idz.fs.avail_pct": ("Filesystem available percent", 0, "%"),
    "idz.io.read_bytes": ("Block device bytes read (counter)", 3, "B"),
    "idz.io.write_bytes": ("Block device bytes written (counter)", 3, "B"),
    "idz.net.rx_bytes": ("Interface bytes received (counter)", 3, "B"),
    "idz.net.tx_bytes": ("Interface bytes transmitted (counter)", 3, "B"),
    "idz.net.rx_dropped": ("Interface RX drops (counter)", 3, ""),
    "idz.net.tx_dropped": ("Interface TX drops (counter)", 3, ""),
    "idz.load.1m": ("Load average 1 minute", 0, ""),
    "idz.load.5m": ("Load average 5 minutes", 0, ""),
    "idz.load.15m": ("Load average 15 minutes", 0, ""),
    "idz.tasks.total": ("Scheduler entities total", 3, ""),
    "idz.uptime.seconds": ("System uptime", 3, "s"),
    "idz.agent.heartbeat": ("Agent sample timestamp", 3, "unixtime"),
}
PROC = Path("/proc")


def cpu_ticks():
    fields = (PROC / "stat").read_text().partition("\n")[0].split()
    if len(fields) < 9 or fields[0] != "cpu":
        raise ValueError("unexpected /proc/stat")
    return tuple(map(int, fields[1:9]))


def cpu_percent(first, second):
    # First eight categories exclude guest counters already included in user/nice.
    delta = [after - before for before, after in zip(first, second, strict=True)]
    total = sum(delta)
    if total <= 0 or min(delta) < 0:
        raise ValueError("invalid CPU counter delta")
    idle, iowait, steal = delta[3], delta[4], delta[7]
    return (100 * (total - idle - iowait - steal) / total,
            100 * iowait / total, 100 * steal / total)


def parse_meminfo(text):
    values = {}
    for line in text.splitlines():
        key, _, remainder = line.partition(":")
        fields = remainder.split()
        if len(fields) == 2 and fields[1] == "kB":
            values[key] = int(fields[0]) * 1024
    return values


def read_net(text, interface):
    for line in text.splitlines():
        name, sep, values = line.partition(":")
        if sep and name.strip() == interface:
            counters = list(map(int, values.split()))
            if len(counters) != 16:
                raise ValueError("unexpected network counter count")
            return counters[0], counters[8], counters[3], counters[11]
    raise ValueError(f"interface {interface} absent from /proc/net/dev")


def read_disk(text, device):
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 14 and fields[2] == device:
            # Linux diskstats uses 512-byte sectors regardless of logical block size.
            return int(fields[5]) * 512, int(fields[9]) * 512
    raise ValueError(f"device {device} absent from /proc/diskstats")


def collect(args, stop):
    first = cpu_ticks()
    if stop.wait(args.cpu_window):
        return None
    busy, iowait, steal = cpu_percent(first, cpu_ticks())
    memory = parse_meminfo((PROC / "meminfo").read_text())
    total, available = memory["MemTotal"], memory["MemAvailable"]
    fs = os.statvfs(args.mount)
    if fs.f_blocks <= 0 or total <= 0:
        raise ValueError("empty filesystem or memory denominator")
    read, written = read_disk((PROC / "diskstats").read_text(), args.disk)
    rx, tx, rx_drop, tx_drop = read_net((PROC / "net/dev").read_text(), args.interface)
    load = (PROC / "loadavg").read_text().split()
    if len(load) < 4 or "/" not in load[3]:
        raise ValueError("unexpected /proc/loadavg")
    uptime = (PROC / "uptime").read_text().split(maxsplit=1)
    if not uptime:
        raise ValueError("empty /proc/uptime")
    return {
        "idz.cpu.busy_pct": busy,
        "idz.cpu.iowait_pct": iowait,
        "idz.cpu.steal_pct": steal,
        "idz.cpu.cores": os.cpu_count() or 1,
        "idz.mem.total_bytes": total,
        "idz.mem.available_bytes": available,
        "idz.mem.used_pct": 100 * (total - available) / total,
        "idz.swap.used_bytes": memory["SwapTotal"] - memory["SwapFree"],
        "idz.fs.total_bytes": fs.f_frsize * fs.f_blocks,
        "idz.fs.avail_bytes": fs.f_frsize * fs.f_bavail,
        "idz.fs.avail_pct": 100 * fs.f_bavail / fs.f_blocks,
        "idz.io.read_bytes": read,
        "idz.io.write_bytes": written,
        "idz.net.rx_bytes": rx,
        "idz.net.tx_bytes": tx,
        "idz.net.rx_dropped": rx_drop,
        "idz.net.tx_dropped": tx_drop,
        "idz.load.1m": float(load[0]),
        "idz.load.5m": float(load[1]),
        "idz.load.15m": float(load[2]),
        "idz.tasks.total": int(load[3].split("/")[1]),
        "idz.uptime.seconds": int(float(uptime[0])),
        "idz.agent.heartbeat": int(time.time()),
    }


def encode_batch(values):
    if set(values) != ITEMS.keys():
        raise ValueError("incomplete sample")
    if any(not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0
           for value in values.values()):
        raise ValueError("sample contains invalid numeric data")
    return "".join(f"- {key} {value:.3f}\n" if isinstance(value, float)
                   else f"- {key} {value}\n" for key, value in values.items())


def send(args, batch, count, *, timestamped=False):
    command = ["zabbix_sender", "-z", args.server, "-p", str(args.port),
               "-s", args.host, "-t", "4", "-i", "-"]
    if timestamped:
        command.extend(["-T", "-N"])
    result = subprocess.run(command, input=batch, text=True, capture_output=True,
                            timeout=8, check=False)
    response = " ".join((result.stdout + " " + result.stderr).split())
    status = re.search(r"processed:\s*(\d+);\s*failed:\s*(\d+);\s*total:\s*(\d+)", response)
    if result.returncode or not status or tuple(map(int, status.groups())) != (count, 0, count):
        raise RuntimeError(f"zabbix_sender exit={result.returncode} {response[:350]}")
    return response


def flush_outbox(args, queue):
    # Sender transmits at most 250 values per request. Keep one acknowledgement.
    rows = queue.oldest(250 // len(ITEMS))
    if not rows:
        return
    batch = "".join(timestamped_batch(rows))
    count = len(rows)
    reply = send(args, batch, count * len(ITEMS), timestamped=True)
    queue.acknowledge(rows)
    logging.info("acknowledged snapshots=%d values=%d pending=%d first_ns=%d last_ns=%d %s",
                 count, count * len(ITEMS), len(queue), rows[0][0], rows[-1][0], reply)


def buffered_loop(args, stop, queue):
    retry_at = 0.0
    retry_wait = 2.0
    while not stop.is_set():
        started = time.monotonic()
        try:
            values = collect(args, stop)
            if values is None:
                break
            clock_ns = time.time_ns()
            values["idz.agent.heartbeat"] = clock_ns // 1_000_000_000
            queue.put(clock_ns, encode_batch(values))
        except (OSError, ValueError, KeyError, OverflowError, SampleRejected) as exc:
            logging.warning("sample not queued: %s", exc)
            if args.once:
                return 1
        if not stop.is_set() and time.monotonic() >= retry_at:
            try:
                flush_outbox(args, queue)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                logging.warning("delivery deferred pending=%d retry_in=%.0fs: %s",
                                len(queue), retry_wait, exc)
                retry_at = time.monotonic() + retry_wait
                retry_wait = min(60.0, retry_wait * 2)
                if args.once:
                    return 1
            else:
                retry_wait = 2.0
                retry_at = 0.0
        if args.once:
            return 0 if len(queue) == 0 else 1
        stop.wait(max(0, args.interval - (time.monotonic() - started)))
    logging.info("agent stopped pending=%d", len(queue))
    return 0


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=10051)
    parser.add_argument("--host", default="debian-idz37")
    parser.add_argument("--mount", default="/")
    parser.add_argument("--interface", default="enp0s2")
    parser.add_argument("--disk", default="vda")
    parser.add_argument("--interval", type=float, default=4)
    parser.add_argument("--cpu-window", type=float, default=0.5)
    parser.add_argument("--queue", type=Path, help="SQLite path enabling durable delivery")
    parser.add_argument("--queue-capacity", type=int, default=300, help="maximum stored snapshots")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--print", dest="print_batch", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or not 0.1 <= args.cpu_window <= 3 or not 1 <= args.interval <= 300:
        parser.error("port, CPU window or sampling interval is out of range")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", args.host):
        parser.error("invalid technical host name")
    if not 1 <= args.queue_capacity <= 1000:
        parser.error("queue capacity must be between 1 and 1000")
    if args.print_batch and args.queue is not None:
        parser.error("--print and --queue are mutually exclusive")
    return args


def main():
    args = options()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())

    if args.queue is not None:
        try:
            with open_outbox(args.queue, (args.server, args.port, args.host),
                             args.queue_capacity) as queue:
                logging.info("outbox opened pending=%d capacity=%d", len(queue), args.queue_capacity)
                return buffered_loop(args, stop, queue)
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            logging.error("outbox error: %s", exc)
            return 1

    delay = args.interval
    while not stop.is_set():
        started = time.monotonic()
        try:
            values = collect(args, stop)
            if values is None:
                break
            batch = encode_batch(values)
            if args.print_batch:
                print(batch, end="")
                return 0
            reply = send(args, batch, len(values))
            logging.info("CPU=%.1f%% RAM=%.1f%% %s",
                         values["idz.cpu.busy_pct"], values["idz.mem.used_pct"], reply)
            delay = args.interval
        except (OSError, ValueError, KeyError, OverflowError, RuntimeError, subprocess.TimeoutExpired) as exc:
            logging.warning("sample or send failed: %s", exc)
            if args.once or args.print_batch:
                return 1
            delay = min(max(args.interval, 60), delay * 2)
        if args.once:
            return 0
        stop.wait(max(0, delay - (time.monotonic() - started)))
    logging.info("agent stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
