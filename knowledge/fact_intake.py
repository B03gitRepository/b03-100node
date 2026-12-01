"""把已核验的原生工单映射为工单事实。审计来源与运行时可见的八维特征各自保存。"""
from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal
import json
from pathlib import Path

from knowledge.agent_facts import evidence_digest
from knowledge.experience import extract
from knowledge.experience_rule_source import CORE, archived_rule_source
from knowledge.fact_store import digest, file_sha, read, require

SCHEMA = "b03.verified-work-order-facts.v1"
REGISTRY = "b03.authorized-work-order-sources.v1"
NS = 1_000_000_000


def authenticated(run, proof_file, registry, pin):
    require(file_sha(registry) == pin, "来源登记文件与授权摘要不符")
    release = read(registry)
    require(release["schema"] == REGISTRY, "来源登记格式错误")
    archive = file_sha(run / "RUN_FILES.json")
    registration = release["archives"].get(archive)
    require(registration is not None, "该原生归档未获来源登记")
    require(registration["split"] in ("train", "review") and registration["strictSha256"] == file_sha(proof_file), "来源不在本次分集或严格核验报告不同")
    proof = read(proof_file)
    verification = proof["verification"]
    require(verification["mode"] == "strict-source" and verification["sourceCompared"] is True
            and verification["archiveIndexSha256"] == archive
            and verification["recordedGitCommit"] == verification["checkoutGitCommit"] == registration["source"]
            and verification["drainStatus"]["status"] == "complete", "经验采集需要原提交严格核验和完整排空")
    members = read(run / "RUN_FILES.json")["files"]
    consumed = {"b03.jsonl","batches.jsonl","business-intervals.jsonl","CONDITIONS.json","SUMMARY.json"}
    require(consumed.issubset(members), "原生采集所需文件必须各自列入签名清单")
    for name, item in members.items():
        p = run / name
        require(not Path(name).is_absolute() and ".." not in Path(name).parts and p.resolve().is_relative_to(run)
                and p.is_file() and file_sha(p) == item["sha256"], "签后文件缺失或变化：" + name)
    require(members["SUMMARY.json"]["sha256"] == proof["summarySha256"], "业务计量摘要与严格签证不符")
    conditions = read(run / "CONDITIONS.json")
    require(read(run / "SUMMARY.json")["clock"] == proof["clock"], "签证窗口与原生计量表不符")
    auth = conditions["authority"]
    expected = {"input":digest(conditions["sourceHashes"]), "roster":digest(sorted(conditions["simulation"]["service_ids"])),
                "authority":digest(auth), "seed":conditions["simulation"]["seed"],"clock":proof["clock"]}
    require(expected == registration["conditions"], "原始输入、种子、业务名册、修改权限或计分窗口未获准")
    require(auth["rateScale"] == 1 and not auth["preemption"] and not auth["healthyMigration"],
            "正式经验只接收原需求与已登记的修改权限")
    return archive, registration, proof, conditions


def confirmed_effect(wanted, writes, reads, held, state, check):
    """需要当单签收。无写入时核对保持的每项原配置、代际和到达的读回。"""
    if not check or not check["configuration_matches"] or any(check.get(k) for k in ("missing","unconfirmed","mismatched","unexpected_services")):
        return False
    if wanted:
        return wanted.issubset(writes) and wanted.issubset({service for service,_,_ in reads})
    if writes or not held or not set(held).issubset(check.get("matched",[])):
        return False
    for sid in held:
        old = state["confirmed"].get(sid)
        if not old or old["confirmed_at_ns"]>state["now_ns"] or not old["decision"].get("accepted"):
            return False
        if not any(service==sid and epoch==old["epoch"] for service,_,epoch in reads):
            return False
    return True


