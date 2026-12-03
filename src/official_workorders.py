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
from official_route_skills import FIXED_NATIVE_SKILLS
from official_snapshot import DeliveredState, REQUEST_FIELDS, reports_healthy, segment_ids, success, walk_path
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
            journal.note_poll(False)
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
        observed = [last[key] for key in ("detailTsUs", "pathTsUs") if last.get(key) is not None]
        return ts > min(observed, default=-1)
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
        self.skills = getattr(args, "official_route_skills", "off")
        self.knowledge = getattr(args,"official_knowledge","off")
        self.knowledge_max_age = getattr(args,"official_knowledge_max_age",30)
        self.incremental = getattr(args, "official_incremental_reservations", False)
        self.follow_confirmed = getattr(args, "official_continue_after_readback", False)
        self.dynamic_tools = getattr(args, "official_dynamic_tools", False)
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
        if getattr(self, "skills", "off") != "off" or self.policy == "T":
            packet["instanceId"] = self.state.instance
        at = time.time_ns()//1000
        if getattr(self,"dynamic_tools",False):
            from official_choice_evidence import capture
            packet["selectionEvidence"] = capture(self.state,permitted,at)
        if getattr(self,"knowledge","off") == "diagnostic-v4":
            from official_knowledge import observation
            packet["knowledgeQuery"] = observation(self.state,snapshot,permitted,at,self.knowledge_max_age*1000000)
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
            if prior is None and row["state"] != "intent":
                prior = self.journal.recorded_acceptance(sid, body)
                if prior is not None:
                    self.journal.mark_write(op, "accepted", acknowledgement=prior)
                    self.state.pending_paths[sid] = (prior["data"]["pathId"], segment_ids(body))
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
                # 收口或写权限变更后，OM 仍读原请求状态。只有确证旧路径时才考虑重传。
                before_reads = self.journal.last_call_ordinal()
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
                if detail["data"].get("serviceId") != sid or current.get("serviceId") != sid:
                    continue
                on_old_path = bool(old.get("pathId")) and current.get("pathId") == old["pathId"] and got == old["links"]
                if got == expected or not on_old_path or reports_healthy(sid, detail):
                    # 目标段相同也可能来自其他写者。原请求只按原生同号回包认领。
                    if got == expected:
                        reason = "target_observed_without_ack"
                    elif on_old_path:
                        reason = "healthy_old_path"
                    else:
                        reason = "other_path_observed"
                    self.journal.mark_write(op, row["state"], readback={
                        "waitingForAck": reason, "omReads": self.journal.bound_reads(before_reads, detail, path)})
                    continue
                if not allow_submit or sid not in self.permitted() or time.time_ns() // 1000 >= self.end_us:
                    continue
                original = old.get("request") or self.journal.request_at_dispatch(sid, body)
                if original is None or any(detail["data"].get(k) != original[k] for k in REQUEST_FIELDS):
                    continue
                self.state.pending_paths.pop(sid, None)
                try:
                    self.state.accept_service(sid, detail, path)
                    if self.state.incomplete:
                        continue
                    snapshot = self.state.snapshot()
                    diag, _ = self.observe({"kind": "retry_precondition"}, work_id, snapshot, self.permitted())
                    req = snapshot["requests"].get(sid)
                    if req is None or any(req.get(k) != original[k] for k in REQUEST_FIELDS):
                        continue
                    route = walk_path(req["srcNodeId"], req["dstNodeId"], expected, snapshot["links"])
                    target = {"nodes": route, "linkIds": expected, "allocatedBps": req["requirement"]["bandwidthBps"]}
                    if not executable_step(snapshot, diag, sid, target)[0]:
                        continue
                finally:
                    self.state.pending_paths[sid] = (None, tuple(expected))
                if time.time_ns() // 1000 >= self.end_us:
                    continue
                try:
                    prior = self.rc.submit("/services/" + quote(sid, safe="") + "/path", body, resume=True)
                except ConnectionError:
                    # 原指令及已核权的路径仍在日记中，下一轮恢复前先重新读回。
                    continue
                if not success(prior) or prior["data"].get("result") != "accepted":
                    self.journal.mark_write(op, "rejected", acknowledgement=prior)
                    self.state.pending_paths.pop(sid, None)
                    continue
                self.journal.mark_write(op, "accepted", acknowledgement=prior)
                self.state.pending_paths[sid] = (prior["data"]["pathId"], tuple(expected))
            self.verify(sid, body, prior, work_id, digest([work_id, body]), None)

    def plan(self, trigger, affected, max_ordinal, *, snapshot=None):
        s = self.state.snapshot() if snapshot is None else snapshot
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
        if self.incremental:
            receipt["reservationRefresh"] = self.state.last_refresh
        self.journal.order(work_id, receipt)
        pending = sorted(result["audit"]["changedServiceIds"], key=lambda k: (-s["requests"][k]["priority"], k))
        inline_followups = {}
        waiting_for_readback = []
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
                before_reads = self.journal.last_call_ordinal()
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
                        or any(detail["data"].get(k) != live["requests"][sid][k]
                               for k in REQUEST_FIELDS)
                        or new_path.get("serviceId") != sid):
                    self.state.accept_service(sid, detail, path)
                    receipt["actions"].append({"service": sid, "status": "precondition_changed"})
                    pending.clear()
                    break
                # 逐项读回也可能花数秒。按此时已送达的新证据决定是否仍可下发。
                if (any(i > max_ordinal and relevant(self.state, e) for i, e in self.journal.pending())
                        or self.incremental and not self.journal.recent_complete_poll()):
                    receipt["actions"].append({"service": sid, "status": "new_evidence_requires_replanning"})
                    pending.clear()
                    break
                if time.time_ns() // 1000 >= self.end_us:
                    receipt["actions"].append({"service": sid, "status": "window_closed_before_submission"})
                    pending.clear()
                    break
                prewrite = self.journal.bound_reads(before_reads, detail, path)
                if reports_healthy(sid, detail):
                    receipt.setdefault("retainedByActualQoS", {})[sid] = prewrite
                    pending.remove(sid)
                    continue
                req = live["requests"][sid]
                op = "b03-rc-" + digest([work_id, sid, target])[:48]
                body = {"requestId": op, "srcNodeId": req["srcNodeId"], "dstNodeId": req["dstNodeId"],
                        "segments": [{"id": lid, "type": "link"} for lid in target["linkIds"]]}
                prior = {"links": list(segment_ids(keep)), "pathId": keep["pathId"],
                         "request": {k: req[k] for k in REQUEST_FIELDS}}
                waiters = []
                if self.follow_confirmed:
                    from official_followup import remaining
                    waiters = remaining(result, pending, sid, diagnosis["authority"])
                    if waiters:
                        prior["followup"] = {"sourceWork":work_id, "services":waiters}
                self.journal.intent(sid, body, prior=prior)
                self.state.pending_paths[sid] = (None, segment_ids(body))
                self.journal.mark_write(op, "dispatched")
                before = new_path if self.state.evidence.get(sid, {}).get("pathObservation") == "service_detail.path" else keep
                act = {"service": sid, "before": before, "body": body, "beforeReadTsUs": path["tsUs"],
                       "capacityAdmission": reason, "prewriteRead": prewrite}
                if live != s:
                    act["admissionSnapshot"] = live
                receipt["actions"].append(act)
                self.journal.order(work_id, receipt)
                try:
                    ack = self.rc.submit("/services/" + quote(sid, safe="") + "/path", body)
                except ConnectionError:
                    act["status"] = "submission_unconfirmed"
                    waiting_for_readback = waiters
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
                if waiters and act["status"]=="verified":
                    inline_followups[op] = "continued_inline"
                elif act["status"]=="readback_unconfirmed":
                    waiting_for_readback = waiters
                self.journal.order(work_id, receipt)
                step_taken = True
                if act["status"] != "verified":
                    pending.clear()
                break
            if not step_taken:
                break
        receipt["deferredServiceIds"] = sorted(set(pending) | set(waiting_for_readback)) if self.follow_confirmed else pending
        statuses = [a["status"] for a in receipt["actions"]]
        if self.follow_confirmed:
            settlements = dict(inline_followups)
            if "new_evidence_requires_replanning" not in statuses:
                settlements.update({item["operation"]:"rechecked" for item in trigger.get("confirmedWriteFollowups",[])})
            if settlements:
                receipt["afterReadbackSettlements"] = settlements
        receipt["status"] = ("partial" if pending or any(a != "verified" for a in statuses)
                             else "verified" if statuses else "no_change")
        self.journal.order(work_id, receipt)
        return receipt


