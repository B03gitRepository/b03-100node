"""经验版的有界规则参数。只接受同优先级搜索预算，不改变权限、需求或全单求解上限。"""
from hashlib import sha256
from time import perf_counter_ns

from knowledge.experience import FEATURE_VERSION
from knowledge.experience_edition import DIGEST, SCHEMA, canonical, vector_ok
from knowledge.experience_range import PROBE_COLUMNS

MATCHING = "b03.knowledge.experience.search-budget.v1"
CONSUMER = "b03.rules.experience.search-budget.v1"
ROW = "b03.knowledge.rule-parameter.v1"
MODULES = ("collab_patch_rule", "experience_budget_rule")
VALUES = ("reserve-within-priority", "shared")
VERSIONED_MODULES = ("collab_budget_v1", "experience_budget_v1")


def provider_modules(registration):
    if registration.get("entrypoint") == "experience_budget_v1:build_rules":
        return VERSIONED_MODULES
    return MODULES


def parameter_id(lower, upper, payload):
    identity = [MATCHING, FEATURE_VERSION, "first-eligible-tool", lower, upper, payload, list(VALUES)]
    return "EX-" + sha256(canonical(identity)).hexdigest()[:16]


def budget_mode(payload):
    if (not isinstance(payload, dict) or set(payload) != {"targetTool", "parameters"}
            or payload["targetTool"] != "X" or not isinstance(payload["parameters"], dict)
            or set(payload["parameters"]) != {"perTierSearchBudget"}):
        raise ValueError("规则参数载荷仅支持 X 的同优先级搜索预算")
    mode = payload["parameters"]["perTierSearchBudget"]
    if mode not in VALUES:
        raise ValueError("未登记的搜索预算分配模式")
    return mode


class BudgetEdition:
    def __init__(self, asset, symbols, semantics, catalog_version, providers):
        fields = {"schema", "matching", "featureVersion", "catalogVersion", "toolSemanticsSha256",
                  "sourceManifestSha256", "providerSha256", "entries"}
        if (set(asset) != fields or asset["schema"] != SCHEMA or asset["matching"] != MATCHING
                or asset["featureVersion"] != FEATURE_VERSION or asset["catalogVersion"] != catalog_version
                or "X" not in symbols or asset["toolSemanticsSha256"] != semantics or not DIGEST.fullmatch(semantics)
                or not isinstance(asset["sourceManifestSha256"],str) or not DIGEST.fullmatch(asset["sourceManifestSha256"])
                or not isinstance(providers, dict) or set(providers) not in (set(MODULES), set(VERSIONED_MODULES))
                or any(not isinstance(x,str) or not DIGEST.fullmatch(x) for x in providers.values())
                or asset["providerSha256"] != providers or not isinstance(asset["entries"],list)):
            raise ValueError("规则经验的来源、目录或实际提供方指纹不匹配")
        self.sha256 = sha256(canonical(asset)).hexdigest()
        self.entries = {}
        for row in asset["entries"]:
            fields = {"id","lower","upper","scope","payload","support","agreementPermille","comparedValues"}
            if not isinstance(row,dict) or set(row) != fields:
                raise ValueError("不完整的规则参数经验条目")
            lo,hi=row["lower"],row["upper"]
            if (not vector_ok(lo) or not vector_ok(hi) or any(a is None or b is None or a>b
                    or i not in PROBE_COLUMNS and a!=b for i,(a,b) in enumerate(zip(lo,hi)))
                    or row["scope"]!="first-eligible-tool" or row["comparedValues"]!=list(VALUES)
                    or type(row["support"]) is not int or row["support"]<2 or type(row["agreementPermille"]) is not int
                    or row["agreementPermille"]!=1000):
                raise ValueError("规则经验缺少独立训练种子、证据区间或一致的受控对照")
            mode = budget_mode(row["payload"])
            key = parameter_id(lo,hi,row["payload"])
            if row["id"]!=key or key in self.entries:
                raise ValueError("规则经验编号与来源参数不符")
            self.entries[key]=(tuple(lo),tuple(hi),mode,row["support"])

    def retrieve(self, feature, legal, *, scope, max_distance, min_confidence):
        if (not vector_ok(feature) or scope not in ("first-eligible-tool","reassessment")
                or type(max_distance) is not int or max_distance!=0 or type(min_confidence) is not int
                or not 0<=min_confidence<=1000):
            raise ValueError("规则经验需合法的零外推检索")
        empty={"editionSha256":self.sha256,"id":None,"payload":{}}
        if any(v is None for v in feature):
            return dict(empty,reason="missing-decision-evidence")
        if "X" not in legal:
            return dict(empty,reason="target-tool-not-legal")
        matches=[(key,mode,support) for key,(lo,hi,mode,support) in self.entries.items()
                 if scope=="first-eligible-tool" and all(a<=v<=b for v,a,b in zip(feature,lo,hi))]
        if not matches:
            return dict(empty,reason="insufficient-observed-support")
        if len({x[1] for x in matches})!=1:
            return dict(empty,reason="conflicting-observed-support")
        key,mode,support=min(matches,key=lambda r:(-r[2],r[0]))
        return {"editionSha256":self.sha256,"id":key,"reason":"hit","payload":{"targetTool":"X","parameters":{"perTierSearchBudget":mode}},
                "support":support,"agreementPermille":1000}


