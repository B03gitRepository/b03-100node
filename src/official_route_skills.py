"""官方链路上的只读容量诊断 U 和按工单预算找回可行配置的规则 T。"""
from copy import deepcopy
import b03_formulas as formula
from b03.solver import candidate_paths, path_errors, usable
from official_journal import digest
from official_path_search import diagnose as bandwidth_diagnosis, search, threshold_graph

U_VERSION = "b03.official.capacity-u.v1"
T_VERSION = "b03.official.cache-recovery-t.v1"


def residual(snapshot, occupied, sid):
    current = snapshot["assignments"].get(sid)
    owned = set(current["linkIds"]) if current else set()
    charge = current["allocatedBps"] if current else 0
    edges = {}
    for lid, link in snapshot["links"].items():
        if not usable(snapshot["nodes"], link):
            continue
        cap = link["params"]["bandwidthBps"]
        others = occupied[lid] - (charge if lid in owned else 0)
        if others < 0:
            raise ValueError("既有路径占用与全网名义账不一致")
        edges[lid] = (link["srcNodeId"], link["dstNodeId"], max(0, cap - others))
    return edges


def observe_skills(data, diagnosis):
    s = data["snapshot"]
    authorized = diagnosis["authority"]["executableServiceIds"]
    occupied = diagnosis["evidence"]["occupied"]
    certificates = {}
    for sid in authorized:
        request = s["requests"][sid]
        a, b = request["srcNodeId"], request["dstNodeId"]
        if a == b:
            result = {"class": "same_endpoint"}
        elif any(not s["nodes"].get(n, {}).get("_online", False) for n in (a,b)):
            result = {"class": "endpoint_unavailable"}
        else:
            result = bandwidth_diagnosis(residual(s, occupied, sid), request, formula.EPS)
        certificates[sid] = dict(result, demandBps=request["requirement"]["bandwidthBps"])
    confirmed = {}
    for sid in data["permitted"]:
        proof = data["observationTimes"].get(sid, {})
        if (sid in s["requests"] and sid not in diagnosis["authority"]["protectedServiceIds"]
                and diagnosis["evidence"]["health"].get(sid) == "satisfied"
                and proof.get("status") == "confirmed_path" and type(proof.get("pathTsUs")) is int
                and s["assignments"].get(sid)):
            confirmed[sid] = proof["pathTsUs"]
    return {"version": U_VERSION, "instance": data["instanceId"], "state": s["stateVersion"],
            "basis": "retain_all_other_confirmed_loads", "checksQoS": False, "proposesRoute": False,
            "services": certificates, "permittedAtOM": sorted(set(data["permitted"]) & s["requests"].keys()), "verifiedHealthy": confirmed}


def _topology(s):
    return digest([(lid, *sorted((row["srcNodeId"], row["dstNodeId"])))
                   for lid, row in sorted(s["links"].items())])


def _key(s, sid, topology):
    return (topology, digest(s["requests"][sid]))


