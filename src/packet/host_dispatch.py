"""在设备下发和工单最终签收前，依据已送达的观测和本地记录判断是否需要重新核验。"""
from time import perf_counter_ns

SCHEMA = "b03.packet.host-dispatch.v1"


def enabled(simulator):
    value = simulator.get("dispatchClock")
    if value is not None and (value != SCHEMA or simulator.get("planClock") != "b03.packet.host-ready.v1"):
        raise ValueError("设备守卫计时依赖同版工单就绪时钟")
    return value == SCHEMA


def lease(loop, now, links, demands):
    """记录权限、QoS、各链路已预留的带宽和设备读回版本，并返回观测最早可能过期的时刻。"""
    key = loop._planning_inputs(links, demands, now)
    ttl = links.get("max_staleness_ns", loop.config["observation_ttl_ns"])
    demand_ttl = demands.get("max_staleness_ns", loop.config["observation_ttl_ns"])
    next_expiry = None

    def expires(stamp, limit):
        nonlocal next_expiry
        if type(stamp) is int:
            end = stamp + limit + 1
            if now < end and (next_expiry is None or end < next_expiry):
                next_expiry = end

    work = loop.work
    witness = work.get("source_stop") or {}
    endpoints = {witness.get(k) for k in ("source_node_id", "destination_node_id")} - {None}
    stop_samples = []
    for lid, link in links["links"].items():
        for node, item in link["reporters"].items():
            if item:
                raw = item["probe"]
                stamp = raw["observed_at_ns"]
                expires(stamp, ttl)
                if endpoints and (node in endpoints or raw["link"]["peer_node_id"] in endpoints):
                    stop_samples.append((lid, node, stamp))
    for sid, row in demands["services"].items():
        expires(row["observed_at_ns"], demand_ttl)
        if endpoints and row["node_id"] in endpoints:
            stop_samples.append((sid, row["node_id"], row["observed_at_ns"]))
    read_fresh = []
    for sid, record in loop.confirmed.items():
        for node, sample in record.get("readback_nodes", {}).items():
            stamp = sample["observed_at_ns"]
            expires(stamp, ttl)
            read_fresh.append((sid,node,sample.get("query_id"), sample.get("version"), now-stamp <= ttl))
    for phases in work.get("receipts", {}).values():
        for sample in phases.get("install", {}).get("nodes", {}).values():
            expires(sample["observed_at_ns"], ttl)
    return (key, sorted(stop_samples), sorted(read_fresh)), next_expiry


class HostStages:
    def __init__(self, loop):
        self.loop = loop
        self.pending = None
        self.serial = 0
        self.local_generation = 0
        self.delivered_generation = None
        self.wake_at = None

    def generation(self):
        return self.local_generation, self.delivered_generation()

    def prepare(self, kind, now, start, payload, links, demands, *, prior_ns=0):
        if self.pending is not None or self.wake_at is None or self.delivered_generation is None:
            raise ValueError("工单等待机制尚未接入仿真时钟，或已有阶段等待处理")
        key, expiry = lease(self.loop, now, links, demands)
        self.serial += 1
        self.pending = {"id":self.serial, "kind":kind, "work":self.loop.work["work_id"], "payload":payload,
                        "key":key, "expiry":expiry, "version":self.generation(), "restart":False}
        elapsed = prior_ns + (perf_counter_ns() - start)
        self._wait(now, elapsed, "initial")

    def _wait(self, now, ns, reason):
        p = self.pending
        p["due"] = now + ns
        self.loop._event("host_stage_wait", now, stage_id=p["id"], kind=p["kind"], reason=reason,
                         phase=p["payload"].get("phase"), service_id=p["payload"].get("sid"),
                         measured_ns=ns, ready_at_ns=p["due"])
        self.wake_at(p["due"], p["id"])

    def resume(self, now):
        p = self.pending
        if p is None or now < p["due"]:
            return
        if p["work"] != self.loop.work["work_id"]:
            raise ValueError("等待中的处理阶段与当前工单不符")
        if not p["restart"] and (self.generation() != p["version"] or (p["expiry"] is not None and now >= p["expiry"])):
            start = perf_counter_ns()
            links, demands = self.loop._snapshots(now)
            key, expiry = lease(self.loop, now, links, demands)
            p["restart"] = key != p["key"]
            p.update(key=key, expiry=expiry, version=self.generation())
            self._wait(now, perf_counter_ns()-start, "evidence-changed" if p["restart"] else "equivalent-evidence")
            return
        self.pending = None
        self.loop._event("host_stage_end", now, stage_id=p["id"], kind=p["kind"], restart=p["restart"],
                         phase=p["payload"].get("phase"), service_id=p["payload"].get("sid"))
        self.loop._commit_host_stage(now, p["kind"], p["payload"], p["restart"])


