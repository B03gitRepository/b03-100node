"""将动态选策、合法动作目录和固定技能的具体配置复算到同一单原生 HTTP 及 OM 记录。"""
import json

from official_choice_evidence import native_details, verify_observation
from official_choice_wire import digest
from official_dynamic import DynamicSession


def compared(value):
    if isinstance(value, list):
        return [compared(x) for x in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for k, v in value.items():
        if k in {"wallNs","wallNsIncludingSolve","solverWallSeconds","solverCpuSeconds","wallSeconds","cpuSeconds"}:
            if type(v) not in (int, float) or not 0 <= v < float("inf"):
                raise ValueError("本单测量的耗时不合法")
            continue
        result[k] = compared(v)
    return result


class Replay:
    def __init__(self, db, spec, *, session=None):
        self.session = DynamicSession.load() if session is None else session
        if spec != self.session.pin:
            raise ValueError("运行登记与冻结的菜单、权重或分词器配置不符")
        self.reads = native_details(db)
        self.calls = {}
        self.completions = set()
        self.consumed = set()
        for (encoded,) in db.execute("SELECT record FROM calls WHERE json_extract(record,'$.resource')='/v1/chat/completions'"):
            row = json.loads(encoded)
            work = row["operation"]
            if work in self.calls or row["method"] != "POST" or row["agent"] != "b03-rc":
                raise ValueError("工单的网关调用重复或角色不符")
            self.calls[work] = row

    def verify(self, receipt):
        snap, diag = receipt["snapshot"], receipt["diagnosis"]
        work = receipt["workId"]
        verify_observation(diag, receipt["observationTimes"], self.reads)
        raw = self.calls.get(work)
        def sender(body):
            if (not raw or work in self.consumed or raw["snapshotId"] != snap["stateVersion"]
                    or raw["requestSha256"] != digest(body)
                    or not diag["selectionEvidence"]["asOfUs"] <= raw["sentEpochUs"] <= raw["receivedEpochUs"]):
                raise ValueError("模型调用缺少同一工单已送达状态的原始网关记录")
            self.consumed.add(work)
            if raw["outcome"] == "transport_error":
                raise TimeoutError()
            if raw["outcome"] not in {"received", "invalid_response"}:
                raise ValueError("网关结束状态无效")
            return raw["reply"]
        envelope = {"kind":"control_request","work_id":work,"snapshot_id":snap["stateVersion"],
                    "payload":{"snapshot":snap,"diagnosis":diag}}
        result = self.session.run(envelope, sender=sender)
        if bool(raw) != result["dynamicDecision"]["modelAttempted"]:
            raise ValueError("原始网关调用次数与按需决策不符")
        if result["selection"]["modelCalled"]:
            completion = result["selection"]["completionId"]
            if completion in self.completions:
                raise ValueError("跨工单重用了同一模型回执")
            self.completions.add(completion)
        actual = {k:v for k,v in receipt["result"].items() if k not in {"technicalBasis","experienceAdvice"}}
        if compared(result) != compared(actual):
            raise ValueError("从本单证据重算的菜单、行为、技能路径或审计与实际回执不一致")

    def finish(self):
        if self.consumed != set(self.calls):
            raise ValueError("网关日志含没有绑定到工单的模型请求")
