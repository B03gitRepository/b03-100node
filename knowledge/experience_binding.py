"""由已登记的原始资产与工具实现构建可复算的经验查询端口。"""
import hashlib
import json
from pathlib import Path

from knowledge.experience_edition import ExperienceEdition, canonical
from knowledge.experience_range import MATCHING, ObservedRangeEdition
from knowledge.experience_rule_source import BINDING_V2, live_rule_source

BINDING = "b03.knowledge.experience.binding.v1"


def rule_semantics(root, catalog, rules):
    paths = [root/"src/rule_component.py", root/"src/rule_patch.py", root/"knowledge/formulas-v1.json"]
    paths.extend(sorted((root/"src/rules").rglob("*.py")))
    files = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    return hashlib.sha256(canonical({"catalog":catalog,"rules":rules,"files":files})).hexdigest()


def require_replayable_catalog(rules):
    """沿用经验回执的独立目录核验要求，在正式选策开始前即可检查。"""
    if rules["entrypoint"] != "builtin" and rules.get("contractVersion") != "b03.rules.patch.v2":
        raise ValueError("二期经验的外部规则需提供可独立核验的 v2 工具目录")


class ExperiencePort:
    def __init__(self, components):
        binding = components.knowledge["experienceBinding"]
        assets = components.knowledge.get("provenance",{}).get("assets",{})
        if not isinstance(binding,dict) or not isinstance(binding.get("asset"),str) or binding["asset"] not in assets:
            raise ValueError("经验绑定需指向已登记的组件资产")
        raw = Path(assets[binding["asset"]]).read_bytes()
        root = Path(__file__).resolve().parents[1]
        if binding.get("schema") == BINDING_V2:
            semantics = live_rule_source(root, components.catalog, components.rules)
        else:
            # 原内置经验和带专项提供方校验的预算经验保留原语义。
            if binding.get("schema") != BINDING:
                raise ValueError("未知经验绑定或字段不完整")
            semantics = rule_semantics(root, components.catalog, components.rules)
        self._load(binding, raw, components.symbols, semantics, components.catalog["version"],
                   live_rules=components.rules)
        if self.binding_schema == BINDING and self.enabled and components.rules["entrypoint"] != "builtin":
            registered = components.rules.get("provenance", {})
            # 先按原约定校验资产结构和指纹，再检查该规则是否已绑定实际提供方。
            if (not self.rule_parameters
                    or any(registered.get(k) for k in ("assets", "distribution", "distributions"))):
                raise ValueError("在新工单上为外部规则加载经验需采用绑定实现内容的 v2 版本")

    @classmethod
    def from_receipt(cls, binding, raw, symbols, semantics, catalog_version, *, providers=None):
        port = cls.__new__(cls)
        port._load(binding,raw,symbols,semantics,catalog_version,providers=providers)
        return port

    def _load(self, binding, raw, symbols, semantics, catalog_version, *, providers=None, live_rules=None):
        fields = {"schema","asset","sha256","maxDistancePermille","minConfidencePermille"}
        if (not isinstance(binding,dict) or set(binding)-{"enabled","omLookup"}!=fields or binding["schema"] not in (BINDING, BINDING_V2)
                or type(binding.get("enabled",True)) is not bool):
            raise ValueError("未知经验绑定或字段不完整")
        for name in ("maxDistancePermille","minConfidencePermille"):
            if type(binding[name]) is not int or not 0<=binding[name]<=1000:
                raise ValueError("经验距离或置信度范围错误")
        self.raw_sha256 = hashlib.sha256(raw).hexdigest()
        if self.raw_sha256 != binding["sha256"]:
            raise ValueError("登记经验资产的 SHA-256 与实际文件不符")
        asset = json.loads(raw)
        if not isinstance(asset,dict):
            raise ValueError("经验资产须为结构化对象")
        from knowledge.rule_experience import MATCHING as BUDGET, BudgetEdition
        self.rule_parameters = asset.get("matching") == BUDGET
        if self.rule_parameters:
            if live_rules is not None:
                from knowledge.rule_experience import provider_modules, accepts
                modules = provider_modules(live_rules)
                declared = live_rules.get("provenance", {}).get("localModules", [])
                if not accepts(live_rules) or set(declared) != set(modules):
                    raise ValueError("预算经验必须绑定实际登记的规则入口与求解模块")
                src = Path(__file__).resolve().parents[1] / "src"
                providers = {name: hashlib.sha256((src / (name + ".py")).read_bytes()).hexdigest() for name in modules}
            if binding["maxDistancePermille"]!=0:
                raise ValueError("规则参数不可向观测区间外推")
            self.edition=BudgetEdition(asset,symbols,semantics,catalog_version,providers)
        elif asset.get("matching") == MATCHING:
            if binding["maxDistancePermille"] != 0:
                raise ValueError("观测区间不允许向外扩展")
            self.edition = ObservedRangeEdition(asset,symbols,semantics,catalog_version)
        else:
            self.edition = ExperienceEdition(asset,symbols,semantics)
        self.om_lookup = binding.get("omLookup")
        if "omLookup" in binding and (self.om_lookup != "applicable-ranges.v1" or
                asset.get("matching") not in (MATCHING,BUDGET) or binding["schema"] != BINDING_V2):
            raise ValueError("OM 查询接口要求按实现签名绑定的区间经验")
        self.binding_schema = binding["schema"]
        self.raw = raw
        self.semantics = semantics
        self.enabled = binding.get("enabled",True)
        self.max_distance = binding["maxDistancePermille"]
        self.min_confidence = binding["minConfidencePermille"]

    def query(self, features, legal, scope):
        if self.om_lookup and isinstance(self.edition,ObservedRangeEdition):
            return self.edition.retrieve(features["vector"],legal,scope=scope,
                                         max_distance=self.max_distance,min_confidence=self.min_confidence,
                                         legal_before_conflicts=True)
        return self.edition.retrieve(features["vector"],legal,scope=scope,
                                     max_distance=self.max_distance,min_confidence=self.min_confidence)
