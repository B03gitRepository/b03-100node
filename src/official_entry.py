"""赛事双容器入口。OM 提供只读观测和 A2A 诊断，RC 运行一场可恢复的工单。"""
import argparse
import os
from pathlib import Path
import re
import signal
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError("请在 docker/.env 设置 " + name)
    return value


def rc_command():
    run_id = required("B03_RUN_ID")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", run_id):
        raise ValueError("B03_RUN_ID 须为单一工单目录名")
    directory = Path(os.getenv("B03_RUN_ROOT", "/work/runs")) / run_id
    seconds = int(required("B03_END_SECONDS"))
    if not 0 < seconds <= 86400:
        raise ValueError("B03_END_SECONDS 超出开发工单范围")
    policy = os.getenv("B03_POLICY", "model")
    required("B03_OPEN_TOKEN")
    if policy == "model":
        required("B03_MODEL_API_KEY")
    cmd = [sys.executable, "-B", str(ROOT / "run.py"), "run", "--backend", "official",
           "--base-url", required("B03_OPEN_BASE_URL"), "--official-om-url", required("B03_OM_URL"),
           "--suite-id", required("B03_SUITE_ID"), "--scenario-id", required("B03_SCENARIO_ID"),
           "--script", required("B03_SCRIPT_ID"), "--end", str(seconds), "--policy", policy,
           "--output", str(directory), "--official-route-skills", os.getenv("B03_ROUTE_SKILLS", "off")]
    knowledge=os.getenv("B03_TECH_KNOWLEDGE","off")
    if knowledge!="off":
        cmd+=["--official-knowledge",knowledge,"--official-knowledge-max-age",os.getenv("B03_KNOWLEDGE_MAX_AGE","30")]
    experience = os.getenv("B03_EXPERIENCE_FILE", "")
    signature = os.getenv("B03_EXPERIENCE_SHA256", "")
    if experience or signature:
        if not experience or not signature:
            raise ValueError("须同时指定冻结经验文件与摘要")
        cmd += ["--official-experience", experience, "--official-experience-sha256", signature]
    requested = os.getenv("B03_WRITABLE_SERVICES", "").strip()
    if requested:
        if not all(re.fullmatch(r"TSV[A-Za-z0-9_-]+", x.strip()) for x in requested.split(",")):
            raise ValueError("B03_WRITABLE_SERVICES 只接受获准的测试业务编号")
        cmd += ["--services", requested]
    for key, flag in [("B03_INCLUDE_ARRIVALS","--include-arrivals"), ("B03_RETAINED_REPAIR","--official-retained-repair"),
                      ("B03_DYNAMIC_TOOLS","--official-dynamic-tools"),
                      ("B03_CONTINUE_AFTER_READBACK","--official-continue-after-readback"),
                      ("B03_OPENING_DETAILS","--official-opening-details"), ("B03_REVISIT_RESOURCES","--official-revisit-resources"), ("B03_INCREMENTAL","--official-incremental-reservations"), ("B03_COMPACT","--official-compact-choice")]:
        value = os.getenv(key,"0")
        if value not in {"0","1"}:
            raise ValueError(key+" 须取 0 或 1")
        if value == "1":
            cmd.append(flag)
    return cmd, directory


def wait_for_om(base_url, timeout=60):
    """在 RC 发起首个官方请求前，确认同一 Compose 网络上的 OM 已发布约定的 A2A 能力。"""
    import json
    import time
    from urllib.error import HTTPError, URLError
    from urllib.parse import urlsplit, urlunsplit
    from urllib.request import ProxyHandler, build_opener
    from official_sim_status import NoRedirect

    base = urlsplit(base_url)
    if (base.scheme not in {"http","https"} or not base.hostname or base.username or base.password
            or base.query or base.fragment or timeout <= 0):
        raise ValueError("OM 服务发现地址或超时无效")
    card_url = urlunsplit((base.scheme,base.netloc,base.path.rstrip("/")+"/.well-known/agent-card.json","",""))
    opener = build_opener(ProxyHandler({}),NoRedirect())
    deadline = time.monotonic() + timeout
    delay = 0.2
    while time.monotonic() < deadline:
        try:
            with opener.open(card_url,timeout=max(.05,min(2,deadline-time.monotonic()))) as response:
                body = response.read(32769)
            if len(body) > 32768:
                raise ValueError("OM 的 Agent Card 超过约定长度")
            card = json.loads(body)
            interfaces = card.get("supportedInterfaces", [])
            skills = card.get("skills", [])
            if (card.get("name") != "B03 packet agent_om" or card.get("version") != "1"
                    or not any(a.get("id") == "b03.packet.agent_om" for a in skills)
                    or not any(a.get("protocolBinding") == "JSONRPC" and a.get("protocolVersion") == "1.0"
                               and a.get("url","").rstrip("/") == base_url.rstrip("/") for a in interfaces)):
                raise ValueError("服务发现收到的角色、技能或 A2A 接口与 OM 不符")
            return
        except HTTPError as exc:
            if exc.code not in {429,502,503,504}:
                raise ValueError("OM 服务发现返回了非就绪状态之外的 HTTP 错误") from exc
        except (URLError,TimeoutError,ConnectionError):
            pass
        time.sleep(min(delay,max(0,deadline-time.monotonic())))
        delay = min(1.0,delay*2)
    raise TimeoutError("在约定时间内未收到 OM 的 A2A Agent Card")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role",choices=("om","rc"))
    args=parser.parse_args()
    if args.role == "om":
        for rel in ("packet","rules","rules/vendor/src"):
            sys.path.insert(0, str(ROOT / "src" / rel))
        from official_role_transport import serve
        return serve()
    cmd, directory=rc_command()
    if not (directory / "summary.json").exists():
        wait_for_om(required("B03_OM_URL"))
        subprocess.run(cmd, cwd=ROOT, check=True)
    subprocess.run([sys.executable,"-B",str(ROOT/"run.py"),"verify",str(directory),
                    "--strict-source","--require-complete-drain"],cwd=ROOT,check=True)
    print("当前工单已签收，回执目录为 "+str(directory),flush=True)
    signal.pause()


if __name__ == "__main__":
    main()
