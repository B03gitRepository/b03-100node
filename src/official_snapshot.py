"""从已到达的官方 HTTP 数据构造同一份 OM/RC 快照，维护逐业务的名义容量账。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import math
from time import time_ns
from urllib.parse import quote

from official_capacity import OfficialLinkAccount
from official_journal import digest

QOS = ("bandwidthBps", "delayMs", "jitterMs", "ber", "packetLossRate")
TERMINAL = {"finished", "stopped"}
REQUEST_FIELDS = ("serviceId", "srcNodeId", "dstNodeId", "serviceType", "priority", "requirement")


def success(reply):
    return reply.get("code") == 0 and type(reply.get("tsUs")) is int and isinstance(reply.get("data"), dict)


def reports_healthy(sid, detail):
    """读取官方业务详情中最近一秒的实际达标标志。"""
    data = detail["data"]
    actual = data.get("actual")
    return (data.get("serviceId") == sid and data.get("status") == "running"
            and isinstance(actual, dict) and actual.get("qosMeet") is True)


def checked_rows(client, name, field, id_field, size=50):
    rows = {}
    for page in range(1, 10001):
        reply = client.get(f"/{name}?page={page}&size={size}")
        if not success(reply):
            raise ValueError(f"尚未获得完整的 {name} 名册，官方代码 {reply.get('code')}")
        batch = reply["data"][field]
        if not isinstance(batch, list):
            raise ValueError("名册无有效分页结果")
        for row in batch:
            key = row[id_field]
            if not isinstance(key, str) or not key or key in rows:
                raise ValueError("名册条目重复或缺少标识，无法确认覆盖")
            rows[key] = row
        if len(batch) < size:
            return rows
    raise ValueError("官方名册未能完整翻页")


def walk_path(src, dst, segments, links):
    nodes = [src]
    for lid in segments:
        if lid not in links:
            raise ValueError("业务路径包含当前拓扑未知的链路")
        link = links[lid]
        a, b = link["srcNodeId"], link["dstNodeId"]
        if nodes[-1] not in (a, b):
            raise ValueError("业务路径逐跳校验不连续")
        nodes.append(b if nodes[-1] == a else a)
    if nodes[-1] != dst or len(nodes) != len(set(nodes)):
        raise ValueError("业务路径终点或环路校验未通过")
    return nodes


def segment_ids(data):
    rows = data.get("segments")
    if not isinstance(rows, list) or not rows:
        return ()
    if any(not isinstance(r, dict) or r.get("type") != "link" or not isinstance(r.get("id"), str) for r in rows):
        raise ValueError("未收到完整的逐跳业务路径")
    return tuple(r["id"] for r in rows)


def valid_qos(values):
    if not isinstance(values, dict) or type(values.get("bandwidthBps")) is not int or values["bandwidthBps"] <= 0:
        return False
    return all(type(values.get(k)) in (float, int) and math.isfinite(values[k]) and values[k] >= 0
               for k in QOS[1:]) and max(values["ber"], values["packetLossRate"]) <= 1


class DeliveredState:
    def __init__(self, start, client, tc_ceiling_bps):
        self.instance = start["instanceId"]
        self.t0 = start["t0TsUs"]
        self.client = client
        self.ceiling = tc_ceiling_bps
        if type(self.ceiling) is not int or self.ceiling <= 0:
            raise ValueError("tc 实际带宽上限须为正整数 bit/s")
        self.account = OfficialLinkAccount(self.instance)
        self.nodes = {}
        self.links = {}
        self.roster = {}
        self.details = {}
        self.paths = {}
        self.evidence = {}
        self.incomplete = set()
        self.pending_paths = {}
        self.stamp = self.t0
        self.graph_time = {}

    def _reply(self, reply):
        if success(reply):
            if reply["data"].get("instanceId") not in (None, self.instance) or reply["tsUs"] < self.t0:
                raise ValueError("读回属于其他实例或早于 T0")
            self.stamp = max(self.stamp, reply["tsUs"])
        return reply

    def _link(self, row, stamp):
        if row["srcNodeId"] not in self.nodes or row["dstNodeId"] not in self.nodes or not valid_qos(row.get("params")):
            raise ValueError("链路端点或五项参数不完整")
        lid = row["linkId"]
        self.links[lid] = deepcopy(row)
        self.graph_time["link:" + lid] = stamp

    def initialize(self, *, opening_details=False):
        topology = self._reply(self.client.get("/topology"))
        links = self._reply(self.client.get("/links?page=1&size=500"))
        if not success(topology) or not success(links):
            raise ValueError("官方网络尚未就绪")
        self.nodes = {r["nodeId"]: r for r in topology["data"]["nodes"]}
        for key in self.nodes:
            self.graph_time["node:" + key] = topology["tsUs"]
        link_rows = links["data"]["links"]
        if len(link_rows) >= 500:
            link_rows = list(checked_rows(self.client, "links", "links", "linkId", 500).values())
        if {r["linkId"] for r in link_rows} != {r["linkId"] for r in topology["data"]["links"]}:
            raise ValueError("拓扑与链路参数的对象集合不一致")
        for row in link_rows:
            self._link(row, links["tsUs"])
        self.roster = checked_rows(self.client, "services", "services", "serviceId")
        if opening_details:
            self.refresh_services(self.roster, opening_details=True)
        else:
            self.refresh_services(self.roster)

    def opening_route(self, sid, detail):
        """仅用本实例首次、运行中且逐跳完整的业务详情建立初始名义占用。"""
        if sid in self.details or sid in self.pending_paths or not success(detail):
            return None
        data = detail["data"]
        route = data.get("path")
        if (data.get("serviceId") != sid or data.get("status") != "running"
                or not isinstance(route, dict) or not isinstance(route.get("pathId"), str) or not route["pathId"]
                or route.get("serviceId", sid) != sid or not valid_qos(data.get("requirement"))):
            return None
        try:
            hops = segment_ids(route)
            if not hops:
                return None
            walk_path(data["srcNodeId"], data["dstNodeId"], hops, self.links)
        except (KeyError, ValueError):
            return None
        return route

    def read_service(self, sid, *, opening_details=False):
        prefix = "/services/" + quote(sid, safe="")
        try:
            detail = self.client.get(prefix)
            if opening_details and self.opening_route(sid, detail) is not None:
                return sid, detail, None
            if success(detail) and detail["data"].get("status") in {"running", "pending", "failed"}:
                return sid, detail, self.client.get(prefix + "/path")
            return sid, detail, None
        except ConnectionError:
            return sid, None, None

    def accept_service(self, sid, detail, path, expected=None, *, opening_details=False):
        if detail is None:
            self.incomplete.add(sid)
            return {"state": "transport_unconfirmed", "serviceId": sid}
        self._reply(detail)
        if path is not None:
            self._reply(path)
        pending = self.pending_paths.get(sid)
        if pending and (detail.get("data") or {}).get("status") not in TERMINAL:
            if (not path or not success(path) or pending[0] is None
                    or path["data"].get("source") != "agent"):
                self.incomplete.add(sid)
                return {"state": "pending_own_write", "serviceId": sid}
            expected = pending
        embedded = opening_details and path is None and self.opening_route(sid, detail) is not None
        receipt = self.account.observe(self.instance, sid, detail, path, expected_path=expected, opening_detail=embedded)
        if receipt["state"] in ("confirmed_path", "terminal_status"):
            self.details[sid] = deepcopy(detail["data"])
            self.roster[sid] = {"serviceId": sid, "status": detail["data"]["status"]}
            self.paths[sid] = deepcopy(path["data"]) if path is not None else {}
            self.evidence[sid] = {"detailTsUs": detail["tsUs"], "pathTsUs": path["tsUs"] if path else None,
                                  "receivedUs": time_ns() // 1000, "status": receipt["state"]}
            if embedded:
                self.paths[sid] = deepcopy(detail["data"]["path"])
                self.evidence[sid].update(pathTsUs=detail["tsUs"], pathObservation="service_detail.path")
            self.incomplete.discard(sid)
        elif receipt["state"] != "stale_or_duplicate":
            self.incomplete.add(sid)
        if (getattr(self, "release_revision", None) is not None
                and any(delta < 0 for delta in receipt.get("nominalDeltaBps", {}).values())):
            self.release_revision += 1
        return receipt

    def refresh_services(self, ids, *, opening_details=False):
        from functools import partial
        fetch = partial(self.read_service, opening_details=True) if opening_details else self.read_service
        with ThreadPoolExecutor(max_workers=4) as pool:
            for sid, detail, path in pool.map(fetch, sorted(set(ids))):
                self.accept_service(sid, detail, path, opening_details=opening_details)

    def refresh_events(self, events, *, reuse_reservations=False):
        # 完整事件流会单列业务状态与换路。纯调参影响可行性，既有业务仍占用原链路。
        pure_parameters = bool(events) and all(
            e["type"] == "link_state_changed" and e.get("payload", {}).get("event") == "param_change"
            for e in events)
        reuse = reuse_reservations and pure_parameters and not self.pending_paths and not self.incomplete
        affected, node_ids, link_ids, service_ids = set(), set(), set(), set()
        for e in events:
            payload = e.get("payload", {})
            if e["type"] == "node_state_changed":
                node_ids.add(payload["nodeId"])
            elif e["type"] == "link_state_changed":
                link_ids.add(payload["linkId"])
            elif e["type"] == "service_state_changed":
                service_ids.add(payload["serviceId"])
        for nid in sorted(node_ids):
            reply = self._reply(self.client.get("/nodes/" + quote(nid, safe="")))
            if not success(reply) or reply["data"].get("nodeId") != nid:
                return False, set()
            self.nodes[nid] = reply["data"]
            self.graph_time["node:" + nid] = reply["tsUs"]
        for lid in sorted(link_ids):
            reply = self._reply(self.client.get("/links/" + quote(lid, safe="")))
            if not success(reply) or reply["data"].get("linkId") != lid:
                return False, set()
            old_link = self.links.get(lid, {})
            new_link = reply["data"]
            reuse = reuse and old_link.get("status") == new_link.get("status") == "up" and all(
                old_link.get(key) == new_link.get(key) for key in ("srcNodeId", "dstNodeId"))
            self._link(new_link, reply["tsUs"])
        for sid, old in self.account.reservations.items():
            if set(old.links) & link_ids or any(
                self.links[lid][end] in node_ids for lid in old.links if lid in self.links
                for end in ("srcNodeId", "dstNodeId")
            ):
                affected.add(sid)
        affected |= service_ids
        for sid in service_ids:
            self.roster.setdefault(sid, {"serviceId": sid})
        reads = set() if reuse else affected | self.incomplete | set(self.pending_paths)
        if reads:
            self.refresh_services(reads)
        self.last_refresh = {"basis": "confirmed_reservations" if reuse else "service_readback",
                             "affected": sorted(affected), "refreshed": sorted(reads),
                             "reused": sorted(affected - reads)}
        return True, affected

    def snapshot(self):
        if self.incomplete or self.roster.keys() - self.details.keys():
            raise ValueError("名册中有尚未确认路径或终态的业务")
        capacities = (min(self.ceiling, row["params"]["bandwidthBps"]) for row in self.links.values())
        if self.links and (not self.account.complete_for(self.roster) or any(type(c) is not int or c < 0 for c in capacities)):
            raise ValueError("本实例链路账本尚未结清")
        nodes = {nid: {"_online": x["status"] == "online"} for nid, x in self.nodes.items()}
        links = {}
        for lid, row in self.links.items():
            params = {k: row["params"][k] for k in QOS}
            params["bandwidthBps"] = min(self.ceiling, params["bandwidthBps"])
            links[lid] = {"srcNodeId": row["srcNodeId"], "dstNodeId": row["dstNodeId"],
                          "_online": row["status"] == "up", "params": params}
        requests, assignments = {}, {}
        for sid, row in self.details.items():
            if row["status"] in TERMINAL:
                continue
            if not valid_qos(row.get("requirement")) or type(row.get("priority")) is not int:
                raise ValueError("请求缺少合法的原始带宽、QoS 或优先级")
            requests[sid] = {k: deepcopy(row[k]) for k in ("serviceId", "srcNodeId", "dstNodeId", "serviceType", "priority", "requirement")}
            if row["status"] == "failed":
                requests[sid]["observedStatus"] = "failed"
            requests[sid]["category"] = "test" if sid.startswith("TSV") else "background" if sid.startswith("BGV") else None
            reservation = self.account.reservations.get(sid)
            if reservation is None:
                assignments[sid] = None
                continue
            route = walk_path(row["srcNodeId"], row["dstNodeId"], reservation.links, links)
            assignments[sid] = {"nodes": route, "linkIds": list(reservation.links), "allocatedBps": reservation.demand_bps}
        return {"nodes": nodes, "links": links, "requests": requests, "assignments": assignments,
                "observedAtSec": (self.stamp - self.t0) / 1000000,
                "stateVersion": digest([self.instance, self.graph_time, self.evidence]),
                "configVersion": digest(self.paths), "objectiveVersion": "priority-classes-then-min-changes-v1"}
