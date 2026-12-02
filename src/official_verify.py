"""离线核验 B03 官方 HTTP 工单的授权、因果调用和名义设路结果。"""
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from urllib.parse import quote

from official_journal import digest, encode
from official_roles import confirmed_write, executable_step
from official_snapshot import segment_ids

TABLES = {"metadata": "name", "calls": "ordinal", "events": "ordinal", "orders": "id", "writes": "id"}
FILES = ("start.json", "official-conditions.json", "summary.json")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def open_db(run):
    db = sqlite3.connect((run / "official.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def manifest(run, db):
    """按主键摘要已提交的数据库行，支持 SQLite 在 WAL 与主文件之间转移页面。"""
    tables = {}
    for table, key in TABLES.items():
        sha = hashlib.sha256()
        n = 0
        for row in db.execute(f"SELECT * FROM {table} ORDER BY {key}"):
            sha.update((encode(dict(row)) + "\n").encode())
            n += 1
        tables[table] = {"rows": n, "sha256": sha.hexdigest()}
    hashes = {name: hashlib.sha256((run / name).read_bytes()).hexdigest() for name in FILES}
    return {"format": "b03.official.evidence.v1", "files": hashes, "tables": tables}


def seal(run):
    from official_observation import _write_receipt
    with closing(open_db(run)) as db:
        _write_receipt(run / "official-manifest.json", manifest(run, db))


def corroborate_order(receipt, work, instance, config, initial):
    require(receipt["workId"] == work and receipt["instanceId"] == instance, "工单归属不一致")
    snap, diag, result = (receipt[k] for k in ("snapshot", "diagnosis", "result"))
    require(diag["snapshotId"] == snap["stateVersion"] and diag["evidenceSha256"] == digest(receipt["observationTimes"]),
            "诊断与已送达观测不一致")
    observe, control = receipt["a2a"]
    require([observe["kind"], control["kind"]] == ["observe", "control_request"]
            and control["parent_message_id"] == observe["message_id"]
            and all(v["work_id"] == work and v["snapshot_id"] == snap["stateVersion"]
                    and v["task_readback_matched"] for v in (observe, control)), "OM/RC 消息链不完整")
    auth = diag["authority"]
    writable = set(auth["executableServiceIds"])
    require(not writable.intersection(auth["protectedServiceIds"]) and all(k.startswith("TSV") for k in writable),
            "可写目录含受保护或非测试业务")
    if config.get("rosterMode") == "named":
        names = set(config["initialRoster"])
        if config["includeArrivals"]:
            names.update(set(snap["requests"]) - initial)
        require(writable <= names, "工单可写业务超出约定名册")
    if config.get("writableServices") is not None:
        require(writable <= set(config["writableServices"]), "工单超出显式写入子集")
    require(not writable.intersection(config.get("protectedServices", [])), "工单写入受保护业务")
    catalog = {a["id"] for a in result["catalog"]}
    choice = result["selection"]
    selected = choice.get("selected")
    if selected is None:
        require(not writable and not choice["modelCalled"], "存在授权时遗漏策略")
    else:
        require(selected in catalog and result["audit"]["valid"], "所选工具或配置无效")
    if choice["modelCalled"]:
        require(choice["method"] == "gateway" and choice["completionId"] and choice["usage"]["prompt_tokens"] > 0
                and choice["usage"]["completion_tokens"] == 1 and selected in choice["legal"]
                and set(choice["legal"]) <= catalog and digest(choice["inputMessages"]) == choice["inputSha256"],
                "模型调用凭据、合法掩码或输入摘要不符")
    intents = {}
    for action in receipt["actions"]:
        if "body" not in action:
            continue
        sid, body = action["service"], action["body"]
        require(sid in writable and sid in result["audit"]["changedServiceIds"], "提交动作未经本工单授权")
        live = action.get("admissionSnapshot", snap)
        target = result["target"][sid]
        admissible, reason = executable_step(live, diag, sid, target)
        require(admissible and reason == action["capacityAdmission"], "容量、原 QoS 或授权未获复核")
        require(tuple(target["linkIds"]) == segment_ids(body) and (body["srcNodeId"], body["dstNodeId"]) ==
                (live["requests"][sid]["srcNodeId"], live["requests"][sid]["dstNodeId"]), "提案与提交路径不一致")
        require(body["requestId"] not in intents, "单中重复登记设路请求")
        intents[body["requestId"]] = (sid, body)
    return choice, intents


def verify(run, *, strict_source=False, source=None):
    from integrity import source_identity
    run = Path(run).resolve()
    start = json.loads((run / "start.json").read_bytes())["data"]
    cfg = json.loads((run / "official-conditions.json").read_bytes())
    summary = json.loads((run / "summary.json").read_bytes())
    instance = start["instanceId"]
    require(cfg["instance"] == summary["instance"] == instance and cfg["t0TsUs"] == summary["t0TsUs"] == start["t0TsUs"],
            "实例或启动时钟不一致")
    require(digest(cfg["sourceManifest"]) == cfg["sourceHash"], "运行来源摘要损坏")
    if strict_source:
        live = source_identity(source) if source is not None else source_identity()
        require(live == cfg["sourceManifest"], "当前源码与实际运行来源不一致")
    elif source is not None:
        raise ValueError("指定工单源码目录时需启用 --strict-source")
    data_seal = run / "official-manifest.json"
    accepted, confirmed, pending = 0, 0, []
    choices, methods, intents = Counter(), Counter(), {}
    with closing(open_db(run)) as db:
        ident = json.loads(db.execute("SELECT value FROM metadata WHERE name='identity'").fetchone()[0])
        require(ident == {"instance": instance, "t0TsUs": start["t0TsUs"]}, "数据库属于另一实例")
        if data_seal.exists():
            require(json.loads(data_seal.read_bytes()) == manifest(run, db), "原始调用、工单或文件摘要不匹配")
        elif cfg.get("evidenceManifestRequired"):
            raise ValueError("缺少本版工单封存清单")
        opening = db.execute("SELECT value FROM metadata WHERE name='opening_roster'").fetchone()
        require(opening or cfg.get("rosterMode") != "named", "缺少开局名册证据")
        initial = set(json.loads(opening[0])) if opening else set()
        calls = defaultdict(list)
        for row in db.execute("SELECT record FROM calls WHERE json_extract(record,'$.method')='POST'"):
            c = json.loads(row[0])
            if c["resource"].startswith("/services/"):
                calls[c["operation"]].append(c)
        for work, rec in db.execute("SELECT id,receipt FROM orders ORDER BY rowid"):
            choice, registrations = corroborate_order(json.loads(rec), work, instance, cfg, initial)
            methods[choice["method"]] += 1
            if choice.get("selected"):
                choices[choice["selected"]] += 1
            require(not intents.keys() & registrations.keys(), "不同工单复用了同一请求号")
            intents.update(registrations)
        sent = set()
        for row in db.execute("SELECT * FROM writes"):
            op, sid, state = (row[k] for k in ("id", "service", "state"))
            body = json.loads(row["body"])
            require(intents.get(op) == (sid, body), "设路请求与父工单不一致")
            records = calls.get(op, [])
            for n, c in enumerate(records):
                require(c["resource"] == "/services/" + quote(sid, safe="") + "/path"
                        and c["agent"] == "b03-rc" and c["body"] == body and (n == 0 or c["retryOf"] == op),
                        "下发主体、幂等号或请求体发生改变")
            if records:
                sent.add(op)
            ack = json.loads(row["acknowledgement"]) if row["acknowledgement"] else None
            if ack:
                require(any(c.get("reply") == ack for c in records), "缺少对应的原生 HTTP 受理回执")
                accepted += int(ack.get("code") == 0 and (ack.get("data") or {}).get("result") == "accepted")
            if state == "verified":
                rb = json.loads(row["readback"])
                verified = confirmed_write({"body": body, "ack": ack, "service": sid, "path": rb["path"]})
                require(verified["confirmed"] and rb["proof"]["confirmed"] and
                        rb["capacity"]["state"] == "confirmed_path", "工单声称生效但缺少一致的设备读回")
                path = db.execute("SELECT record FROM calls WHERE json_extract(record,'$.resource')=? AND "
                                  "json_extract(record,'$.method')='GET' AND json_extract(record,'$.reply.tsUs')=?",
                                  ("/services/" + quote(sid, safe="") + "/path", rb["path"]["tsUs"]))
                require(any(json.loads(v[0]).get("reply") == rb["path"] for v in path), "原始查询中找不到该读回")
                confirmed += 1
            elif state in {"intent", "dispatched", "accepted", "unconfirmed"}:
                pending.append(op)
        require(sent == set(calls), "原生下发日志存在未登记请求")
        require(set(summary["unresolvedWrites"]) == set(pending), "未完成的设路与总结不一致")
        counts = {key: db.execute("SELECT count(*) FROM " + key).fetchone()[0] for key in ("calls", "orders", "writes", "events")}
        require(counts == summary["counts"], "工单计数与总结不一致")
    return {"instance": instance, "strictSource": strict_source, "sourceHash": cfg["sourceHash"],
            "sealedEvidence": data_seal.exists(), "counts": counts, "toolChoices": dict(choices),
            "selectionMethods": dict(methods), "actualModelCalls": methods["gateway"],
            "accepted": accepted, "confirmedPaths": confirmed, "pending": pending,
            "drainComplete": not pending and not summary["unconfirmedServices"], "physicalReleaseTsUs": None}