class OfficialRoutingSkills:
    def __init__(self):
        self.instance = None
        self.cache = {}

    def remember(self, s, diag):
        evidence = diag["capacityU"]
        if evidence["instance"] != self.instance:
            self.cache.clear()
            self.instance = evidence["instance"]
        if not evidence["verifiedHealthy"]:
            return
        topology = _topology(s)
        for sid, when in sorted(evidence["verifiedHealthy"].items()):
            key = _key(s, sid, topology)
            old = self.cache.get(sid)
            primary = s["assignments"][sid]
            if old and old["key"] == key and old["primary"] == primary:
                continue
            edges = residual(s, diag["evidence"]["occupied"], sid)
            links = {lid: dict(link, params=dict(link["params"], bandwidthBps=edges[lid][2]))
                     for lid,link in s["links"].items() if lid in edges}
            config = dict(diag["config"], path_limit=min(4,diag["config"]["path_limit"]),
                          path_expansion_budget=min(128,diag["config"]["path_expansion_budget"]))
            paths, _ = candidate_paths(s["nodes"], links, s["requests"][sid], config)
            self.cache[sid] = {"key": key, "primary": deepcopy(primary), "readTsUs": when,
                               "sourceSnapshot": s["stateVersion"], "paths": [p for p in paths if p != primary]}

    def repair(self, s, diag, admit):
        cfg = diag["config"]
        eligible = sorted(diag["authority"]["executableServiceIds"],
                          key=lambda sid: (-s["requests"][sid]["priority"], sid))
        topology = _topology(s)
        left = cfg["search_budget"]
        params = {lid: link["params"] for lid,link in s["links"].items()}
        records = []
        for sid in eligible[:cfg["search_service_limit"]]:
            req = s["requests"][sid]
            row = {"service": sid, "cache": "cold", "expanded": 0}
            records.append(row)
            if diag["capacityU"]["services"][sid]["class"] != "has_single_bandwidth_path":
                row["status"] = "no_full_demand_single_path"
                continue
            edges = residual(s, diag["evidence"]["occupied"], sid)
            old = self.cache.get(sid)
            if old and old["key"] == _key(s, sid, topology):
                row.update(cache="miss_after_recheck", cacheSource=old["sourceSnapshot"], readTsUs=old["readTsUs"])
                for path in old["paths"]:
                    if (not path_errors(s["nodes"],s["links"],req,path)
                            and all(lid in edges and edges[lid][2] >= req["requirement"]["bandwidthBps"] for lid in path["linkIds"])
                            and admit(s,diag,sid,path)[0]):
                        row["status"] = "valid_cached_alternative"
                        return sid, deepcopy(path), records
            budget = min(128, cfg["path_expansion_budget"], left)
            if budget <= 0:
                row["status"] = "budget_exhausted"
                continue
            graph = threshold_graph(edges, req["requirement"]["bandwidthBps"], formula.EPS)
            path, expanded = search(graph, params, req, mode="multi", width=4, budget=budget,
                                    hops=cfg.get("max_path_hops") or len(s["nodes"])-1,
                                    max_paths=cfg["path_limit"], formula=formula,
                                    accept=lambda p: admit(s, diag, sid, p)[0])
            left -= expanded
            row.update(expanded=expanded, status="new_valid_path" if path else "no_path_within_budget")
            if path:
                return sid, path, records
        return None, None, records


RELIEF_VERSION = "b03.official.retained-overload-relief.v1"


def retained_relief(snapshot, diagnosis, admit):
    """旧路径上的共用边保留本业务原有占用，新边只用实有余量。逐条复核获准业务及全网账。"""
    cfg = diagnosis["config"]
    requests = snapshot["requests"]
    links = snapshot["links"]
    params = {lid: row["params"] for lid, row in links.items()}
    authorized = sorted(diagnosis["authority"]["executableServiceIds"],
                        key=lambda sid: (-requests[sid]["priority"], sid))
    remaining = cfg["search_budget"]
    trace = []
    for sid in authorized[:cfg["search_service_limit"]]:
        budget = min(128, cfg["path_expansion_budget"], remaining)
        if budget <= 0:
            break
        current = snapshot["assignments"].get(sid)
        if not current:
            continue
        owned = set(current["linkIds"])
        demand = requests[sid]["requirement"]["bandwidthBps"]
        available = residual(snapshot, diagnosis["evidence"]["occupied"], sid)
        edges = {lid: (a, b, params[lid]["bandwidthBps"] if lid in owned else free)
                 for lid, (a, b, free) in available.items()}
        graph = threshold_graph(edges, demand, formula.EPS)
        admission = {}

        def improves(path):
            valid, facts = admit(snapshot, diagnosis, sid, path)
            if not valid:
                return False
            if not facts["predictedSatisfied"] and facts["nominalExcessAfterBps"] >= facts["nominalExcessBeforeBps"]:
                return False
            admission.update(facts)
            return True

        path, expanded = search(graph, params, requests[sid], mode="multi", width=4,
                                budget=budget, hops=cfg.get("max_path_hops") or len(snapshot["nodes"])-1,
                                max_paths=cfg["path_limit"], formula=formula, accept=improves)
        remaining -= expanded
        row = {"service": sid, "budget": budget, "expanded": expanded,
               "status": "admissible" if path else "no_path_within_budget"}
        trace.append(row)
        if path:
            row.update(oldPathSha256=digest(current), newPathSha256=digest(path),
                       admission=admission)
            return sid, path, trace
    return None, None, trace


PEAK_VERSION = "b03.official.peak-overload-relief.v1"


