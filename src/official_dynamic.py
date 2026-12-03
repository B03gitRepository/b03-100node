"""把已送达的官方工单交给按状态裁剪的模型菜单，再以同条件固定技能执行。"""
import hashlib
import json
import os
from pathlib import Path
import time

from official_candidate_screen import VERSION as SCREEN_VERSION, inspect_plans
from official_choice_dispatch import decide, display_reply
from official_choice_menu import TOOLS, wire_map
from official_choice_wire import digest
from official_gateway import GatewayChoice
from official_roles import OfficialRoles
from official_route_skills import RELIEF_RULES, T_VERSION
from strong_tools import enumerate_actions

PIN = Path(__file__).resolve().parents[1] / "config" / "official-tools-v2.json"
VERSION = "b03.official-tools.v2"
BINDINGS = {"A": "A", "C": "C", "I": "I", "T": "T", "R1": "retained-relief", "R2": "peak-relief"}


def active_model(directory=PIN.parent):
    """按公开模型配置核验权重、输入上限和工况菜单的完整指纹。"""
    catalog = directory / PIN.name
    raw = catalog.read_bytes()
    tools = json.loads(raw)
    model = json.loads((directory / "official-model.json").read_bytes())
    expected = {key: tools[key] for key in ("model", "weightsSha256", "tokenizerSha256", "tokenLimit")}
    expected.update(schema="b03.official-model.v2", toolCatalog=catalog.name,
                    toolCatalogSha256=hashlib.sha256(raw).hexdigest(),
                    actionDescriptions={s: TOOLS[s][2] for s in tools["enabled"]})
    if model != expected:
        raise ValueError("官方模型配置与冻结目录、动作说明或权重不一致")
    return tools


def read_tokenizer(pin):
    from tokenizers import Tokenizer
    location = os.getenv("B03_OFFICIAL_TOKENIZER")
    if not location:
        raise ValueError("动态菜单需要用 B03_OFFICIAL_TOKENIZER 指定冻结分词器的 tokenizer.json")
    raw = Path(location).read_bytes()
    if hashlib.sha256(raw).hexdigest() != pin["tokenizerSha256"]:
        raise ValueError("分词器与当前选策权重登记不一致")
    return Tokenizer.from_str(raw.decode("utf-8"))


