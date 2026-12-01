"""新经验使用规则端的内容身份。构建器与读回核验均可从已封存工单重算。"""
from copy import deepcopy
import hashlib
from pathlib import Path

from knowledge.experience_edition import canonical

BINDING_V2 = "b03.knowledge.experience.binding.v2"
SOURCE_VERSION = "b03.experience.rule-source.v2"
CORE = ("src/rule_component.py", "src/rule_patch.py", "src/b03_formulas.py", "knowledge/formulas-v1.json")


def _digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _registration(rules):
    registry = deepcopy(rules)
    provenance = registry.get("provenance", {})
    if "assets" in provenance:
        provenance["assets"] = sorted(provenance["assets"])
    return registry


def _source_files(files):
    if not all(name in files for name in CORE):
        raise ValueError("回执缺少规则运行所需的核心文件")
    return {name: sha for name, sha in files.items()
            if name in CORE or name.startswith("src/rules/") and name.endswith(".py")}


def _packages(records, scope):
    selected = {}
    for name, editable in scope.items():
        if name not in records or not isinstance(editable, list) or editable != sorted(set(editable)):
            raise ValueError("经验引用的规则发行包或可编辑模块不完整")
        record = {k:v for k,v in records[name].items() if k != "installationWheelSha256"}
        if "editableModules" in record:
            members = record["editableModules"]
            if not set(editable).issubset(members):
                raise ValueError("回执缺少规则使用的可编辑模块")
            record["editableModules"] = {key: members[key] for key in editable}
        elif editable:
            raise ValueError("普通发行包不应有可编辑模块")
        selected[name] = _digest(record)
    return selected


def _identity(catalog, rules, files, provider, records, scope):
    return _digest({"schema": SOURCE_VERSION, "catalog": catalog, "rules": _registration(rules),
                    "files": _source_files(files), "provider": provider, "packages": _packages(records, scope)})


def live_rule_source(root, catalog, rules):
    """在构建或加载经验时收集一次；选策与工单内查询不重新扫描文件。"""
    from provenance import Distributions, provider_record, sha256
    root = Path(root).resolve()
    paths = [root/name for name in CORE]
    paths.extend((root/"src/rules").rglob("*.py"))
    files = {p.relative_to(root).as_posix():sha256(p) for p in paths}
    installed = Distributions()
    requested = []
    provider = provider_record(root, rules, installed, requested)
    records = installed.collect(requested)
    scope = {name: sorted(value.get("editableModules", {})) for name, value in records.items()}
    return _identity(catalog, rules, files, provider, records, scope)


def archived_rule_source(components, proof, implementation=None):
    """按原工单的规则、文件登记和已安装发行包重算，可在仓外无插件环境使用。"""
    rules = components["rules"]
    if proof.get("activeComponents", {}).get("rules") != _registration(rules):
        raise ValueError("归档的活动规则与组件清单不符")
    files = proof["checkoutFiles"]
    if implementation is not None and _source_files(implementation) != _source_files(files):
        raise ValueError("规则代码在两份原生回执中的来源不一致")
    provider = proof["providers"]["rules"]
    registry = rules.get("provenance", {})
    if set(provider["localModules"]) != set(registry.get("localModules", [])) or set(provider["assets"]) != set(registry.get("assets", {})):
        raise ValueError("规则提供方记录与登记的模块或资产不符")
    external = rules["entrypoint"] != "builtin"
    if external:
        if provider.get("entrySha256") != components["providerModuleSha256"]["rules"]:
            raise ValueError("规则工厂入口与组件指纹不符")
        entry = provider.get("source", {}).get("checkout")
        if entry and files.get(entry) != provider["entrySha256"]:
            raise ValueError("规则工厂入口与封存代码不符")
    owner = provider.get("source", {}).get("distribution")
    roots = owner or registry.get("distributions")
    if roots and "ruleDistributionClosure" not in proof:
        raise ValueError("该回执缺少规则单独使用的发行包清单，请使用原版本核验")
    scope = proof.get("ruleDistributionClosure", {})
    if not isinstance(scope, dict) or (not roots and scope) or (owner and owner not in scope):
        raise ValueError("规则发行包清单不符合声明")
    return _identity(components["catalog"], rules, files, provider, proof["distributions"], scope)