def peak_relief(snapshot, diagnosis, admit):
    """新边收取整笔原带宽，仅为原本获准的业务寻找避开其最拥塞边的路径。"""
    from collections import defaultdict
    from official_path_search import least_peak_then_delay

    limits = diagnosis["config"]
    requests = snapshot["requests"]
    links = snapshot["links"]
    occupied = diagnosis["evidence"]["occupied"]
    authority = diagnosis["authority"]
    protected = set(authority["protectedServiceIds"]) | set(authority["frozenHealthyServiceIds"])
    eligible = sorted(set(authority["executableServiceIds"]) - protected,
                      key=lambda sid: (-requests[sid]["priority"], sid))
    remaining = limits["search_budget"]
    trace = []
    for sid in eligible[:limits["search_service_limit"]]:
        allowance = min(128, limits["path_expansion_budget"], remaining)
        if allowance <= 0:
            break
        request = requests[sid]
        current = snapshot["assignments"].get(sid)
        if not current or request["category"] != "test":
            continue
        prior = set(current["linkIds"])
        old_peak = max((occupied[k] - links[k]["params"]["bandwidthBps"] for k in prior), default=0)
        if old_peak <= 0:
            continue
        demand = request["requirement"]["bandwidthBps"]
        graph = defaultdict(list)
        for lid, edge in sorted(links.items()):
            params = edge["params"]
            capacity = params["bandwidthBps"]
            if capacity < demand or not usable(snapshot["nodes"], edge):
                continue
            existing = occupied[lid] - (current["allocatedBps"] if lid in prior else 0)
            if existing < 0:
                raise ValueError("当前业务占用超过已确认容量账")
            excess = max(0, existing + demand - capacity)
            if excess >= old_peak or (excess and lid not in prior):
                continue
            a, b = edge["srcNodeId"], edge["dstNodeId"]
            graph[a].append((b, lid, excess, params["delayMs"]))
            graph[b].append((a, lid, excess, params["delayMs"]))
        candidate, best_peak, expanded, status = least_peak_then_delay(
            graph, request["srcNodeId"], request["dstNodeId"], allowance)
        remaining -= expanded
        row = {"service": sid, "budget": allowance, "expanded": expanded,
               "oldPeakBps": old_peak, "peakLowerBoundBps": best_peak, "status": status}
        trace.append(row)
        if candidate is None:
            continue
        nodes, path_links, delay = candidate
        row["minDelayAtPeakMs"] = delay
        if delay > request["requirement"]["delayMs"] + formula.EPS:
            row["status"] = "min_delay_exceeds_original_qos"
            continue
        path = {"nodes": nodes, "linkIds": path_links, "allocatedBps": demand}
        authorized, evidence = admit(snapshot, diagnosis, sid, path)
        if not authorized:
            row.update(status="rejected_by_original_guard", reason=evidence["reason"])
            continue
        row.update(status="admissible_lower_peak", oldPathSha256=digest(current),
                   newPathSha256=digest(path), admission=evidence)
        return sid, path, trace
    return None, None, trace


RELIEF_RULES = {
    "retained-relief": (RELIEF_VERSION, retained_relief, "retained_overload_relief"),
    "peak-relief": (PEAK_VERSION, peak_relief, "peak_overload_relief"),
}
FIXED_NATIVE_SKILLS = ("T", *RELIEF_RULES)


def fixed_native_result(symbol, snapshot, diagnosis, cache, admit):
    """直接执行该固定技能，保留它本身的搜索轨迹和预算。"""
    if symbol == "T":
        version = T_VERSION
        sid, route, trace = cache.repair(snapshot, diagnosis, admit)
    else:
        version, search_rule, _ = RELIEF_RULES[symbol]
        sid, route, trace = search_rule(snapshot, diagnosis, admit)
    target = dict(snapshot["assignments"])
    changed = []
    if route is not None:
        if sid not in diagnosis["authority"]["executableServiceIds"] or not admit(snapshot, diagnosis, sid, route)[0]:
            raise ValueError("固定技能返回的路径未通过原工单准入")
        target[sid] = route
        changed.append(sid)
    return {"target": target,
            "audit": {"valid": True, "changedServiceIds": changed,
                      "solverStatus": "fixed_native_path" if changed else "fixed_native_hold"},
            "fixedSkill": {"id": symbol, "version": version, "trace": trace}}
