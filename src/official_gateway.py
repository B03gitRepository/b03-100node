"""用经验证的网关权重在冻结模型训练过的工具中选择一个动作。"""
import json
from pathlib import Path
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from frozen_policy import canonical, model_instructions, policy_observation
from official_journal import digest
from official_projection import input_limit, project
from official_sim_status import NoRedirect

PIN = Path(__file__).resolve().parents[1] / "config" / "official-model-v18.json"


def observation(snapshot, authority, evidence, config, actions, *, fast_tables=False):
    writable = set(authority["executableServiceIds"])
    protected = set(authority["protectedServiceIds"])
    state = {"now_ns": round(snapshot["observedAtSec"] * 1e9), "links": {}, "services": {}, "confirmed": {}}
    diagnosis = {"services": {}}
    for lid, link in snapshot["links"].items():
        state["links"][lid] = {"reason": "ok" if link["_online"] else "link_down",
                               "capacity_bps": link["params"]["bandwidthBps"]}
    for sid, req in snapshot["requests"].items():
        qos = req["requirement"]
        state["services"][sid] = {"fresh": True, "active": True, "revision": None, "service": {
            "src_node_id": req["srcNodeId"], "dst_node_id": req["dstNodeId"], "service_type": req["serviceType"],
            "category": req["category"], "priority": req["priority"], "required_bps": qos["bandwidthBps"],
            "delay_limit_s": qos["delayMs"] / 1000, "jitter_limit_s": qos["jitterMs"] / 1000,
            "ber_limit": qos["ber"], "loss_limit": qos["packetLossRate"]}}
        assignment = snapshot["assignments"][sid]
        if assignment:
            state["confirmed"][sid] = {"epoch": None, "configuration_evidence": {"verified": True},
                "decision": {"link_path": assignment["linkIds"], "reserved_bps": qos["bandwidthBps"],
                             "wire_bps": assignment["allocatedBps"]}}
        diagnosis["services"][sid] = {"authorized": sid in writable, "protected": sid in protected,
                                       "status": evidence["health"][sid]}
    return policy_observation(state, snapshot, {"reported_wire_bps": evidence["occupied"]},
                              diagnosis, config, actions, fast_tables=fast_tables)


def build_messages(snapshot, authority, evidence, config, catalog, pin, *, compact):
    labels = pin["symbols"]
    allowed = [a for a in catalog if a["id"] in labels and labels[a["id"]]["tool"] == a["tool"]]
    if not allowed:
        raise ValueError("该检查点与合法目录没有语义一致的工具")
    projection = None
    if compact:
        view, projection = project(snapshot, authority, evidence, config)
        obs = observation(view, authority, evidence, config, allowed, fast_tables=True)
        obs["viewScope"] = {"services": "all writable", "edges": "current and bounded alternative routes",
                            "heldWireBps": "all confirmed services", "fullState": snapshot["stateVersion"]}
    else:
        obs = observation(snapshot, authority, evidence, config, allowed)
    messages = [{"role": "system", "content": model_instructions(pin)},
                {"role": "user", "content": canonical(obs)}]
    return allowed, messages, projection


class GatewayChoice:
    def __init__(self, base_url, api_key, *, pin=PIN, compact=False):
        base = urlsplit(base_url)
        if (base.scheme not in ("http", "https") or not base.hostname or base.username or base.password
                or base.query or base.fragment or base.path.rstrip("/") not in ("", "/v1")):
            raise ValueError("模型网关需要 HTTP(S) 服务地址，可含 /v1")
        if not api_key or not api_key.isascii() or not api_key.isprintable():
            raise ValueError("须设置本队获准的模型网关凭据")
        self.url = f"{base.scheme}://{base.netloc}/v1/chat/completions"
        self.headers = {"Authorization": "Bearer " + api_key, "Content-Type": "application/json",
                        "X-Agent-Id": "b03-rc"}
        self.compact = compact
        self.pin = json.loads(Path(pin).read_bytes())
        self.opener = build_opener(NoRedirect)

    def post(self, body, *, timeout):
        req = Request(self.url, data=json.dumps(body, allow_nan=False).encode(), headers=self.headers)
        with self.opener.open(req, timeout=timeout) as response:
            return json.load(response)

    def select(self, snapshot, authority, evidence, config, catalog):
        allowed, messages, projection = build_messages(snapshot, authority, evidence, config, catalog,
                                                      self.pin, compact=self.compact)
        labels = self.pin["symbols"]
        window = None
        if self.compact:
            tokenizer = json.loads((PIN.parent / "model.json").read_bytes())["tokenizerSha256"]["tokenizer.json"]
            window = input_limit(messages, self.pin["tokenLimit"], tokenizer)
        body = {"model": self.pin["model"], "messages": messages, "temperature": 0, "max_tokens": 1,
                "logit_bias": {str(labels[a["id"]]["token"]): 100 for a in allowed}, "stream": False}
        started = time.monotonic_ns()
        out = self.post(body, timeout=60)
        text = out["choices"][0]["message"]["content"]
        if text not in {a["id"] for a in allowed}:
            raise ValueError("网关返回了训练映射和本单合法目录之外的动作")
        tokens = out.get("usage", {}).get("prompt_tokens")
        if type(tokens) is not int or tokens < 1 or tokens > self.pin["tokenLimit"]:
            raise ValueError("模型输入 token 数缺失或超过冻结版本上限")
        if window and (tokens + 1 > window["inputAndOutputAtMost"]
                       or "inputTokens" in window and tokens != window["inputTokens"]):
            raise ValueError("网关报告的 token 数与冻结分词边界不符")
        details = {} if projection is None else {"projection": projection, "inputWindow": window}
        return text, {**details, "method": "gateway", "modelCalled": True, "selected": text, "model": out.get("model"),
                      "policyVersion": self.pin["policyVersion"], "weightsSha256": self.pin["weightsSha256"],
                      "completionId": out["id"], "usage": out["usage"], "legal": [a["id"] for a in allowed],
                      "inputSha256": digest(messages), "inputMessages": messages,
                      "wallNs": time.monotonic_ns() - started}