class DynamicSession:
    def __init__(self, pin, tokenizer, post=None):
        self.pin = pin
        self.tokenizer = tokenizer
        self.post = post
        self.record = None
        enabled = pin["enabled"]
        if (pin["schema"] != VERSION or not 4 <= len(enabled) <= 6 or enabled[0] != "A"
                or len(set(enabled)) != len(enabled) or not set(enabled) <= BINDINGS.keys()
                or set(enabled) != set(pin["fallbackOrder"]) or len(enabled) != len(pin["fallbackOrder"])
                or (pin["minInputTokens"], pin["tokenLimit"]) != (500, 1500)
                or not 0 < pin["gatewayTimeoutSeconds"] < 5):
            raise ValueError("动态技能的版本、候选目录、回退范围或时限不符")
        if pin.get("proposalScreen") not in (None, SCREEN_VERSION):
            raise ValueError("未登记的候选方案筛选版本")
        if (type(pin.get("includeProposalHints", False)) is not bool or
                pin.get("includeProposalHints") and pin.get("proposalScreen") != SCREEN_VERSION):
            raise ValueError("候选首步提示须与同版筛选同时配置")
        mapped = wire_map(tokenizer, enabled)
        for symbol in enabled:
            if pin["symbols"][symbol] != {"policy":BINDINGS[symbol], "wire":TOOLS[symbol][0], "token":mapped[symbol]}:
                raise ValueError("冻结模型的符号未与技能和单 token 编码绑定")
        self.rules = {s: OfficialRoles(BINDINGS[s], retained=s=="I", skills="diagnose") for s in enabled}

    @classmethod
    def load(cls, base_url=None, api_key=None):
        pin = active_model()
        gateway = GatewayChoice(base_url, api_key, pin=PIN) if base_url else None
        return cls(pin, read_tokenizer(pin), gateway.post if gateway else None)

    def catalog(self, snapshot, diagnosis):
        authority = diagnosis["authority"]
        native = {a["id"]:a for a in enumerate_actions(snapshot, authority, diagnosis["config"])}
        rows = []
        for symbol in self.pin["enabled"]:
            impl = BINDINGS[symbol]
            if impl in ("A", "C", "I"):
                if impl not in native:
                    continue
                entry = dict(native[impl])
            else:
                version = T_VERSION if impl == "T" else RELIEF_RULES[impl][0]
                entry = {"id":symbol, "tool":TOOLS[symbol][1], "version":version,
                         "scope":{"kind":"authorized_services", "serviceIds":sorted(authority["executableServiceIds"])}}
            rows.append({**entry, "implementation":impl, "retainedRepair":symbol=="I"})
        if not rows or rows[0]["id"] != "A":
            raise ValueError("原工单没有授权保持动作")
        return rows

    def remember(self, snapshot, diagnosis):
        if "T" in self.rules:
            self.rules["T"].routing.remember(snapshot, diagnosis)

    def restore(self, db):
        for (raw,) in db.execute("SELECT receipt FROM orders ORDER BY rowid"):
            row = json.loads(raw)
            if "dynamicDecision" not in row["result"]:
                raise ValueError("当前实例已有不同选策契约的工单")
            self.remember(row["snapshot"], row["diagnosis"])

    def audited_post(self, work, state, body):
        started = time.time_ns() // 1000
        row = {"resource":"/v1/chat/completions","method":"POST","agent":"b03-rc",
               "operation":work, "snapshotId":state, "requestSha256":digest(body), "sentEpochUs":started}
        answer = None
        try:
            answer = self.post(body, timeout=self.pin["gatewayTimeoutSeconds"])
        except (ValueError, UnicodeError):
            answer = None
        except OSError:
            row["outcome"] = "transport_error"
            raise
        else:
            row["outcome"] = "received"
        finally:
            row["receivedEpochUs"] = time.time_ns() // 1000
            if "outcome" not in row:
                row["outcome"] = "invalid_response"
            if row["outcome"] != "transport_error":
                row["reply"] = display_reply(answer) if isinstance(answer, dict) else None
            self.record(row)
        return answer

    def run(self, envelope, *, sender=None):
        started = time.monotonic_ns()
        snapshot = envelope["payload"]["snapshot"]
        diag = envelope["payload"]["diagnosis"]
        if diag["snapshotId"] != snapshot["stateVersion"] or envelope["snapshot_id"] != diag["snapshotId"]:
            raise ValueError("动态选策未绑定原 OM 快照")
        facts = diag["selectionEvidence"]
        self.remember(snapshot, diag)
        catalog = self.catalog(snapshot, diag)
        enabled = [row["id"] for row in catalog]
        if sender is None:
            if self.post is None or self.record is None:
                raise ValueError("模型与可追溯的网关请求日志尚未绑定")
            def sender(body):
                return self.audited_post(envelope["work_id"], snapshot["stateVersion"], body)
        plans = {}
        screen = None
        if self.pin.get("proposalScreen") == SCREEN_VERSION:
            def screen(legal):
                return inspect_plans(envelope, legal, self.rules, plans)
        decision = decide(snapshot, diag, enabled, facts["services"], facts["asOfUs"],
                          self.tokenizer, self.pin["model"], self.pin["fallbackOrder"], sender,
                          screen=screen, include_hints=self.pin.get("includeProposalHints", False))
        symbol = decision["selected"]
        elapsed = time.monotonic_ns() - started
        if symbol is None:
            result = {"target":snapshot["assignments"],"audit":{"valid":True,"changedServiceIds":[]}}
        else:
            result = plans[symbol] if symbol in plans else self.rules[symbol]._choose(envelope)
            result["implementationSelection"] = result.pop("selection")
        selection = {"method":decision["method"],"selected":symbol, "modelCalled":decision["validModelSelection"],
                     "attemptedModel":decision["modelAttempted"],"policyVersion":self.pin["policyVersion"],
                     "wallNs":elapsed, "wallNsIncludingSolve":time.monotonic_ns()-started}
        if decision["validModelSelection"]:
            reply = decision["reply"]
            selection.update(completionId=reply["id"], model=reply["model"], usage=reply["usage"],
                             legal=decision["menuPruning"]["legal"], inputSha256=decision["input"]["inputSha256"],
                             weightsSha256=self.pin["weightsSha256"])
        return {**result,"selection":selection,"catalog":catalog,"dynamicDecision":decision}
