"""采集官方 HTTP 接口已经送达的读回，并生成可复查的阶段一回执。"""
import argparse
import json
import math
import os
from pathlib import Path
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, build_opener

from official_capacity import OfficialLinkAccount
from official_sim_status import NoRedirect, endpoint


class OfficialReadClient:
    def __init__(self, base_url, token):
        self.prefix = endpoint(base_url, None).removesuffix("/topology")
        if not token or not token.isascii() or any(not 32 <= ord(c) < 127 for c in token):
            raise ValueError("需要本实例的有效公开接口令牌")
        self.headers = {"X-Open-Token": token, "X-Agent-Id": "b03-om", "Accept": "application/json"}
        self.opener = build_opener(NoRedirect)
        self.log = []

    def get(self, resource):
        start = time.monotonic_ns()
        request = Request(self.prefix + resource, headers=self.headers)
        try:
            response = self.opener.open(request, timeout=6.0)
        except HTTPError as error:
            if not 400 <= error.code < 600:
                error.close()
                raise
            response = error
        with response:
            reply = json.load(response)
            http_status = response.status
        if not isinstance(reply, dict) or type(reply.get("code")) is not int:
            raise ValueError("官方回复缺少整数状态码")
        self.log.append({"resource": resource, "httpStatus": http_status,
                         "elapsedNs": time.monotonic_ns() - start, "reply": reply})
        return reply


def _data(reply, field):
    if not isinstance(reply, dict) or type(reply.get("code")) is not int or reply["code"] != 0:
        raise ValueError(f"{field} 尚未成功读回")
    if not isinstance(reply.get("data"), dict):
        raise ValueError(f"{field} 缺少数据对象")
    return reply["data"]


def collect(client, start_receipt, requested, samples=1, interval=2.0):
    if type(samples) is not int or samples < 1 or not math.isfinite(interval) or interval < 0:
        raise ValueError("取样次数须为正整数，间隔须为有限非负数")
    origin = _data(start_receipt, "启动回执")
    instance = origin.get("instanceId")
    t0 = origin.get("t0TsUs")
    if not isinstance(instance, str) or not instance or type(t0) is not int or t0 < 0:
        raise ValueError("官方启动回执缺少实例标识或 T0")
    first_request = len(client.log)
    clock = _data(client.get("/time"), "时间")
    if type(clock.get("tsUs")) is not int or clock["tsUs"] < t0:
        raise ValueError("官方时间早于该实例 T0")
    topology = _data(client.get("/topology"), "拓扑")
    if not all(isinstance(topology.get(key), list) for key in ("nodes", "links")):
        raise ValueError("拓扑缺少节点或链路列表")
    roster = _data(client.get("/services"), "业务名册").get("services")
    if not isinstance(roster, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("serviceId"), str) or not row["serviceId"]
        for row in roster
    ):
        raise ValueError("业务名册缺少有效标识")
    ids = [row["serviceId"] for row in roster]
    if requested:
        if not set(requested).issubset(ids):
            raise ValueError("请求业务未出现在已送达的名册页")
        selected = list(dict.fromkeys(requested))
    else:
        running = [row["serviceId"] for row in roster if row.get("status") == "running"]
        selected = (running or ids)[:2]
    account = OfficialLinkAccount(instance)
    records = []
    for cycle in range(samples):
        if cycle:
            time.sleep(interval)
        for service_id in selected:
            resource = "/services/" + quote(service_id, safe="")
            detail = client.get(resource)
            payload = detail.get("data")
            path = None
            if detail["code"] == 0 and isinstance(payload, dict) and payload.get("status") in {"running", "pending"}:
                path = client.get(resource + "/path")
            records.append(account.observe(instance, service_id, detail, path))
    requests = client.log[first_request:]
    for query in requests:
        data = query["reply"].get("data")
        if isinstance(data, dict) and data.get("instanceId") not in (None, instance):
            raise ValueError("采样期间官方实例已变化")
    return {
        "contract": "b03.official-observation.v1", "instanceId": instance, "t0TsUs": t0,
        "startReceipt": start_receipt,
        "identityBasis": "start receipt, server time, instance IDs when supplied",
        "nodeCount": len(topology["nodes"]), "linkCount": len(topology["links"]),
        "serviceCountOnPage": len(ids), "observedServiceIds": selected, "capacityObservations": records,
        "nominalOccupiedBpsForObservedServices": account.occupied_bps(),
        "physicalReleaseTsUs": None, "requests": requests,
    }


def _write_receipt(output, result):
    # 先写入同目录临时文件。并发复验时只有第一个完整回执获准占用目标文件名。
    with tempfile.NamedTemporaryFile(dir=output.parent, mode="w", encoding="utf-8", delete=False) as stream:
        staged = Path(stream.name)
        try:
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        os.link(staged, output)
    finally:
        staged.unlink(missing_ok=True)


def add_arguments(parser):
    parser.add_argument("--start-receipt", type=Path, required=True, help="官方启动响应 JSON，包含 instanceId 和 t0TsUs")
    parser.add_argument("--output", type=Path, required=True, help="写入新的私有回执文件")
    parser.add_argument("--base-url", default=os.getenv("B03_OPEN_BASE_URL", "http://127.0.0.1:10100"))
    parser.add_argument("--service", action="append", default=[], help="已送达名册中的业务，可重复；默认最多取两项")
    parser.add_argument("--samples", type=int, default=1, help="同一实例的取样次数")
    parser.add_argument("--interval", type=float, default=2.0, help="相邻取样间隔，单位为秒")


def execute(args):
    if args.output.exists():
        raise FileExistsError(args.output)
    client = OfficialReadClient(args.base_url, os.getenv("B03_OPEN_TOKEN", ""))
    start = json.loads(args.start_receipt.read_text(encoding="utf-8"))
    result = collect(client, start, args.service, args.samples, args.interval)
    _write_receipt(args.output, result)
    print(json.dumps({"instanceId": result["instanceId"], "nodeCount": result["nodeCount"],
                      "samples": len(result["capacityObservations"]), "calls": len(result["requests"])},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    raise SystemExit(execute(parser.parse_args()))