def native_facts(run, proof_file, registry, pin):
    run = Path(run).resolve(strict=True)
    archive, ticket, proof, cond = authenticated(run, proof_file, registry, pin)
    clock = proof["clock"]
    lo, hi = clock["start_ns"], clock["end_ns"]
    members = cond["provenance"]
    semantic = archived_rule_source(cond["components"], members, cond["implementationSha256"])
    partner = members["providers"]["rules"]["localModules"]
    engine = {n:p["sha256"] for n,p in partner.items()}
    audit = {"archiveSha256":archive,"strictSha256":ticket["strictSha256"],"source":ticket["source"],
             "sourceTicketSha256":digest(ticket),"registrationSha256":ticket["registrationSha256"],"case":ticket["case"],
             "clock":clock, "W":proof["business"]["W"], "deviceReadbacks":proof["verifiedDeviceQueryCount"]}
    rules = cond["components"]["rules"]
    core = {key:value for key,value in cond["implementationSha256"].items()
            if key in CORE or key.startswith("src/rules/") and key.endswith(".py")}
    contract = {"catalog":cond["components"]["catalog"], "coreSha256":digest(core),
                "customTools":rules.get("options",{}).get("customTools",{}),
                "solverModules":engine, "version":rules.get("contractVersion")}
    data = [json.loads(x) for x in (run / "b03.jsonl").open("rb")]
    observations, diagnoses, checks = {}, {}, {}
    reads = defaultdict(set)
    writes = defaultdict(set)
    first_change = set()
    boundaries = {hi}
    for e in data:
        k, w, t = e["event"], e.get("work_id"), e["time_ns"]
        if k == "b03_observation_evidence" and e["purpose"] == "plan":
            observations[w,e["snapshot_id"]] = e["state"]
        elif k == "b03_om_diagnosis":
            diagnoses[w,e["snapshot_id"]] = e
        elif k == "b03_om_verify":
            checks[w,e["source_snapshot_id"]] = e
        elif k == "device_readback" and e["matched"]:
            reads[w].add((e["service_id"],e["node_id"],e["epoch"]))
        elif k == "device_ack" and e["status"] == "applied" and e["op"] in ("activate","cleanup","install","deactivate","prepare"):
            writes[w].add(e["service_id"])
        elif k == "b03_rc_plan" and (e.get("install_ids") or e.get("release_ids") or e.get("refresh_ids")):
            boundaries.add(t)
            first_change.add((w,t))
    for e in map(json.loads,(run/"batches.jsonl").open("rb")):
        if e["operations"]:
            boundaries.add(e["time_ns"])
    ordered = sorted(boundaries)
    intervals = [json.loads(x) for x in (run/"business-intervals.jsonl").open("rb")]
    whole = sum((e["end_ns"]-e["start_ns"])*len(e["unmet"]) for e in intervals)
    require(intervals and intervals[0]["start_ns"]==lo and intervals[-1]["end_ns"]==hi
            and all(x["end_ns"]==y["start_ns"] for x,y in zip(intervals,intervals[1:]))
            and abs(Decimal(str(proof["business"]["U"]))*NS-whole) < 1, "未加权 U 未与完整业务计分区间闭合")
    facts, prefix = [], digest([])
    for e in data:
        if e["event"] != "b03_rc_plan" or not e.get("real_solver_calls"):
            continue
        w, snap, t = e["work_id"], e["snapshot_id"], e["time_ns"]
        choice=e.get("tool_choice") or {}
        selected=choice.get("selected")
        if not selected:
            continue
        state = observations.get((w,snap))
        diagnosis = diagnoses.get((w,snap))
        require(state is not None and diagnosis is not None and evidence_digest(state)==snap, "缺少当步已送达证据或证据摘要错误")
        bound = e.get("component_io") or {}
        catalog = [x["id"] for x in bound.get("catalog",[])]
        legal = choice.get("eligibleActions") or (choice.get("observation") or {}).get("legalActions") or catalog
        solver=e["solver_audit"]
        action=solver.get("action") or {}
        executed=solver.get("valid") is True and selected in legal and action.get("id")==selected
        if catalog:
            require(set(legal).issubset(catalog),"实际可选工具与当步规则目录不符")
        scope=sorted(e["authorized"])
        require(scope==sorted(diagnosis["authority"]["executableServiceIds"]),"配置范围与当步 OM 授权不同")
        features=extract(state,diagnosis)
        wanted=set(e.get("install_ids",[])+e.get("release_ids",[]))
        check=checks.get((w,snap))
        confirmed=confirmed_effect(wanted,writes[w],reads[w],diagnosis.get("held_confirmed"),state,check)
        index=bisect_right(ordered,t)
        end=min(hi,ordered[index]) if index<len(ordered) else hi
        if sum(time==t for _,time in first_change)>1:
            end=t
        patch=solver.get("rulePatch") or {}
        output=patch.get("output",{}).get("audit",{})
        retained=[]
        if lo<=t<hi:
            for seg in intervals:
                start,stop=max(t,seg["start_ns"]),min(end,seg["end_ns"])
                if start<stop:
                    retained.append([start,stop,sorted(set(seg["unmet"]).intersection(scope))])
            facts.append({"work":w,"snapshot":snap,"prefix":prefix,"timeNs":t,
                          "scope":"first-eligible-tool" if not facts and prefix==digest([]) else "reassessment",
                          "authority":digest(diagnosis["authority"]),"granted":scope,"legal":list(legal),
                          "features":features,"action":selected,"executed":executed,"ruleSignature":semantic,
                          "ruleModules":engine,"budget":output.get("budgetMode"),"limits":digest(patch.get("input",{}).get("budgets",{})),
                          "target":solver.get("targetHash"),"installed":sorted(e.get("install_ids",[])),
                          "released":sorted(e.get("release_ids",[])),"deviceWrites":len(writes[w]),"deviceReads":len(reads[w]),
                          "confirmedNs":check["time_ns"] if confirmed else None, "endNs":end,"slices":retained})
        prefix=digest([prefix,snap,t,selected,solver.get("targetHash")])
    return {"schema":SCHEMA,"split":ticket["split"],"audit":audit,"family":ticket["family"],
            "seed":ticket["conditions"]["seed"],"conditions":ticket["conditions"],"sourceScope":ticket["sourceScope"],
            "contract":contract,"block":ticket["block"],"continuation":ticket["continuation"],"noiseNs":ticket["noiseNs"],"comparison":ticket["comparison"],
            "U_ns":whole,"facts":facts}
