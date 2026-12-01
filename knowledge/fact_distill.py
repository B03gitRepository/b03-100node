"""从已核验工单事实提炼首单经验：按整窗未加权 U 比较优劣，并用下次干扰前共同生效窗口归因当步差异。"""
from collections import defaultdict
from itertools import combinations, product

from knowledge import experience_range, rule_experience
from knowledge.experience import FEATURE_VERSION
from knowledge.experience_edition import SCHEMA, canonical
from knowledge.fact_store import digest, require

FIRST = "first-eligible-tool"
COMPARISONS = {"tool": ("B", "I"), "budget": rule_experience.VALUES}


def scoped_exposure(fact, start, end):
    """在共同左闭右开区间内逐业务累计未保障业务时长，拒绝有缺口或重叠的计量数据。"""
    by_service = defaultdict(int)
    cursor = start
    for low, high, unmet in fact["slices"]:
        left, right = max(low, start), min(high, end)
        if left >= right:
            continue
        require(left == cursor and len(unmet) == len(set(unmet)), "局部计量重叠或缺失")
        for service in unmet:
            by_service[service] += right - left
        cursor = right
    require(cursor == end, "局部业务区间未覆盖完整共同窗")
    return dict(by_service)


def value(fact, kind):
    return fact["action"] if kind == "tool" else fact["budget"]


def same_decision(left, right):
    keys = ("scope", "snapshot", "prefix", "timeNs", "authority", "granted", "legal",
            "ruleSignature", "limits", "features")
    return all(left[key] == right[key] for key in keys)


def comparison(left, right, kind, noise):
    """比较同一登记实验中采用不同工具或预算的两份工单。无法判定优劣时返回原因。"""
    a, fa = left
    b, fb = right
    if a["split"] != "train" or b["split"] != "train":
        return {"reason":"not-training"}
    if (a["conditions"] != b["conditions"] or a["block"] != b["block"]
            or a["audit"]["source"] != b["audit"]["source"] or not same_decision(fa, fb)):
        return {"reason":"different-condition-prefix-or-provider"}
    if (not fa["executed"] or not fb["executed"] or fa["action"] not in fa["legal"]
            or fb["action"] not in fb["legal"] or kind == "budget" and (fa["action"],fb["action"]) != ("X","X")):
        return {"reason":"action-not-executed"}
    if any(f["confirmedNs"] is None for f in (fa,fb)):
        return {"reason":"missing-device-confirmation"}
    start = max(fa["confirmedNs"], fb["confirmedNs"])
    end = min(fa["endNs"], fb["endNs"])
    if start >= end:
        return {"reason":"empty-common-window", "startNs":start, "endNs":end}
    values = (value(fa, kind), value(fb, kind))
    qa, qb = scoped_exposure(fa,start,end), scoped_exposure(fb,start,end)
    changes = {key:qa.get(key,0)-qb.get(key,0) for key in sorted(qa.keys() | qb.keys())
               if qa.get(key,0) != qb.get(key,0)}
    delta = a["U_ns"]-b["U_ns"]
    report = {"values":list(values), "startNs":start, "endNs":end, "U_ns":[a["U_ns"],b["U_ns"]],
              "noiseNs":noise, "localDeltaNs":sum(changes.values()), "byServiceDeltaNs":changes}
    if abs(delta) <= noise:
        return dict(report, reason="within-noise")
    if not changes or (fa["target"] and fa["target"] == fb["target"]):
        return dict(report, reason="no-attributed-device-difference")
    if delta * report["localDeltaNs"] < 0:
        return dict(report, reason="conflicting-local-and-window-direction")
    return dict(report, reason="supported", winner=values[0] if delta<0 else values[1],
                attribution="service-tradeoff" if not report["localDeltaNs"] else "local-U")


def first_candidate(bundle):
    """冻结首单条目要求后续实际处置符合来源登记，保持相同的后续策略。"""
    rows = bundle["facts"]
    if not rows or rows[0]["scope"] != FIRST:
        return None
    action, _, mode = bundle["continuation"].partition("/")
    if any(row["action"] != action or mode and row["budget"] != mode for row in rows[1:] if row["executed"]):
        return None
    return rows[0]


