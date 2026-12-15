"""Controlled integration checks using a temporary host and two simple keys."""
from pathlib import Path
from types import SimpleNamespace
import subprocess
import tempfile
import time

from agent import send
from outbox import open_outbox, timestamped_batch
from zabbix_setup import Api, GROUP, RATES, configure, hosted


def reload_cache():
    subprocess.run(["docker", "compose", "exec", "-T", "server", "zabbix_server",
                    "-R", "config_cache_reload"], check=True, timeout=30)
    time.sleep(3)


def history(api, ident, storage, since):
    rows = api.call("history.get", {"itemids": [ident], "history": storage,
                    "time_from": since, "output": ["clock", "ns", "value"]})
    return sorted((int(row["clock"]), int(row["ns"]), float(row["value"])) for row in rows)


def test_temporary_host(api):
    (group,) = api.call("hostgroup.get", {"filter": {"name": GROUP}, "output": ["groupid"]})
    name = f"idz37-accept-{time.time_ns()}"
    host, = api.call("host.create", {"host": name, "groups": [{"groupid": group["groupid"]}],
                                    "interfaces": []})["hostids"]
    dest = ("127.0.0.1", 10051, name)
    args = SimpleNamespace(server=dest[0], port=dest[1], host=name)
    try:
        def make(key, **params):
            return api.call("item.create", {"hostid": host, "name": key, "key_": key, **params})["itemids"][0]
        counter = make("accept.counter", type=2, value_type=3)
        switch = make("accept.other", type=2, value_type=3)
        rate = make("accept.rate", type=18, value_type=0, master_itemid=counter,
                    preprocessing=[{"type":10, "params":"", "error_handler":0, "error_handler_params":""}])
        reload_cache()
        first = int(time.time()) - 25
        for label, offset, value in (("initial",0,100),("rise",2,300),("repeated",2,300),
                                     ("next",4,500),("reset",6,20),("post-reset",8,220),
                                     ("same-time",8,230),("out-of-order",7,120),("newer",10,420)):
            send(args, f"- accept.counter {first+offset} 111 {value}\n", 1, timestamped=True)
            print(f"sent {label}: clock={first+offset}.000000111 value={value}", flush=True)
            time.sleep(.6)
        time.sleep(5)
        raw, derived = history(api,counter,3,first), history(api,rate,0,first)
        print(f"raw={raw}\nderived={derived}", flush=True)
        assert any(clock == first+2 and value == 100 for clock,_,value in derived), derived
        assert any(clock == first+8 and value == 100 for clock,_,value in derived), derived
        assert not any(clock==first+6 for clock,_,value in derived), derived
        print("PASS: baseline rise, reset suppression and post-reset rate; replay behaviour recorded", flush=True)
        api.call("item.update", {"itemid":switch, "status":1})
        reload_cache()
        with tempfile.TemporaryDirectory() as work:
            with open_outbox(Path(work)/"test.sqlite", dest, 2) as queue:
                for n in range(2):
                    stamp = (first+11+n)*1_000_000_000+111
                    queue.put(stamp, f"- accept.counter {500+n}\n- accept.other {n}\n")
                pending = queue.oldest(2)
                for attempt in (1,2):
                    try:
                        send(args, "".join(timestamped_batch(pending)),4,timestamped=True)
                    except RuntimeError as err:
                        print(f"attempt={attempt} queued={len(queue)} reply={err}", flush=True)
                        assert "failed: 2" in str(err), err
                    else:
                        raise AssertionError("disabled key unexpectedly accepted")
                    assert queue.oldest(2)==pending
                api.call("item.update", {"itemid":switch, "status":0})
                reload_cache()
                reply=send(args, "".join(timestamped_batch(pending)),4,timestamped=True)
                queue.acknowledge(pending)
                assert len(queue)==0
                print(f"PASS: partial refusal retained both snapshots; recovered queue={len(queue)} {reply}", flush=True)
    finally:
        api.call("host.delete",[host])
        print("Temporary host removed", flush=True)


def test_managed_configuration(api):
    def item_ids():
        return {r["key_"]:r["itemid"] for r in hosted(api,"item",output=["key_","itemid"])}
    before=item_ids()
    configure(api)
    assert item_ids()==before and len(before)==27
    key=next(iter(RATES))
    ident=before[key]
    api.call("item.update",{"itemid":ident,"units":"B"})
    try:
        try:
            configure(api)
        except RuntimeError as err:
            assert f"drift in managed rate item {key}" in str(err), err
            print(f"PASS: {err}",flush=True)
        else:
            raise AssertionError("drift was not diagnosed")
    finally:
        api.call("item.update",{"itemid":ident,"units":"Bps"})
    assert item_ids()==before
    print("PASS: reconfigure preserved 27 IDs and essential drift was detected",flush=True)


if __name__=="__main__":
    api=Api()
    api.login()
    test_temporary_host(api)
    test_managed_configuration(api)
