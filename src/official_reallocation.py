"""用相邻两份完整的已送达快照识别新余量或链路恢复，交由原授权工单重新评估。"""
from collections import Counter, defaultdict

from b03.solver import assess, usable

VERSION = "b03.official.reallocation.v1"
QUALITY = ("delayMs", "jitterMs", "ber", "packetLossRate")


def charges(snapshot):
    per_link = defaultdict(Counter)
    for sid, path in snapshot["assignments"].items():
        if path:
            for lid in path["linkIds"]:
                per_link[lid][sid] += path["allocatedBps"]
    return per_link


def registered_services(snap, config, opening):
    ids = set(snap["requests"])
    if config["rosterMode"] == "named":
        permitted = ids.intersection(config["initialRoster"])
        if config["includeArrivals"]:
            permitted.update(ids - opening)
    else:
        permitted = ids
    if config.get("writableServices") is not None:
        permitted.intersection_update(config["writableServices"])
    return {sid for sid in permitted - set(config.get("protectedServices", ())) if sid.startswith("TSV")}


def opportunity(previous, current, observation_times, permitted):
    """只把确认的余量或链路质量改善带到下一单，仍由原规则检查五项 QoS。"""
    old = charges(previous)
    new = charges(current)
    changes = {}
    holders = set()
    opens_to_others = False
    for lid, after in sorted(current["links"].items()):
        before = previous["links"].get(lid)
        if not before or not usable(current["nodes"], after):
            continue
        old_up = usable(previous["nodes"], before)
        before_cap = before["params"]["bandwidthBps"] if old_up else 0
        after_cap = after["params"]["bandwidthBps"]
        old_load, new_load = sum(old[lid].values()), sum(new[lid].values())
        old_free = max(0, before_cap - old_load)
        new_free = max(0, after_cap - new_load)
        cleared = old_load > before_cap and new_load <= after_cap
        better = [k for k in QUALITY if after["params"][k] < before["params"][k]]
        open_edge = new_free > old_free or (old_up and bool(better) and new_free > 0)
        if not open_edge and not cleared:
            continue
        sources = []
        valid = True
        for sid, delta in sorted((old[lid] - new[lid]).items()):
            proof = observation_times.get(sid, {})
            terminal = sid not in current["requests"]
            field = "detailTsUs" if terminal else "pathTsUs"
            if proof.get("status") != ("terminal_status" if terminal else "confirmed_path") or type(proof.get(field)) is not int:
                valid = False
                break
            sources.append({"service": sid, "releasedBps": delta, "basis": proof["status"], "tsUs": proof[field]})
        if valid:
            opens_to_others = opens_to_others or open_edge
            if cleared:
                holders.update(new[lid])
            changes[lid] = {"beforeFreeBps": old_free, "afterFreeBps": new_free,
                            "beforeCapacityBps": before_cap, "afterCapacityBps": after_cap,
                            "restored": not old_up, "overloadCleared": cleared, "improvedQoS": better, "releasedBy": sources}
    if not changes:
        return None
    health = assess(current["nodes"], current["links"], current["requests"], current["assignments"],
                    current["observedAtSec"])["services"]
    eligible = permitted if opens_to_others else set(permitted) & holders
    waiting = sorted(sid for sid in eligible if sid in health and sid.startswith("TSV")
                     and current["requests"][sid].get("category") == "test"
                     and current["requests"][sid].get("observedStatus") != "failed" and not health[sid]["satisfied"])
    return {"version": VERSION, "previousState": previous["stateVersion"],
            "state": current["stateVersion"], "links": changes, "waiting": waiting,
            "recheckedAuthorizedHolders": sorted(holders & set(permitted))}

def native_release_index(db):
    """只摘取本实例公开读回中的状态、带宽与链路，供封存后独立核验。"""
    import json
    from urllib.parse import unquote
    from official_snapshot import segment_ids

    index = {}
    for (body,) in db.execute("SELECT record FROM calls WHERE json_extract(record,'$.method')='GET' "
                              "AND json_extract(record,'$.resource') LIKE '/services/%'"):
        call = json.loads(body)
        fields = call["resource"].split("?")[0].strip("/").split("/")
        reply = call.get("reply") or {}
        item = reply.get("data") or {}
        if reply.get("code") != 0 or len(fields) not in (2, 3) or not isinstance(item, dict):
            continue
        sid = unquote(fields[1])
        stamp = reply.get("tsUs")
        if item.get("serviceId") != sid or type(stamp) is not int:
            continue
        if len(fields) == 2:
            index[sid,"detail",stamp] = (item.get("status"), (item.get("requirement") or {}).get("bandwidthBps"))
        elif fields[2] == "path":
            index[sid,"path",stamp] = segment_ids(item)
    return index


def verify_native_releases(change, current, times, index):
    for row in change["links"].values():
        for source in row["releasedBy"]:
            sid = source["service"]
            stamp = times[sid]["detailTsUs"]
            status, bps = index.get((sid,"detail",stamp), (None,None))
            if source["basis"] == "terminal_status":
                if status not in {"finished","stopped"} or stamp != source["tsUs"]:
                    raise ValueError("名义释放缺少官方终态读回")
            else:
                path = current["assignments"][sid]
                if (status not in {"running","pending","failed"} or bps != path["allocatedBps"]
                        or index.get((sid,"path",source["tsUs"])) != tuple(path["linkIds"])):
                    raise ValueError("名义释放缺少原需求或新路径的官方读回")