def build_edition(objects, kind, deployment):
    """生成带适用区间和支持数的工具或预算建议。两组工单的整窗 U、噪声容差和归因明细留在准入审计记录中。"""
    require(kind in COMPARISONS, "未知首单对照类型")
    arms = COMPARISONS[kind]
    groups = defaultdict(list)
    lineage = {"schema":"b03.fact-admission.v1", "kind":kind, "pairs":[], "unpaired":[],
               "admitted":{}, "sources":{}}
    for key, bundle in objects:
        if bundle["split"] != "train" or bundle["comparison"] != kind:
            continue
        fact = first_candidate(bundle)
        if not fact or value(fact,kind) not in arms:
            lineage["unpaired"].append({"fact":key,"reason":"outside-registered-cut-or-continuation"})
            continue
        lineage["sources"][key] = {**bundle["audit"],"work":fact["work"],"snapshot":fact["snapshot"],
                                   "conditions":bundle["conditions"],"ruleSignature":fact["ruleSignature"]}
        if not deployment.compatible(bundle, fact, kind):
            lineage["unpaired"].append({"fact":key,"reason":"different-tool-semantics"})
            continue
        grouped = (bundle["family"], bundle["sourceScope"], bundle["seed"], bundle["block"], bundle["audit"]["source"])
        groups[grouped].append((key,bundle,fact))
    buckets = defaultdict(list)
    for (family, scope, seed, block, _), rows in sorted(groups.items()):
        by_arm = [[row for row in rows if value(row[2],kind)==arm] for arm in arms]
        if not all(by_arm):
            lineage["unpaired"].extend({"fact":row[0],"reason":"no-matching-arm"} for row in rows)
            continue
        noise = max([r[1]["noiseNs"] for r in rows] +
                    [abs(x[1]["U_ns"]-y[1]["U_ns"]) for arm in by_arm for x,y in combinations(arm,2)])
        for (ka,a,fa),(kb,b,fb) in product(*by_arm):
            result = comparison((a,fa),(b,fb),kind,noise)
            index = len(lineage["pairs"])
            lineage["pairs"].append(dict(result,facts=[ka,kb],works=[fa["work"],fb["work"]],
                                         seed=seed,block=block,family=family))
            if result["reason"] in {"supported","conflicting-local-and-window-direction","within-noise",
                                    "no-attributed-device-difference"} and same_decision(fa,fb):
                v=fa["features"]["vector"]
                if any(x is None for x in v):
                    continue
                fixed=tuple(x for j,x in enumerate(v) if j not in experience_range.PROBE_COLUMNS)
                buckets[family,fixed].append((index,seed,v,result))
    entries, manifest, support_by_id = [], [], {}
    for _, rows in sorted(buckets.items()):
        winners = {r.get("winner") for _,_,_,r in rows}
        if len(winners) != 1 or None in winners or len({seed for _,seed,_,_ in rows}) < 2:
            continue
        winner = next(iter(winners))
        columns = list(zip(*(v for _,_,v,_ in rows)))
        low, high = [min(col) for col in columns], [max(col) for col in columns]
        seeds = {seed for _,seed,_,_ in rows}
        payload = {"tool":winner} if kind=="tool" else {"targetTool":"X","parameters":{"perTierSearchBudget":winner}}
        if kind=="tool":
            ident=experience_range.evidence_id(low,high,payload,FIRST,list(arms))
            compared={"comparedTools":list(arms)}
        else:
            ident=rule_experience.parameter_id(low,high,payload)
            compared={"comparedValues":list(arms)}
        support_by_id.setdefault(ident,set()).update(seeds)
        if ident not in lineage["admitted"]:
            entries.append({"id":ident,"lower":low,"upper":high,"scope":FIRST,"payload":payload,
                            **compared,"support":0,"agreementPermille":1000})
            lineage["admitted"][ident]=[]
        lineage["admitted"][ident].extend(i for i,_,_,_ in rows)
        for _,_,v,r in rows:
            manifest.append({"features":v,"values":r["values"],"U_ns":r["U_ns"],"noiseNs":r["noiseNs"],
                             "localDeltaNs":r["localDeltaNs"],"attribution":r["attribution"],"winner":winner})
    for entry in entries:
        entry["support"]=len(support_by_id[entry["id"]])
    asset={"schema":SCHEMA,"matching":experience_range.MATCHING if kind=="tool" else rule_experience.MATCHING,
           "featureVersion":FEATURE_VERSION,"catalogVersion":deployment.catalog["version"],
           "toolSemanticsSha256":deployment.semantics,"sourceManifestSha256":digest(sorted(manifest,key=canonical)),
           "entries":sorted(entries,key=lambda x:x["id"])}
    if kind=="budget":
        asset["providerSha256"]=deployment.providers
        rule_experience.BudgetEdition(asset,deployment.catalog["symbols"],deployment.semantics,deployment.catalog["version"],deployment.providers)
    else:
        experience_range.ObservedRangeEdition(asset,deployment.catalog["symbols"],deployment.semantics,deployment.catalog["version"])
    lineage["projection"]=sorted(manifest,key=canonical)
    return asset,lineage
