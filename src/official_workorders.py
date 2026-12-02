"""运行官方 HTTP 开发工单。OM 从公开接口读取，RC 使用原工具目录与固定规则或冻结模型。"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import threading
import time
from urllib.parse import quote
import uuid

from official_gateway import GatewayChoice
from official_http import OfficialReadClient
from official_journal import Journal, digest, poll_page
from official_observation import _write_receipt
from official_roles import OfficialRoles, confirmed_write, executable_step
from official_snapshot import DeliveredState, segment_ids, success, walk_path
from packet_a2a import PacketA2A


def start_instance(client, args, out):
    record = out / "start.json"
    if record.exists():
        existing = json.loads(record.read_bytes())
        if args.start_receipt and existing != json.loads(args.start_receipt.read_bytes()):
            raise ValueError("恢复目录与传入的启动回执不一致")
        requested = {"suiteId": args.suite_id, "scenarioId": args.scenario_id}
        if args.script:
            requested["scriptId"] = args.script if args.script.startswith("script-") else "script-" + args.script.zfill(2)
        if any(v and existing["data"].get(k) != v for k, v in requested.items()):
            raise ValueError("恢复目录与请求的套件、场景或脚本不一致")
        return existing
    if args.no_start:
        if args.start_receipt is None:
            raise ValueError("首次附接须提供 --start-receipt")
        reply = json.loads(args.start_receipt.read_bytes())
    else:
        if not args.suite_id or not args.scenario_id or not args.script:
            raise ValueError("启动场景须指定 --suite-id、--scenario-id 和 --script")
        script = args.script if args.script.startswith("script-") else "script-" + args.script.zfill(2)
        fields = {"suiteId": args.suite_id, "scenarioId": args.scenario_id, "scriptId": script}
        intent = out / "start-intent.json"
        retry = intent.exists()
        if retry:
            body = json.loads(intent.read_bytes())
            if any(body.get(k) != v for k, v in fields.items()):
                raise ValueError("同一目录的启动参数发生变化")
        else:
            body = dict(fields, requestId="b03-start-" + uuid.uuid4().hex)
            _write_receipt(intent, body)
        reply = client.submit("/simulation/start", body, resume=retry)
        if not success(reply) or any(reply["data"].get(k) != v for k, v in fields.items()):
            raise RuntimeError(f"官方启动未获确认，业务码 {reply.get('code')}，见 startup-http.jsonl")
    if (not success(reply) or not reply["data"].get("instanceId")
            or type(reply["data"].get("t0TsUs")) is not int or reply["data"]["t0TsUs"] <= 0):
        raise ValueError("官方启动回执缺少实例号或有效 T0")
    _write_receipt(record, reply)
    return reply


def wait_ready(client, instance, t0):
    deadline = time.monotonic() + 360
    while time.monotonic() < deadline:
        try:
            clock = client.get("/time")
        except ConnectionError:
            time.sleep(2)
            continue
        if success(clock):
            if clock["data"]["tsUs"] < t0:
                raise ValueError("公开接口时钟早于本次启动")
            events = client.get("/events?sinceTsUs=0&limit=1")
            if success(events):
                items = events["data"]["events"]
                if items and items[0].get("payload", {}).get("instanceId") == instance:
                    return
                if items:
                    raise ValueError("接口正运行另一实例")
        elif clock.get("code") not in (1005, 2001, 2002):
            raise RuntimeError("场景就绪查询失败，官方代码 " + str(clock.get("code")))
        time.sleep(2)
    raise TimeoutError("在本机建网等待期内未读回对应实例")


def poll_events(client, journal, interval, stop):
    next_time = time.monotonic()
    while not stop.is_set():
        try:
            code = poll_page(client, journal)
            if code not in (0, 1005, 2001, 2002):
                raise RuntimeError("事件查询被拒绝，官方代码 " + str(code))
        except ConnectionError:
            pass
        next_time = max(time.monotonic(), next_time + interval)
        stop.wait(max(0, next_time - time.monotonic()))


def names(value):
    return {x.strip() for x in (value or "").split(",") if x.strip()}


def relevant(state, event):
    p = event.get("payload", {})
    ts = event["tsUs"]
    if event["type"] == "link_state_changed":
        return ts > state.graph_time.get("link:" + p["linkId"], -1)
    if event["type"] == "node_state_changed":
        return ts > state.graph_time.get("node:" + p["nodeId"], -1)
    if event["type"] == "service_state_changed":
        last = state.evidence.get(p["serviceId"], {})
        return ts > (last.get("pathTsUs") or last.get("detailTsUs") or -1)
    return False


class Workorders:
    def __init__(self, state, journal, rc, bus, args):
        self.state, self.journal, self.rc, self.bus = state, journal, rc, bus
        self.protected = names(args.protected_services)
        self.allowed = names(args.writable_services) if args.writable_services else None
        if args.services == "all":
            self.selected = None
        elif args.services is not None:
            self.selected = names(args.services)
        else:
            self.selected = self.allowed or set()
        self.opening_roster = journal.opening_roster(state.roster)
        self.include_arrivals = args.include_arrivals
        self.policy = args.policy
        self.next_verify = {}
        self.end_us = state.t0 + args.end * 1000000

    def permitted(self):
        ids = set(self.state.roster)
        active = ids if self.selected is None else self.selected & ids
        if self.include_arrivals:
            active |= ids - self.opening_roster
        if self.allowed is not None:
            active &= self.allowed
        # 参赛接口仅接受测试业务设路；未识别的业务仍参与全网计账。
        return {sid for sid in active - self.protected if sid.startswith("TSV")}

    def observe(self, trigger, work_id, snapshot, permitted):
        packet = {"snapshot": snapshot, "protected": sorted(self.protected), "permitted": sorted(permitted),
                  "observationTimes": self.state.evidence, "trigger": trigger}
        return self.bus.exchange("observe", work_id, snapshot["stateVersion"], packet)

    def terminal_readback(self, sid, detail):
        if not detail or not success(detail) or detail["data"].get("status") not in ("finished", "stopped"):
            return None
        if detail["data"].get("serviceId") != sid:
            return None
        receipt = self.state.accept_service(sid, detail, None)
        if receipt["state"] == "terminal_status" or (
                receipt["state"] == "stale_or_duplicate"
                and self.state.details.get(sid, {}).get("status") in ("finished", "stopped")):
            self.state.pending_paths.pop(sid, None)
            self.state.incomplete.discard(sid)
            return receipt
        return None

    def verify(self, sid, body, ack, work_id, snapshot_id, parent):
        _, detail, path = self.state.read_service(sid)
        payload = {"body": body, "ack": ack, "service": sid, "path": path or {},
                   "actual": ((detail or {}).get("data") or {}).get("actual")}
        payload["planningSnapshotId"] = snapshot_id
        readback_id = digest([snapshot_id, body["requestId"], (path or {}).get("tsUs")])
        proof, a2a = self.bus.exchange("verify", work_id, readback_id, payload, parent_message_id=parent)
        changes = self.terminal_readback(sid, detail) if path is None else None
        if changes:
            proof.update(confirmed=False, reason="terminal_before_confirmation", firstConfirmedTsUs=None)
            result = {"proof": proof, "capacity": changes, "a2a": a2a, "path": None, "detail": detail}
            self.journal.mark_write(body["requestId"], "terminal_before_confirmation", readback=result)
            return result
        if detail and path and proof["confirmed"]:
            changes = self.state.accept_service(sid, detail, path, (ack["data"]["pathId"], segment_ids(body)))
            if changes["state"] != "confirmed_path":
                proof["confirmed"] = False
                proof["reason"] = "account_readback_unconfirmed"
        if proof["confirmed"]:
            self.state.pending_paths.pop(sid, None)
            earliest = self.journal.first_match(sid, ack["tsUs"], ack["data"]["pathId"], segment_ids(body))
            if earliest:
                proof.update(firstConfirmedTsUs=earliest["tsUs"], firstMatchCallOrdinal=earliest["call"])
        else:
            self.state.incomplete.add(sid)
            self.next_verify[body["requestId"]] = time.monotonic() + 5
        result = {"proof": proof, "capacity": changes, "a2a": a2a, "path": path, "detail": detail}
        self.journal.mark_write(body["requestId"], "verified" if proof["confirmed"] else "unconfirmed", readback=result)
        return result

    def recover(self, *, force=False, allow_submit=True):
        for row in self.journal.unresolved():
            op, sid = row["id"], row["service"]
            body = json.loads(row["body"])
            prior = json.loads(row["acknowledgement"]) if row["acknowledgement"] else None
            self.state.pending_paths[sid] = (prior["data"]["pathId"] if prior else None, segment_ids(body))
            if not force and time.monotonic() < self.next_verify.get(op, 0):
                continue
            self.next_verify[op] = time.monotonic() + 5
            work_id = "recover-" + uuid.uuid4().hex
            if self.state.details.get(sid, {}).get("status") in ("finished", "stopped"):
                self.journal.mark_write(op, "terminal_before_confirmation")
                self.state.pending_paths.pop(sid, None)
                continue
            if prior is None:
                if row["state"] == "intent":
                    self.journal.mark_write(op, "cancelled_before_dispatch")
                    self.state.pending_paths.pop(sid, None)
                    continue
                if not allow_submit or sid not in self.permitted():
                    continue
                # 上次在网络边界断开。先读回。新路或无变化的老路才可能重传同一请求。
                _, detail, path = self.state.read_service(sid)
                terminal = self.terminal_readback(sid, detail) if path is None else None
                if terminal:
                    self.journal.mark_write(op, "terminal_before_confirmation", readback={"detail": detail, "capacity": terminal})
                    continue
                if not detail or not path or not success(path) or not success(detail):
                    continue
                current = path["data"]
                old = self.journal.prior_path(op)
                if not isinstance(old, dict):
                    # 早期回执没有旧路径编号，保留原记录，并保守处理可能的并发换路。
                    old = {"links": old, "pathId": None}
                expected = list(segment_ids(body))
                got = list(segment_ids(current))
                if got != expected and (got != old["links"] or current.get("pathId") != old["pathId"]):
                    self.journal.mark_write(op, "superseded")
                    self.state.pending_paths.pop(sid, None)
                    self.state.accept_service(sid, detail, path)
                    continue
                if got != expected:
                    self.state.pending_paths.pop(sid, None)
                    self.state.accept_service(sid, detail, path)
                    if self.state.incomplete:
                        self.state.pending_paths[sid] = (None, tuple(expected))
                        continue
                    snapshot = self.state.snapshot()
                    diag, _ = self.observe({"kind": "retry_precondition"}, work_id, snapshot, self.permitted())
                    req = snapshot["requests"].get(sid)
                    if req is None:
                        continue
                    route = walk_path(req["srcNodeId"], req["dstNodeId"], expected, snapshot["links"])
                    target = {"nodes":route, "linkIds":expected, "allocatedBps":req["requirement"]["bandwidthBps"]}
                    if not executable_step(snapshot, diag, sid, target)[0]:
                        self.journal.mark_write(op, "authority_or_capacity_changed")
                        continue
                    self.state.pending_paths[sid] = (None, tuple(expected))
                if time.time_ns() // 1000 >= self.end_us:
                    continue
                prior = self.rc.submit("/services/" + quote(sid, safe="") + "/path", body, resume=True)
                if not success(prior) or prior["data"].get("result") != "accepted":
                    self.journal.mark_write(op, "rejected", acknowledgement=prior)
                    self.state.pending_paths.pop(sid, None)
                    continue
                self.journal.mark_write(op, "accepted", acknowledgement=prior)
                self.state.pending_paths[sid] = (prior["data"]["pathId"], tuple(expected))
            self.verify(sid, body, prior, work_id, digest([work_id, body]), None)

    def plan(self, trigger, affected, max_ordinal):
        s = self.state.snapshot()
        permitted = self.permitted() & affected if affected is not None else self.permitted()
        work_id = "official-" + uuid.uuid4().hex
        snapshot_id = s["stateVersion"]
        diagnosis, om_link = self.observe(trigger, work_id, s, permitted)
        result, rc_link = self.bus.exchange("control_request", work_id, snapshot_id,
                                            {"snapshot": s, "diagnosis": diagnosis},
                                            parent_message_id=om_link["message_id"])
        receipt = {"workId": work_id, "instanceId": self.state.instance, "trigger": trigger,
                   "snapshot": s, "observationTimes": dict(self.state.evidence), "diagnosis": diagnosis,
                   "result": result, "a2a": [om_link, rc_link], "actions": [], "status": "planned"}
        self.journal.order(work_id, receipt)
        pending = sorted(result["audit"]["changedServiceIds"], key=lambda k: (-s["requests"][k]["priority"], k))
        while pending:
            step_taken = False
            for sid in list(pending):
                target = result["target"][sid]
                live = self.state.snapshot()
                ok, reason = executable_step(live, diagnosis, sid, target)
                if not ok:
                    continue
                if any(i > max_ordinal and relevant(self.state, e) for i, e in self.journal.pending()):
                    receipt["actions"].append({"service": sid, "status": "new_evidence_requires_replanning"})
                    pending.clear()
                    break
                _, detail, path = self.state.read_service(sid)
                keep = self.state.paths.get(sid, {})
                if not path or not detail or not success(path) or not success(detail):
                    self.state.incomplete.add(sid)
                    receipt["actions"].append({"service": sid, "status": "precondition_unconfirmed"})
                    pending.clear()
                    break
                new_path = path["data"]
                if (new_path.get("pathId") != keep.get("pathId") or segment_ids(new_path) != segment_ids(keep)
                        or detail["data"].get("status") not in ("running", "pending")
                        or detail["data"].get("requirement") != live["requests"][sid]["requirement"]):
                    self.state.accept_service(sid, detail, path)
                    receipt["actions"].append({"service": sid, "status": "precondition_changed"})
                    pending.clear()
                    break
                if time.time_ns() // 1000 >= self.end_us:
                    receipt["actions"].append({"service": sid, "status": "window_closed_before_submission"})
                    pending.clear()
                    break
                req = live["requests"][sid]
                op = "b03-rc-" + digest([work_id, sid, target])[:48]
                body = {"requestId": op, "srcNodeId": req["srcNodeId"], "dstNodeId": req["dstNodeId"],
                        "segments": [{"id": lid, "type": "link"} for lid in target["linkIds"]]}
                self.journal.intent(sid, body, prior={"links": list(segment_ids(keep)), "pathId": keep["pathId"]})
                self.state.pending_paths[sid] = (None, segment_ids(body))
                self.journal.mark_write(op, "dispatched")
                act = {"service": sid, "before": keep, "body": body, "beforeReadTsUs": path["tsUs"],
                       "capacityAdmission": reason}
                if live != s:
                    act["admissionSnapshot"] = live
                receipt["actions"].append(act)
                self.journal.order(work_id, receipt)
                try:
                    ack = self.rc.submit("/services/" + quote(sid, safe="") + "/path", body)
                except ConnectionError:
                    act["status"] = "submission_unconfirmed"
                    self.state.incomplete.add(sid)
                    pending.clear()
                    break
                act["ack"] = ack
                if success(ack) and ack["data"].get("result") == "accepted":
                    self.journal.mark_write(op, "accepted", acknowledgement=ack)
                    self.state.pending_paths[sid] = (ack["data"]["pathId"], segment_ids(body))
                    act["readback"] = self.verify(sid, body, ack, work_id, snapshot_id, rc_link["message_id"])
                    proof = act["readback"]["proof"]
                    act["status"] = ("verified" if proof["confirmed"] else "terminal_before_confirmation"
                                     if proof["reason"] == "terminal_before_confirmation" else "readback_unconfirmed")
                else:
                    self.journal.mark_write(op, "rejected", acknowledgement=ack)
                    self.state.pending_paths.pop(sid, None)
                    act["status"] = "rejected"
                pending.remove(sid)
                self.journal.order(work_id, receipt)
                step_taken = True
                if act["status"] != "verified":
                    pending.clear()
                break
            if not step_taken:
                break
        receipt["deferredServiceIds"] = pending
        statuses = [a["status"] for a in receipt["actions"]]
        receipt["status"] = ("partial" if pending or any(a != "verified" for a in statuses)
                             else "verified" if statuses else "no_change")
        self.journal.order(work_id, receipt)
        return receipt


def execute(args):
    if (not 0.25 <= args.poll_seconds <= 10 or args.end is None or args.end <= 0
            or args.mode != "workorder" or args.policy not in ("I", "model") or args.tc_cap_bps <= 0):
        raise ValueError("官方工单需要正数结束秒、0.25–10 秒轮询，以及固定 I 或 model 策略")
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    if (out / "summary.json").exists():
        raise FileExistsError("该工单已收口，请使用独立实例目录")
    token = os.environ.get("B03_OPEN_TOKEN", "")
    init = OfficialReadClient(args.base_url, token)
    try:
        start = start_instance(init, args, out)["data"]
    finally:
        if init.log:
            with (out / "startup-http.jsonl").open("a", encoding="utf-8") as stream:
                for call in init.log:
                    stream.write(json.dumps(call, ensure_ascii=False) + "\n")
    from integrity import source_identity
    identity = source_identity()
    conditions = {"schema": "b03.official.conditions.v1", "instance": start["instanceId"],
                  "t0TsUs": start["t0TsUs"], "seconds": args.end, "policy": args.policy,
                  "rosterMode": "all" if args.services == "all" else "named",
                  "writableServices": sorted(names(args.writable_services)) if args.writable_services else None,
                  "protectedServices": sorted(names(args.protected_services)), "evidenceManifestRequired": True,
                  "initialRoster": sorted(names(args.writable_services if args.services is None else args.services)),
                  "includeArrivals": bool(args.include_arrivals), "tcCapBps": args.tc_cap_bps,
                  "retainedRepair": bool(args.official_retained_repair), "pollSeconds": args.poll_seconds,
                  "sourceManifest": identity, "sourceHash": digest(identity)}
    pin = out / "official-conditions.json"
    if pin.exists() and json.loads(pin.read_bytes()) != conditions:
        raise ValueError("实例的源码、策略、授权或窗口与封存的启动条件不一致")
    if not pin.exists():
        _write_receipt(pin, conditions)
    journal = Journal(out, start)
    for row in init.log:
        journal.record(row)
    om = OfficialReadClient(args.base_url, token, record=journal.record)
    rc = OfficialReadClient(args.base_url, token, agent="b03-rc", record=journal.record)
    poller = OfficialReadClient(args.base_url, token, record=journal.record)
    gateway = None
    if args.policy == "model":
        gateway = GatewayChoice(os.getenv("B03_MODEL_BASE_URL", "http://127.0.0.1:10110/v1"),
                                os.getenv("B03_MODEL_API_KEY", ""))
    stop = threading.Event()
    state = DeliveredState(start, om, args.tc_cap_bps)
    try:
        wait_ready(om, state.instance, state.t0)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(poll_events, poller, journal, args.poll_seconds, stop)
            bus = None
            try:
                state.initialize()
                roles = OfficialRoles(args.policy, gateway, retained=args.official_retained_repair)
                bus = PacketA2A(roles.handle)
                worker = Workorders(state, journal, rc, bus, args)
                worker.recover()
                initial = True
                while time.time_ns() // 1000 < state.t0 + args.end * 1000000:
                    if future.done():
                        future.result()
                    worker.recover()
                    if journal.unresolved():
                        time.sleep(.25)
                        continue
                    queue = journal.pending()
                    updates = [e for _, e in queue if relevant(state, e)]
                    watermark = max((i for i, _ in queue), default=0)
                    if initial or updates or state.incomplete:
                        ok, affected = state.refresh_events(updates)
                        if not ok or state.incomplete:
                            time.sleep(1)
                            continue
                        trigger = {"kind": "initial" if initial else "delivered_events", "events": updates}
                        worker.plan(trigger, None if initial else affected, watermark)
                        initial = False
                    journal.done(i for i, _ in queue)
                    time.sleep(.10)
                stop.set()
                future.result()
                worker.recover(force=True, allow_submit=False)
                summary = {"schema": "b03.official.workorders.v1", "instance": state.instance,
                           "t0TsUs": state.t0, "endSec": args.end, "policy": args.policy, "counts": journal.counts(),
                           "retainedRepairEnabled": args.official_retained_repair,
                           "unresolvedWrites": [x["id"] for x in journal.unresolved()],
                           "unconfirmedServices": sorted(state.incomplete), "physicalReleaseTsUs": None}
                _write_receipt(out / "summary.json", summary)
                print(json.dumps(summary, ensure_ascii=False), flush=True)
            finally:
                stop.set()
                if bus:
                    bus.close()
                future.result()
    finally:
        stop.set()
        journal.close()
    from official_verify import seal
    seal(out)
