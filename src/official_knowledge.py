"""在官方 OM/RC 工单中将已确认的链路质量与节点状态对照冻结技术知识。"""
from functools import lru_cache
import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

from b03.solver import EPS, QOS, path_metrics
from official_journal import digest
from official_snapshot import QOS as LINK_PARAMS
from tech_knowledge import query_library

SOURCE = Path(__file__).resolve().parents[1] / "knowledge" / "technical-v4.json"
EDITION = "1.3.0"
EDITION_SHA = "1decbf34dbbb180a6831be429aed49355a2b70bf730a380f0abece8c4c27b373"
PROFILE = "b03.official.diagnostic-knowledge.v1"


@lru_cache(maxsize=1)
def entries():
    body = SOURCE.read_bytes()
    if hashlib.sha256(body).hexdigest() != EDITION_SHA:
        raise ValueError("诊断知识版指纹不符")
    library = json.loads(body)
    result = {}
    for identifier in ("K051", "K052", "K053"):
        (item,) = query_library(library, EDITION, identifier=identifier)
        result[identifier] = {
            "id": identifier,
            "edition": EDITION,
            "entrySha256": digest(item),
            "sources": item["sources"],
            "applicability": item["applicability"],
        }
    return result


def observation(state, snapshot, permitted, decision_us, max_age_us):
    """只随包提交本单获准名册所涉的图状态、官方响应时钟和未加工的状态枚举。"""
    names = sorted(set(permitted) & snapshot["requests"].keys())
    graph = {}
    for sid in names:
        req = snapshot["requests"][sid]
        route = snapshot["assignments"].get(sid) or {}
        for kind, ids, raw in (
            (
                "node",
                set(route.get("nodes", ())) | {req["srcNodeId"], req["dstNodeId"]},
                state.nodes,
            ),
            ("link", set(route.get("linkIds", ())), state.links),
        ):
            for key in sorted(ids):
                label = kind + ":" + key
                graph[label] = {
                    "sampleUs": state.graph_time.get(label),
                    "status": raw.get(key, {}).get("status"),
                }
    return {
        "profile": PROFILE,
        "asOfUs": decision_us,
        "maxAgeUs": max_age_us,
        "services": names,
        "graph": graph,
    }


def freshness(value, at, age):
    if type(value) is not int or value < 0 or value > at:
        return "missing"
    return "fresh" if at - value <= age else "stale"


def diagnose_knowledge(snap, evidence, query):
    if query.get("profile") != PROFILE:
        raise ValueError("未知官方知识查询契约")
    at, age = query["asOfUs"], query["maxAgeUs"]
    if (
        type(at) is not int
        or at <= 0
        or type(age) is not int
        or not 0 < age <= 3_600_000_000
    ):
        raise ValueError("知识证据时钟或有效期无效")
    identifiers = entries()
    facts = {}
    used = set()
    for sid in query["services"]:
        req = snap["requests"][sid]
        if req.get("category") != "test":
            raise ValueError("知识查询超出本单测试业务")
        path = snap["assignments"].get(sid)
        proof = evidence.get(sid, {})
        hits = []
        status = "quality_within_limits"
        if not path or proof.get("status") != "confirmed_path":
            status = "path_unconfirmed"
        else:
            keys = ["node:" + key for key in path["nodes"]] + [
                "link:" + key for key in path["linkIds"]
            ]
            rows = [query["graph"].get(key, {}) for key in keys]
            path_clock = [
                freshness(proof.get(k), at, age) for k in ("detailTsUs", "pathTsUs")
            ]
            if type(proof.get("receivedUs")) is not int or proof["receivedUs"] > at:
                path_clock.append("missing")
            graph_clock = [freshness(row.get("sampleUs"), at, age) for row in rows]
            node_states = [
                query["graph"].get("node:" + key, {}).get("status")
                for key in path["nodes"]
            ]
            link_states = [
                query["graph"].get("link:" + key, {}).get("status")
                for key in path["linkIds"]
            ]
            offline = []
            for key, value, clock in zip(path["nodes"], node_states, graph_clock):
                if value == "offline" and clock == "fresh":
                    position = (
                        "source"
                        if key == req["srcNodeId"]
                        else "destination"
                        if key == req["dstNodeId"]
                        else "transit"
                    )
                    offline.append({"node": key, "position": position})
            if "missing" in path_clock:
                status = "missing_observation"
            elif "stale" in path_clock:
                status = "stale_observation"
            elif offline:
                status = "observed_node_offline"
                hits.append({"id": "K052", "nodes": offline})
            elif (
                "missing" in graph_clock
                or any(v not in ("online", "offline") for v in node_states)
                or any(v not in ("up", "down") for v in link_states)
            ):
                status = "missing_observation"
            elif "stale" in graph_clock:
                status = "stale_observation"
            elif "down" in link_states:
                status = "observed_link_down"
            else:
                values = path_metrics(snap["links"], path)
                excess = {
                    k: {"observed": values[k], "limit": req["requirement"][k]}
                    for k in QOS
                    if values[k] > req["requirement"][k] + EPS
                }
                if excess:
                    status = "observed_path_quality_excess"
                    hits.append({"id": "K051", "exceeded": excess})
                hits.append(
                    {
                        "id": "K053",
                        "bandwidthBps": req["requirement"]["bandwidthBps"],
                        "capacityBasis": "official_nominal_requirement_bps",
                        "qosBasis": "configured_path",
                        "actualDelivery": "requires_independent_traffic_observation",
                    }
                )
        used.update(hit["id"] for hit in hits)
        facts[sid] = {"status": status, "references": hits}
    return {
        "profile": PROFILE,
        "edition": EDITION,
        "editionSha256": EDITION_SHA,
        "snapshot": snap["stateVersion"],
        "querySha256": digest(query),
        "references": {k: identifiers[k] for k in sorted(used)},
        "byService": facts,
    }


