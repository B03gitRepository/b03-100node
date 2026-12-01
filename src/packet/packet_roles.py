"""新版分组仿真器的 OM/RC 角色逻辑实现；所有决策输入均来自已送达控制器缓存。"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import b03_formulas as formula
import hashlib
from functools import lru_cache
import inspect
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import uuid

from packet_a2a import PacketA2A, digest
from destination_guard import choose_source_stop
from knowledge_ports import accepts_model, accepts_rules, check_om_advice, lookup
from knowledge import experience_flow
import work_profile
from b03_formulas import DEFAULT_TTL_NS as OBSERVATION_TTL_NS
from resnet.control.observation import SERVICE_FIELDS, describe_service
from b03_formulas import wire_bps as required_wire_bps

_DEFAULT_RUNTIME = Path(__file__).resolve().parent.parent / "rules"
RUNTIME = Path(os.environ.get("B03_PACKET_RUNTIME", _DEFAULT_RUNTIME)).resolve()
if not (RUNTIME / "vendor" / "src" / "b03" / "solver.py").is_file():
    raise ImportError(f"B03_PACKET_RUNTIME does not contain the T119 solver: {RUNTIME}")
sys.path[:0] = [str(RUNTIME / "vendor" / "src"), str(RUNTIME)]
from b03.solver import assess, loads, solve
from official20_adapter import candidate_scope
from strong_tools import default_authority, enumerate_actions, solve_action, validate_proposal

CONFIG = {"path_limit": 4, "path_expansion_budget": 2000, "search_budget": 2000,
          "search_service_limit": 12, "max_path_hops": None}
METRICS = ("capacity_bps", "delay_ns", "jitter_ns", "ber", "packet_loss_rate")
CHOICE_FIELDS = ("service_id", "accepted", "node_path", "link_path",
                 "reserved_bps", "wire_bps", "demand_revision")
DOWN = {"link_down", "endpoint_offline"}


@lru_cache(maxsize=1)
def _implementations():
    files = {}
    for fn in (solve, default_authority, solve_action, validate_proposal, candidate_scope):
        path = Path(inspect.getfile(fn)).resolve()
        files[fn.__module__ + "." + fn.__name__] = {
            "file": path.relative_to(RUNTIME).as_posix(),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    return files


def _packet_options(payload_bytes, epoch_overhead_bytes, control_headroom_fraction):
    if (payload_bytes, epoch_overhead_bytes) != (formula.PAYLOAD_BYTES, formula.EPOCH_BYTES):
        raise ValueError("Packet control mode requires 1000 payload bytes and 8 epoch bytes")
    if (type(control_headroom_fraction) not in (int, float)
            or not 0 <= control_headroom_fraction < 1):
        raise ValueError("Invalid fractional control headroom")
    return {"payload_bytes": payload_bytes, "epoch_overhead_bytes": epoch_overhead_bytes,
            "control_headroom_fraction": control_headroom_fraction}


def _delivered_probe(report, *, lid, nid, peer, now, ttl):
    if report is None:
        return None
    p, arrived = report["probe"], report["received_at_ns"]
    sampled = p["observed_at_ns"]
    if not (type(sampled) is int and type(arrived) is int and 0 <= sampled <= arrived <= now):
        return None
    q = p["link"]
    if p["node_id"] != nid or q["link_id"] != lid or q["peer_node_id"] != peer:
        raise ValueError("Endpoint identity differs from the delivered probe")
    return {"status": "fresh" if formula.fresh_sample(sampled, arrived, now, ttl) else "stale",
            "sampled_at_ns": sampled, "received_at_ns": arrived, "seq": p["seq"], "version": p["version"],
            "node_online": p["node_online"], "admin_up": q["admin_up"], "endpoint_online": q["endpoint_online"],
            **({"queue_packets": q["queue_packets"]} if "queue_packets" in q else {}),
            **{k: q[k] for k in METRICS}}


def _project_links(now_ns, snapshot):
    if snapshot.get("sampled_for_decision_at_ns") != now_ns:
        raise ValueError("Expected a link-cache snapshot sampled at this decision time")
    ttl = snapshot.get("max_staleness_ns", OBSERVATION_TTL_NS)
    out = {}
    for lid, row in snapshot["links"].items():
        a, b = row["src_node_id"], row["dst_node_id"]
        reports = {nid: _delivered_probe(row.get("reporters", {}).get(nid), lid=lid, nid=nid,
                                         peer=peer, now=now_ns, ttl=ttl) for nid, peer in ((a, b), (b, a))}
        link = {"src_node_id": a, "dst_node_id": b, "reports": reports, "usable": False}
        depths = [r["queue_packets"] for r in reports.values()
                  if r is not None and r["status"] == "fresh" and "queue_packets" in r]
        if depths:
            link["queue_packets"] = max(depths)
        if "queue_pressure" in row:
            link["queue_pressure"] = row["queue_pressure"]
        if any(v is None for v in reports.values()) or row["reason"] == "future_snapshot_time":
            link["reason"] = "missing_endpoint_observation"
        elif any(v["status"] == "stale" for v in reports.values()):
            link["reason"] = "stale_endpoint_observation"
        else:
            # 保留原生可用性与时间戳，同时由链路两端已送达探针综合推导 QoS 参数。
            link.update({k: row[k] for k in ("usable", "reason", "observed_at_ns") if k in row})
            if "capacity_bps" in row:
                link.update(formula.fuse_endpoints(reports[a], reports[b]))
        out[lid] = link
    return out


def _signature(decision):
    return {k: deepcopy(decision[k]) for k in CHOICE_FIELDS if k in decision}


def _state(now_ns, links_snapshot, demands_snapshot, confirmed, retained):
    if demands_snapshot.get("sampled_for_decision_at_ns") != now_ns:
        raise ValueError("Expected a demand-cache snapshot sampled at this decision time")
    services = {}
    for sid, row in demands_snapshot["services"].items():
        if not (0 <= row["observed_at_ns"] <= row["received_at_ns"] <= now_ns):
            continue
        spec = row["service"]
        if sid != spec["service_id"] or row["node_id"] != spec["src_node_id"]:
            raise ValueError("Demand and reporting source identities differ")
        services[sid] = {k: row[k] for k in ("node_id", "seq", "fresh", "registered", "active", "revision",
                                             "observed_at_ns", "received_at_ns")}
        services[sid]["service"] = {k: spec[k] for k in sorted(SERVICE_FIELDS)}
    links = _project_links(now_ns, links_snapshot)
    ttl = links_snapshot.get("max_staleness_ns", OBSERVATION_TTL_NS)
    latest_probes = {}
    for link in links.values():
        for nid, probe in link["reports"].items():
            if probe is None or probe["status"] != "fresh":
                continue
            prev = latest_probes.get(nid)
            if prev is None or (probe["version"], probe["sampled_at_ns"]) > (prev["version"], prev["sampled_at_ns"]):
                latest_probes[nid] = probe
    floors = dict(links_snapshot.get("controller_known_node_versions", {}))
    if any(type(v) is not int or v < 0 for v in floors.values()):
        raise ValueError("Invalid delivered node version floor")
    acks = {}
    for sid, record in confirmed.items():
        if not 0 <= record["confirmed_at_ns"] <= now_ns:
            continue
        d = _signature(record["decision"])
        if sid != d["service_id"] or d["accepted"] is not True:
            raise ValueError("Invalid confirmed service")
        samples = {}
        for nid, rec in record.get("readback_nodes", {}).items():
            sampled, arrived = rec.get("observed_at_ns"), rec.get("arrived_at_ns")
            if (nid in d["node_path"] and type(sampled) is int and type(arrived) is int
                    and 0 <= sampled <= arrived <= now_ns):
                samples[nid] = {k: deepcopy(rec[k]) for k in
                                ("phase", "work_id", "service_id", "epoch", "node_id", "network_source",
                                 "query_id", "version", "issued_at_ns", "observed_at_ns", "arrived_at_ns",
                                 "result", "matched") if k in rec}
        witness = _configuration_evidence(d, record["epoch"], samples, services.get(sid),
                                          latest_probes, floors, now_ns, ttl)
        acks[sid] = {"epoch": record["epoch"], "confirmed_at_ns": record["confirmed_at_ns"],
                     "decision": d, "readback_nodes": samples, "configuration_evidence": witness}
    hold = links_snapshot.get("controller_deferred_writes", [])
    return {"now_ns": now_ns, "links": links, **({"controller_deferred_writes": sorted(set(hold))} if hold else {}),
            "node_versions": {nid: p["version"] for nid, p in latest_probes.items()},
            "link_ttl_ns": ttl, "controller_known_node_versions": floors,
            "services": services, "confirmed": acks, "retained_wire_bps": dict(retained or {})}


def _request(service):
    return {"serviceId": service["service_id"], "srcNodeId": service["src_node_id"],
            "dstNodeId": service["dst_node_id"], "priority": service["priority"],
            "category": service["category"], "serviceType": service["service_type"],
            "requirement": {"bandwidthBps": required_wire_bps(service["required_bps"]),
                            "delayMs": formula.seconds_to_ms(service["delay_limit_s"]),
                            "jitterMs": formula.seconds_to_ms(service["jitter_limit_s"]), "ber": service["ber_limit"],
                            "packetLossRate": service["loss_limit"]},
            "requiredPayloadBps": service["required_bps"]}


def _assignment(choice):
    return {"nodes": list(choice["node_path"]), "linkIds": list(choice["link_path"]),
            "allocatedBps": choice["wire_bps"]}


def _graph(raw_links, headroom, fixed):
    if set(fixed) - set(raw_links) or any(type(value) is not int or value < 0 for value in fixed.values()):
        raise ValueError("Invalid link or value in retained wire budget")
    nodes, links, budget = {}, {}, {}
    for lid, row in raw_links.items():
        src, dst = row["src_node_id"], row["dst_node_id"]
        up = row["usable"]
        nodes.setdefault(src, {"_online": False})
        nodes.setdefault(dst, {"_online": False})
        if up:
            nodes[src]["_online"] = nodes[dst]["_online"] = True
        budget[lid] = formula.capacity_budget(row["capacity_bps"], headroom) if up else 0
        links[lid] = {"srcNodeId": src, "dstNodeId": dst, "_online": up,
                      "params": {"bandwidthBps": max(0, budget[lid] - fixed.get(lid, 0)),
                                 "delayMs": formula.ns_to_ms(row.get("delay_ns", 0)),
                                 "jitterMs": formula.ns_to_ms(row.get("jitter_ns", 0)),
                                 "packetLossRate": row.get("packet_loss_rate", 0),
                                 "ber": row.get("ber", 0)}}
    return nodes, links, budget


def _choice(service, path, raw_links, *, revision=None, reason="no_feasible_b03_candidate"):
    wire = required_wire_bps(service["required_bps"])
    choice = {"service_id": service["service_id"], "priority": service["priority"],
              "accepted": False, "reason": reason, "node_path": [], "link_path": [],
              "required_payload_bps": service["required_bps"], "required_wire_bps": wire,
              "reserved_bps": 0, "wire_bps": 0, "quality_estimates": None, "violations": []}
    if revision is not None:
        choice.update(revision=revision, demand_revision=revision)
    if path is None:
        return choice
    if path["allocatedBps"] != wire:
        raise ValueError("B03 modified the original payload demand")
    if any(not raw_links[lid]["usable"] for lid in path["linkIds"]):
        choice["reason"] = "hold_existing_unusable_path"
        return choice
    quality, violations = formula.packet_quality(SimpleNamespace(**service), path["linkIds"], raw_links,
                                   qos_profile="official")
    choice.update(quality_estimates=quality, violations=violations)
    if violations:
        choice["reason"] = "selected_candidate_failed_official_qos"
        return choice
    choice.update(accepted=True, reason="accepted", node_path=list(path["nodes"]),
                  link_path=list(path["linkIds"]), reserved_bps=service["required_bps"], wire_bps=wire)
    return choice


def single_policy(snapshot, services, *, now_ns, payload_bytes=formula.PAYLOAD_BYTES, epoch_overhead_bytes=formula.EPOCH_BYTES,
                  control_headroom_fraction=formula.DEFAULT_HEADROOM, retained_wire_bps=None):
    """原生单步决策策略：沿用原始 B03 优先级贪心（priority_greedy）实现。"""
    options = _packet_options(payload_bytes, epoch_overhead_bytes, control_headroom_fraction)
    raw = _project_links(now_ns, snapshot)
    retained = dict(retained_wire_bps or {})
    nodes, links, budget = _graph(raw, control_headroom_fraction, retained)
    specs = [describe_service(s) for s in services]
    requests = {s["service_id"]: _request(s) for s in specs}
    if len(requests) != len(specs):
        raise ValueError("Duplicate service in DecisionPolicy input")
    started = time.perf_counter_ns()
    target, audit = solve(nodes, links, requests, {}, formula.ns_to_seconds(now_ns),
                          dict(CONFIG, protected_service_ids=[]), "priority_greedy")
    elapsed = time.perf_counter_ns() - started
    remaining = {lid: max(0, cap - retained.get(lid, 0)) for lid, cap in budget.items()}
    decisions = []
    for s in sorted(specs, key=lambda row: (-row["priority"], row["service_id"])):
        d = _choice(s, target[s["service_id"]], raw)
        if d["accepted"]:
            for lid in d["link_path"]:
                remaining[lid] -= d["wire_bps"]
        decisions.append(d)
    return {"decided_at_ns": now_ns, "policy": "b03.solver.solve/priority_greedy",
            "decisions": decisions, "solver_wall_ns": elapsed, "solver_audit": audit,
            "initial_wire_budget_bps": budget, "retained_wire_bps": retained,
            "remaining_wire_bps": remaining, **options}


def _superseded(demand, ack):
    return (ack is not None and demand["fresh"] and demand["active"] and demand["registered"]
            and demand["revision"] > ack["decision"]["demand_revision"])


def _model(state, headroom, permitted, *, verified_snapshot_id=None):
    # 求解代价与分配均按线路速率（wire bps）计算；需求不明的已确认业务、旧配置版本
    # 以及状态未决的预配路径都继续扣除未建模余量，避免超额分配带宽。
    raw, acks = state["links"], state["confirmed"]
    demands = {sid: row for sid, row in state["services"].items() if row["fresh"]}
    requests = {sid: dict(_request(row["service"]), _deleted=not (row["active"] and row["registered"]))
                for sid, row in demands.items()}
    superseded = {sid for sid, row in demands.items() if _superseded(row, acks.get(sid))}
    uncertain = {sid for sid, record in acks.items() if not record["configuration_evidence"]["verified"]}
    # 业务每次需求修订时，原生源端都会收回旧发送许可；但在设备确认退场前，
    # 旧配置版本路径仍继续保留在链路预留记录中。
    current = {sid: _assignment(acks[sid]["decision"]) if sid in acks and sid not in superseded and sid not in uncertain else None
               for sid in requests}
    modeled_load = loads(raw, current)
    expiring = sorted(sid for sid in (permitted & acks.keys()) - uncertain
                      if sid in requests and requests[sid]["_deleted"])
    # 纯释放工单不能把挂起中活跃修订的旧预留提前释放给新接入使用。
    reusable = set() if expiring else (superseded & permitted) - uncertain
    conditional = loads(raw, {sid: _assignment(acks[sid]["decision"]) for sid in reusable})
    confirmed_load = Counter()
    for item in acks.values():
        for lid in item["decision"]["link_path"]:
            if lid not in raw:
                raise ValueError("Confirmed assignment references an unknown link")
            confirmed_load[lid] += item["decision"]["wire_bps"]
    reported = state["retained_wire_bps"]
    if set(reported) - set(raw) or any(type(v) is not int or v < 0 for v in reported.values()):
        raise ValueError("Invalid controller wire ledger")
    fixed = {lid: max(reported.get(lid, 0), confirmed_load[lid]) - modeled_load[lid] - conditional[lid]
             for lid in raw}
    nodes, links, budget = _graph(raw, headroom, fixed)
    snapshot = {"nodes": nodes, "links": links, "requests": requests, "assignments": current,
                "observedAtSec": formula.ns_to_seconds(state["now_ns"]), "stateVersion": verified_snapshot_id or digest(state),
                "configVersion": digest({"acks": acks, "node_versions": state["node_versions"]}),
                "objectiveVersion": "priority-classes-then-min-changes-v1"}
    ledger = {"budget_bps": budget, "reported_wire_bps": reported,
              "confirmed_wire_bps": dict(confirmed_load), "uncertain_held_service_ids": sorted(uncertain),
              "superseded_release_before_reuse_bps": {k: v for k, v in conditional.items() if v},
              "fixed_outside_model_bps": {k: v for k, v in fixed.items() if v}}
    if expiring:
        ledger["lifecycle_release_ids"] = expiring
    return snapshot, ledger


def _diagnose(state, snapshot, ledger, config, allowed, protected, network_facts=None, *, allow_source_stop=True):
    authority = default_authority(snapshot, config)
    details = assess(snapshot["nodes"], snapshot["links"], snapshot["requests"],
                     snapshot["assignments"], snapshot["observedAtSec"])["services"]
    healthy = set(authority["frozenHealthyServiceIds"])
    rows, authorized, refresh = {}, [], []
    for sid in sorted(set(state["services"]) | set(state["confirmed"]) | allowed):
        demand, old = state["services"].get(sid), state["confirmed"].get(sid)
        evidence = []
        if demand is None:
            status = "demand_missing"
        elif not demand["fresh"]:
            status = "demand_stale"
        elif not demand["registered"] or not demand["active"]:
            status = "reported_inactive" if old else "inactive_unassigned"
        elif old is None:
            status = "observed_pending_admission"
        elif _superseded(demand, old):
            status = "observed_pending_new_demand_revision"
            evidence.append({"reason": "source_permit_revoked_on_demand_change",
                             "previous_revision": old["decision"]["demand_revision"],
                             "received_revision": demand["revision"]})
        elif demand["revision"] < old["decision"]["demand_revision"]:
            status = "demand_older_than_confirmed"
        else:
            lids = old["decision"]["link_path"]
            for lid in lids:
                row = state["links"][lid]
                if not row["usable"] and row.get("reason") in DOWN:
                    evidence.append({"link_id": lid, "reason": row["reason"]})
                elif row["usable"] and not formula.within_capacity(ledger["confirmed_wire_bps"].get(lid, 0), row["capacity_bps"]):
                    evidence.append({"link_id": lid, "reason": "confirmed_load_exceeds_observed_capacity"})
            all_fresh = all(state["links"][lid]["usable"] for lid in lids)
            if all_fresh:
                _, violated = formula.packet_quality(SimpleNamespace(**demand["service"]), lids, state["links"],
                                       qos_profile="official")
                evidence.extend({"reason": v} for v in violated)
            if evidence and sid not in healthy:
                status = "observed_physical_failure"
            elif not all_fresh:
                status = "path_observation_incomplete"
            elif not old["configuration_evidence"]["verified"]:
                status = "configuration_unverified_hold"
            elif sid in healthy and not evidence:
                status = "configuration_qos_passed"
            else:
                status = "held_without_b03_physical_failure_authority"
        potential = status
        eligible = (sid in allowed and sid not in protected
                    and status in {"reported_inactive", "observed_pending_admission",
                                   "observed_pending_new_demand_revision", "observed_physical_failure"})
        requires_refresh = bool(eligible and old and not old["configuration_evidence"]["verified"])
        if requires_refresh:
            refresh.append(sid)
            status = "configuration_refresh_required"
        can_change = eligible and not requires_refresh
        if can_change:
            authorized.append(sid)
        rows[sid] = {"status": status, "allowed": sid in allowed, "protected": sid in protected,
                     "authorized": can_change, "requires_refresh": requires_refresh,
                     "potential_action_status": potential, "evidence": evidence,
                     "configuration_evidence": old["configuration_evidence"] if old else None,
                     "b03_reasons": details.get(sid, {}).get("reasons", [])}
    lifecycle = {}
    if expiring := ledger.get("lifecycle_release_ids"):
        if not set(expiring) <= set(authorized):
            raise ValueError("An inactive release lacks OM permission")
        deferred = sorted(set(authorized) - set(expiring))
        for sid in deferred:
            rows[sid]["authorized"] = False
        lifecycle["lifecycle_release"] = {"owner": "controller", "release_ids": expiring,
                                          "deferred_active_ids": deferred, "deferred_refresh_ids": refresh}
        # 这些已通过新鲜读回验证的旧配置版本现在可以安全退场；其他维护与活跃任务
        # 将在下一张观测快照中各自获取独立授权。
        authorized, refresh = expiring, []
    elif allow_source_stop and (stop := choose_source_stop(state, allowed - protected, healthy)):
        # 即使目的端离线导致无法确认全跳清理，在线源端仍可先确认停发；
        # 但任何新安装都不得挪用该业务尚未清理完毕的链路预留。
        sid = stop["service_id"]
        for item in rows.values():
            item["authorized"] = False
        rows[sid].update(status="destination_offline_source_stop", authorized=True, requires_refresh=False)
        lifecycle["source_stop"] = stop
        authorized, refresh = [sid], []
    authority.update(policyId="b03.packet.reported-failure-and-admission.v1",
                     policyVersion="wire-shared-healthy-freeze.v1", executableServiceIds=authorized)
    baseline = {"networkBaseline": network_facts.compare_reports(state)} if network_facts is not None else {}
    return {"authority": authority, "services": rows, "refresh_ids": refresh, **baseline,
            "held_confirmed": sorted(set(state["confirmed"]) - set(authorized)),
            "protected_ids": sorted(protected), "allowed_ids": sorted(allowed), **lifecycle}


def _configuration(protected, snapshot):
    return dict(CONFIG, protected_service_ids=sorted(protected & set(snapshot["requests"])))


def _bound(work_id, state, config, diagnosis, snapshot, policy_hash, *, verified_snapshot_id=None):
    identity = {"workOrderId": work_id, "sourceSnapshotHash": verified_snapshot_id or digest(state),
                "physicalStateHash": digest(snapshot), "policyHash": policy_hash,
                "authorityHash": digest(diagnosis["authority"])}
    return {"identity": identity, "snapshot": snapshot, "config": config,
            "authority": diagnosis["authority"]}


def _conditional_reservations(state, authority):
    """整理已被新版需求取代、但设备已确认的旧配置版本（epoch）预留，供求解器按条件复用。"""
    result = {}
    for sid in authority["executableServiceIds"]:
        ack = state["confirmed"].get(sid)
        demand = state["services"].get(sid)
        if ack and demand and ack["configuration_evidence"]["verified"] and _superseded(demand, ack):
            result[sid] = _assignment(ack["decision"])
    return result


def _device_plan(bound, state, target, ledger, audit):
    writable = set(bound["authority"]["executableServiceIds"])
    proposal = audit.get("rulePatch")
    if proposal:
        # 补丁中未提及的业务保持现有已安装配置版本不变，即便逻辑快照把新修订显示为未分配；
        # 一次被拒绝的安装不应隐式撤销原本完好的旧配置版本。
        # （保证未受影响业务的转发连续性。）
        intended = set(proposal["output"]["patch"]) | set(audit.get("openingAdmission", {}).get("applied", []))
        writable &= intended - set(audit.get("strictPacketQosRejected", []))
    before, desired = {}, {}
    for sid in bound["snapshot"]["requests"]:
        ack = state["confirmed"].get(sid)
        before[sid] = (dict(_assignment(ack["decision"]), demandRevision=ack["decision"]["demand_revision"])
                       if ack else None)
        desired[sid] = before[sid]
        if sid in writable:
            desired[sid] = (dict(target[sid], demandRevision=state["services"][sid]["revision"])
                            if target[sid] is not None else None)
    physical = dict(bound, snapshot=dict(bound["snapshot"], assignments=before))
    scope = candidate_scope(physical, physical, desired)
    changed = scope["changedServiceIds"]
    release = [s for s in changed if s in state["confirmed"]]
    install = [s for s in changed if target[s] is not None]
    if not proposal:
        logical_load = loads(bound["snapshot"]["links"], target)
        final = {lid: logical_load.get(lid, 0) + ledger["fixed_outside_model_bps"].get(lid, 0)
                 for lid in bound["snapshot"]["links"]}
    else:
        request = proposal["input"]
        budget = request["budgets"]
        if (set(changed) - set(request["action"]["scope"]["serviceIds"])
                or len(changed) > budget["maxChangedServices"]
                or any(len(target[s]["linkIds"]) > budget["maxHops"] for s in install)):
            raise ValueError("Final device operations exceed the selected action scope or budget")
        final = {lid:max(ledger["reported_wire_bps"].get(lid, 0), ledger["confirmed_wire_bps"].get(lid, 0))
                 for lid in bound["snapshot"]["links"]}
        for sid in release:
            old = before[sid]
            for lid in old["linkIds"]:
                final[lid] -= old["allocatedBps"]
        touched = set()
        for sid in install:
            for lid in target[sid]["linkIds"]:
                final[lid] += target[sid]["allocatedBps"]
                touched.add(lid)
        if any(v < 0 for v in final.values()) or any(final[lid] > ledger["budget_bps"][lid] for lid in touched):
            raise ValueError("Proposed writes exceed the physical wire budget with retained epochs")
    return scope, release, install, {lid: value for lid, value in final.items() if value}


def _resource(work_id, state, model, ledger, config, diagnosis, policy_hash, chooser, om_advice=None, om_experience=None, *, verified_snapshot_id=None):
    rc_start = time.perf_counter_ns()
    b = _bound(work_id, state, config, diagnosis, model, policy_hash, verified_snapshot_id=verified_snapshot_id)
    writable = diagnosis["authority"]["executableServiceIds"]
    selection = {"method": "lifecycle", "selected": None, "selectionWallNs": 0, "modelCalled": False}
    component_meta = {}
    if "networkBaseline" in diagnosis:
        component_meta["rc_network_baseline_digest"] = digest(diagnosis["networkBaseline"])
    if "knowledgeContext" in diagnosis:
        # 如实记录 RC 决策函数实际收到的知识上下文（包括空命中情况）。
        component_meta["rc_knowledge_input_ids"] = [entry["id"] for entry in diagnosis["knowledgeContext"]]
    rules = None
    rule_context = None
    knowledge = None
    components = getattr(chooser, "components", None)
    metered=[] if work_profile.enabled(getattr(components,"simulator",{})) else None
    legal_at=audited_at=None
    contexts = {"om":om_advice} if om_advice is not None else {}
    lifecycle = diagnosis.get("lifecycle_release")
    source_stop = diagnosis.get("source_stop")
    run_rule = bool(writable) and not (lifecycle or source_stop)
    experience_port = experience_flow.port_for(components)
    if (om_experience is not None) != bool(experience_port is not None and run_rule):
        raise ValueError("经验交接与本次工单的决策触发不符")
    experience = None
    if lifecycle or source_stop:
        target = deepcopy(model["assignments"])
        release_ids = lifecycle["release_ids"] if lifecycle else [source_stop["service_id"]]
        for sid in release_ids:
            target[sid] = None
        audit = validate_proposal(model, config, b["authority"], target)
        logical_releases = [sid for sid in release_ids if model["assignments"].get(sid) is not None]
        if not audit["valid"] or audit["changedServiceIds"] != logical_releases:
            raise ValueError("Invalid controller source release")
        audit.update(solverStatus="controller_lifecycle_release" if lifecycle else "destination_offline_source_stop", action=None, pathSearch={},
                     globallyOptimal=False, targetHash=digest(target))
        if lifecycle:
            component_meta["lifecycle_release"] = lifecycle
        else:
            component_meta["source_stop"] = source_stop
            selection["method"] = "source_stop"
    elif run_rule:
        from rule_component import begin_sample, external_rules
        rules = external_rules(chooser)
        if rules is not None and rules.patch_mode:
            conditional = _conditional_reservations(state, b["authority"])
            if conditional:
                b["conditionalReservations"] = conditional
        capture = getattr(chooser, "record_component_io", False)
        timing = {}
        if rules is not None:
            timing["setupWallNs"] = time.perf_counter_ns() - rc_start
        if (components and getattr(chooser, "actor", None) is not None
                and accepts_model(components.model, chooser.identity)):
            advice = work_profile.call(metered,"technical.model",lookup,components, "model", work_id, b["identity"]["sourceSnapshotHash"], state["now_ns"],
                            om_advice=om_advice)
            if advice is not None:
                contexts["model"] = advice
        catalog = (enumerate_actions(model, b["authority"], config) if rules is None
                   else rules.catalog(b, timing))
        offered = tuple(a["id"] for a in catalog) if rules is not None else ()
        # RC 已对整份 OM 交接完成复核；各下游决策端口只接收自己显式登记的输入。
        decision_diagnosis = diagnosis
        if "knowledgeContext" in diagnosis or "networkBaseline" in diagnosis:
            decision_diagnosis = dict(diagnosis)
            decision_diagnosis.pop("knowledgeContext", None)
            if not chooser.identity.get("networkFoundationHook"):
                decision_diagnosis.pop("networkBaseline", None)
        inputs = {}
        if "model" in contexts:
            inputs["knowledge_context"] = contexts["model"]["output"]
        if om_experience is not None:
            available = [a["id"] for a in catalog]
            mapping = chooser.identity.get("symbols",available)
            legal = [s for s in mapping if s in available]
            stage = "reassessment" if chooser.opening_checked else "first-eligible-tool"
            experience = work_profile.call(metered,"experience.query",experience_flow.query,experience_port,om_experience,work_id,
                    b["identity"]["sourceSnapshotHash"],state["now_ns"],legal,stage)
            if not getattr(experience_port,"rule_parameters",False) and experience_flow.model_accepts(components.model,chooser.identity):
                inputs["experience_context"] = experience["result"]
        action, selection = chooser.select(catalog,state,model,ledger,decision_diagnosis,config,**inputs)
        if metered is not None:legal_at=time.perf_counter_ns()
        if experience is not None:
            work_profile.call(metered,"experience.consume",experience_flow.record_model_use,experience,selection,"experience_context" in inputs)
            component_meta["experience_work_order"] = experience
        if metered is not None:audited_at=time.perf_counter_ns() if experience is not None else legal_at
        if components and accepts_rules(components.rules, action["id"]):
            advice = work_profile.call(metered,"technical.rules",lookup,components, "rules", work_id, b["identity"]["sourceSnapshotHash"], state["now_ns"],
                            om_advice=om_advice)
            if advice is not None:
                contexts["rules"] = advice
                b["knowledgeContext"] = advice["output"]
        if experience is not None and getattr(experience_port,"rule_parameters",False):
            from knowledge.rule_experience import deliver
            work_profile.call(metered, "experience.rule-deliver", deliver, experience, components.rules, action["id"], b)
        if capture:
            capture_start = time.perf_counter_ns()
            sample = begin_sample(chooser, action, catalog, b, chooser.context if rules is None else rules.context)
            timing["sampleCopyWallNs"] = time.perf_counter_ns() - capture_start
        started = time.perf_counter_ns()
        excluded = 0
        if rules is None:
            target, audit = solve_action(action, b, chooser.context)
            if capture:
                timing["solverHookWallNs"] = time.perf_counter_ns() - started
            raw_audit = audit
        else:
            target, raw_audit, audit, rule_context = rules.propose(action, offered, b, timing)
            excluded += timing["proposalGuardWallNs"]
        if capture:
            capture_start = time.perf_counter_ns()
            sample["returned"] = deepcopy({"target": target, "audit": raw_audit})
            component_meta["component_io"] = sample
            copied = time.perf_counter_ns() - capture_start
            timing["sampleCopyWallNs"] += copied
            excluded += copied
        if timing:
            component_meta["component_timing"] = timing
        if not chooser.opening_checked:
            from opening import check_opening
            from tech_knowledge import check_opening_advice, opening_lookup
            knowledge = work_profile.call(metered,"opening.lookup",opening_lookup,getattr(chooser, "components", None), work_id,
                                       b["identity"]["sourceSnapshotHash"], state, diagnosis,
                                       chooser.initial_admission, action["id"])
            old_target_hash = digest(target)
            prior = deepcopy(target) if knowledge is not None and knowledge["output"] else None
            patch_request = audit.get("rulePatch", {}).get("input")
            hold = action["tool"] == "hold_current" or (patch_request is not None and action["scope"]["kind"] in ("retain","current"))
            target, admission = check_opening(target, model, config, b["authority"], chooser.initial_admission, hold,
                                              rule_request=patch_request,
                                              rule_output=audit.get("rulePatch", {}).get("output"))
            if knowledge is not None:
                knowledge["procedureCheck"] = work_profile.call(metered,"opening.check",check_opening_advice, knowledge, prior, target, model, b["authority"], admission)
            if admission["applied"]:
                guard = validate_proposal(model,config,b["authority"],target)
                if not guard["valid"]:
                    raise ValueError("Opening supplement failed the original proposal guard")
                audit["toolOnlyTargetHash"] = old_target_hash
                audit["targetHash"] = digest(target)
            audit["openingAdmission"] = admission
    else:
        target = deepcopy(model["assignments"])
        audit = {"solverStatus": "no_authorized_work", "action": None, "pathSearch": {},
                 "proposedActions": [], "prefixRisk": [], "globallyOptimal": False}
    after_solver = time.perf_counter_ns()
    elapsed = after_solver - started - excluded if run_rule else 0
    if experience is not None and "ruleDelivery" in experience:
        from knowledge.rule_experience import record_consumption
        work_profile.call(metered, "experience.rule-audit", record_consumption, experience, components.rules, audit)
    choices = {}
    rejected = []
    for sid in writable:
        row = state["services"][sid]
        reason = ("reported_inactive" if diagnosis["services"][sid]["status"] == "reported_inactive"
                  else "no_feasible_b03_candidate")
        if source_stop:
            reason = "destination_offline_source_stop"
        choices[sid] = _choice(row["service"], target[sid], state["links"],
                               revision=row["revision"], reason=reason)
        # 同时守住分组契约的严格阈值边界和 B03 求解器的浮点容差（EPS）。
        if target[sid] is not None and not choices[sid]["accepted"] and target[sid] != model["assignments"][sid]:
            rejected.append(sid)
            target[sid] = None
    if rejected:
        check = validate_proposal(model, config, b["authority"], target)
        if not check["valid"]:
            raise ValueError("Packet QoS guard left an invalid B03 proposal")
        audit.update(check, strictPacketQosRejected=rejected, targetHash=digest(target))
    if "rulePatch" in audit:
        from rule_patch import check_final
        check_final(audit["rulePatch"]["input"], target)
    logical_scope = candidate_scope(b, b, target)
    scope, release_ids, install_ids, projected = _device_plan(b, state, target, ledger, audit)
    if set(scope["changedServiceIds"]) - set(writable):
        raise ValueError("Changed service outside work-order authority")
    ledger = dict(ledger, proposed_wire_bps=projected)
    if knowledge is not None:
        from tech_knowledge import opening_outcome
        knowledge["disposition"] = work_profile.call(metered,"opening.outcome",opening_outcome,knowledge, audit["openingAdmission"], choices, install_ids)
        component_meta["knowledge_io"] = knowledge
    snapshot_hash = b["identity"]["sourceSnapshotHash"]
    decision = elapsed + selection["selectionWallNs"]
    if contexts:
        component_meta["knowledge_contexts"] = contexts
        # RC 知识查询先于求解器耗时统计；下方外部规则计时已自动包含查询开销。
        if rules is None:
            decision += sum(rec["wallNs"] for port,rec in contexts.items() if port != "om")
    if rules is not None:
        finished = time.perf_counter_ns()
        charged = finished - rc_start - timing.get("sampleCopyWallNs", 0)
        timing["postProposalWallNs"] = finished - after_solver
        timing["chargedComponentWallNs"] = charged - decision
        if timing["chargedComponentWallNs"] < 0:
            raise ValueError("Component and native decision clocks disagree")
        decision = charged
    elif lifecycle or source_stop:
        decision = time.perf_counter_ns() - rc_start
    if om_advice is not None:
        # OM 端口查询在 RC 启动决策计时前执行完毕。
        decision += om_advice["wallNs"]
        if rules is not None:
            timing["chargedComponentWallNs"] += om_advice["wallNs"]
    if experience is not None:
        # 外部规则的整段 RC 时钟已经包含 RC 查询与调用核查。OM 提取发生在该段之前。
        om_ns = om_experience["wallNs"]
        if rules is None:
            decision += om_ns + experience["queryWallNs"] + experience["consumerAuditWallNs"]
        else:
            decision += om_ns
            timing["chargedComponentWallNs"] += om_ns
    if lifecycle:
        component_meta["lifecycle_wall_ns"] = decision
    if run_rule:
        chooser.opening_checked = True
        if rules is not None and not rejected:
            rules.context = rule_context
    if metered is not None:
        component_meta["_rawWorkProfile"]={"points":{"legalChoice":legal_at,"consumerChecked":audited_at},"calls":metered}
    return {"work_id": work_id, "snapshot_id": snapshot_hash, "policy_hash": policy_hash,
            "decisions": choices, "authorized": list(writable), "solver_wall_ns": elapsed,
            "decision_wall_ns": decision, "tool_choice": selection,
            "release_ids": release_ids, "install_ids": install_ids, "refresh_ids": diagnosis["refresh_ids"],
            "scope": scope, "solver_scope": logical_scope,
            "target": target, "wire_ledger": ledger, "solver_audit": audit,
            "real_solver_calls": int(run_rule), **component_meta}



def _same_config(left, right):
    return isinstance(left, dict) and isinstance(right, dict) and _signature(left) == _signature(right)


def _installed_path(choice, node, result):
    if result.get("retired") is not False:
        return False
    path = choice["node_path"]
    if node == path[-1]:
        return all(k in result and result[k] is None for k in ("prepared", "installed", "forwarding"))
    i = path.index(node)
    hop = {"next_node_id": path[i + 1], "link_id": choice["link_path"][i]}
    p = result.get("prepared")
    return (result.get("forwarding") == hop and isinstance(p, dict) and p == result.get("installed")
            and all(p.get(k) == v for k, v in hop.items()) and p.get("reserved_bps") == choice["reserved_bps"])


def _check_local_rule(phase, choice, epoch, node, result):
    keys = {"source", "prepared", "installed", "forwarding", "retired"}
    if not isinstance(result, dict) or not keys <= result.keys():
        return False
    path, src = choice["node_path"], result["source"]
    if (node == path[0]) != isinstance(src, dict):
        return False
    if phase == "release":
        return (result["retired"] is True
                and all(result[k] is None for k in ("prepared", "installed", "forwarding"))
                and (src is None or (src.get("enabled") is False and src.get("rate_bps") == 0)))
    if src is not None:
        if not (src.get("enabled") is True and src.get("active") is True
                and src.get("registered") is True and src.get("demand_active") is True
                and src.get("epoch") == epoch == src.get("active_epoch")
                and src.get("rate_bps") == choice["reserved_bps"]
                and src.get("demand_revision") == choice["demand_revision"]):
            return False
    return _installed_path(choice, node, result)


def _configuration_evidence(choice, epoch, samples, demand, probes, floors, now, ttl):
    """将每条已安装路径的每一跳绑定到已送达的设备查询及其时间/版本证据。"""
    path = choice["node_path"]
    demand_fresh = demand is not None and demand["fresh"]
    active_epoch = bool(demand_fresh and demand["registered"] and demand["active"]
                        and demand["revision"] == choice["demand_revision"])
    revoked_epoch = bool(demand_fresh and demand["revision"] > choice["demand_revision"])
    mode = "active_original_permit" if active_epoch else "revoked_permit_old_rules" if revoked_epoch else "unknown"
    details = {}
    for nid in path:
        rec, probe = samples.get(nid), probes.get(nid)
        node = {"status": "missing_readback", "delivered_version_floor": floors.get(nid),
                "probe": {k: probe[k] for k in ("version", "sampled_at_ns", "received_at_ns", "seq")} if probe else None}
        details[nid] = node
        if rec is None:
            continue
        sampled, arrived, rev = rec["observed_at_ns"], rec["arrived_at_ns"], rec.get("version")
        node.update(readback={k: rec.get(k) for k in ("query_id", "phase", "observed_at_ns",
                                                       "arrived_at_ns", "version")})
        issued = rec.get("issued_at_ns")
        if (rec.get("service_id") != choice["service_id"] or rec.get("epoch") != epoch
                or rec.get("node_id") != nid or rec.get("network_source") != nid
                or not rec.get("work_id") or not rec.get("query_id") or type(rev) is not int
                or type(issued) is not int or not 0 <= issued <= sampled <= arrived <= now
                or rec.get("phase") not in ("install", "config_refresh") or rec.get("matched") is False):
            node["status"] = "readback_mismatch"
            continue
        state = rec.get("result")
        src = state.get("source") if isinstance(state, dict) else None
        if not isinstance(state, dict) or not _installed_path(choice, nid, state):
            node["status"] = "readback_mismatch"
            continue
        if nid == path[0]:
            if active_epoch:
                matches = _check_local_rule("install", choice, epoch, nid, state)
            elif revoked_epoch:
                # 需求变更回调会撤销源端许可但不递增节点版本号，
                # 因此必须取得对应需求修订的新源端读回样本。
                matches = (rec["phase"] == "config_refresh" and isinstance(src, dict)
                           and src.get("enabled") is False and src.get("rate_bps") == 0
                           and src.get("active_epoch") == epoch == src.get("epoch")
                           and src.get("demand_revision") == demand["revision"]
                           and src.get("registered") is demand["registered"]
                           and src.get("demand_active") is demand["active"])
            else:
                matches = False
            if not matches:
                node["status"] = "demand_revision_or_source_unverified"
                continue
        elif src is not None:
            node["status"] = "readback_mismatch"
            continue
        # 一旦收到更新的节点版本号，该设备此前的读回样本即便尚未超时也立即失效。
        if (floors.get(nid, rev) > rev or (probe and
                (probe["version"] > rev or (probe["sampled_at_ns"] >= sampled and probe["version"] != rev)))):
            node["status"] = "node_version_changed"
        elif now - sampled <= ttl:
            node["status"] = "fresh_readback"
        elif probe and probe["version"] == rev and probe["sampled_at_ns"] >= sampled:
            node["status"] = "version_continuity"
        else:
            node["status"] = "stale_readback"
    states = {item["status"] for item in details.values()}
    verified = bool(path) and states <= {"fresh_readback", "version_continuity"} and (active_epoch or revoked_epoch)
    if verified:
        status = "version_continuity" if "version_continuity" in states else "fresh_readback"
    elif states & {"node_version_changed", "readback_mismatch"}:
        status = "mismatch"
    elif "stale_readback" in states:
        status = "stale"
    else:
        status = "unknown"
    return {"status": status, "verified": bool(verified), "source_mode": mode, "nodes": details,
            "demand_revision": demand["revision"] if demand_fresh else None}


def _delivered_receipts(receipts, now_ns):
    delivered = {}
    for sid, phases in (receipts or {}).items():
        for phase, batch in phases.items():
            nodes = {}
            for nid, row in batch.get("nodes", {}).items():
                arrived, sampled = row.get("arrived_at_ns"), row.get("observed_at_ns")
                if type(arrived) is int and type(sampled) is int and 0 <= sampled <= arrived <= now_ns:
                    nodes[nid] = deepcopy(row)
            if nodes:
                delivered.setdefault(sid, {})[phase] = {"epoch": batch["epoch"],
                                                        "decision": _signature(batch["decision"]),
                                                        "nodes": nodes}
    return delivered


def _verify_order(work_id, saved, state, receipts, expected, operations):
    now = state["now_ns"]
    if now < saved["time_ns"]:
        raise ValueError("Verification precedes the work order")
    changed = sorted(set(saved["release_ids"]) | set(saved["install_ids"]))
    matched, missing, mismatched, rows = [], [], [], {}
    seen_queries = set()
    for sid in changed:
        d, ack = saved["decisions"][sid], state["confirmed"].get(sid)
        absent, wrong = [], []
        if expected is not None and not _same_config(expected.get(sid), d):
            wrong.append("expected_decision_differs_from_original_rc_artifact")
        if sid in saved["install_ids"]:
            if ack is None:
                absent.append("controller_activation_ack")
            elif not _same_config(ack["decision"], d):
                wrong.append("controller_confirmed_different_config")
        elif ack is not None:
            wrong.append("controller_still_confirms_released_config")
        phase_summaries = {}
        for phase in ("release", "install"):
            if sid not in saved[phase + "_ids"]:
                continue
            report = receipts.get(sid, {}).get(phase)
            choice = saved["old"][sid]["decision"] if phase == "release" else d
            expected_epoch = (saved["old"][sid]["epoch"] if phase == "release"
                              else None if ack is None else ack["epoch"])
            if not isinstance(report, dict):
                absent.append(phase + "_device_queries")
                continue
            epoch = report.get("epoch")
            if (type(epoch) is not int or epoch != expected_epoch
                    or not _same_config(report.get("decision"), choice)
                    or (phase == "install" and sid in saved["old"] and epoch <= saved["old"][sid]["epoch"])):
                wrong.append(phase + "_decision_or_epoch")
            queried = report.get("nodes", {})
            if not isinstance(queried, dict):
                wrong.append(phase + "_invalid_nodes")
                continue
            if set(queried) - set(choice["node_path"]):
                wrong.append(phase + "_off_path_query")
            node_rows = {}
            for nid in choice["node_path"]:
                rec = queried.get(nid)
                label = phase + "/" + nid
                if not isinstance(rec, dict):
                    absent.append(label)
                    continue
                query_id = rec.get("query_id")
                times = [rec.get(k) for k in ("issued_at_ns", "observed_at_ns", "arrived_at_ns")]
                valid = (rec.get("work_id") == work_id and rec.get("phase") == phase
                         and rec.get("service_id") == sid and rec.get("epoch") == epoch
                         and rec.get("node_id") == nid == rec.get("network_source")
                         and type(rec.get("version")) is int and rec["version"] >= 0
                         and isinstance(query_id, str) and bool(query_id) and query_id not in seen_queries
                         and all(type(t) is int for t in times)
                         and saved["time_ns"] <= times[0] <= times[1] <= times[2] <= now
                         and (phase == "release" or now - times[1] <= state["link_ttl_ns"])
                         and _check_local_rule(phase, choice, epoch, nid, rec.get("result")))
                if not valid:
                    wrong.append(label)
                if isinstance(query_id, str):
                    seen_queries.add(query_id)
                node_rows[nid] = {"query_id": query_id, "observed_at_ns": times[1],
                                  "arrived_at_ns": times[2], "matched": valid}
            phase_summaries[phase] = {"epoch": epoch, "nodes": node_rows}
            if operations is not None and phase not in operations.get("completed", {}).get(sid, []):
                absent.append(phase + "_device_completion")
        failure = (operations or {}).get("failures", {}).get(sid)
        if failure:
            wrong.append("device_operation_failed")
        current = state["services"].get(sid)
        latest = "unknown"
        if current and current["fresh"]:
            if not (current["active"] and current["registered"]):
                latest = "reported_inactive"
            elif ack is None:
                latest = "active_unassigned"
            elif not all(state["links"][lid]["usable"] for lid in ack["decision"]["link_path"]):
                latest = "path_unavailable_or_unobserved"
            else:
                _, violations = formula.packet_quality(SimpleNamespace(**current["service"]), ack["decision"]["link_path"],
                                         state["links"], qos_profile="official")
                latest = "fresh_path_qos_violations" if violations else "fresh_path_configured_qos_passed"
        if absent:
            missing.append(sid)
        if wrong:
            mismatched.append(sid)
        if not wrong and not absent:
            matched.append(sid)
        rows[sid] = {"matched": not (wrong or absent), "missing": absent, "mismatched": wrong,
                     "phases": phase_summaries, "operation_failure": failure, "demand_and_path": latest}
    unexpected = sorted((set(receipts) | set((operations or {}).get("completed", {}))) - set(changed))
    return {"work_id": work_id, "source_snapshot_id": saved["snapshot_id"], "snapshot_id": digest(state),
            "unexpected_services": unexpected, "device_receipts_sha256": digest(receipts),
            "configuration_matches": (len(matched) == len(changed) and not unexpected) if changed or unexpected else None,
            "matched": matched, "unconfirmed": sorted(set(changed) - set(matched)),
            "missing": missing, "mismatched": mismatched, "details": rows,
            "evidence_source": "delivered_device_query_replies_and_controller_confirmed",
            "business_delivery_measured": False, "read_only": True}


class _PacketAgents:
    """角色服务端点仅可见深拷贝 JSON 与不可变策略配置，OM 和 RC 均不直接持有设备写通道。"""

    def __init__(self, allowed, protected, headroom, chooser, network_foundation=None):
        self.chooser = chooser
        import host_clock
        from host_dispatch import enabled as dispatch_enabled
        simulator = getattr(getattr(chooser, "components", None), "simulator", {})
        self.host_ready = host_clock.enabled(simulator)
        self.host_dispatch = dispatch_enabled(simulator)
        self.profile = work_profile.enabled(simulator)
        self.network_facts = None
        if network_foundation is not None:
            from knowledge.agent_facts import AgentNetworkFacts
            self.network_facts = AgentNetworkFacts(network_foundation)
            if chooser.identity.get("networkFoundationHook"):
                chooser.actor.set_network_foundation(self.network_facts.export())
        elif chooser.identity.get("networkFoundationHook") and getattr(chooser, "actor", None) is not None:
            raise ValueError("This model requires a startup network foundation; select --foundation, --network or --scenario")
        self.allowed = None if allowed is None else frozenset(allowed)
        self.protected = frozenset(protected)
        self.headroom = headroom
        self.policy_hash = digest({"policy": "b03.packet.reported-failure-and-admission.v1",
                                   "allowed": "all_arrived_registered" if self.allowed is None else sorted(self.allowed),
                                   "protected": sorted(self.protected),
                                   "config_evidence": "per_node_query_ttl_or_unchanged_fresh_version.v1",
                                   "headroom": headroom, "method": chooser.identity, "config": CONFIG,
                                   **({"hostPlanClock": host_clock.SCHEMA} if self.host_ready else {}),
                                   **({"dispatchClock": simulator["dispatchClock"]} if self.host_dispatch else {})})
        self.exchange = None
        self.orders = {}

    def scopes(self, state):
        protected = self.protected | set(state.get("controller_deferred_writes", ()))
        if self.allowed is not None:
            return self.allowed, protected
        known = set(state["services"]) | set(state["confirmed"])
        eligible = {sid for sid, row in state["services"].items() if row["registered"]} | set(state["confirmed"])
        return eligible, protected & known

    def handle(self, request):
        entered = time.perf_counter_ns() if self.host_ready else 0
        role_calls=[] if self.profile else None
        kind, wid, p = request["kind"], request["work_id"], request["payload"]
        state = p["state"]
        if p.get("policy_hash") != self.policy_hash or digest(state) != request["snapshot_id"]:
            raise ValueError("Work-order policy or source snapshot binding failed")
        if kind == "verify":
            saved = self.orders[wid]
            if request["parent_message_id"] != saved["observe_message_id"]:
                raise ValueError("Verification not correlated to original order")
            result = _verify_order(wid, saved, state, p["device_receipts"], p["expected"], p["operations"])
            if self.host_dispatch:
                result["_om_verify_compute_ns"] = time.perf_counter_ns()-entered
            return result
        allowed, protected = self.scopes(state)
        model, ledger = _model(state, self.headroom, allowed - protected, verified_snapshot_id=request["snapshot_id"])
        config = _configuration(protected, model)
        diagnosis = _diagnose(state, model, ledger, config, allowed, protected, self.network_facts)
        diagnosis["authority_mode"] = "all_arrived_registered" if self.allowed is None else "explicit_whitelist"
        if kind == "control_request":
            received = p.get("om_advisory")
            work_profile.call(role_calls,"technical.rc-check-om",check_om_advice,getattr(self.chooser, "components", None), wid, request["snapshot_id"],
                            state, diagnosis, received)
            expected = diagnosis if received is None else dict(diagnosis, knowledgeContext=received["output"])
            if expected != p["diagnosis"] or not request["parent_message_id"]:
                raise ValueError("RC cannot reproduce OM authority on this snapshot")
            # RC 规划器与选择器直接接收 OM 发出并经复核的诊断结论及配套知识。
            result = _resource(wid, state, model, ledger, config, p["diagnosis"], self.policy_hash,
                               self.chooser, received, p.get("om_experience"), verified_snapshot_id=request["snapshot_id"])
            if "reassessment_after_release" in p:
                result["reassessment_after_release"] = p["reassessment_after_release"]
            if self.host_ready:
                returned=time.perf_counter_ns()
                result["_rc_handler_ns"] = returned - entered
                if self.profile:
                    raw=result["_rawWorkProfile"]
                    raw["calls"]=role_calls+raw["calls"]
                    raw["points"].update(rcEnter=entered,rcReturn=returned)
            return result
        if kind != "observe":
            raise ValueError("Unknown packet role operation")
        data = {"state": state, "policy_hash": self.policy_hash, "diagnosis": diagnosis}
        advisory = work_profile.call(role_calls,"technical.om",lookup,getattr(self.chooser, "components", None), "om", wid, request["snapshot_id"],
                          state["now_ns"], diagnosis=diagnosis, state=state)
        if advisory is not None:
            diagnosis = dict(diagnosis, knowledgeContext=advisory["output"])
            data.update(diagnosis=diagnosis, om_advisory=advisory)
        port = experience_flow.port_for(getattr(self.chooser,"components",None))
        om_experience = None
        if port is not None and experience_flow.decision_due(diagnosis):
            om_experience = work_profile.call(role_calls,"experience.observe",experience_flow.observe,port,wid,request["snapshot_id"],state,diagnosis)
            data["om_experience"] = om_experience
        if "reassessment_after_release" in p:
            data["reassessment_after_release"] = p["reassessment_after_release"]
        child_start = time.perf_counter_ns() if self.host_ready else 0
        res, receipt = self.exchange("control_request", wid, request["snapshot_id"], data,
                                     parent_message_id=request["message_id"])
        child_end = time.perf_counter_ns() if self.host_ready else 0
        if res.get("experience_work_order",{}).get("observation") != om_experience:
            raise ValueError("OM 拒绝与原始已送达特征不同的 RC 回执")
        target = res.pop("target")
        bound = _bound(wid, state, config, diagnosis, model, self.policy_hash, verified_snapshot_id=request["snapshot_id"])
        scope, releases, installs, projected = _device_plan(bound, state, target, ledger, res["solver_audit"])
        if "rulePatch" in res["solver_audit"] and (releases != res["release_ids"] or installs != res["install_ids"]
                or projected != res["wire_ledger"]["proposed_wire_bps"]):
            raise ValueError("OM rejected release, install or wire accounting beyond the rule patch")
        lifecycle = diagnosis.get("lifecycle_release")
        stop = diagnosis.get("source_stop")
        if res.get("source_stop") != stop or (stop and (
                releases != [stop["service_id"]] or res["release_ids"] != releases
                or res["install_ids"] or res["refresh_ids"])):
            raise ValueError("OM rejected source stop outside the reported outage or epoch")
        if (res.get("lifecycle_release") != lifecycle
                or (lifecycle and (res["release_ids"] != lifecycle["release_ids"] or res["install_ids"]))
                or res.get("reassessment_after_release") != p.get("reassessment_after_release")):
            raise ValueError("OM rejected lifecycle scope or release evidence binding")
        if (res["scope"] != scope or res["solver_scope"] != candidate_scope(bound, bound, target) or res["authorized"] != diagnosis["authority"]["executableServiceIds"]
                or res["refresh_ids"] != diagnosis["refresh_ids"]
                or set(res["refresh_ids"]) & set(res["authorized"])
                or set(res["release_ids"]) | set(res["install_ids"]) != set(scope["changedServiceIds"])
                or res["work_id"] != wid or res["snapshot_id"] != request["snapshot_id"]
                or res["policy_hash"] != self.policy_hash):
            raise ValueError("OM rejected unbound RC result or action scope")
        for sid in res["install_ids"]:
            row = state["services"][sid]
            choice = _choice(row["service"], target[sid], state["links"], revision=row["revision"])
            if not choice["accepted"] or not _same_config(res["decisions"][sid], choice):
                raise ValueError("RC install differs from its B03 candidate or original demand")
        changed = scope["changedServiceIds"]
        self.orders[wid] = {"snapshot_id": request["snapshot_id"], "time_ns": state["now_ns"],
                            "observe_message_id": request["message_id"], "release_ids": res["release_ids"],
                            "install_ids": res["install_ids"], "decisions": {sid: res["decisions"][sid] for sid in changed},
                            "old": {sid: state["confirmed"][sid] for sid in res["release_ids"]}}
        result = dict(res, diagnosis=diagnosis, resource_a2a=receipt)
        if self.profile:
            raw=result["_rawWorkProfile"]
            raw["calls"]=role_calls+raw["calls"]
            raw["points"].update(omEnter=entered,omDispatch=child_start,omReply=child_end)
        if self.host_ready:
            result["_clock_roles"] = {"omBeforeRcNs": child_start - entered,
                                      "innerExchangeNs": child_end - child_start,
                                      "rcHandlerNs": result.pop("_rc_handler_ns"),
                                      "omAfterRcNs": time.perf_counter_ns() - child_end}
        return result


class PacketRoles:
    """面向主控循环的工单规划与签收端口，输入全部取自已送达缓存副本。"""

    def __init__(self, allowed_ids, log, *, control_headroom_fraction=formula.DEFAULT_HEADROOM, protected_ids=(),
                 urls=None, run_id=None, chooser=None, network_foundation=None):
        from frozen_policy import DecisionPolicy
        options = _packet_options(formula.PAYLOAD_BYTES, formula.EPOCH_BYTES, control_headroom_fraction)
        self._agents = _PacketAgents(allowed_ids, protected_ids, options["control_headroom_fraction"],
                                     chooser or DecisionPolicy("I"), network_foundation)
        self.host_ready = self._agents.host_ready
        self.profile = self._agents.profile
        self.host_dispatch = self._agents.host_dispatch
        self._log = log
        self._run = run_id or uuid.uuid4().hex
        self._seq = 0
        self._messages = {}
        self._urls = urls
        self._transport = None
        self._closed = False

    def release_authority(self, now_ns, links_snapshot, demands_snapshot, confirmed, retained_wire_bps, sid):
        """在真正下发释放指令前，对照最新已送达观测再次复核 OM 的停源/释放授权。"""
        state = _state(now_ns, links_snapshot, demands_snapshot, confirmed, retained_wire_bps)
        allowed, protected = self._agents.scopes(state)
        model, ledger = _model(state, self._agents.headroom, allowed - protected)
        config = _configuration(protected, model)
        diagnosis = _diagnose(state, model, ledger, config, allowed, protected)
        row = diagnosis["services"].get(sid, {})
        return {"authorized": sid in state["confirmed"] and row.get("authorized") is True,
                "source_stop": diagnosis.get("source_stop"),
                "status": row.get("status", "demand_missing"), "requires_refresh": row.get("requires_refresh", False),
                "refresh_required": row.get("requires_refresh", False), "snapshot_id": digest(state)}

    def planning_key(self):
        """生成当前运行不可变白名单、决策方法与搜索预算的稳定规划指纹。"""
        return self._agents.policy_hash

    def _exchange(self, kind, wid, state, payload, parent=None, *, snapshot_digest=None):
        if self._closed:
            raise RuntimeError("PacketRoles is closed")
        if self._transport is None:
            self._transport = PacketA2A(self._agents.handle, self._urls)
            self._agents.exchange = self._transport.exchange
        return self._transport.exchange(kind, wid, snapshot_digest or digest(state),
                                        dict(payload, state=state, policy_hash=self._agents.policy_hash),
                                        parent_message_id=parent)

    def plan(self, now_ns, links_snapshot, demands_snapshot, confirmed, retained_wire_bps, *,
             reassessment_after_release=None, snapshot_copy_ns=0, device_finalizes=False, cache_ready_ns=None):
        start = time.perf_counter_ns() if self.host_ready else 0
        state = _state(now_ns, links_snapshot, demands_snapshot, confirmed, retained_wire_bps)
        if links_snapshot.get("controller_pending_cleanups"):
            components = getattr(self._agents.chooser, "components", None)
            if components and components.knowledge.get("bindings", {}).get("om", {}).get("from") == "diagnosis":
                state["controller_pending_cleanups"] = list(links_snapshot["controller_pending_cleanups"])
        self._seq += 1
        wid = f"{self._run}-W{self._seq:06d}"
        payload = {} if reassessment_after_release is None else {"reassessment_after_release": reassessment_after_release}
        if self.host_ready:
            snap = digest(state)
            wire_start = time.perf_counter_ns()
            plan, om = self._exchange("observe", wid, state, payload, snapshot_digest=snap)
            wire_end = time.perf_counter_ns()
        else:
            plan, om = self._exchange("observe", wid, state, payload)
        rc = plan.pop("resource_a2a")
        allowed, protected = self._agents.scopes(state)
        if (plan["work_id"] != wid or plan["snapshot_id"] != digest(state)
                or plan["policy_hash"] != self._agents.policy_hash
                or not set(plan["authorized"]) <= allowed - protected):
            raise ValueError("Controller rejected work-order binding or executable scope")
        self._messages[wid] = om["message_id"]
        if self.host_ready:
            import host_clock
            parts = plan.pop("_clock_roles")
            parts.update(snapshotCopyNs=snapshot_copy_ns, controllerPrepareNs=wire_start-start,
                         outerExchangeNs=wire_end-wire_start, controllerAcceptNs=time.perf_counter_ns()-wire_end,
                         deviceGuardNs=0, sampleCopyNs=plan.get("component_timing", {}).get("sampleCopyWallNs", 0))
            plan["host_clock"] = {"schema": host_clock.SCHEMA, "workId": wid, "snapshotId": plan["snapshot_id"],
                                  "parts": parts, "legacyRoleSubtotalNs": plan["decision_wall_ns"]}
            host_clock.finish(plan, 0)
            if self.profile:
                if cache_ready_ns is None:
                    raise ValueError("原生时间线需要控制器实际缓存就绪时间")
                raw=plan.pop("_rawWorkProfile")
                raw["points"].update(cacheReady=cache_ready_ns,copyDone=start,controllerDispatch=wire_start,controllerReply=wire_end)
                plan["work_profile"]=work_profile.seal(wid,snap,raw["points"],raw["calls"],cache_ready_ns)
        if self._seq == 1:
            self._log({"event": "b03_runtime", "time_ns": now_ns, "implementations": _implementations(),
                       "role_schema": "b03.packet.role.v1", "policy_hash": self.planning_key(),
                       "lifecycle_policy": "controller-confirmed-expiry.v1",
                       "configuration_evidence": "per_node_query_ttl_or_unchanged_fresh_version",
                       "protocol": om["protocol"], "binding": om["binding"], "sdk_version": om["sdk_version"],
                       "task_store": "separate_in_memory_per_role", "process_restart_recovery": False})
        # 对于无需变更且未归档完整快照的空转工单，保留单标量摘要即可。
        from competition_metrics import latest_input_arrival
        self._log({"event": "b03_plan_evidence_clock", "time_ns": now_ns, "work_id": wid,
                   "snapshot_id": plan["snapshot_id"], "fresh_arrival_ns": latest_input_arrival(state)})
        if (self._agents.network_facts is not None or reassessment_after_release is not None
                or plan.get("knowledge_io") or plan.get("knowledge_contexts") or plan.get("experience_work_order")
                or plan.get("solver_audit",{}).get("rulePatch")
                or plan["release_ids"] or plan["install_ids"] or plan["refresh_ids"]):
            self._log({"event": "b03_observation_evidence", "purpose": "plan", "time_ns": now_ns,
                       "work_id": wid, "snapshot_id": plan["snapshot_id"], "state": state})
        self._log({"event": "b03_om_diagnosis", "time_ns": now_ns, "work_id": wid,
                   "snapshot_id": plan["snapshot_id"], **plan["diagnosis"]})
        for receipt in (rc, om):
            self._log({"event": "b03_a2a", "time_ns": now_ns, **receipt})
        if not (self.host_ready and device_finalizes):
            self.record_plan(now_ns, plan)
        return plan

    def record_plan(self, now_ns, plan):
        self._log({"event": "b03_rc_plan", "time_ns": now_ns, **{k: v for k, v in plan.items() if k != "diagnosis"}})

    def verify(self, work_id, now_ns, links_snapshot, demands_snapshot, confirmed, *,
               device_receipts=None, expected=None, operations=None, retained_wire_bps=None):
        verify_start = time.perf_counter_ns() if self.host_dispatch else 0
        state = _state(now_ns, links_snapshot, demands_snapshot, confirmed, retained_wire_bps)
        payload = {"device_receipts": _delivered_receipts(device_receipts, now_ns),
                   "expected": deepcopy(expected), "operations": deepcopy(operations)}
        pre = time.perf_counter_ns() if self.host_dispatch else 0
        result, om = self._exchange("verify", work_id, state, payload, self._messages[work_id])
        if self.host_dispatch:
            end = time.perf_counter_ns()
            service = result.pop("_om_verify_compute_ns")
            if not 0 <= service <= om["wall_ns"] <= end-pre:
                raise ValueError("OM 终签角色处理与同步往返时钟不符")
            result["hostVerifyClock"] = {"evidenceAtNs":now_ns, "durationNs":end-verify_start,
                                         "omComputeNs":service,"callerPrepareNs":pre-verify_start,
                                         "protocolNs":end-pre-service}
        self._log({"event": "b03_observation_evidence", "purpose": "verify", "time_ns": now_ns,
                   "work_id": work_id, "snapshot_id": result["snapshot_id"], "state": state,
                   "device_receipts": payload["device_receipts"], "operations": payload["operations"]})
        self._log({"event": "b03_a2a", "time_ns": now_ns, **om})
        self._log({"event": "b03_om_verify", "time_ns": now_ns, **result})
        return result

    def close(self):
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        self._agents.exchange = None
        self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        self.close()
