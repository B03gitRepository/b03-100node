"""同一台主机的工单性能回执，记录缓存、两层 A2A、合法选择以及逐次知识调用。"""
from collections import Counter
from time import perf_counter_ns

SCHEMA="b03.packet.work-profile.v1"
POINTS=("cacheReady","copyDone","controllerDispatch","omEnter","omDispatch","rcEnter","legalChoice","consumerChecked",
        "rcReturn","omReply","controllerReply")


def enabled(simulator):
    value=simulator.get("workTrace")
    if value is None:return False
    if value!=SCHEMA or simulator.get("planClock")!="b03.packet.host-ready.v1" or simulator.get("dispatchClock")!="b03.packet.host-dispatch.v1":
        raise ValueError("工单分段计时需要已登记的主机就绪、下发和签收时钟")
    return True


def call(items,label,fn,*args,**kwargs):
    if items is None:return fn(*args,**kwargs)
    start=perf_counter_ns()
    result=fn(*args,**kwargs)
    stop=perf_counter_ns()
    items.append({"operation":label,"from":start,"to":stop,"returned":result is not None})
    return result


def knowledge_ns(items):
    end=0;total=0
    for r in items:
        if (set(r)!={"operation","from","to","returned"} or not isinstance(r["operation"],str)
                or type(r["returned"]) is not bool or type(r["from"]) is not int or type(r["to"]) is not int
                or not end<=r["from"]<=r["to"]):
            raise ValueError("工单知识调用发生重叠或时钟无效")
        total+=r["to"]-r["from"];end=r["to"]
    return total


def seal(work,snapshot,points,items,origin):
    ordered={k:None if points[k] is None else points[k]-origin for k in POINTS}
    calls=[{**v,"from":v["from"]-origin,"to":v["to"]-origin} for v in sorted(items,key=lambda r:r["from"])]
    return {"schema":SCHEMA,"work":work,"snapshot":snapshot,"pointsNs":ordered,"calls":calls,"knowledgeNs":knowledge_ns(calls)}


def verify_rule_calls(plan, calls):
    delivery = (plan.get("experience_work_order") or {}).get("ruleDelivery")
    expected = ("experience.rule-deliver", "experience.rule-audit")
    rows = [row for row in calls if row["operation"] in expected]
    if delivery is None:
        if rows:
            raise ValueError("无规则经验投递的工单出现规则经验计时")
        return
    if tuple(row["operation"] for row in rows) != expected:
        raise ValueError("参数投递或规则采纳核验的计时记录缺失或重复")
    for row, field in zip(rows, ("prepareNs", "auditNs")):
        inner = delivery.get(field)
        if type(inner) is not int or not 0 <= inner <= row["to"] - row["from"]:
            raise ValueError("规则内部计时超出对应的整次调用")


def verify(conditions,events):
    configured=enabled((conditions.get("components") or {}).get("simulator",{}))
    proven=[]
    for p in events:
        if p["event"]!="b03_rc_plan":continue
        rec=p.get("work_profile")
        if not configured:
            if rec is not None:raise ValueError("未启用工单分段计时却带有新回执")
            continue
        if (not isinstance(rec,dict) or set(rec)!={"schema","work","snapshot","pointsNs","calls","knowledgeNs"}
                or rec["schema"]!=SCHEMA or rec["work"]!=p["work_id"] or rec["snapshot"]!=p["snapshot_id"]):
            raise ValueError("工单时间线未绑定同一工单与快照")
        pts=rec["pointsNs"];due=bool(p["real_solver_calls"])
        if set(pts)!=set(POINTS) or pts["cacheReady"]!=0:raise ValueError("缓存时钟端点不全")
        ordered=[pts[key] for key in POINTS if due or key not in ("legalChoice","consumerChecked")]
        if (any(type(x) is not int or x<0 for x in ordered) or ordered!=sorted(ordered)
                or not due and (pts["legalChoice"] is not None or pts["consumerChecked"] is not None)):
            raise ValueError("工具选择、经验采纳核验、A2A 与缓存事件的时间顺序不符")
        c=p["host_clock"]["parts"]
        if (pts["copyDone"]<c["snapshotCopyNs"] or pts["controllerDispatch"]-pts["copyDone"]!=c["controllerPrepareNs"]
                or pts["controllerReply"]-pts["controllerDispatch"]!=c["outerExchangeNs"]
                or pts["omDispatch"]-pts["omEnter"]!=c["omBeforeRcNs"]
                or pts["omReply"]-pts["omDispatch"]!=c["innerExchangeNs"]
                or pts["rcReturn"]-pts["rcEnter"]!=c["rcHandlerNs"]):
            raise ValueError("工单分段时刻与原生嵌套主机时钟不相符")
        total=knowledge_ns(rec["calls"])
        if total!=rec["knowledgeNs"] or (rec["calls"] and rec["calls"][-1]["to"]>pts["controllerReply"]):
            raise ValueError("全单知识开销与逐次时间和不符")
        verify_rule_calls(p, rec["calls"])
        ops=Counter(r["operation"] for r in rec["calls"])
        for label in ("technical.om","technical.rc-check-om"):
            if ops[label]!=1:raise ValueError("缺少 OM 交接的实际查询或核查")
        for label in ("experience.observe","experience.query","experience.consume"):
            if ops[label]!=int("experience_work_order" in p):
                raise ValueError("经验特征提取、查询或采纳核验的次数与工单回执不符")
        if ops["opening.lookup"]!=int("openingAdmission" in p["solver_audit"]):
            raise ValueError("首单补接查询与真实求解阶段不符")
        for label in ("opening.check","opening.outcome"):
            if ops[label]!=int("knowledge_io" in p):
                raise ValueError("首单知识处置与实际原始记录不符")
        for port in p.get("knowledge_contexts",{}):
            if not any(r["operation"]=="technical."+port and r["returned"] for r in rec["calls"]):
                raise ValueError("知识端口实际返回与时序清单不符")
        proven.append({"work":p["work_id"],"snapshot":p["snapshot_id"],"selection":p["tool_choice"]["selected"],"selected":due,
                       "cacheToLegalNs":pts["legalChoice"],"cacheToConsumerNs":pts["consumerChecked"],"knowledgeNs":total,
                       "calls":dict(ops),"cacheToDeviceReadyNs":p["decision_wall_ns"]})
    return {"orders":proven} if configured else None