def rc_basis(knowledge):
    return {
        "editionSha256": knowledge["editionSha256"],
        "observationSha256": digest(knowledge),
        "diagnoses": {
            sid: item["status"] for sid, item in knowledge["byService"].items()
        },
        "references": sorted(knowledge["references"]),
        "use": "work_order_rationale",
    }


def index_native_graph(db):
    """仅在封存复核时从真实 HTTP 响应构造索引，避免每单重复扫描整份日志。"""
    result = {}
    for (record,) in db.execute(
        "SELECT record FROM calls WHERE json_extract(record,'$.method')='GET'"
    ):
        row = json.loads(record)
        if row.get("agent") != "b03-om":
            continue
        native = row.get("reply") or {}
        if native.get("code") != 0 or type(native.get("tsUs")) is not int:
            continue
        data = native.get("data") or {}
        resource = urlsplit(row["resource"]).path
        if resource == "/topology":
            objects = (("node", r) for r in data.get("nodes", ()))
        elif resource == "/links":
            objects = (("link", r) for r in data.get("links", ()))
        elif resource.startswith("/links/"):
            objects = (("link", data),)
        elif resource.startswith("/nodes/"):
            objects = (("node", data),)
        else:
            continue
        for kind, item in objects:
            key = item.get(kind + "Id")
            if type(key) is not str or type(row.get("receivedEpochUs")) is not int:
                continue
            lookup = (kind + ":" + key, native["tsUs"], item.get("status"))
            current = result.get(lookup)
            if current is None or row["receivedEpochUs"] < current[0]:
                # 只保留重算需要的内容，拓扑行内的其他字段不进入诊断。
                result[lookup] = (
                    row["receivedEpochUs"],
                    {k: (item.get("params") or {}).get(k) for k in LINK_PARAMS}
                    if kind == "link"
                    else None,
                )
    return result


def check_native(query, snapshot, raw_index, *, tc_cap_bps=None):
    if tc_cap_bps is not None and (type(tc_cap_bps) is not int or tc_cap_bps <= 0):
        raise ValueError("实际 tc 容量上限必须是正整数 bit/s")
    for label, row in query["graph"].items():
        ts, status = row.get("sampleUs"), row.get("status")
        if ts is None and status is None:
            continue
        native = raw_index.get((label, ts, status))
        if native is None or native[0] > query["asOfUs"]:
            raise ValueError("知识诊断缺少在决策前已送达的原始官方记录")
        kind, key = label.split(":", 1)
        state = snapshot["nodes" if kind == "node" else "links"].get(key)
        if state is None or state["_online"] != (
            status == ("online" if kind == "node" else "up")
        ):
            raise ValueError("知识诊断的图状态与工单不同")
        if kind == "link":
            params = dict(native[1])
            if tc_cap_bps is not None:
                capacity = params["bandwidthBps"]
                if type(capacity) is not int or capacity <= 0:
                    raise ValueError("原始链路容量无效")
                params["bandwidthBps"] = min(capacity, tc_cap_bps)
            fields = LINK_PARAMS if tc_cap_bps is not None else QOS
            if any(params[k] != state["params"][k] for k in fields):
                raise ValueError("工单链路质量与原始官方观测及实际 tc 上限不符")
