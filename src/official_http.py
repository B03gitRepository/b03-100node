"""官方参赛 HTTP 客户端。所有请求使用实例令牌；重试保留原操作的关联号。"""
import http.client
import json
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from official_sim_status import NoRedirect, endpoint


class OfficialReadClient:
    def __init__(self, base_url, token, *, agent="b03-om", record=None, attempts=4, sleep=time.sleep):
        self.prefix = endpoint(base_url, None).removesuffix("/topology")
        if not token or not token.isascii() or any(not 32 <= ord(c) < 127 for c in token):
            raise ValueError("需要本实例的有效公开接口令牌")
        if not agent or len(agent) > 64 or not agent.isascii() or not agent.isprintable():
            raise ValueError("智能体标识须为不超过 64 个可打印 ASCII 字符")
        if type(attempts) is not int or not 1 <= attempts <= 8:
            raise ValueError("重试次数须在 1 至 8 之间")
        self.headers = {"X-Open-Token": token, "X-Agent-Id": agent, "Accept": "application/json"}
        self.opener = build_opener(NoRedirect)
        self.record = record
        self.attempts = attempts
        self.sleep = sleep
        self.log = []

    def get(self, resource):
        return self._request(resource)

    def submit(self, resource, body, *, resume=False):
        request_id = body.get("requestId")
        if not isinstance(request_id, str) or not request_id or len(request_id) > 64:
            raise ValueError("设路或启动须先登记 1–64 个字符的 requestId")
        return self._request(resource, body, previously_sent=resume)

    def _request(self, resource, body=None, *, previously_sent=False):
        if not resource.startswith("/") or resource.startswith("//") or "#" in resource:
            raise ValueError("需要官方接口相对路径")
        intent = None if body is None else json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        operation = uuid.uuid4().hex if body is None else body["requestId"]
        method = "GET" if body is None else "POST"
        route_write = method == "POST" and resource.startswith("/services/") and resource.endswith("/path")
        # 百节点设备可能在请求发出十秒后才返回确认。查询和启动仍用原响应期限。
        timeout = 20.0 if route_write else 6.0
        for index in range(self.attempts):
            retry = index > 0 or previously_sent
            headers = dict(self.headers, **{"X-Request-Id": operation})
            if intent is not None:
                headers["Content-Type"] = "application/json"
            if retry:
                headers["X-Retry-Of"] = operation
            request = Request(self.prefix + resource, data=intent, headers=headers, method=method)
            began = time.monotonic_ns()
            row = {"resource": resource, "method": method, "agent": self.headers["X-Agent-Id"],
                   "operation": operation, "attempt": index + 1, "retryOf": operation if retry else None,
                   "sentEpochUs": time.time_ns() // 1000, "responseTimeoutSeconds": timeout}
            if body is not None:
                row["body"] = body
            reply = None
            fault = None
            try:
                try:
                    response = self.opener.open(request, timeout=timeout)
                except HTTPError as error:
                    if not 400 <= error.code < 600:
                        error.close()
                        raise
                    response = error
                with response:
                    row["httpStatus"] = response.status
                    reply = json.load(response)
                if not isinstance(reply, dict) or type(reply.get("code")) is not int:
                    raise ValueError("官方回复缺少整数状态码")
                row["reply"] = reply
            except (URLError, OSError, http.client.HTTPException) as error:
                fault = error
                row["fault"] = type(error).__name__
            finally:
                row["receivedEpochUs"] = time.time_ns() // 1000
                row["elapsedNs"] = time.monotonic_ns() - began
                if self.record is None:
                    self.log.append(row)
                else:
                    self.record(row)
            if route_write and fault is not None:
                # 网络中断时，设备可能已开始执行。先交还工单，由 OM 读回后再决定是否重试。
                raise ConnectionError(f"官方 {method} {resource} 的回执未到") from fault
            transient = fault is not None or reply["code"] == 1005
            if body is None and reply is not None and reply["code"] == 2003:
                transient = True
            if not transient or index + 1 == self.attempts:
                if fault is not None:
                    raise ConnectionError(f"官方 {method} {resource} 的回执未到") from fault
                return reply
            self.sleep(min(4.0, 0.5 * 2 ** index))
