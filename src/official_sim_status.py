"""通过 B03 官方 HTTP 公开接口查询场景就绪状态与指定业务的生效路径。"""
import argparse
from http.client import HTTPException, IncompleteRead
import json
import math
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


WAIT_STATES = {
    1005: "rate_limited",
    2001: "scene_not_running",
    2002: "scene_initializing",
    2003: "path_adjusting",
}
SUCCESS_STATES = {"scene_ready", "path_confirmed"}
API_PREFIX = "/api/open/v1"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # 访问令牌仅发往当前配置的服务地址，关闭自动重定向避免令牌跨主机发送。
        return None


def endpoint(base_url, service_id):
    base = urlsplit(base_url)
    if (base.scheme not in {"http", "https"} or not base.hostname or base.username is not None
            or base.password is not None or base.query or base.fragment
            or base.path.rstrip("/") not in {"", API_PREFIX}):
        raise ValueError("expected an HTTP(S) simulator origin, optionally ending in /api/open/v1")
    if service_id is not None and (not service_id.strip() or service_id in {".", ".."}):
        raise ValueError("invalid service ID")
    resource = "/topology" if service_id is None else "/services/" + quote(service_id, safe="") + "/path"
    return f"{base.scheme}://{base.netloc}{API_PREFIX}{resource}"


def classify(reply, service_id, expected_path):
    if not isinstance(reply, dict) or type(reply.get("code")) is not int:
        raise ValueError("missing integer response code")
    code = reply["code"]
    record = {"code": code, "time": reply.get("time"), "tsUs": reply.get("tsUs")}
    if code != 0:
        state = WAIT_STATES.get(code, "api_error")
        if code == 2003 and service_id is None:
            state = "unexpected_status"
        return dict(record, state=state)
    data = reply.get("data")
    if not isinstance(data, dict):
        raise ValueError("success response lacks data")
    if service_id is None:
        if not all(isinstance(data.get(key), list) for key in ("nodes", "links")):
            raise ValueError("topology response lacks node or link list")
        return dict(record, state="scene_ready", nodes=len(data["nodes"]), links=len(data["links"]))
    if (data.get("serviceId") != service_id or not isinstance(data.get("pathId"), str)
            or not data["pathId"].strip() or not isinstance(data.get("segments"), list)):
        raise ValueError("path response lacks the requested service, path ID or segment list")
    if expected_path is not None and data["pathId"] != expected_path:
        return dict(record, state="path_mismatch", observedPathId=data["pathId"], expectedPathId=expected_path)
    return dict(record, state="path_confirmed", path=data)


def read_status(url, token, service_id, expected_path, wait_seconds):
    headers = {"Accept": "application/json", "X-Open-Token": token, "X-Agent-Id": "b03-status"}
    fault_retry_id = None
    opener = build_opener(NoRedirect)
    started = time.monotonic()
    deadline = started + wait_seconds
    attempts = 0
    delay = 0.25
    while True:
        remaining = deadline - time.monotonic()
        if attempts and remaining <= 0:
            break
        timeout = min(6.0, remaining) if wait_seconds else 6.0
        attempts += 1
        request = Request(url, headers=headers)
        if fault_retry_id is not None:
            request.add_header("X-Retry-Of", fault_retry_id)
        retryable_fault = False
        try:
            with opener.open(request, timeout=max(0.001, timeout)) as response:
                result = classify(json.load(response), service_id, expected_path)
        except HTTPError as exc:
            with exc:
                try:
                    body = json.load(exc)
                except (ValueError, OSError, HTTPException):
                    body = None
                code = body.get("code") if isinstance(body, dict) else None
                state = "rate_limited" if (exc.code, code) == (429, 1005) else "http_error"
                result = {"state": state, "httpStatus": exc.code, "code": code}
        except (URLError, OSError, HTTPException, ValueError) as exc:
            cause = exc.reason if isinstance(exc, URLError) else exc
            retryable_fault = isinstance(cause, (TimeoutError, ConnectionError, IncompleteRead))
            result = {"state": "read_error", "error": type(exc).__name__}
        remaining = deadline - time.monotonic()
        if remaining <= delay or (not retryable_fault and result["state"] not in WAIT_STATES.values()):
            break
        # 同一条查询因传输故障重发时沿用关联 ID，收到业务状态后开始下一条正常查询。
        if retryable_fault:
            fault_retry_id = fault_retry_id or uuid4().hex
        else:
            fault_retry_id = None
        time.sleep(delay)
        delay = min(2.0, delay * 2)
    result["attempts"] = attempts
    return result


def add_arguments(parser):
    parser.add_argument("--base-url", default=os.getenv("B03_OPEN_BASE_URL", "http://127.0.0.1:10100"), help="赛事仿真服务 HTTP 基地址（默认读 B03_OPEN_BASE_URL，回退为 http://127.0.0.1:10100）")
    parser.add_argument("--service", help="查询此业务的生效路径，省略时查询场景就绪状态")
    parser.add_argument("--expected-path", help="核对此前受理的 pathId，须同时提供 --service")
    parser.add_argument("--wait-seconds", type=float, default=0.0, help="等待重查的总秒数，默认只查询一次")


def query(args, parser):
    if not math.isfinite(args.wait_seconds) or args.wait_seconds < 0:
        parser.error("--wait-seconds 必须是有限非负数")
    if args.expected_path is not None and (not args.service or not args.expected_path.strip()):
        parser.error("--expected-path 需要业务 ID 和有效的 pathId")
    token = os.getenv("B03_OPEN_TOKEN")
    if not token or not token.isascii() or any(ord(c) < 32 or ord(c) == 127 for c in token):
        parser.error("请通过 B03_OPEN_TOKEN 提供该实例的公开接口令牌")
    try:
        url = endpoint(args.base_url, args.service)
    except ValueError as exc:
        parser.error(str(exc))
    result = read_status(url, token, args.service, args.expected_path, args.wait_seconds)
    print(json.dumps(result, ensure_ascii=False))
    if result["state"] in SUCCESS_STATES:
        return 0
    return 3 if result["state"] in WAIT_STATES.values() else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="查询官方场景就绪状态或指定业务的生效路径")
    add_arguments(parser)
    return query(parser.parse_args(argv), parser)


if __name__ == "__main__":
    sys.exit(main())
