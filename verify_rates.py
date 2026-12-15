"""Compare Zabbix rates to adjacent real Linux counter samples."""
import argparse
from datetime import datetime
import math
import time
from zabbix_setup import Api, RATES, hosted


def read_history(api, key, storage, since, ids):
    rows = api.call("history.get", {"history": storage, "output": ["clock", "ns", "value"],
                                    "itemids": [ids[key]], "time_from": since})
    return {(int(row["clock"]), int(row["ns"])): row["value"] for row in rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("since", type=int)
    args = parser.parse_args()
    api = Api()
    api.login()
    items = hosted(api, "item", output=["itemid", "key_", "type", "master_itemid", "value_type"], selectPreprocessing="extend")
    by_key = {row["key_"]: row for row in items}
    ids = {key: row["itemid"] for key, row in by_key.items()}
    for key, (_, master) in RATES.items():
        item = by_key[key]
        assert item["type"] == "18" and item["value_type"] == "0" and item["master_itemid"] == ids[master], item
        assert [step["type"] for step in item["preprocessing"]] == ["10"], item
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            raw = read_history(api, master, 3, args.since - 12, ids)
            derived = read_history(api, key, 0, args.since, ids)
            pairs = sorted(raw)
            matches = []
            for earlier, later in zip(pairs, pairs[1:]):
                if later not in derived:
                    continue
                delta = int(raw[later]) - int(raw[earlier])
                dt = later[0] - earlier[0] + (later[1] - earlier[1])/1_000_000_000
                actual = float(derived[later])
                if delta > 0 and dt > 0 and actual >= 65536 and math.isclose(actual, delta/dt, rel_tol=0.01):
                    matches.append((actual, delta, dt, later))
            if matches:
                actual, delta, dt, stamp = max(matches)
                print(f"{key}: rate={actual:.1f} B/s delta={delta} B elapsed={dt:.3f}s "
                      f"clock={datetime.fromtimestamp(stamp[0]).isoformat()}", flush=True)
                break
            time.sleep(2)
        else:
            raise RuntimeError(f"No matching rate during controlled workload: {key}")
    print("PASS: all four rates agree with real counter deltas")
if __name__ == "__main__":
    main()
