"""校验冻结经验版格式，并在条件匹配的条目中按特征距离检索建议。"""
import hashlib
import json
import re

from knowledge.experience import COLUMNS, FEATURE_VERSION

SCHEMA = "b03.knowledge.experience.v1"
DIGEST = re.compile(r"[0-9a-f]{64}\Z")

def canonical(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()

def vector_ok(values):
    return isinstance(values,list) and len(values)==len(COLUMNS) and all(
        v is None or type(v) is int and 0<=v<=1000 for v in values)

def entry_id(vector,payload,scope,compared):
    return "EX-"+hashlib.sha256(canonical([FEATURE_VERSION,vector,payload,scope,compared])).hexdigest()[:16]

class ExperienceEdition:
    def __init__(self, asset, symbols, semantics_sha, *, max_path_limit=None):
        required={"schema","featureVersion","catalogVersion","toolSemanticsSha256","sourceManifestSha256","entries"}
        if (not isinstance(asset,dict) or set(asset)!=required or asset["schema"]!=SCHEMA or asset["featureVersion"]!=FEATURE_VERSION
                or asset["catalogVersion"]!="b03.tools.v1" or not DIGEST.fullmatch(semantics_sha)
                or asset["toolSemanticsSha256"]!=semantics_sha or not DIGEST.fullmatch(asset["sourceManifestSha256"])
                or not isinstance(asset["entries"],list)):
            raise ValueError("经验版、特征版、工具语义或来源摘要不一致")
        self.sha256=hashlib.sha256(canonical(asset)).hexdigest()
        self.entries=[]
        seen=set()
        for row in asset["entries"]:
            if not isinstance(row,dict) or set(row)!={"id","vector","payload","support","confidencePermille","scope","comparedTools"} or not vector_ok(row["vector"]):
                raise ValueError("经验条目字段或特征范围错误")
            scope=row["scope"]
            compared=row["comparedTools"]
            if (scope not in ("first-eligible-tool","reassessment") or not isinstance(compared,list)
                    or not compared or not all(isinstance(s,str) and s in symbols for s in compared)
                    or compared!=sorted(set(compared))):
                raise ValueError("经验的决策阶段或对照工具范围不合法")
            payload=row["payload"]
            if not isinstance(payload,dict) or not payload or payload.keys()-{"tool","pathLimit"}:
                raise ValueError("经验载荷仅支持登记工具及有界路径数")
            if "tool" in payload and payload["tool"] not in compared:
                raise ValueError("经验建议超出经对照的工具范围")
            if "pathLimit" in payload and (type(payload["pathLimit"]) is not int or type(max_path_limit) is not int or not 1<=payload["pathLimit"]<=max_path_limit):
                raise ValueError("路径数提示超出本规则登记的路径上限")
            if (type(row["support"]) is not int or row["support"]<1 or type(row["confidencePermille"]) is not int
                    or not 0<=row["confidencePermille"]<=1000 or row["id"]!=entry_id(row["vector"],payload,scope,compared)
                    or row["id"] in seen):
                raise ValueError("经验编号、支持数或置信度不合法")
            seen.add(row["id"])
            self.entries.append((row["id"],tuple(row["vector"]),dict(payload),row["support"],row["confidencePermille"],scope,tuple(compared)))

    def retrieve(self, feature, legal, *, scope, max_distance, min_confidence):
        if (scope not in ("first-eligible-tool","reassessment") or not vector_ok(feature) or type(max_distance) is not int or not 0<=max_distance<=1000
                or type(min_confidence) is not int or not 0<=min_confidence<=1000):
            raise ValueError("检索向量或阈值非法")
        legal=set(legal)
        candidates=[]
        for ident,vec,payload,support,confidence,phase,compared in self.entries:
            if scope!=phase:
                continue
            if any((x is None)!=(v is None) for x,v in zip(feature,vec)):continue
            diffs=[abs(a-b) for a,b in zip(feature,vec) if a is not None]
            if not diffs:continue
            total=sum(diffs)
            if total>max_distance*len(diffs):continue
            candidates.append((total/len(diffs),ident,payload,support,confidence,compared))
        def fallback(reason):return {"editionSha256":self.sha256,"id":None,"payload":{},"reason":reason}
        if not candidates:return fallback("no-matching-experience")
        nearest=min(r[0] for r in candidates)
        top=[r for r in candidates if r[0]==nearest]
        if any(row[2]!=top[0][2] for row in top[1:]):return fallback("ambiguous-nearest")
        _,ident,payload,support,confidence,compared=min(top,key=lambda r:r[1])
        if confidence<min_confidence:return fallback("low-confidence")
        if "tool" in payload and payload["tool"] not in legal:return fallback("tool-not-legal")
        if not legal.issuperset(compared):return fallback("comparison-tool-not-legal")
        return {"editionSha256":self.sha256,"id":ident,"payload":dict(payload),"reason":"hit",
                "distancePermille":nearest,"support":support,"confidencePermille":confidence}
