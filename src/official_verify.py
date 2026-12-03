"""离线核验 B03 官方 HTTP 工单的授权、因果调用和名义设路结果。"""
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from urllib.parse import quote

from official_journal import digest, encode
from official_roles import confirmed_write, executable_step
from official_snapshot import REQUEST_FIELDS, reports_healthy, segment_ids, success

TABLES = {"metadata": "name", "calls": "ordinal", "events": "ordinal", "orders": "id", "writes": "id"}
FILES = ("start.json", "official-conditions.json", "summary.json")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def open_db(run):
    db = sqlite3.connect((run / "official.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def manifest(run, db):
    """按主键摘要已提交的数据库行，支持 SQLite 在 WAL 与主文件之间转移页面。"""
    tables = {}
    for table, key in TABLES.items():
        sha = hashlib.sha256()
        n = 0
        for row in db.execute(f"SELECT * FROM {table} ORDER BY {key}"):
            sha.update((encode(dict(row)) + "\n").encode())
            n += 1
        tables[table] = {"rows": n, "sha256": sha.hexdigest()}
    hashes = {name: hashlib.sha256((run / name).read_bytes()).hexdigest() for name in FILES}
    if json.loads((run / "official-conditions.json").read_bytes()).get("experience"):
        hashes["official-experience.json"] = hashlib.sha256((run / "official-experience.json").read_bytes()).hexdigest()
    return {"format": "b03.official.evidence.v1", "files": hashes, "tables": tables}


def seal(run):
    from official_observation import _write_receipt
    with closing(open_db(run)) as db:
        _write_receipt(run / "official-manifest.json", manifest(run, db))



def verify_relief(config, snap, diag, result):
    """从原始快照重算补搜，核对上游动作、额定带宽、现有占用和其他业务配置。"""
    from official_route_skills import RELIEF_RULES

    receipt = result.get("reliefRule")
    solver_status = result["audit"].get("solverStatus")
    relief_statuses = {spec[2] for spec in RELIEF_RULES.values()}
    if receipt is None:
        require(solver_status not in relief_statuses, "补搜提案缺少原动作或逐步证据")
        return
    selected = result["selection"].get("selected")
    mode = config.get("routeSkills")
    require(mode in RELIEF_RULES, "补搜未绑定实际启用的规则")
    version, solve_relief, expected_status = RELIEF_RULES[mode]
    applied = solver_status == expected_status
    require(selected in {"B", "C", "I"} and receipt["version"] == version
            and receipt["upstream"] == selected and (applied or solver_status not in relief_statuses),
            "补搜未绑定实际启用的规则或原策略动作")
    target = result.get("jointTarget", result["target"])
    audit = result.get("jointAudit", result["audit"])
    require(audit["valid"] and not any(executable_step(snap, diag, k, target[k])[0]
                                       for k in audit["changedServiceIds"]),
            "补搜覆盖了已经可执行的原方案")
    sid, path, trace = solve_relief(snap, diag, executable_step)
    require(trace == receipt["trace"] and applied == (path is not None), "补搜证据或计账不符")
    if applied:
        expected = dict(snap["assignments"], **{sid: path})
        require(result["target"] == expected and result["audit"]["changedServiceIds"] == [sid],
                "可执行换路与全网原状态重算不符")


def corroborate_order(receipt, work, instance, config, initial, knowledge_index=None, experience=None):
    require(receipt["workId"] == work and receipt["instanceId"] == instance, "工单归属不一致")
    snap, diag, result = (receipt[k] for k in ("snapshot", "diagnosis", "result"))
    require(diag["snapshotId"] == snap["stateVersion"] and diag["evidenceSha256"] == digest(receipt["observationTimes"]),
            "诊断与已送达观测不一致")
    observe, control = receipt["a2a"]
    require([observe["kind"], control["kind"]] == ["observe", "control_request"]
            and control["parent_message_id"] == observe["message_id"]
            and all(v["work_id"] == work and v["snapshot_id"] == snap["stateVersion"]
                    and v["task_readback_matched"] for v in (observe, control)), "OM/RC 消息链不完整")
    auth = diag["authority"]
    writable = set(auth["executableServiceIds"])
    require(not writable.intersection(auth["protectedServiceIds"]) and all(k.startswith("TSV") for k in writable),
            "可写目录含受保护或非测试业务")
    if config.get("rosterMode") == "named":
        names = set(config["initialRoster"])
        if config["includeArrivals"]:
            names.update(set(snap["requests"]) - initial)
        require(writable <= names, "工单可写业务超出约定名册")
    if config.get("writableServices") is not None:
        require(writable <= set(config["writableServices"]), "工单超出显式写入子集")
    require(not writable.intersection(config.get("protectedServices", [])), "工单写入受保护业务")
    if config.get("routeSkills", "off") != "off" or config.get("policy") == "T":
        from official_route_skills import observe_skills
        evidence = diag["capacityU"]
        permitted = set(evidence["permittedAtOM"])
        require(not permitted.intersection(config.get("protectedServices", []))
                and all(sid.startswith("TSV") for sid in permitted), "U 的查询名册不符")
        if config.get("rosterMode") == "named":
            require(permitted <= names, "U 接收的名册超出工单约定")
        if config.get("writableServices") is not None:
            require(permitted <= set(config["writableServices"]), "U 接收的名册超出显式子集")
        rebuilt = observe_skills({"snapshot": snap, "instanceId": instance, "permitted": permitted,
                                  "observationTimes": receipt["observationTimes"]}, diag)
        require(evidence == rebuilt, "U 容量诊断与原工单的名义占用不一致")
    if config.get("technicalKnowledge"):
        from official_knowledge import check_native, diagnose_knowledge, rc_basis, EDITION_SHA, PROFILE
        spec = config["technicalKnowledge"]; query = diag["knowledgeQuery"]
        require(spec["profile"]==query["profile"]==PROFILE and spec["editionSha256"]==EDITION_SHA and spec["maxAgeUs"]==query["maxAgeUs"],"知识查询与本次工单登记不一致")
        selected=set(query["services"])
        require(selected<=set(snap["requests"]) and all(s.startswith("TSV") for s in selected) and not selected.intersection(config.get("protectedServices",[])),"知识查询名册不符")
        if config.get("rosterMode")=="named":require(selected<=names,"知识引用超出当单名册")
        if config.get("writableServices") is not None:require(selected<=set(config["writableServices"]),"知识引用超出显式授权子集")
        require(knowledge_index is not None,"缺少知识核验的原生来源记录")
        check_native(query, snap, knowledge_index, tc_cap_bps=config["tcCapBps"])
        expected=diagnose_knowledge(snap,receipt["observationTimes"],query)
        require(expected==diag["technicalKnowledge"] and result["technicalBasis"]==rc_basis(expected),"OM 诊断或 RC 引用与原知识、原观测不符")
        require(type(diag["knowledgeWallNs"]) is int and diag["knowledgeWallNs"]>=0,"诊断用时无效")
    else:
        require("technicalKnowledge" not in diag and "technicalBasis" not in result,"未启用的知识组件产生决策说明")
    if experience is not None:
        from official_experience import advice_catalog, attribution
        catalog = advice_catalog(snap,diag,config["policy"])
        expected = experience.query(snap, diag, catalog, config["experience"]["toolsetSha256"])
        actual = dict(result.get("experienceAdvice") or {})
        elapsed = actual.pop("queryWallNs", None)
        require(type(elapsed) is int and elapsed >= 0 and actual == dict(expected, decision=attribution(result)),
                "经验建议、决策归属或工单绑定与冻结版不符")
    else:
        require("experienceAdvice" not in result, "未启用的经验组件产生了建议")
    chain = result.get("ruleChain")
    if chain:
        from official_route_skills import T_VERSION
        require(config.get("routeSkills") == "recover" and config["policy"] == "I"
                and chain["version"] == T_VERSION and chain["initialTool"] == "I", "T 不在本工单启用的规则组合中")
        trace = chain["trace"]
        require(all(r["service"] in writable and 0 <= r["expanded"] <= min(128, diag["config"]["path_expansion_budget"])
                    for r in trace) and sum(r["expanded"] for r in trace) <= diag["config"]["search_budget"],
                "T 的业务范围或搜索预算不符")
        if result["selection"].get("selected") == "T":
            changed = result["audit"]["changedServiceIds"]
            require(len(changed) == 1 and len(trace) > 0 and changed == [trace[-1]["service"]]
                    and trace[-1]["status"] in {"new_valid_path", "valid_cached_alternative"}
                    and executable_step(snap, diag, changed[0], result["target"][changed[0]])[0]
                    and all(result["target"][sid] == old for sid, old in snap["assignments"].items() if sid != changed[0]),
                    "T 的返回配置未通过原约束或改变了其他业务")
    elif result["selection"].get("selected") == "T" and config.get("policy") != "T" and not config.get("dynamicTools"):
        raise ValueError("T 的调用缺少规则链证据")
    verify_relief(config, snap, diag, result)
    catalog = {a["id"] for a in result["catalog"]}
    choice = result["selection"]
    selected = choice.get("selected")
    if selected is None:
        require(not writable and not choice["modelCalled"], "存在授权时遗漏策略")
    else:
        require(selected in catalog and result["audit"]["valid"], "所选工具或配置无效")
    if choice["modelCalled"] and not config.get("dynamicTools"):
        require(choice["method"] == "gateway" and choice["completionId"] and choice["usage"]["prompt_tokens"] > 0
                and choice["usage"]["completion_tokens"] == 1 and selected in choice["legal"]
                and set(choice["legal"]) <= catalog and digest(choice["inputMessages"]) == choice["inputSha256"],
                "模型调用凭据、合法掩码或输入摘要不符")
        if config.get("policyView"):
            from official_gateway import PIN, build_messages
            pin = json.loads(PIN.read_bytes())
            allowed, messages, projected = build_messages(snap, auth, diag["evidence"], diag["config"],
                                                         result["catalog"], pin, compact=True)
            window = choice.get("inputWindow") or {}
            count = choice["usage"]["prompt_tokens"]
            require(config["policyView"] == projected["version"] and choice.get("projection") == projected
                    and messages == choice["inputMessages"] and choice["legal"] == [a["id"] for a in allowed]
                    and count + 1 <= window.get("inputAndOutputAtMost", 0) <= pin["tokenLimit"]
                    and window.get("inputTokens", count) == count,
                    "模型局部输入无法从同一完整工单重建，或 token 窗口不符")
    intents = {}
    for action in receipt["actions"]:
        if "body" not in action:
            continue
        sid, body = action["service"], action["body"]
        require(sid in writable and sid in result["audit"]["changedServiceIds"], "提交动作未经本工单授权")
        live = action.get("admissionSnapshot", snap)
        target = result["target"][sid]
        admissible, reason = executable_step(live, diag, sid, target)
        require(admissible and reason == action["capacityAdmission"], "容量、原 QoS 或授权未获复核")
        require(tuple(target["linkIds"]) == segment_ids(body) and (body["srcNodeId"], body["dstNodeId"]) ==
                (live["requests"][sid]["srcNodeId"], live["requests"][sid]["dstNodeId"]), "提案与提交路径不一致")
        require(body["requestId"] not in intents, "单中重复登记设路请求")
        intents[body["requestId"]] = (sid, body)
    return choice, intents



def bound_service_reads(db, sid, proof):
    """按调用序号精确找回本次 OM 查询到的业务原文。"""
    require(isinstance(proof, dict), "缺少写前原生读回")
    first, last = proof.get("afterCall"), proof.get("throughCall")
    require(type(first) is int and type(last) is int and 0 <= first < last, "写前查询边界错误")
    resource = "/services/" + quote(sid, safe="")
    observations = {}
    for ordinal, raw in db.execute("SELECT ordinal,record FROM calls WHERE ordinal>? AND ordinal<=? ORDER BY ordinal",
                                  (first, last)):
        call = json.loads(raw)
        reply = call.get("reply")
        if (call.get("agent") == "b03-om" and call.get("method") == "GET"
                and call.get("resource") in (resource, resource + "/path") and reply and success(reply)):
            observations[call["resource"]] = (ordinal, reply)
    require(len(observations) == 2, "写前缺少同业务的两次成功原生读回")
    detail_at, detail = observations[resource]
    path_at, path = observations[resource + "/path"]
    require(detail_at < path_at and digest(detail) == proof.get("detailSha256")
            and digest(path) == proof.get("pathSha256"), "写前证据顺序或摘要不符")
    require(detail["data"].get("serviceId") == path["data"].get("serviceId") == sid, "查询回包的业务不符")
    return detail, path


def verify_prewrite_reads(db, receipt, config):
    """将保留现路和实际提交这两类决策分别绑定到当次 OM 原生详情、路径查询。"""
    held = receipt.get("retainedByActualQoS", {})
    writes = [a for a in receipt["actions"] if "body" in a]
    guard = config.get("directWriteGuard")
    if guard is None:
        require(not held and all("prewriteRead" not in a for a in writes), "旧版工单含未登记的写前核验")
        return
    require(guard == "b03.official.actual-qos.v1", "未知的写前业务保护版本")
    writable = set(receipt["diagnosis"]["authority"]["executableServiceIds"])
    proposed = set(receipt["result"]["audit"].get("changedServiceIds", []))
    require(set(held) <= writable & proposed and set(held).isdisjoint(a["service"] for a in writes),
            "保留现路与本单授权、提案或实际下发冲突")
    evidence = [(sid, proof, receipt["snapshot"], True) for sid, proof in held.items()]
    evidence.extend((a["service"], a.get("prewriteRead"), a.get("admissionSnapshot", receipt["snapshot"]), False)
                    for a in writes)
    for sid, proof, snap, retained in evidence:
        detail, path = bound_service_reads(db, sid, proof)
        req = snap["requests"][sid]
        kept = snap["assignments"].get(sid) or {}
        require(all(detail["data"].get(k) == req[k] for k in REQUEST_FIELDS)
                and detail["data"].get("status") in ("running", "pending")
                and path["data"].get("serviceId") == sid and segment_ids(path["data"]) == tuple(kept.get("linkIds", [])),
                "写前业务、需求或原路径不符")
        require(reports_healthy(sid, detail) == retained, "写前官方实际达标与处置不一致")


def verify_fixed_native(receipt, policy, cache):
    """按工单到达次序恢复 T 的缓存，并独立重算固定技能的合法配置与搜索轨迹。"""
    from official_route_skills import FIXED_NATIVE_SKILLS, fixed_native_result
    result = receipt["result"]
    if policy not in FIXED_NATIVE_SKILLS:
        require("fixedSkill" not in result, "工单中出现未登记的固定技能")
        return
    snapshot, diagnosis = receipt["snapshot"], receipt["diagnosis"]
    if cache is not None:
        cache.remember(snapshot, diagnosis)
    if not diagnosis["authority"]["executableServiceIds"]:
        require("fixedSkill" not in result and result["selection"]["method"] == "no_authorized_changes",
                "无写权限时调用了固定技能")
        return
    expected = fixed_native_result(policy, snapshot, diagnosis, cache, executable_step)
    require(all(result.get(k) == v for k, v in expected.items()), "固定技能的路径或有界搜索轨迹不符")
    choice, version = result["selection"], expected["fixedSkill"]["version"]
    require(choice["selected"] == policy and choice["method"] == "fixed" and choice["modelCalled"] is False
            and choice.get("policyVersion") == version
            and [a for a in result["catalog"] if a["id"] == policy] == [
                {"id":policy, "version":version, "scope":"authorized_services"}],
            "固定技能版本或调用归属不符")


def native_opening_details(db):
    """索引每项业务在本实例第一次成功送达的详情，只保存复核开局占用所需的数据。"""
    result = {}
    for (encoded,) in db.execute("SELECT record FROM calls WHERE json_extract(record,'$.method')='GET' AND json_extract(record,'$.resource') LIKE '/services/%' ORDER BY ordinal"):
        call = json.loads(encoded)
        reply = call.get("reply") or {}
        data = reply.get("data") or {}
        sid = data.get("serviceId")
        if (not isinstance(sid, str) or not sid or sid in result or call.get("agent") != "b03-om"
                or call["resource"] != "/services/" + quote(sid, safe="") or reply.get("code") != 0):
            continue
        result[sid] = (reply.get("tsUs"), call.get("receivedEpochUs"), data)
    return result


def verify_opening_details(receipt, initial, index):
    snap = receipt["snapshot"]
    for sid, evidence in receipt["observationTimes"].items():
        origin = evidence.get("pathObservation")
        if origin is None:
            continue
        require(origin == "service_detail.path" and index is not None and sid in initial and sid in index,
                "开局详情未绑定本实例原名册或已启用来源")
        stamp, received, native = index[sid]
        req = snap["requests"].get(sid)
        assigned = snap["assignments"].get(sid)
        require(native.get("status") == "running" and evidence["status"] == "confirmed_path" and
                type(stamp) is int and type(received) is int and type(evidence.get("receivedUs")) is int and
                stamp == evidence["detailTsUs"] == evidence["pathTsUs"] and received <= evidence["receivedUs"],
                "名义开局占用的源接口、采样时刻或状态不符")
        require(isinstance(req, dict) and isinstance(assigned, dict) and
                all(native.get(k) == req.get(k) for k in ("serviceId","srcNodeId","dstNodeId","serviceType","priority","requirement")) and
                native["requirement"]["bandwidthBps"] == assigned["allocatedBps"] and
                bool((native.get("path") or {}).get("pathId")) and
                segment_ids(native["path"]) == tuple(assigned["linkIds"]),
                "开局详情的原始需求或路径与名义容量账不同")


def verify(run, *, strict_source=False, source=None):
    from integrity import source_identity
    run = Path(run).resolve()
    start = json.loads((run / "start.json").read_bytes())["data"]
    cfg = json.loads((run / "official-conditions.json").read_bytes())
    summary = json.loads((run / "summary.json").read_bytes())
    instance = start["instanceId"]
    require(cfg["instance"] == summary["instance"] == instance and cfg["t0TsUs"] == summary["t0TsUs"] == start["t0TsUs"],
            "实例或启动时钟不一致")
    require(digest(cfg["sourceManifest"]) == cfg["sourceHash"], "运行来源摘要损坏")
    if strict_source:
        live = source_identity(source) if source is not None else source_identity()
        require(live == cfg["sourceManifest"], "当前源码与实际运行来源不一致")
    elif source is not None:
        raise ValueError("指定工单源码目录时需启用 --strict-source")
    experience = None
    if cfg.get("experience"):
        from official_experience import archived_advice, semantics
        spec = cfg["experience"]
        require(spec["toolsetSha256"] == semantics(cfg["sourceManifest"], cfg.get("retainedRepair",False),
                                                    cfg.get("routeSkills","off")), "经验动作语义不符")
        experience = archived_advice(run, spec)
    data_seal = run / "official-manifest.json"
    accepted, confirmed, pending = 0, 0, []
    choices, methods, intents = Counter(), Counter(), {}
    with closing(open_db(run)) as db:
        ident = json.loads(db.execute("SELECT value FROM metadata WHERE name='identity'").fetchone()[0])
        require(ident == {"instance": instance, "t0TsUs": start["t0TsUs"]}, "数据库属于另一实例")
        if data_seal.exists():
            require(json.loads(data_seal.read_bytes()) == manifest(run, db), "原始调用、工单或文件摘要不匹配")
        elif cfg.get("evidenceManifestRequired"):
            raise ValueError("缺少本版工单封存清单")
        knowledge_index=None
        if cfg.get("technicalKnowledge"):
            from official_knowledge import index_native_graph
            knowledge_index=index_native_graph(db)
        opening = db.execute("SELECT value FROM metadata WHERE name='opening_roster'").fetchone()
        require(opening or cfg.get("rosterMode") != "named", "缺少开局名册证据")
        initial = set(json.loads(opening[0])) if opening else set()
        opening_src = cfg.get("openingReservationSource")
        require(opening_src in (None, "service_detail.path.v1"), "开局名义占用来源版本无效")
        opening_details = native_opening_details(db) if opening_src else None
        calls = defaultdict(list)
        for row in db.execute("SELECT record FROM calls WHERE json_extract(record,'$.method')='POST'"):
            c = json.loads(row[0])
            if c["resource"].startswith("/services/"):
                calls[c["operation"]].append(c)
        release_index = None
        if cfg.get("reallocation"):
            from official_reallocation import native_release_index
            release_index = native_release_index(db)
        dynamic = None
        if cfg.get("dynamicTools"):
            from official_choice_verify import Replay
            require(cfg.get("policy")=="model" and cfg.get("routeSkills")=="diagnose" and cfg.get("technicalKnowledge"),
                    "动态工单缺少对应的模型、容量或知识契约")
            dynamic = Replay(db,cfg["dynamicTools"])
        previous_snapshot = None
        fixed_cache = None
        if cfg.get("policy") == "T":
            from official_route_skills import OfficialRoutingSkills
            fixed_cache = OfficialRoutingSkills()
        for work, rec in db.execute("SELECT id,receipt FROM orders ORDER BY rowid"):
            receipt = json.loads(rec)
            verify_opening_details(receipt, initial, opening_details)
            verify_prewrite_reads(db, receipt, cfg)
            if cfg.get("confirmedFollowup") or "confirmedWriteFollowups" in receipt.get("trigger", {}) or receipt.get("afterReadbackSettlements"):
                from official_followup import VERSION as FOLLOWUP_VERSION, validate_order
                require(cfg.get("confirmedFollowup")==FOLLOWUP_VERSION, "工单续办与登记版本不符")
                validate_order(db, receipt, True)
            trigger = receipt.get("trigger", {})
            if cfg.get("reallocation"):
                require("kind" in trigger, "重新分配工单缺少触发类型")
                from official_reallocation import VERSION, opportunity, registered_services
                require(cfg["reallocation"] == VERSION, "重新分配口径与本程序不符")
                snapshot = receipt["snapshot"]
                expected = None
                if previous_snapshot is not None and trigger.get("kind") != "initial":
                    permitted = registered_services(snapshot, cfg, initial)
                    expected = opportunity(previous_snapshot, snapshot, receipt["observationTimes"], permitted)
                require(trigger.get("resourceChange") == expected, "重新分配证据与相邻完整工单不符")
                if expected:
                    from official_reallocation import verify_native_releases
                    verify_native_releases(expected, snapshot, receipt["observationTimes"], release_index)
                    require(set(expected["waiting"]) <= set(receipt["diagnosis"]["authority"]["executableServiceIds"]),
                            "发现新资源后遗漏了已授权等待业务")
                previous_snapshot = snapshot
            else:
                require("resourceChange" not in trigger, "未启用重分配的工单含重分配记录")
            choice, registrations = corroborate_order(receipt, work, instance, cfg, initial, knowledge_index, experience)
            if dynamic is not None:
                dynamic.verify(receipt)
            else:
                require("dynamicDecision" not in receipt["result"] and "selectionEvidence" not in receipt["diagnosis"],
                        "工单含没有启用的动态技能记录")
                verify_fixed_native(receipt, cfg.get("policy"), fixed_cache)
            methods[choice["method"]] += 1
            if choice.get("selected"):
                choices[choice["selected"]] += 1
            require(not intents.keys() & registrations.keys(), "不同工单复用了同一请求号")
            intents.update(registrations)
        if cfg.get("roleTransport") == "b03.official.external-om.v1":
            for row in db.execute("SELECT record FROM calls WHERE json_extract(record,'$.method')='GET'"):
                native = json.loads(row[0])
                transport = native.get("omTransport") or {}
                require(native["agent"] == "b03-om" and transport.get("confirmed") is True
                        and transport.get("taskId") and transport.get("requestSha256") and transport.get("artifactSha256"),
                        "双容器工单中缺少 OM 原生查询或 A2A 任务读回")
        sent = set()
        for row in db.execute("SELECT * FROM writes"):
            op, sid, state = (row[k] for k in ("id", "service", "state"))
            body = json.loads(row["body"])
            require(intents.get(op) == (sid, body), "设路请求与父工单不一致")
            records = calls.get(op, [])
            for n, c in enumerate(records):
                require(c["resource"] == "/services/" + quote(sid, safe="") + "/path"
                        and c["agent"] == "b03-rc" and c["body"] == body and (n == 0 or c["retryOf"] == op),
                        "下发主体、幂等号或请求体发生改变")
            if records:
                sent.add(op)
            ack = json.loads(row["acknowledgement"]) if row["acknowledgement"] else None
            if ack:
                require(any(c.get("reply") == ack for c in records), "缺少对应的原生 HTTP 受理回执")
                accepted += int(ack.get("code") == 0 and (ack.get("data") or {}).get("result") == "accepted")
            if state == "verified":
                rb = json.loads(row["readback"])
                verified = confirmed_write({"body": body, "ack": ack, "service": sid, "path": rb["path"]})
                require(verified["confirmed"] and rb["proof"]["confirmed"] and
                        rb["capacity"]["state"] == "confirmed_path", "工单声称生效但缺少一致的设备读回")
                path = db.execute("SELECT record FROM calls WHERE json_extract(record,'$.resource')=? AND "
                                  "json_extract(record,'$.method')='GET' AND json_extract(record,'$.reply.tsUs')=?",
                                  ("/services/" + quote(sid, safe="") + "/path", rb["path"]["tsUs"]))
                require(any(json.loads(v[0]).get("reply") == rb["path"] for v in path), "原始查询中找不到该读回")
                confirmed += 1
            elif state in {"intent", "dispatched", "accepted", "unconfirmed"}:
                rb = json.loads(row["readback"]) if row["readback"] else {}
                if "waitingForAck" in rb:
                    require(ack is None and state == "dispatched" and cfg.get("directWriteGuard") == "b03.official.actual-qos.v1",
                            "缺少回执的原请求状态不符")
                    detail, path = bound_service_reads(db, sid, rb.get("omReads"))
                    prior = json.loads(row["prior"]) if row["prior"] else None
                    original = prior if isinstance(prior, dict) else {}
                    hops = segment_ids(path["data"])
                    on_old = (bool(original.get("pathId")) and path["data"].get("pathId") == original["pathId"]
                              and hops == tuple(original.get("links", [])))
                    reason = rb["waitingForAck"]
                    require((reason == "target_observed_without_ack" and hops == segment_ids(body))
                            or (reason == "healthy_old_path" and hops != segment_ids(body) and on_old and reports_healthy(sid, detail))
                            or (reason == "other_path_observed" and hops != segment_ids(body) and not on_old),
                            "在途请求的待核原因与读回不符")
                pending.append(op)
        if dynamic is not None:
            dynamic.finish()
        pending_followups = []
        if cfg.get("confirmedFollowup"):
            from official_followup import VERSION as FOLLOWUP_VERSION, ready
            require(cfg["confirmedFollowup"]==FOLLOWUP_VERSION, "未知的慢确认续办版本")
            pending_followups = [item["operation"] for item in ready(db)]
            require(pending_followups==summary.get("unhandledConfirmedFollowups"), "续办签收与总结不一致")
        require(sent == set(calls), "原生下发日志存在未登记请求")
        require(set(summary["unresolvedWrites"]) == set(pending), "未完成的设路与总结不一致")
        counts = {key: db.execute("SELECT count(*) FROM " + key).fetchone()[0] for key in ("calls", "orders", "writes", "events")}
        require(counts == summary["counts"], "工单计数与总结不一致")
    return {"instance": instance, "strictSource": strict_source, "sourceHash": cfg["sourceHash"],
            "sealedEvidence": data_seal.exists(), "counts": counts, "toolChoices": dict(choices),
            "selectionMethods": dict(methods), "actualModelCalls": methods["gateway"],
            "accepted": accepted, "confirmedPaths": confirmed, "pending": pending,
            "drainComplete": not pending and not summary["unconfirmedServices"] and not pending_followups, "physicalReleaseTsUs": None,
            **({"pendingConfirmedFollowups":pending_followups} if cfg.get("confirmedFollowup") else {})}
