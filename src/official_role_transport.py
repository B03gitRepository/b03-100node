"""把两容器之间的感知请求绑定到 OM 的只读官方接口；RC 独立负责选策和下发。"""
import os
import re
import uuid
from urllib.parse import parse_qsl, urlsplit

from official_http import OfficialReadClient
from official_journal import digest
from official_roles import OfficialRoles


def allowed_query(resource):
    if not isinstance(resource, str) or len(resource) > 512 or not resource.startswith("/") or resource.startswith("//"):
        return False
    parts = urlsplit(resource)
    if parts.scheme or parts.netloc or parts.fragment or any(x in resource for x in ("\\", "%", "\r", "\n")):
        return False
    if parts.path in ("/events", "/links", "/services"):
        keys = {"sinceTsUs", "limit"} if parts.path == "/events" else {"page", "size"}
        try:
            args = parse_qsl(parts.query, strict_parsing=True, keep_blank_values=True)
        except ValueError:
            return False
        return (len(args) == len({k for k,_ in args}) and all(k in keys and re.fullmatch(r"[0-9]{1,20}",v)
                                                                 for k,v in args))
    if parts.query:
        return False
    return parts.path in ("/time", "/topology") or re.fullmatch(
        r"/(?:nodes/[A-Za-z0-9_-]+|links/[A-Za-z0-9_-]+|services/[A-Za-z0-9_-]+(?:/path)?)", parts.path) is not None


class ObservationService:
    def __init__(self, base_url, token, *, skills="off", client=OfficialReadClient):
        self.base_url, self.token, self.client = base_url, token, client
        self.roles = OfficialRoles("I", skills=skills)

    def handle(self, envelope):
        if envelope["kind"] in ("observe","verify"):
            return self.roles.handle(envelope)
        if envelope["kind"] != "official_read":
            raise ValueError("OM 仅接收观测、诊断和核验请求")
        resource = envelope["payload"]["resource"]
        if not allowed_query(resource):
            raise ValueError("资源不在 OM 只读接口目录内")
        http = self.client(self.base_url, self.token)
        try:
            http.get(resource)
        except ConnectionError:
            return {"received": False, "calls": http.log}
        return {"received": True, "calls": http.log}


class RemoteObservations:
    def __init__(self, bus, record, instance):
        self.bus, self.record, self.instance = bus, record, instance

    def get(self, resource):
        order = "om-read-" + uuid.uuid4().hex
        scope = digest([self.instance, resource, order])
        result, receipt = self.bus.exchange("official_read", order, scope, {"resource": resource})
        link = {"taskId": receipt["task_id"], "requestSha256": receipt["request_sha256"],
                "artifactSha256": receipt["artifact_sha256"], "confirmed": receipt["task_readback_matched"]}
        calls = result["calls"]
        if not calls or not link["confirmed"] or any(c.get("agent") != "b03-om" or c.get("method") != "GET"
                                                      or c.get("resource") != resource for c in calls):
            raise ValueError("OM 返回的原始查询与 A2A 请求不匹配")
        for row in calls:
            self.record(dict(row, omTransport=link))
        if not result["received"]:
            raise ConnectionError("OM 尚未收到官方查询结果")
        return calls[-1]["reply"]


def serve():
    import uvicorn
    from packet_a2a import _app
    port = int(os.environ.get("B03_OM_PORT", "10830"))
    if not 1024 <= port <= 65535:
        raise ValueError("OM 内部监听端口不合法")
    reader = ObservationService(os.environ["B03_OPEN_BASE_URL"], os.environ["B03_OPEN_TOKEN"],
                                skills=os.environ.get("B03_ROUTE_SKILLS", "off"))
    url = os.environ.get("B03_OM_URL", f"http://ops-agent:{port}/")
    uvicorn.run(_app("agent_om",url,reader.handle),host="0.0.0.0",port=port,log_level="warning",access_log=False)
