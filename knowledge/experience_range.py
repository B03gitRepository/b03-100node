"""从一致的训练观测区间检索工具经验。缺证据、冲突或越出支持范围时回退。"""
from hashlib import sha256

from knowledge.experience import COLUMNS, FEATURE_VERSION
from knowledge.experience_edition import DIGEST, SCHEMA, canonical, vector_ok


MATCHING = "b03.knowledge.experience.observed-range.v1"
# 两维均取自本次先后到达的端点探针。其余六维必须完全相同。
PROBE_COLUMNS = (COLUMNS.index("unusableLinks"), COLUMNS.index("missingProbeReports"))
SCOPES = {"first-eligible-tool", "reassessment"}


def evidence_id(lower, upper, payload, scope, compared):
    identity = [MATCHING, FEATURE_VERSION, lower, upper, payload, scope, compared]
    return "EX-" + sha256(canonical(identity)).hexdigest()[:16]


class ObservedRangeEdition:
    def __init__(self, asset, symbols, semantics_sha, catalog_version):
        fields = {"schema", "matching", "featureVersion", "catalogVersion", "toolSemanticsSha256",
                  "sourceManifestSha256", "entries"}
        if (not isinstance(asset, dict) or set(asset) != fields or asset["schema"] != SCHEMA
                or asset["matching"] != MATCHING or asset["featureVersion"] != FEATURE_VERSION
                or asset["catalogVersion"] != catalog_version or not DIGEST.fullmatch(semantics_sha)
                or asset["toolSemanticsSha256"] != semantics_sha or not isinstance(asset["sourceManifestSha256"], str)
                or not DIGEST.fullmatch(asset["sourceManifestSha256"]) or not isinstance(asset["entries"], list)):
            raise ValueError("训练来源、工具版本或经验匹配协议不符")
        self.sha256 = sha256(canonical(asset)).hexdigest()
        self.entries = []
        identifiers = set()
        for row in asset["entries"]:
            fields = {"id", "lower", "upper", "payload", "support", "agreementPermille", "scope", "comparedTools"}
            if not isinstance(row, dict) or set(row) != fields:
                raise ValueError("经验区间字段错误")
            low, high = row["lower"], row["upper"]
            if (not vector_ok(low) or not vector_ok(high)
                    or any(x is None or y is None or x > y or (j not in PROBE_COLUMNS and x != y)
                           for j, (x, y) in enumerate(zip(low,high)))):
                raise ValueError("经验区间含未知值、非法边界或未登记的变化维度")
            compared, scope, payload = row["comparedTools"], row["scope"], row["payload"]
            if (scope not in SCOPES or not isinstance(compared, list)
                    or not all(isinstance(s,str) and s in symbols for s in compared) or len(compared)<2
                    or compared != sorted(set(compared)) or not isinstance(payload,dict) or set(payload)!={"tool"}
                    or payload["tool"] not in compared or type(row["support"]) is not int or row["support"]<2
                    or type(row["agreementPermille"]) is not int or row["agreementPermille"] != 1000):
                raise ValueError("对照工具、支持数或一致方向不满足经验条件")
            ident = evidence_id(low, high, payload, scope, compared)
            if ident != row["id"] or ident in identifiers:
                raise ValueError("经验编号重复或与载荷不符")
            identifiers.add(ident)
            self.entries.append((ident, tuple(low), tuple(high), scope, tuple(compared), payload["tool"], row["support"]))

    def retrieve(self, feature, legal, *, scope, max_distance, min_confidence, legal_before_conflicts=False):
        if (not vector_ok(feature) or scope not in SCOPES or type(max_distance) is not int or max_distance != 0
                or type(min_confidence) is not int or not 0 <= min_confidence <= 1000):
            raise ValueError("观测区间检索要求零外推距离、合法时点和阈值")
        def abstain(reason):
            return {"editionSha256":self.sha256, "id":None, "payload":{}, "reason":reason}

        if any(v is None for v in feature):
            return abstain("missing-decision-evidence")
        candidates = [record for record in self.entries if record[3]==scope
                      and all(a<=v<=b for v,a,b in zip(feature,record[1],record[2]))]
        if not candidates:
            return abstain("insufficient-observed-support")
        if not legal_before_conflicts and len({row[5] for row in candidates})>1:
            return abstain("conflicting-observed-support")
        allowed = set(legal)
        compatible = [row for row in candidates if allowed.issuperset(row[4])]
        if not compatible:
            return abstain("comparison-tool-not-legal")
        if len({row[5] for row in compatible})>1:
            return abstain("conflicting-observed-support")
        ident, _, _, _, _, tool, support = min(compatible,key=lambda row:(-row[6],row[0]))
        # 1000 表示已纳入的训练对照方向全同；不把它表示为预测正确率。
        return {"editionSha256":self.sha256, "id":ident, "payload":{"tool":tool}, "reason":"hit",
                "support":support, "agreementPermille":1000}
