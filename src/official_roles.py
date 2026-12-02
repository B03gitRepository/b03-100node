"""官方工单沿用双角色 A2A，把已送达快照交给原有规则求解器。"""
import time

from b03.solver import assess, path_errors, usable
from official_journal import digest
from official_snapshot import segment_ids
from strong_tools import default_authority, enumerate_actions, solve_action

CONFIG = {"path_limit": 4, "path_expansion_budget": 2000, "search_budget": 2000,
          "search_service_limit": 12, "max_path_hops": None}


def diagnose(data):
    s = data["snapshot"]
    backend_readonly = {sid for sid, req in s["requests"].items() if req.get("category") != "test"}
    config = dict(CONFIG, protected_service_ids=sorted(set(data["protected"]) | backend_readonly))
    auth = default_authority(s, config)
    auth["executableServiceIds"] = sorted(set(auth["executableServiceIds"]) & set(data["permitted"]))
    measured = assess(s["nodes"], s["links"], s["requests"], s["assignments"], s["observedAtSec"])
    facts = {"health": {sid: "satisfied" if item["satisfied"] else "unsatisfied"
                        for sid, item in measured["services"].items()},
             "occupied": measured["linkLoadsBps"]}
    return {"snapshotId": s["stateVersion"], "config": config, "authority": auth, "evidence": facts,
            "evidenceSha256": digest(data["observationTimes"]), "trigger": data["trigger"]}


class OfficialRoles:
    def __init__(self, policy, gateway=None, *, retained=False):
        self.policy = policy
        self.gateway = gateway
        self.retained = retained
        self.rule_context = {}

    def handle(self, envelope):
        payload = envelope["payload"]
        if envelope["kind"] == "observe":
            return diagnose(payload)
        if envelope["kind"] == "verify":
            return confirmed_write(payload)
        if envelope["kind"] != "control_request":
            raise ValueError("官方工单收到未知的 A2A 消息")
        snapshot, diagnosis = payload["snapshot"], payload["diagnosis"]
        if snapshot["stateVersion"] != diagnosis["snapshotId"] or snapshot["stateVersion"] != envelope["snapshot_id"]:
            raise ValueError("控制请求未绑定本次观测")
        config = diagnosis["config"]
        authority = diagnosis["authority"]
        bound = {"snapshot": snapshot, "config": config, "authority": authority}
        catalog = enumerate_actions(snapshot, authority, config)
        if not authority["executableServiceIds"]:
            return {"selection": {"method": "no_authorized_changes", "modelCalled": False},
                    "catalog": catalog, "target": snapshot["assignments"], "audit": {"valid": True, "changedServiceIds": []}}
        start = time.monotonic_ns()
        selected = self.policy
        selection = {"method": "fixed", "selected": selected, "modelCalled": False}
        if selected == "model":
            if self.gateway is None:
                raise ValueError("模型策略未配置网关")
            try:
                selected, selection = self.gateway.select(snapshot, authority, diagnosis["evidence"], config, catalog)
            except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
                selected = "I"
                selection = {"method": "fallback_after_gateway_error", "selected": selected,
                             "attemptedModel": True, "modelCalled": False, "reason": str(exc)[:180]}
        action = next((a for a in catalog if a["id"] == selected), None)
        if action is None:
            raise ValueError("选择的工具未获得本单授权")
        target, audit = solve_action(action, bound, self.rule_context)
        if not audit["valid"]:
            raise ValueError("规则提案未通过原始权限、容量和 QoS 校验")
        selection["wallNsIncludingSolve"] = time.monotonic_ns() - start
        changed = audit["changedServiceIds"]
        if self.retained and changed and not any(executable_step(snapshot, diagnosis, sid, target[sid])[0] for sid in changed):
            repair = retained_repair(action, snapshot, diagnosis)
            if repair is not None:
                sid, path, trace = repair
                return {"selection": selection, "catalog": catalog,
                        "target": dict(snapshot["assignments"], **{sid: path}),
                        "audit": {"valid": True, "changedServiceIds": [sid], "solverStatus": "held_reservations"},
                        "jointAudit": audit, "jointTarget": target, "retainedRule": trace}
        return {"selection": selection, "catalog": catalog, "target": target, "audit": audit}



