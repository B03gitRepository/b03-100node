"""官方工单的冻结经验旁路。用未加权 U 比较已执行动作，建议与实际投递分别留痕。"""
from collections import defaultdict
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from official_journal import digest, encode
from official_snapshot import QOS

SCHEMA = "b03.official.experience-u.v1"
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
TOKEN = re.compile(r"[A-Z][A-Z0-9_-]{0,12}\Z")
GROUP = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,95}\Z")
FRESH = {"quality_within_limits", "observed_path_quality_excess", "observed_node_offline",
         "observed_link_down"}
TOOL_FILES = {"src/official_roles.py", "src/official_route_skills.py", "src/official_path_search.py",
              "src/official_capacity.py", "src/official_snapshot.py", "src/b03_formulas.py",
              "knowledge/formulas-v1.json", "config/official-model.json"}


def semantics(source, retained, skills):
    """绑定规则代码、原模型的目录映射与本场实际打开的规则。"""
    subset = {k: v for k, v in source.items() if k in TOOL_FILES or k.startswith("src/rules/")}
    legacy = "config/official-model-v18.json"
    if legacy in source:
        subset[legacy] = source[legacy]
    if not TOOL_FILES <= subset.keys() or "src/rules/strong_tools.py" not in subset:
        raise ValueError("经验版本缺少工具语义来源")
    return digest([subset, bool(retained), skills])


def advice_catalog(snapshot, diagnosis, policy):
    from strong_tools import enumerate_actions
    result = enumerate_actions(snapshot,diagnosis["authority"],diagnosis["config"])
    if policy != "model":
        return result
    from official_gateway import PIN
    symbols = model_symbols(str(PIN))
    return [a for a in result if symbols.get(a["id"]) == a["tool"]]


@lru_cache(maxsize=1)
def model_symbols(path):
    symbols=json.loads(Path(path).read_bytes())["symbols"]
    return {label:row["tool"] for label,row in symbols.items()}


def checked_comparison(row):
    if set(row) != {"state", "tools", "group", "windowUs", "lossUs"}:
        raise ValueError("冻结对照只接收已登记的未加权字段")
    for key in ("state", "tools"):
        if not isinstance(row[key], str) or DIGEST.fullmatch(row[key]) is None:
            raise ValueError("经验状态或动作语义摘要无效")
    if not isinstance(row["group"], str) or GROUP.fullmatch(row["group"]) is None:
        raise ValueError("经验缺少来源组")
    if type(row["windowUs"]) is not int or row["windowUs"] <= 0:
        raise ValueError("对照时段必须是正的微秒数")
    losses = row["lossUs"]
    if (not isinstance(losses, dict) or len(losses) < 2 or
            any(not isinstance(a, str) or TOKEN.fullmatch(a) is None or type(u) is not int or u < 0
                for a, u in losses.items())):
        raise ValueError("需要至少两个已执行合法动作的实测未保障业务微秒")
    return row


def freeze(verified_pairs):
    """仅接收离线核验过的配对投影，去重后的安全内容决定冻结版标识。"""
    rows = {}
    for row in verified_pairs:
        check = checked_comparison(row)
        rows[encode(check)] = check
    return {"schema": SCHEMA, "comparisons": [rows[key] for key in sorted(rows)]}


