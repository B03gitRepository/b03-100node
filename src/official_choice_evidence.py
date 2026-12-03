"""把模型可看的业务保障事实绑定到 OM 已送达的官方详情，保持原工单权限。"""
import json


def values(detail):
    actual = (detail.get("actual") or {}).get("qosMeet")
    return detail.get("status"), actual if type(actual) is bool else None


def capture(state, permitted, at):
    records = {}
    for sid in sorted(permitted):
        stamp = state.evidence.get(sid) or {}
        if not sid.startswith("TSV") or type(stamp.get("detailTsUs")) is not int:
            continue
        detail = state.details[sid]
        if detail["serviceId"] != sid:
            raise ValueError("业务详情与 OM 名册不符")
        status, qos = values(detail)
        records[sid] = {"sampleUs": stamp["detailTsUs"], "receivedUs": stamp["receivedUs"],
                        "status": status, "qosMeet": qos}
    return {"asOfUs": at, "services": records}


def restrict(packet, authority, stamps):
    at = packet["asOfUs"]
    if type(at) is not int or at <= 0:
        raise ValueError("缺少选策前的 OM 时钟")
    records = {}
    for sid in authority["executableServiceIds"]:
        stamp = stamps.get(sid) or {}
        row = packet["services"].get(sid)
        if type(stamp.get("detailTsUs")) is not int:
            if row is not None:
                raise ValueError("该业务没有原始读回时刻")
            continue
        if (not isinstance(row, dict) or set(row) != {"sampleUs", "receivedUs", "status", "qosMeet"}
                or row["sampleUs"] != stamp["detailTsUs"] or row["receivedUs"] != stamp.get("receivedUs")
                or type(row["receivedUs"]) is not int or max(row["receivedUs"], row["sampleUs"]) > at):
            raise ValueError("保障事实与本次工单已收到的业务详情不符")
        records[sid] = row
    return {"asOfUs": at, "services": records}


def native_details(db):
    observed = {}
    query = ("SELECT record FROM calls WHERE json_extract(record,'$.method')='GET' "
             "AND json_extract(record,'$.resource') LIKE '/services/TSV%'")
    for (encoded,) in db.execute(query):
        call = json.loads(encoded)
        reply = call.get("reply") or {}
        detail = reply.get("data") or {}
        sid = detail.get("serviceId")
        if (not sid or call.get("agent") != "b03-om" or call["resource"] != "/services/" + sid
                or reply.get("code") != 0 or type(reply.get("tsUs")) is not int):
            continue
        status, qos = values(detail)
        key = sid, reply["tsUs"]
        received = call["receivedEpochUs"]
        previous = observed.get(key)
        if previous is not None:
            if previous[:2] != (status, qos):
                raise ValueError("相同官方采样时刻出现相互冲突的业务保障读数")
            received = min(received, previous[2])
        observed[key] = status, qos, received
    return observed


def verify_observation(diagnosis, stamps, index):
    facts = diagnosis["selectionEvidence"]
    if restrict(facts, diagnosis["authority"], stamps) != facts:
        raise ValueError("模型读到了当单写权限以外的业务详情")
    if "knowledgeQuery" in diagnosis and diagnosis["knowledgeQuery"]["asOfUs"] != facts["asOfUs"]:
        raise ValueError("同一工单的知识诊断与业务决策时刻不符")
    for sid, row in facts["services"].items():
        native = index.get((sid, row["sampleUs"]))
        if (native is None or native[:2] != (row["status"], row["qosMeet"])
                or native[2] > row["receivedUs"]):
            raise ValueError("工单的保障读数无法绑定到已送达的官方业务详情")