def accepts(registration):
    options=registration.get("options",{})
    return (registration.get("entrypoint") in ("experience_budget_rule:build_rules","experience_budget_v1:build_rules")
            and registration.get("contractVersion")=="b03.rules.patch.v2" and options.get("acceptKnowledge") is True
            and options.get("experienceContract")==CONSUMER and "X" in options.get("customTools",{}))


def projection(result, registration, selected):
    if not accepts(registration) or selected!="X" or result["reason"]!="hit":
        return None
    mode=budget_mode(result["payload"])
    return {"schema":ROW,"editionSha256":result["editionSha256"],"id":result["id"],
            "targetTool":"X","parameters":{"perTierSearchBudget":mode}}


def combined_context(technical, extra):
    if extra is None:
        return technical
    base=[] if technical is None else technical
    if any(r["id"]==extra["id"] for r in base):
        raise ValueError("技术条目与经验条目的编号冲突")
    return [*base,extra]


def deliver(report, registration, selected, bound):
    start=perf_counter_ns()
    extra=projection(report["result"],registration,selected)
    if extra is not None:
        bound["knowledgeContext"]=combined_context(bound.get("knowledgeContext"),extra)
    report["ruleDelivery"]={"selected":selected,"row":extra,"prepareNs":perf_counter_ns()-start}


def check_consumption(row, registration, patch, *, replay=False):
    extra=row["row"]
    selected=row["selected"]
    if selected!="X" or not accepts(registration):
        if extra is not None:raise ValueError("规则参数投递给了未启用的动作")
        return {"effective":None,"used":[]}
    if not patch:
        raise ValueError("核验规则是否采用经验参数时，缺少本次求解的配置补丁")
    msg,reply=patch["input"],patch["output"]
    actual_rows=[v for v in msg.get("knowledgeContext",[]) if v.get("schema")==ROW]
    if actual_rows != ([extra] if extra else []):
        raise ValueError("规则收到的参数与本工单投递不符")
    mode=extra["parameters"]["perTierSearchBudget"] if extra else "shared"
    used=[extra["id"]] if extra else []
    audit=reply["audit"]
    if (audit["budgetMode"]!=mode or audit.get("ruleExperienceUsed")!=used
            or any(ident not in audit["usedKnowledge"] for ident in used)):
        raise ValueError("登记的经验编号与实际求解参数不符")
    if replay:
        # 使用封存的通用搜索算法独立重算真实补丁及展开量，逐项核对实际作用。
        if provider_modules(registration) == VERSIONED_MODULES:
            from collab_budget_v1 import Router
        else:
            from collab_patch_rule import Router
        expected=Router(mode).solve_action(msg)
        expected["audit"]["usedKnowledge"].extend(used)
        expected["audit"]["ruleExperienceUsed"]=used
        if expected!=reply:raise ValueError("由原快照和实际参数重算的规则补丁或展开数与回执不符")
    return {"effective":mode,"used":used}


def record_consumption(report, registration, audit):
    start=perf_counter_ns()
    row=report["ruleDelivery"]
    row["consumption"]=check_consumption(row,registration,audit.get("rulePatch"))
    row["auditNs"]=perf_counter_ns()-start
