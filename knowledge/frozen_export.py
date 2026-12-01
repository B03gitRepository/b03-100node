"""生成可独立分发的冻结经验部署包（含冻结资产与开/关配置），运行时无需访问原事实库。"""
from copy import deepcopy
import hashlib
from pathlib import Path
import json
import os
import tempfile

from component_config import read_manifest
from knowledge.experience_edition import canonical, DIGEST
from knowledge.experience_rule_source import CORE, live_rule_source, BINDING_V2
from knowledge.fact_store import atomic, digest, file_sha, read, publication_lock, require
from knowledge.rule_experience import VERSIONED_MODULES, accepts

ROOT = Path(__file__).resolve().parents[1]


class Deployment:
    def __init__(self, profile, kind):
        self.profile = Path(profile)
        self.manifest = read_manifest(self.profile)
        self.rules, self.catalog = self.manifest["rules"], self.manifest["catalog"]
        self.semantics = live_rule_source(ROOT,self.catalog,self.rules)
        paths = [ROOT/x for x in CORE] + list((ROOT/"src/rules").rglob("*.py"))
        self.core = digest({f.relative_to(ROOT).as_posix():file_sha(f) for f in paths})
        self.providers={}
        if kind=="budget":
            require(accepts(self.rules) and set(self.rules["provenance"]["localModules"])==set(VERSIONED_MODULES),
                    "新预算版需要登记的预算提供方")
            self.providers={name:file_sha(ROOT/"src"/(name+".py")) for name in VERSIONED_MODULES}

    def compatible(self, bundle, fact, kind):
        c=bundle["contract"]
        if c["catalog"]!=self.catalog or c["coreSha256"]!=self.core:
            return False
        if kind=="tool":
            return fact["ruleSignature"]==self.semantics
        # 训练驱动仅切换首次预算；部署驱动从 RC 取同一个枚举值，底层 Router 源码逐字节一致。
        original=c["solverModules"]
        return (set(original)=={"collab_patch_rule","training_first_budget"}
                and original["collab_patch_rule"]==self.providers["collab_budget_v1"]
                and original["training_first_budget"]=="5559acab7ebd4c43bcea346f0b139072be1f2b61b7c9a2a203bff4522fc82524"
                and c["version"]==self.rules["contractVersion"]
                and c["customTools"]==self.rules["options"]["customTools"]
                and fact["action"]=="X")


def freeze(store, asset, lineage):
    raw=canonical(asset)
    pin=hashlib.sha256(raw).hexdigest()
    home=Path(store)/"editions"/pin
    with publication_lock(Path(store)):
        for path,data in ((home/"experience.json",raw),(home/"lineage"/(digest(lineage)+".json"),canonical(lineage))):
            if path.exists():
                require(path.read_bytes()==data,"不可变版本的同名文件内容不符")
            else:
                atomic(path,data)
    return pin


def checked_edition(store,pin):
    require(isinstance(pin,str) and DIGEST.fullmatch(pin), "冻结版编号无效")
    p=Path(store)/"editions"/pin/"experience.json"
    require(p.is_file() and file_sha(p)==pin,"冻结版缺失或摘要不符")
    return p


def export(store, pin, profile, directory):
    edition=checked_edition(store,pin)
    asset=read(edition)
    kind="budget" if "providerSha256" in asset else "tool"
    deployment=Deployment(profile,kind)
    require(asset["toolSemanticsSha256"]==deployment.semantics,"冻结版与部署规则不符")
    cfg=deepcopy(deployment.manifest)
    directory=Path(directory).resolve()
    directory.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
        staging=Path(tmp)/"kit"
        staging.mkdir()
        def carry(path):
            path=Path(path)
            require(path.is_file(),"便携配置需要可校验的单文件资产")
            name="assets/"+path.name
            data=path.read_bytes()
            target=staging/name
            if target.exists():
                require(data==target.read_bytes(),"导出资产重名且内容不同")
            else:
                atomic(target,data)
            return name
        cfg["knowledge"]["source"]=carry(cfg["knowledge"]["source"])
        for name in ("knowledge","rules","model","simulator"):
            assets=cfg[name].get("provenance",{}).get("assets",{})
            for key,path in list(assets.items()):
                assets[key]=carry(path)
        knowledge=cfg["knowledge"]
        assets=knowledge.setdefault("provenance",{}).setdefault("assets",{})
        require("experience" not in assets and "experienceBinding" not in knowledge,"部署基底应由未绑定经验的配置产生")
        assets["experience"]=carry(edition)
        knowledge["experienceBinding"]={"schema":BINDING_V2,"asset":"experience","sha256":pin,
            "maxDistancePermille":0,"minConfidencePermille":1000,"omLookup":"applicable-ranges.v1","enabled":True}
        atomic(staging/"on.json",canonical(cfg))
        knowledge["experienceBinding"]["enabled"]=False
        atomic(staging/"off.json",canonical(cfg))
        files={p.relative_to(staging).as_posix():file_sha(p) for p in sorted(staging.rglob("*")) if p.is_file()}
        index={"schema":"b03.frozen-experience-kit.v1","editionSha256":pin,"rulesSha256":deployment.semantics,"files":files}
        atomic(staging/"DEPENDENCIES.json",canonical(index))
        check_kit(staging,pin)
        if directory.exists():
            require(read(directory/"DEPENDENCIES.json")==index,"目标目录已有不同冻结版")
            check_kit(directory,pin)
        else:
            os.rename(staging,directory)
    return index


def check_kit(directory, pin=None):
    root=Path(directory).resolve(strict=True)
    index=read(root/"DEPENDENCIES.json")
    require(index.get("schema")=="b03.frozen-experience-kit.v1" and (pin is None or pin==index["editionSha256"]),
            "冻结版导出清单或外部指定摘要不符")
    files=index["files"]
    require({"on.json","off.json","assets/experience.json"}<=files.keys(),"缺少冻结版或开关配置")
    require({p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}==set(files)|{"DEPENDENCIES.json"},
            "文件清单与实际便携包不符")
    for name,sha in files.items():
        p=root/name
        require(not Path(name).is_absolute() and p.resolve(strict=True).is_relative_to(root)
                and not p.is_symlink() and DIGEST.fullmatch(sha) and file_sha(p)==sha,"导出成员损坏："+name)
    on,off=read(root/"on.json"),read(root/"off.json")
    a,b=on["knowledge"]["experienceBinding"],off["knowledge"]["experienceBinding"]
    require(a.pop("enabled") is True and b.pop("enabled") is False and on==off
            and files["assets/experience.json"]==index["editionSha256"]==a["sha256"],"开关配置或版本摘要不同")
    references = {on["knowledge"]["source"]}
    for component in ("knowledge","model","rules","simulator"):
        references.update(on[component].get("provenance",{}).get("assets",{}).values())
    require(references==set(files)-{"on.json","off.json"}
            and on["knowledge"]["provenance"]["assets"].get(a["asset"])=="assets/experience.json",
            "配置中的资产必须完整来自便携包")
    require(read(root/"assets/experience.json")["toolSemanticsSha256"]==index["rulesSha256"],"便携包规则来源不符")
    return index