def state_key(snapshot, diagnosis, catalog):
    """只比较已知链路、原需求、占用、当前权限和合法动作均相同的工单。"""
    auth = diagnosis["authority"]
    writable = sorted(auth["executableServiceIds"])
    if not writable:
        return None, "no_write_authority"
    knowledge = diagnosis.get("technicalKnowledge") or {}
    facts = knowledge.get("byService", {})
    if any(facts.get(sid, {}).get("status") not in FRESH for sid in writable):
        return None, "missing_or_stale"
    requests = snapshot["requests"]
    if (set(writable).intersection(auth["protectedServiceIds"]) or set(writable).intersection(auth["frozenHealthyServiceIds"])
            or any(sid not in requests or requests[sid].get("category") != "test" for sid in writable)):
        return None, "invalid_scope"
    nodes = [[key, item["_online"]] for key, item in sorted(snapshot["nodes"].items())]
    links = [[key, item["srcNodeId"], item["dstNodeId"], item["_online"],
              [item["params"][k] for k in QOS], diagnosis["evidence"]["occupied"][key]]
             for key, item in sorted(snapshot["links"].items())]
    services = []
    for sid, row in sorted(requests.items()):
        route = snapshot["assignments"].get(sid)
        services.append([sid, row["category"], row["srcNodeId"], row["dstNodeId"], row["serviceType"],
                         row["priority"], [row["requirement"][k] for k in QOS],
                         row.get("observedStatus"), diagnosis["evidence"]["health"][sid],
                         [route["linkIds"],route["allocatedBps"]] if route else None])
    limits = diagnosis["config"]
    comparison = [snapshot["objectiveVersion"], nodes, links, services, writable,
                  sorted(auth["protectedServiceIds"]), sorted(auth["frozenHealthyServiceIds"]),
                  auth["policyVersion"], sorted(auth["allowedMethods"]),
                  [[k,limits.get(k)] for k in ("path_limit","path_expansion_budget","search_budget",
                                                "search_service_limit","max_path_hops")],
                  sorted([[a["id"],a["tool"],a.get("pool"),a.get("budget"),a.get("stage"),
                           a["scope"]["kind"],sorted(a["scope"]["serviceIds"])]
                          for a in catalog],key=lambda a:a[0]),
                  [[s,facts[s]["status"]] for s in writable], knowledge["editionSha256"]]
    return digest(comparison), "complete"


class FrozenAdvice:
    def __init__(self, value, file_sha):
        if not isinstance(value,dict) or set(value)!={"schema","comparisons"} or value["schema"]!=SCHEMA:
            raise ValueError("未知的官方经验版")
        if not isinstance(value["comparisons"], list) or freeze(value["comparisons"])!=value:
            raise ValueError("经验记录须稳定去重与排序")
        self.sha = file_sha
        self.rows = defaultdict(list)
        for item in value["comparisons"]:
            self.rows[(item["tools"],item["state"])].append(item)

    @classmethod
    def load(cls, path, expected):
        if not isinstance(expected,str) or DIGEST.fullmatch(expected) is None:
            raise ValueError("需给出已核验经验文件的完整 SHA-256")
        raw = Path(path).read_bytes()
        if hashlib.sha256(raw).hexdigest()!=expected:
            raise ValueError("冻结经验版与指定摘要不同")
        return cls(json.loads(raw),expected),raw

    def query(self, snapshot, diagnosis, catalog, tool_sha):
        legal = {a["id"] for a in catalog}
        key, reason = state_key(snapshot,diagnosis,catalog)
        result = {"schema":SCHEMA,"editionSha256":self.sha,"toolsetSha256":tool_sha,"stateKey":key,
                  "status":reason,"recommended":None,"matchedGroups":0}
        if key is None:
            return result
        matches = self.rows.get((tool_sha,key),())
        if not matches:
            result["status"]="no_qualified_pair"
            return result
        # 每个来源在自身同状态、同时段内比较。不同来源的 U 绝对值不能直接拼到一起。
        winners=set()
        groups=set()
        for item in matches:
            loss=item["lossUs"]
            if not set(loss)<=legal:
                result["status"]="catalog_changed"
                return result
            groups.add(item["group"])
            best=min(loss.values())
            choices=[a for a,u in loss.items() if u==best]
            winners.add(choices[0] if len(choices)==1 else None)
        result["matchedGroups"]=len(groups)
        if len(winners)!=1 or None in winners:
            result["status"]="conflicting_or_tied"
        elif len(groups)<2:
            result["status"]="one_source_only"
        else:
            result.update(status="matched",recommended=winners.pop())
        return result


def attribution(result):
    selection=result["selection"]
    return {"method":selection["method"],"modelCalled":selection.get("modelCalled",False),
            "actualModelChoice":selection.get("selected") if selection.get("modelCalled") else None,
            "controllerTool":selection.get("selected"),"use":"shadow"}



def archive_edition(path, raw):
    """同实例重复启动只接受相同版本，新文件完整落盘后才出现在正式路径。"""
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        try:
            os.link(staged, path)
        except FileExistsError:
            if path.read_bytes() != raw:
                raise ValueError("当前实例的冻结经验文件发生变化")
    finally:
        staged.unlink(missing_ok=True)


def archived_advice(run, spec):
    if spec is None:
        return None
    if spec.get("schema")!=SCHEMA:
        raise ValueError("官方经验工单契约不符")
    return FrozenAdvice.load(Path(run)/"official-experience.json",spec["editionSha256"])[0]