def retained_repair(action, snapshot, diagnosis):
    """有些联合解需要单独撤销其他业务。逐一询问同一工具如何在其他占用冻结时实际换路。"""
    if action["id"] == "A":
        return None
    authority = diagnosis["authority"]
    occupied = diagnosis["evidence"]["occupied"]
    config = diagnosis["config"]
    candidates = sorted(authority["executableServiceIds"], key=lambda s: (-snapshot["requests"][s]["priority"], s))
    for sid in candidates:
        old = snapshot["assignments"][sid]
        if old is None:
            continue
        prior_links = set(old["linkIds"])
        links = {}
        for lid, row in snapshot["links"].items():
            cap = row["params"]["bandwidthBps"]
            owned = old["allocatedBps"] if lid in prior_links else 0
            allowance = min(cap, max(0, owned, cap - occupied[lid] + owned))
            links[lid] = dict(row, params=dict(row["params"], bandwidthBps=allowance))
        view = dict(snapshot, links=links, requests={sid: snapshot["requests"][sid]}, assignments={sid: old})
        view["stateVersion"] = digest([snapshot["stateVersion"], "held-reservations.v1", sid, links])
        scoped_config = dict(config, protected_service_ids=[])
        scoped_auth = default_authority(view, scoped_config)
        if sid not in scoped_auth["executableServiceIds"]:
            continue
        bound = {"snapshot": view, "config": scoped_config, "authority": scoped_auth}
        scoped_action = next(a for a in enumerate_actions(view, scoped_auth, scoped_config) if a["id"] == action["id"])
        # 缓存与全网求解分离，以免局部预算串入下一次联合求解。
        target, audit = solve_action(scoped_action, bound, {})
        ok, admission = executable_step(snapshot, diagnosis, sid, target[sid])
        if ok and audit["valid"]:
            return sid, target[sid], {"contract":"b03.official.retained-reservations.v1", "service":sid,
                                     "scopedSnapshot":view, "scope":scoped_auth, "ruleAudit":audit,
                                     "fullSnapshotAdmission":admission}
    return None

def confirmed_write(data):
    acknowledgement = data["ack"]
    path = data["path"]
    expected = [x["id"] for x in data["body"]["segments"]]
    if acknowledgement.get("code") != 0 or acknowledgement.get("data", {}).get("result") != "accepted":
        return {"confirmed": False, "reason": "not_accepted"}
    got = path.get("data") or {}
    if path.get("code") != 0:
        return {"confirmed": False, "reason": "read_pending", "code": path.get("code")}
    matches = (got.get("serviceId") == data["service"] and got.get("pathId") == acknowledgement["data"].get("pathId")
               and segment_ids(got) == tuple(expected) and got.get("source") == "agent"
               and type(path.get("tsUs")) is int and type(acknowledgement.get("tsUs")) is int
               and path["tsUs"] >= acknowledgement["tsUs"])
    return {"confirmed": matches, "reason": "matched_official_readback" if matches else "readback_does_not_match",
            "pathId": got.get("pathId"), "source": got.get("source"), "actual": data.get("actual"),
            "effectiveTsUs": acknowledgement["data"].get("effectiveTsUs"), "firstConfirmedTsUs": path["tsUs"] if matches else None,
            "physicalReleaseTsUs": None}


def executable_step(snapshot, diagnosis, service, target):
    """以官方一次逐跳设路为单位计账，共用链路始终保留该业务原有名义占用。"""
    if target is None:
        return False, {"reason": "official_api_has_no_standalone_release"}
    auth = diagnosis["authority"]
    if service not in auth["executableServiceIds"] or service in auth["protectedServiceIds"]:
        return False, {"reason": "no_current_write_authority"}
    requests, current, links = snapshot["requests"], snapshot["assignments"], snapshot["links"]
    req = requests[service]
    if target == current[service] or target.get("allocatedBps") != req["requirement"]["bandwidthBps"]:
        return False, {"reason": "unchanged_or_demand_mismatch"}
    errors = path_errors(snapshot["nodes"], links, req, target)
    if errors or any(links[lid]["params"]["bandwidthBps"] < target["allocatedBps"] for lid in target["linkIds"]):
        return False, {"reason": "original_five_qos", "errors": errors}
    after = dict(current, **{service: target})
    now = snapshot["observedAtSec"]
    before_qos = assess(snapshot["nodes"], links, requests, current, now)
    after_qos = assess(snapshot["nodes"], links, requests, after, now)
    occupied, projected = before_qos["linkLoadsBps"], after_qos["linkLoadsBps"]
    capacities = {lid: row["params"]["bandwidthBps"] if usable(snapshot["nodes"], row) else 0
                  for lid, row in links.items()}
    prior = set(current[service]["linkIds"]) if current[service] else set()
    added = set(target["linkIds"]) - prior
    if any(projected[lid] > capacities[lid] for lid in added):
        return False, {"reason": "new_link_has_insufficient_residual"}
    if any(projected[lid] > max(occupied[lid], cap) for lid, cap in capacities.items()):
        return False, {"reason": "worsened_capacity_violation"}
    if any(row["satisfied"] and not after_qos["services"][sid]["satisfied"]
           for sid, row in before_qos["services"].items()):
        return False, {"reason": "previously_healthy_service_harmed"}
    common_overload = sorted(lid for lid in prior & set(target["linkIds"]) if projected[lid] > capacities[lid])
    excess_before = sum(max(0, occupied[k] - c) for k, c in capacities.items())
    excess_after = sum(max(0, projected[k] - c) for k, c in capacities.items())
    if common_overload and excess_after >= excess_before:
        return False, {"reason": "no_reduction_of_existing_overload"}
    return True, {"reason": "official_replace_v1", "addedLinks": sorted(added),
                  "retainedOverloadedLinks": common_overload, "nominalExcessBeforeBps": excess_before,
                  "nominalExcessAfterBps": excess_after, "predictedSatisfied": after_qos["services"][service]["satisfied"]}
