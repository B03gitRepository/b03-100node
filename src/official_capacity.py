"""从官方已送达的业务与路径读回维护求解器的名义链路占用，单位为 bit/s。"""
from collections import Counter
from dataclasses import dataclass


@dataclass(frozen=True)
class Reservation:
    path_id: str
    links: tuple
    demand_bps: int

    def charges(self):
        return Counter({link: count * self.demand_bps for link, count in Counter(self.links).items()})


def _timestamp(reply):
    value = reply.get("tsUs") if isinstance(reply, dict) else None
    return value if type(value) is int and value >= 0 else None


def _confirmed_links(path):
    segments = path.get("segments")
    if not isinstance(segments, list) or not segments:
        return None
    if any(not isinstance(item, dict) or item.get("type") != "link"
           or not isinstance(item.get("id"), str) or not item["id"] for item in segments):
        return None
    return tuple(item["id"] for item in segments)


class OfficialLinkAccount:
    """每个官方测试实例独立建账。只按本实例实际收到的业务详情或专门路径读回计账。"""

    def __init__(self, instance_id):
        if not isinstance(instance_id, str) or not instance_id:
            raise ValueError("需要官方实例标识")
        self.instance_id = instance_id
        self.reservations = {}
        self._latest = {}
        self._settled = set()

    def observe(self, instance_id, service_id, detail, path=None, *, expected_path=None, opening_detail=False):
        """先查询业务详情，再查生效路径。expected_path 可取该单已受理的 (pathId, linkIds)。"""
        if instance_id != self.instance_id or not service_id:
            raise ValueError("观测与容量账的实例或业务不符")
        stamp = _timestamp(detail)
        receipt = {"instanceId": instance_id, "serviceId": service_id,
                   "detailTsUs": stamp, "pathTsUs": None,
                   "nominalDeltaBps": {}, "physicalReleaseTsUs": None}
        previous_stamp = self._latest.get(service_id, -1)
        if opening_detail and (previous_stamp >= 0 or expected_path is not None or path is not None):
            return dict(receipt, state="dedicated_read_required")
        if stamp is None or stamp <= previous_stamp:
            return dict(receipt, state="stale_or_duplicate")
        self._latest[service_id] = stamp
        self._settled.discard(service_id)
        if type(detail.get("code")) is not int or detail["code"] != 0 or not isinstance(detail.get("data"), dict):
            return dict(receipt, state="detail_unconfirmed")
        data = detail["data"]
        if data.get("serviceId") != service_id:
            return dict(receipt, state="service_mismatch")
        status = data.get("status")
        previous = self.reservations.get(service_id)
        if status in {"finished", "stopped"}:
            current = None
            reason = "terminal_status"
        else:
            if opening_detail:
                if status != "running" or not isinstance(data.get("path"), dict):
                    return dict(receipt, state="awaiting_path")
                observed = data["path"]
                receipt["pathTsUs"] = stamp
                receipt["observationEndpoint"] = "service_detail.path"
            else:
                if status not in {"running", "pending", "failed"} or not isinstance(path, dict):
                    return dict(receipt, state="awaiting_path")
                path_stamp = _timestamp(path)
                receipt["pathTsUs"] = path_stamp
                if path_stamp is None or path_stamp < stamp:
                    return dict(receipt, state="stale_path")
                self._latest[service_id] = path_stamp
                if type(path.get("code")) is not int or path["code"] != 0 or not isinstance(path.get("data"), dict):
                    return dict(receipt, state="path_unconfirmed")
                observed = path["data"]
            path_id = observed.get("pathId")
            links = _confirmed_links(observed)
            demand = data.get("requirement", {}).get("bandwidthBps") if isinstance(data.get("requirement"), dict) else None
            if ((not opening_detail and observed.get("serviceId") != service_id) or not isinstance(path_id, str)
                    or not path_id or not links or type(demand) is not int or demand <= 0):
                return dict(receipt, state="incomplete_path_or_demand")
            if expected_path is not None:
                expected_id, expected_links = expected_path
                if expected_id != path_id or tuple(expected_links) != links:
                    return dict(receipt, state="expected_path_mismatch")
            else:
                referenced = data.get("path")
                if isinstance(referenced, dict) and referenced.get("pathId") and referenced["pathId"] != path_id:
                    return dict(receipt, state="observations_disagree")
            if status == "failed":
                detail_path = data.get("path") or {}
                if detail_path.get("pathId") != path_id or _confirmed_links(detail_path) != links:
                    return dict(receipt, state="failed_path_unconfirmed")
                receipt["failedPathHeld"] = True
            current = Reservation(path_id, links, demand)
            reason = "confirmed_path"
            receipt["pathSource"] = observed.get("source")
        before = previous.charges() if previous else Counter()
        after = current.charges() if current else Counter()
        if current is None:
            self.reservations.pop(service_id, None)
        else:
            self.reservations[service_id] = current
        self._settled.add(service_id)
        return dict(receipt, state=reason, serviceStatus=status,
                    oldPathId=previous.path_id if previous else None,
                    newPathId=current.path_id if current else None,
                    nominalDeltaBps={k: after[k]-before[k] for k in sorted(before.keys()|after.keys())
                                     if before[k] != after[k]})

    def occupied_bps(self):
        occupied = Counter()
        for reservation in self.reservations.values():
            occupied.update(reservation.charges())
        return dict(occupied)

    def complete_for(self, service_ids):
        if service_ids is None:
            return False
        roster = set(service_ids)
        return (not (self._latest.keys() - self._settled) and roster.issubset(self._settled)
                and self.reservations.keys() <= roster)

    def available_bps(self, link_id, capacity_bps, *, complete_service_ids):
        """需由同一工单给出完整业务名册和有效链路容量；名册证据不足时保留未知。"""
        if complete_service_ids is None or type(capacity_bps) is not int or capacity_bps < 0:
            return None
        if not self.complete_for(complete_service_ids):
            return None
        return max(0, capacity_bps-self.occupied_bps().get(link_id, 0))
