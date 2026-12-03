"""从已送达的完整工单构造冻结模型的局部观测，完整事实保存在同张工单。"""
import hashlib
import os
from pathlib import Path

from b03.solver import candidate_paths
from official_journal import digest

VERSION = "b03.official.writable-corridors.v1"


def project(snapshot, authority, evidence, config):
    writable = sorted(authority["executableServiceIds"])
    known_links = set()
    known_nodes = set()
    paths_by_service = {}
    for sid in writable:
        req = snapshot["requests"][sid]
        known_nodes.update((req["srcNodeId"], req["dstNodeId"]))
        installed = snapshot["assignments"][sid]
        if installed:
            known_links.update(installed["linkIds"])
        paths, search = candidate_paths(snapshot["nodes"], snapshot["links"], req, config)
        paths_by_service[sid] = {"paths": [x["linkIds"] for x in paths], "search": search}
        for path in paths:
            known_links.update(path["linkIds"])
    for lid in known_links:
        link = snapshot["links"][lid]
        known_nodes.update((link["srcNodeId"], link["dstNodeId"]))

    nodes, links = sorted(known_nodes), sorted(known_links)
    view = dict(snapshot, nodes={k: snapshot["nodes"][k] for k in nodes},
                links={k: snapshot["links"][k] for k in links},
                requests={k: snapshot["requests"][k] for k in writable},
                assignments={k: snapshot["assignments"][k] for k in writable})
    meta = {"version": VERSION, "sourceSnapshot": snapshot["stateVersion"],
            "sourceConfig": snapshot["configVersion"], "serviceIds": writable,
            "nodeIds": nodes, "linkIds": links, "boundedRoutes": paths_by_service,
            "allServiceCount": len(snapshot["requests"]), "allLinkCount": len(snapshot["links"]),
            "allNodeCount": len(snapshot["nodes"]), "loadSource": "all_confirmed_services",
            "sourceEvidenceSha256": digest([snapshot, authority, evidence])}
    return view, meta


def input_limit(messages, limit, expected_tokenizer):
    # Qwen2.5 的字节级 BPE 最坏每个 UTF-8 字节一个 token。包含聊天模板和一个输出符号。
    chat = "".join("<|im_start|>" + m["role"] + "\n" + m["content"] + "<|im_end|>\n"
                   for m in messages) + "<|im_start|>assistant\n"
    upper = len(chat.encode("utf-8")) + 1
    if upper <= limit:
        return {"method": "qwen2-byte-upper-bound", "inputAndOutputAtMost": upper}
    filename = os.getenv("B03_OFFICIAL_TOKENIZER")
    if not filename:
        raise ValueError("输入字节上界超过窗口，需配置与冻结权重对应的 B03_OFFICIAL_TOKENIZER 才能核实长度")
    try:
        from tokenizers import Tokenizer
    except ImportError as exc:
        raise ValueError("核实长输入需要已安装的 tokenizers 分词运行库") from exc
    raw = Path(filename).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_tokenizer:
        raise ValueError("分词器摘要与冻结版本不符")
    count = len(Tokenizer.from_str(raw.decode("utf-8")).encode(chat, add_special_tokens=False).ids)
    if count + 1 > limit:
        raise ValueError(f"本张工单完整投影需要 {count}+1 token，超过 {limit}")
    return {"method": "pinned-qwen2-tokenizer", "inputTokens": count, "inputAndOutputAtMost": count + 1}
