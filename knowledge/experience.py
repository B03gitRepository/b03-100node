"""将一张 OM 已送达的工单快照投影为无实体编号的状态特征。"""
from __future__ import annotations

FEATURE_VERSION = "b03.knowledge.experience.features.v1"
COLUMNS = (
    "unusableLinks", "queuePressure", "belowStartupCapacity", "outsideStartupRequests",
    "writableServices", "pendingAdmissions", "missingProbeReports", "staleProbeReports",
)

def permille(count, total):
    return (1000 * count + total // 2) // total if total else None

def extract(state, diagnosis):
    """返回八维千分比特征向量与证据时间戳；冻结经验资产仅保留特征向量。"""
    now = state["now_ns"]
    links = state["links"]
    services = state["services"]
    diagnosed = diagnosis["services"]
    foundation = diagnosis.get("networkBaseline")
    usable = pressure = expected = missing = stale = 0
    oldest = latest = last_arrival = None

    def accept_clock(sample, arrival):
        nonlocal oldest, latest, last_arrival
        if type(sample) is not int or type(arrival) is not int or not 0 <= sample <= arrival <= now:
            raise ValueError("证据时间超出当前工单的送达边界")
        oldest = sample if oldest is None else min(oldest, sample)
        latest = sample if latest is None else max(latest, sample)
        last_arrival = arrival if last_arrival is None else max(last_arrival, arrival)

    for link in links.values():
        usable += bool(link["usable"])
        pressure += link.get("queue_pressure") is True
        for report in link["reports"].values():
            expected += 1
            if report is None or report.get("status") == "missing":
                missing += 1
                continue
            if report["status"] == "stale":
                stale += 1
            accept_clock(report["sampled_at_ns"], report["received_at_ns"])
    fresh_requests = 0
    for row in services.values():
        if row.get("received_at_ns") is not None:
            accept_clock(row["observed_at_ns"], row["received_at_ns"])
        fresh_requests += row.get("fresh") is True
    requests = len(services)
    writable = sum(item["authorized"] is True for item in diagnosed.values())
    pending = sum(item["status"] == "observed_pending_admission" for item in diagnosed.values())
    vector = [
        permille(len(links)-usable, len(links)), permille(pressure,len(links)),
        permille(len(foundation["linksBelowStartupCapacity"]),len(links)) if foundation is not None else None,
        permille(sum(sid in services for sid in foundation["reportedOutsideInitialDefinitions"]),requests) if foundation is not None else None,
        permille(writable,len(diagnosed)), permille(pending,len(diagnosed)), permille(missing,expected), permille(stale,expected),
    ]
    return {"featureVersion":FEATURE_VERSION, "vector":vector,
            "evidence":{"snapshotNs":now,"oldestSampleNs":oldest,"latestSampleNs":latest,"latestArrivalNs":last_arrival,
                        "expectedEndpointReports":expected,"missingEndpointReports":missing,"staleEndpointReports":stale,
                        "reportedServices":requests,"freshServiceReports":fresh_requests,"startupAvailable":foundation is not None}}
