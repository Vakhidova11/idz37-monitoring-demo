#!/usr/bin/env python3
"""Configure or query the local Zabbix API for the reproducible IDZ stand."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import time
from urllib.request import Request, urlopen

from agent import ITEMS

HOST = "debian-idz37"
GROUP = "IDZ 37 Linux"
MEDIA = "IDZ37 Local Webhook"
ACTION = "IDZ37 Events to local webhook"
GRAPH = "IDZ37 CPU, I/O wait and steal"
CPU = "IDZ37 CPU above 75 percent"
MEM = "IDZ37 Available RAM below 10 percent"
DISK = "IDZ37 Filesystem space below 10 percent"
SILENCE = "IDZ37 No data for 30 seconds"
RATES = {
    "idz.net.rx_bytes_per_second": ("Network received rate", "idz.net.rx_bytes"),
    "idz.net.tx_bytes_per_second": ("Network sent rate", "idz.net.tx_bytes"),
    "idz.io.read_bytes_per_second": ("Disk read rate", "idz.io.read_bytes"),
    "idz.io.write_bytes_per_second": ("Disk write rate", "idz.io.write_bytes"),
}

TRIGGERS = {
    CPU: (f"min(/{HOST}/idz.cpu.busy_pct,#3)>75", 2),
    MEM: (f"last(/{HOST}/idz.mem.used_pct)>90", 3),
    DISK: (f"last(/{HOST}/idz.fs.avail_pct)<10", 3),
    SILENCE: (f"nodata(/{HOST}/idz.agent.heartbeat,30s)=1", 4),
}


class Api:
    def __init__(self):
        self.url = os.getenv("ZBX_API", "http://127.0.0.1:19080/api_jsonrpc.php")
        self.token = None
        self.counter = 0

    def call(self, method, params):
        self.counter += 1
        data = {"jsonrpc": "2.0", "method": method, "params": params, "id": self.counter}
        headers = {"Content-Type": "application/json-rpc"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        with urlopen(Request(self.url, json.dumps(data).encode(), headers), timeout=12) as result:
            response = json.load(result)
        if "error" in response:
            raise RuntimeError(f"{method}: {response['error']}")
        return response["result"]

    def login(self):
        self.token = self.call("user.login", {
            "username": os.getenv("ZBX_USER", "Admin"),
            "password": os.getenv("ZBX_PASSWORD", "zabbix"),
        })

    def ensure(self, kind, idfield, lookup, values):
        found = self.call(f"{kind}.get", {"output": [idfield], **lookup})
        if found:
            if len(found) != 1:
                raise RuntimeError(f"ambiguous {kind} lookup: {lookup}")
            return found[0][idfield]
        response = self.call(f"{kind}.create", values)
        return next(iter(response.values()))[0]


def configure(api):
    group = api.ensure("hostgroup", "groupid", {"filter": {"name": GROUP}}, {"name": GROUP})
    host = api.ensure("host", "hostid", {"filter": {"host": HOST}}, {
        "host": HOST, "name": HOST, "groups": [{"groupid": group}], "interfaces": [],
    })
    item_ids = {}
    for key, (title, value_type, units) in ITEMS.items():
        item_ids[key] = api.ensure("item", "itemid", {
            "hostids": [host], "filter": {"key_": key},
        }, {
            "hostid": host, "name": title, "key_": key, "type": 2, "value_type": value_type,
            "units": units, "history": "14d", "trends": "90d",
        })
    rate_ids = {}
    for key, (title, master) in RATES.items():
        ident = api.ensure("item", "itemid", {"hostids": [host], "filter": {"key_": key}}, {
            "hostid": host, "name": title, "key_": key, "type": 18, "value_type": 0,
            "master_itemid": item_ids[master], "units": "Bps", "history": "14d", "trends": "90d",
            "preprocessing": [{"type": 10, "params": "", "error_handler": 0, "error_handler_params": ""}],
        })
        rate_ids[key] = ident
        print(f"dependent_rate={ident} {key} <- {master}")
    live = {item["key_"]: item for item in api.call("item.get", {
        "hostids": [host], "output": ["key_", "type", "value_type", "units", "master_itemid"],
        "selectPreprocessing": "extend",
    })}
    for key, (_, value_type, units) in ITEMS.items():
        item = live[key]
        if (item["type"], item["value_type"], item["units"], item["preprocessing"]) != ("2", str(value_type), units, []):
            raise RuntimeError(f"Configuration drift in managed trapper item {key}")
    for key, (_, master) in RATES.items():
        item = live[key]
        preprocess = [(p["type"], p["params"], p["error_handler"]) for p in item["preprocessing"]]
        if (item["type"], item["value_type"], item["units"], item["master_itemid"], preprocess) != (
            "18", "0", "Bps", item_ids[master], [("10", "", "0")]
        ):
            raise RuntimeError(f"Configuration drift in managed rate item {key}")
    print("Verified 23 trapper items and four rate configurations")
    for name, (expr, priority) in TRIGGERS.items():
        ident = api.ensure("trigger", "triggerid", {
            "hostids": [host], "filter": {"description": name},
        }, {"description": name, "expression": expr, "priority": priority})
        print(f"trigger={ident} {name}: {expr}")
    graph = api.ensure("graph", "graphid", {"hostids": [host], "filter": {"name": GRAPH}}, {
        "name": GRAPH, "width": 900, "height": 240, "gitems": [
            {"itemid": item_ids[key], "color": color, "sortorder": index}
            for index, (key, color) in enumerate([
                ("idz.cpu.busy_pct", "1A56DB"),
                ("idz.cpu.iowait_pct", "D03801"),
                ("idz.cpu.steal_pct", "046C4E"),
            ])
        ],
    })

    for name, prefix in (("IDZ37 Network throughput", "idz.net."),
                         ("IDZ37 Disk throughput", "idz.io.")):
        keys = [key for key in RATES if key.startswith(prefix)]
        graph_id = api.ensure("graph", "graphid", {"hostids": [host], "filter": {"name": name}}, {
            "name": name, "width": 900, "height": 240, "gitems": [
                {"itemid": rate_ids[key], "color": color, "sortorder": index}
                for index, (key, color) in enumerate(zip(keys, ("1A56DB", "D03801"), strict=True))
            ],
        })
        print(f"rate_graph={graph_id} {name}")

    script = (Path(__file__).parent / "config/webhook.js").read_text()
    media = api.ensure("mediatype", "mediatypeid", {"filter": {"name": MEDIA}}, {
        "type": 4, "name": MEDIA, "script": script, "status": 0, "timeout": "8s",
        "parameters": [
            {"name": name, "value": macro} for name, macro in (
                ("event_value", "{EVENT.VALUE}"), ("event_id", "{EVENT.ID}"),
                ("subject", "{ALERT.SUBJECT}"), ("message", "{ALERT.MESSAGE}"),
            )
        ],
        "message_templates": [
            {"eventsource": 0, "recovery": mode, "subject": "{TRIGGER.NAME}",
             "message": "{EVENT.STATUS} | {HOST.HOST} | {ITEM.KEY1} | value={ITEM.LASTVALUE1}"}
            for mode in (0, 1)
        ],
    })
    api.call("mediatype.update", {"mediatypeid": media, "status": 0})
    login = os.getenv("ZBX_USER", "Admin")
    user = api.call("user.get", {"filter": {"username": login},
                                "output": ["userid"], "selectMedias": "extend"})[0]
    prior = [{k: entry[k] for k in ("mediatypeid", "sendto", "active", "severity", "period")}
             for entry in user.get("medias", []) if entry["mediatypeid"] != media]
    prior.append({"mediatypeid": media, "sendto": ["local-audit"],
                  "active": 0, "severity": 63, "period": "1-7,00:00-24:00"})
    api.call("user.update", {"userid": user["userid"], "medias": prior})
    action = api.ensure("action", "actionid", {"filter": {"name": ACTION}}, {
        "name": ACTION, "eventsource": 0, "status": 0, "esc_period": "1m",
        "filter": {"evaltype": 0, "conditions": [{"conditiontype": 1, "operator": 0, "value": host}]},
        "operations": [{
            "operationtype": 0, "opmessage_usr": [{"userid": user["userid"]}],
            "opmessage": {"default_msg": 1, "mediatypeid": media},
        }],
        "recovery_operations": [{
            "operationtype": 11, "opmessage": {"default_msg": 1},
        }],
    })
    print(f"HOST={HOST} hostid={host}; trapper_items={len(item_ids)}; dependent_rates={len(RATES)}; graphid={graph}")
    print(f"actionid={action}; mediatypeid={media}; destination=receiver:8080/alerts")


def hosted(api, kind, **params):
    host = api.call("host.get", {"output": ["hostid"], "filter": {"host": HOST}})
    if len(host) != 1:
        raise RuntimeError(f"expected exactly one host {HOST}")
    return api.call(f"{kind}.get", {"hostids": [host[0]["hostid"]], **params})


def latest(api):
    rows = hosted(api, "item", output=["key_", "lastvalue", "lastclock", "state"], sortfield="key_")
    for item in rows:
        at = datetime.fromtimestamp(int(item["lastclock"])).isoformat() if int(item["lastclock"]) else "no data"
        print(f"{item['key_']:<25} {item['lastvalue']:>17} {at} state={item['state']}")
    return rows


def events(api):
    triggers = hosted(api, "trigger", output=["triggerid", "description"], sortfield="description")
    names = {t["triggerid"]: t["description"] for t in triggers}
    rows = api.call("event.get", {
        "source": 0, "object": 0, "objectids": list(names),
        "output": ["eventid", "objectid", "clock", "value"],
        "sortfield": "eventid", "sortorder": "DESC", "limit": 35,
    })
    for row in reversed(rows):
        at = datetime.fromtimestamp(int(row["clock"])).isoformat()
        print(f"{at} event={row['eventid']} {'PROBLEM' if row['value'] == '1' else 'RESOLVED':8} {names[row['objectid']]}")


def wait_state(api, name, desired, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        triggers = hosted(api, "trigger", output=["value", "state", "error", "lastchange"],
                          filter={"description": name})
        if len(triggers) != 1:
            raise RuntimeError(f"expected exactly one trigger {name}")
        row = triggers[0]
        if row["state"] == "0" and row["value"] == desired:
            at = datetime.fromtimestamp(int(row["lastchange"])).isoformat()
            print(f"PASS {name} => {'PROBLEM' if desired == '1' else 'OK'} lastchange={at}")
            return
        time.sleep(2)
    raise RuntimeError(f"timeout waiting for {name}={desired}; last={row}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["configure", "latest", "events", "wait"])
    parser.add_argument("name", nargs="?", choices=list(TRIGGERS))
    parser.add_argument("value", nargs="?", choices=["0", "1"])
    parser.add_argument("--timeout", type=int, default=75)
    args = parser.parse_args()
    api = Api()
    if args.command == "configure":
        print(f"Zabbix API {api.call('apiinfo.version', [])}")
    api.login()
    if args.command == "configure":
        configure(api)
    elif args.command == "latest":
        latest(api)
    elif args.command == "events":
        events(api)
    else:
        if not args.name or not args.value:
            parser.error("wait requires trigger name and 0 or 1")
        wait_state(api, args.name, args.value, args.timeout)


if __name__ == "__main__":
    main()