def execute(args):
    if (not 0.25 <= args.poll_seconds <= 10 or args.end is None or args.end <= 0
            or args.mode != "workorder" or args.policy not in ("A", "B", "C", "I", *FIXED_NATIVE_SKILLS, "model") or args.tc_cap_bps <= 0):
        raise ValueError("官方工单需要正数结束秒、0.25–10 秒轮询，以及固定 A/B/C/I/T/retained-relief/peak-relief 或 model 策略")
    dynamic = None
    if getattr(args,"official_dynamic_tools",False):
        if (args.policy != "model" or getattr(args,"official_compact_choice",False)
                or getattr(args,"official_route_skills","off") not in ("off","diagnose")):
            raise ValueError("动态菜单仅适用于独立的 model 选策和同单容量诊断")
        from official_dynamic import DynamicSession
        dynamic = DynamicSession.load(os.getenv("B03_MODEL_BASE_URL","http://127.0.0.1:10110/v1"),
                                      os.getenv("B03_MODEL_API_KEY",""))
        if os.getenv("B03_MODEL") not in (None, "", dynamic.pin["model"]):
            raise ValueError("容器登记的模型别名与冻结菜单不一致")
        args.official_route_skills="diagnose"
        args.official_knowledge="diagnostic-v4"
    age = getattr(args,"official_knowledge_max_age",30)
    if type(age) is not int or not 1 <= age <= 3600:
        raise ValueError("知识证据有效期须为 1–3600 秒")
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    if (out / "summary.json").exists():
        raise FileExistsError("该工单已收口，请使用独立实例目录")
    fresh_start = not (out / "start.json").exists() and not getattr(args, "no_start", False)
    experience = None
    exp_path = getattr(args, "official_experience", None)
    exp_sha = getattr(args, "official_experience_sha256", None)
    if (exp_path is None) != (exp_sha is None):
        raise ValueError("启用经验旁路须同时指定冻结文件与 SHA-256")
    archived = out / "official-experience.json"
    if exp_path is not None:
        from official_experience import FrozenAdvice, archive_edition
        experience, raw = FrozenAdvice.load(exp_path, exp_sha)
        archive_edition(archived, raw)
    elif archived.exists():
        raise ValueError("恢复工单须使用实例原有的冻结经验版")
    token = os.environ.get("B03_OPEN_TOKEN", "")
    om_url = getattr(args, "official_om_url", None)
    init = OfficialReadClient(args.base_url, token, agent="b03-rc" if om_url else "b03-om")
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
                  "directWriteGuard": "b03.official.actual-qos.v1",
                  "sourceManifest": identity, "sourceHash": digest(identity)}
    skills = getattr(args, "official_route_skills", "off")
    follow_confirmed = getattr(args, "official_continue_after_readback", False)
    if dynamic is not None:
        conditions["dynamicTools"] = dynamic.pin
    if follow_confirmed:
        from official_followup import VERSION as FOLLOWUP_VERSION
        conditions["confirmedFollowup"] = FOLLOWUP_VERSION
    reallocate = getattr(args, "official_revisit_resources", False)
    if reallocate:
        from official_reallocation import VERSION, opportunity
        conditions["reallocation"] = VERSION
    opening_details = getattr(args, "official_opening_details", False)
    if opening_details:
        conditions["openingReservationSource"] = "service_detail.path.v1"
    if om_url:
        conditions["roleTransport"] = "b03.official.external-om.v1"
    if getattr(args,"official_knowledge","off") == "diagnostic-v4":
        from official_knowledge import EDITION_SHA, PROFILE
        conditions["technicalKnowledge"] = {"profile":PROFILE,"editionSha256":EDITION_SHA,"maxAgeUs":age*1000000}
    experience_tools = None
    if experience is not None:
        from official_experience import SCHEMA, semantics
        experience_tools = semantics(identity, args.official_retained_repair, skills)
        conditions["experience"] = {"schema":SCHEMA, "editionSha256":experience.sha, "toolsetSha256":experience_tools}
    if skills != "off":
        conditions["routeSkills"] = skills
    if getattr(args, "official_compact_choice", False):
        conditions["policyView"] = "b03.official.writable-corridors.v1"
    if getattr(args, "official_incremental_reservations", False):
        conditions["reservationRefresh"] = "continuous-events.v1"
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
    if dynamic is not None:
        dynamic.record=journal.record
        dynamic.restore(journal.db)
    elif args.policy == "model":
        gateway = GatewayChoice(os.getenv("B03_MODEL_BASE_URL", "http://127.0.0.1:10110/v1"),
                                os.getenv("B03_MODEL_API_KEY", ""), compact=getattr(args, "official_compact_choice", False))
    stop = threading.Event()
    roles = OfficialRoles(args.policy, gateway, retained=args.official_retained_repair, skills=skills,
                          experience=experience, experience_tools=experience_tools, dynamic=dynamic)
    bus = None
    try:
        if om_url:
            from official_role_transport import RemoteObservations
            bus = PacketA2A(roles.handle, {"agent_om": om_url}, local_roles=("agent_rc",))
            om = poller = RemoteObservations(bus, journal.record, start["instanceId"])
        state = DeliveredState(start, om, args.tc_cap_bps)
        if reallocate:
            state.release_revision = 0
        wait_ready(om, state.instance, state.t0)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(poll_events, poller, journal, args.poll_seconds, stop)
            try:
                if opening_details and fresh_start:
                    state.initialize(opening_details=True)
                else:
                    state.initialize()
                if bus is None:
                    bus = PacketA2A(roles.handle)
                worker = Workorders(state, journal, rc, bus, args)
                worker.recover()
                initial = True
                revisit = set()
                previous_snapshot = None
                last_release = 0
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
                    released = reallocate and last_release != state.release_revision
                    followups = journal.confirmed_followups() if follow_confirmed else []
                    if initial or updates or state.incomplete or revisit or released or followups:
                        fresh = journal.recent_complete_poll()
                        if getattr(args, "official_incremental_reservations", False) and not fresh:
                            time.sleep(.25)
                            continue
                        ok, affected = state.refresh_events(updates, reuse_reservations=(
                            getattr(args, "official_incremental_reservations", False) and fresh and not initial))
                        if not ok or state.incomplete:
                            time.sleep(1)
                            continue
                        trigger = {"kind": "initial" if initial else "delivered_events", "events": updates}
                        requested = worker.permitted() if initial else affected | revisit
                        if followups:
                            trigger["confirmedWriteFollowups"] = followups
                            trigger["followupAsOfUs"] = time.time_ns() // 1000
                            requested.update(sid for item in followups for sid in item["services"])
                        ready = None
                        if reallocate:
                            ready = state.snapshot()
                            if previous_snapshot is not None:
                                growth = opportunity(previous_snapshot, ready, state.evidence, worker.permitted())
                                if growth:
                                    trigger["resourceChange"] = growth
                                    requested.update(growth["waiting"])
                            previous_snapshot = ready
                            last_release = state.release_revision
                        receipt = worker.plan(trigger, None if initial else requested, watermark, snapshot=ready)
                        revisit = (set(requested) if any(a["status"] == "new_evidence_requires_replanning"
                                   for a in receipt["actions"]) else set())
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
                if follow_confirmed:
                    summary["unhandledConfirmedFollowups"] = [item["operation"] for item in journal.confirmed_followups()]
                _write_receipt(out / "summary.json", summary)
                print(json.dumps(summary, ensure_ascii=False), flush=True)
            finally:
                stop.set()
                future.result()
    finally:
        stop.set()
        if bus:
            bus.close()
        journal.close()
    from official_verify import seal
    seal(out)
