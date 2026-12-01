"""通过 OM/RC 消息传递工单经验，核对已送达的快照、实际选择的工具和模型采纳的建议。"""
from time import perf_counter_ns

from knowledge.experience import FEATURE_VERSION, extract
from knowledge.experience_edition import vector_ok
from knowledge.work_order import accepts_model

OBSERVATION = "b03.knowledge.experience.observation.v1"
WORK_ORDER = "b03.knowledge.experience.workorder.v1"
CONSUMER = "b03.knowledge.experience.consumer.v1"


def port_for(components):
    port = getattr(components, "experience", None)
    return port if port is not None and port.enabled else None


def decision_due(diagnosis):
    return bool(diagnosis["authority"]["executableServiceIds"]) and not (
        diagnosis.get("lifecycle_release") or diagnosis.get("source_stop"))


def model_accepts(model, policy):
    return accepts_model(model, policy) and model.get("options",{}).get("experienceContract")==CONSUMER


def arrived_candidates(port, vector):
    """OM 仅按已送达特征和冻结区间检索，选用时点与动作权限由 RC 再核查。"""
    if any(value is None for value in vector):
        return []
    if port.rule_parameters:
        rows = ((key, value[0], value[1]) for key,value in port.edition.entries.items())
    else:
        rows = ((value[0], value[1], value[2]) for value in port.edition.entries)
    return sorted(key for key,lower,upper in rows if all(a<=x<=b for x,a,b in zip(vector,lower,upper)))


def observe(port, work, snapshot, state, diagnosis):
    started = perf_counter_ns()
    features = extract(state, diagnosis)
    message = {"schema":OBSERVATION,"work":work,"snapshotId":snapshot,"timeNs":state["now_ns"],
               "assetSha256":port.raw_sha256,"features":features}
    if getattr(port,"om_lookup",None):
        message["arrivedCandidates"] = arrived_candidates(port, features["vector"])
    message["wallNs"] = perf_counter_ns()-started
    return message


def check_envelope(message, port, work, snapshot, stamp):
    fields = {"schema","work","snapshotId","timeNs","assetSha256","features","wallNs"}
    if getattr(port,"om_lookup",None):
        fields.add("arrivedCandidates")
    if (not isinstance(message,dict) or set(message)!=fields or message["schema"]!=OBSERVATION
            or message["work"]!=work or message["snapshotId"]!=snapshot or message["timeNs"]!=stamp
            or message["assetSha256"]!=port.raw_sha256 or type(message["wallNs"]) is not int or message["wallNs"]<0):
        raise ValueError("经验交接与工单、快照、时刻或版本不符")
    features = message["features"]
    if (not isinstance(features,dict) or set(features)!={"featureVersion","vector","evidence"}
            or features["featureVersion"]!=FEATURE_VERSION or not vector_ok(features["vector"])
            or not isinstance(features["evidence"],dict) or features["evidence"].get("snapshotNs")!=stamp):
        raise ValueError("经验特征缺少原工单的观测边界")
    if getattr(port,"om_lookup",None) and arrived_candidates(port,features["vector"])!=message["arrivedCandidates"]:
        raise ValueError("OM 检索结果与已送达证据和冻结版不符")


def query(port, message, work, snapshot, stamp, legal, scope):
    started = perf_counter_ns()
    check_envelope(message,port,work,snapshot,stamp)
    legal = list(legal)
    if not legal or len(set(legal))!=len(legal):
        raise ValueError("需提供本次决策的唯一合法工具目录")
    result = port.query(message["features"],legal,scope)
    if getattr(port,"om_lookup",None) and result["id"] and result["id"] not in message["arrivedCandidates"]:
        raise ValueError("RC 投递的条目未由 OM 查到")
    report = {"schema":WORK_ORDER,"observation":message,"scope":scope,"legalActions":legal,"result":result,
              "modelDelivered":False,"modelUsed":[]}
    report["queryWallNs"] = perf_counter_ns()-started
    return report


def check_model_use(report, choice, delivered):
    actual = choice.get("observation",{}).get("experienceContext")
    if delivered:
        if actual!=report["result"] or not isinstance(choice.get("usedKnowledge"),list):
            raise ValueError("模型收到的经验与投递不符，或回执缺少采纳记录")
        ids = choice["usedKnowledge"]
        result = report["result"]
        if ids and (ids!=[result["id"]] or result["id"] is None or result["reason"]!="hit"
                    or result["payload"].get("tool")!=choice["selected"]):
            raise ValueError("模型填报的经验编号与实际选择的合法工具不符")
        return list(ids)
    if actual is not None:
        raise ValueError("模型收到未登记的冻结经验")
    return []


def record_model_use(report, choice, delivered):
    started=perf_counter_ns()
    report["modelUsed"]=check_model_use(report,choice,delivered)
    report["modelDelivered"]=delivered
    report["consumerAuditWallNs"]=perf_counter_ns()-started
