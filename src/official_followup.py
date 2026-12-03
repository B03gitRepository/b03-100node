"""在已确认换路后按原工单名册重新评估未办理的路径。凭据随原设路意图持久化。"""
import json

VERSION = "b03.official.after-confirmation.v1"
KEY = "after-confirmation:"


def remaining(result, pending, selected, authority):
    permitted = set(authority["executableServiceIds"])
    return sorted(sid for sid in pending if sid != selected and sid in permitted and result["target"].get(sid))


def ready(db):
    rows = db.execute("""
        SELECT w.id,w.prior,w.readback FROM writes w
        LEFT JOIN metadata m ON m.name = ? || w.id
        WHERE w.state='verified' AND json_type(w.prior,'$.followup')='object' AND m.name IS NULL
        ORDER BY w.rowid
    """, (KEY,))
    pending = []
    for op, origin, source in rows:
        prior = json.loads(origin)["followup"]
        rb = json.loads(source)
        stamp = (rb.get("path") or {}).get("tsUs")
        if not rb["proof"]["confirmed"] or type(stamp) is not int:
            raise ValueError("后续重评缺少前一笔官方路径读回")
        pending.append({**prior, "operation":op, "pathReadUs":stamp})
    return pending


def settle(db, work, outcomes):
    for op, mode in outcomes.items():
        entry = json.dumps([work,mode], ensure_ascii=False, separators=(",",":"))
        db.execute("INSERT OR IGNORE INTO metadata(name,value) VALUES(?,?)",(KEY+op,entry))
        found = db.execute("SELECT value FROM metadata WHERE name=?",(KEY+op,)).fetchone()
        if found[0] != entry:
            raise ValueError("先前工单已处置同一笔换路的后续业务")


def validate_order(db, receipt, enabled):
    trigger = receipt["trigger"]
    items = trigger.get("confirmedWriteFollowups",[])
    closed = receipt.get("afterReadbackSettlements",{})
    if not enabled and (items or closed):
        raise ValueError("未启用慢确认续办的工单含续办记录")
    if not enabled:
        return
    work = receipt["workId"]
    expected = {}
    for item in items:
        op = item["operation"]
        if op in expected or item["sourceWork"]==work:
            raise ValueError("工单重复或自行引用续办请求")
        row = db.execute("SELECT service,prior,readback,state,acknowledgement FROM writes WHERE id=?",(op,)).fetchone()
        if not row or row["state"]!="verified":
            raise ValueError("前一笔尚未获独立路径确认")
        prior = json.loads(row["prior"])["followup"]
        rb = json.loads(row["readback"])
        if item != {**prior, "operation":op, "pathReadUs":rb["path"]["tsUs"]} or not rb["proof"]["confirmed"]:
            raise ValueError("续办名册或读回时刻与原意图不符")
        parent = db.execute("SELECT p.receipt FROM orders p JOIN orders child ON child.id=? "
                            "WHERE p.id=? AND p.rowid<child.rowid",(work,prior["sourceWork"])).fetchone()
        if not parent:
            raise ValueError("缺少原工单")
        original = json.loads(parent[0])
        candidates = set(original["result"]["audit"]["changedServiceIds"]) & set(original["diagnosis"]["authority"]["executableServiceIds"])
        kept = prior["services"]
        if (not kept or kept!=sorted(set(kept)) or row["service"] in kept or not set(kept)<=candidates
            or any(not original["result"]["target"].get(sid) for sid in kept)
            or not any(a.get("body",{}).get("requestId")==op for a in original["actions"])):
            raise ValueError("续办范围超过原工单已获授权的待执行路径")
        at = trigger.get("followupAsOfUs")
        ack = json.loads(row["acknowledgement"])["tsUs"]
        if type(at) is not int or not ack<=item["pathReadUs"]<=at:
            raise ValueError("续办发生在原指令读回前")
        proof = db.execute("SELECT min(json_extract(record,'$.receivedEpochUs')) FROM calls "
                           "WHERE json_extract(record,'$.method')='GET' AND json_extract(record,'$.resource')=? "
                           "AND json_extract(record,'$.reply.tsUs')=? AND json_extract(record,'$.reply.data.pathId')=?",
                           ("/services/"+row["service"]+"/path",item["pathReadUs"],rb["path"]["data"]["pathId"])).fetchone()
        if not proof or proof[0] is None or proof[0]>at:
            raise ValueError("续办时该路径读回尚未送达")
        diag = receipt.get("diagnosis",{})
        if "capacityU" in diag:
            active = set(kept) & set(receipt["snapshot"]["requests"])
            still_eligible = active - set(diag["authority"]["protectedServiceIds"])
            if not still_eligible <= set(diag["capacityU"]["permittedAtOM"]):
                raise ValueError("后续工单未向 OM 重新核查尚符合原范围的业务")
        expected[op]="rechecked"
    replanning = any(a.get("status")=="new_evidence_requires_replanning" for a in receipt["actions"])
    if replanning:
        expected.clear()
    for a in receipt["actions"]:
        if a.get("status")!="verified":
            continue
        op=a["body"]["requestId"]
        row=db.execute("SELECT prior FROM writes WHERE id=?",(op,)).fetchone()
        if row and (json.loads(row[0]) or {}).get("followup"):
            expected[op]="continued_inline"
    if closed!=expected:
        raise ValueError("后续工单未正确签收其来源")
    for op,mode in closed.items():
        row=db.execute("SELECT value FROM metadata WHERE name=?",(KEY+op,)).fetchone()
        if not row or json.loads(row[0])!=[work,mode]:
            raise ValueError("续办签收与持久化日志不一致")