def verify_stages(conditions, events):
    on = enabled((conditions.get("components") or {}).get("simulator", {}))
    waits, ended, latest, initial = {}, {}, {}, {}
    totals, counts = {"step":0,"signature":0}, {"step":0,"signature":0}
    if not on:
        if any(r["event"] in ("host_stage_wait","host_stage_end") for r in events):
            raise ValueError("未登记的设备守卫计时")
        return None
    for row in events:
        event, wid, at = row["event"], row.get("work_id"), row.get("time_ns")
        if event in ("host_stage_wait","host_stage_end"):
            key=(wid,row["stage_id"]); kind = row["kind"]
            if kind not in totals or key in ended:
                raise ValueError("设备守卫计时标识不合法")
            if event=="host_stage_wait":
                value=row["measured_ns"]
                if type(value) is not int or value<0 or row["ready_at_ns"] != at+value:
                    raise ValueError("设备守卫的就绪时刻与独占时长不符")
                if (row["reason"]=="initial") != (key not in waits) or (key in waits and at<waits[key]):
                    raise ValueError("重复初始守卫或到期前重新使用旧证据")
                if key not in waits:
                    counts[kind]+=1
                    initial[key]=(kind,row.get("phase"),row.get("service_id"),at,value)
                if initial[key][:3]!=(kind,row.get("phase"),row.get("service_id")):
                    raise ValueError("同一守卫的阶段或业务身份改变")
                waits[key]=row["ready_at_ns"]; totals[kind]+=value
            else:
                if key not in waits or at<waits[key] or initial[key][:3]!=(kind,row.get("phase"),row.get("service_id")):
                    raise ValueError("设备守卫提前完成")
                ended[key]=row["restart"]
                if not row["restart"]:
                    latest[wid,kind,row.get("phase"),row.get("service_id")] = (at,key)
        elif event=="work_step":
            approved=latest.pop((wid,"step",row["phase"],row["service_id"]),None)
            if approved is None or approved[0]!=at:
                raise ValueError("实际发单缺少此刻通过的设备守卫")
        elif event in ("work_verified","work_incomplete"):
            approved=latest.pop((wid,"signature",None,None),None)
            if approved is None or approved[0]!=at:
                raise ValueError("整单签收缺少此刻到期的 OM 核验")
            raw=row["om"]["hostVerifyClock"]
            if (raw["evidenceAtNs"]!=initial[approved[1]][3] or raw["durationNs"]>initial[approved[1]][4]
                or raw["durationNs"]!=sum(raw[k] for k in ("omComputeNs","callerPrepareNs","protocolNs"))
                or any(type(raw[k]) is not int or raw[k]<0 for k in ("omComputeNs","callerPrepareNs","protocolNs"))):
                raise ValueError("OM 终签角色计算或往返时长不符")
    return {"schema":SCHEMA,"stages":len(waits),"completed":len(ended),"restarts":sum(bool(v) for v in ended.values()),
            "counts":counts, "rechecks":sum(r["event"]=="host_stage_wait" and r["reason"]!="initial" for r in events),
            "stageWallNs":totals,"pending":len(waits.keys()-ended.keys())}
