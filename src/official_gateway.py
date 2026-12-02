"""用经验证的网关权重在冻结模型训练过的工具中选择一个动作。"""
import json
from pathlib import Path
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from frozen_policy import canonical, model_instructions, policy_observation
from official_journal import digest
from official_sim_status import NoRedirect

PIN = Path(__file__).resolve().parents[1] / "config" / "official-model.json"


def observation(snapshot, authority, evidence, config, actions):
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
                              diagnosis, config, actions)


class GatewayChoice:
    def __init__(self, base_url, api_key, *, pin=PIN):
        base = urlsplit(base_url)
        if (base.scheme not in ("http", "https") or not base.hostname or base.username or base.password
                or base.query or base.fragment or base.path.rstrip("/") not in ("", "/v1")):
            raise ValueError("模型网关需要 HTTP(S) 服务地址，可含 /v1")
        if not api_key or not api_key.isascii() or not api_key.isprintable():
            raise ValueError("须设置本队获准的模型网关凭据")
        self.url = f"{base.scheme}://{base.netloc}/v1/chat/completions"
        self.headers = {"Authorization": "Bearer " + api_key, "Content-Type": "application/json",
                        "X-Agent-Id": "b03-rc"}
        self.pin = json.loads(Path(pin).read_bytes())
        self.opener = build_opener(NoRedirect)

    def select(self, snapshot, authority, evidence, config, catalog):
        labels = self.pin["symbols"]
        allowed = [a for a in catalog if a["id"] in labels and labels[a["id"]]["tool"] == a["tool"]]
        if not allowed:
            raise ValueError("该检查点与合法目录没有语义一致的工具")
        obs = observation(snapshot, authority, evidence, config, allowed)
        messages = [{"role": "system", "content": model_instructions(self.pin)},
                    {"role": "user", "content": canonical(obs)}]
        body = {"model": self.pin["model"], "messages": messages, "temperature": 0, "max_tokens": 1,
                "logit_bias": {str(labels[a["id"]]["token"]): 100 for a in allowed}, "stream": False}
        req = Request(self.url, data=json.dumps(body, allow_nan=False).encode(), headers=self.headers)
        started = time.monotonic_ns()
        with self.opener.open(req, timeout=60) as response:
            out = json.load(response)
        text = out["choices"][0]["message"]["content"]
        if text not in {a["id"] for a in allowed}:
            raise ValueError("网关返回了训练映射和本单合法目录之外的动作")
        tokens = out.get("usage", {}).get("prompt_tokens")
        if type(tokens) is not int or tokens < 1 or tokens > self.pin["tokenLimit"]:
            raise ValueError("模型输入 token 数缺失或超过冻结版本上限")
        return text, {"method": "gateway", "modelCalled": True, "selected": text, "model": out.get("model"),
                      "policyVersion": self.pin["policyVersion"], "weightsSha256": self.pin["weightsSha256"],
                      "completionId": out["id"], "usage": out["usage"], "legal": [a["id"] for a in allowed],
                      "inputSha256": digest(messages), "inputMessages": messages,
                      "wallNs": time.monotonic_ns() - started}
