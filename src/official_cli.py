"""官方后端命令行参数。默认分组工单启动时无须加载官方求解器或网络服务。"""
import os
from pathlib import Path


def add_arguments(run):
    run.add_argument("--backend", choices=("packet", "official"), default="packet",
                     help="分组引擎，或通过赛事公开 HTTP 接口运行工单")
    run.add_argument("--base-url", default=os.getenv("B03_OPEN_BASE_URL", "http://127.0.0.1:10100"))
    run.add_argument("--suite-id", help="官方启动请求使用的获准套件编号")
    run.add_argument("--scenario-id", help="官方启动请求使用的获准场景编号")
    run.add_argument("--no-start", action="store_true", help="通过启动回执附接已经运行的同一实例")
    run.add_argument("--start-receipt", type=Path, help="附接时提供该实例的官方启动响应")
    run.add_argument("--poll-seconds", type=float, default=1.0, help="官方事件查询间隔（秒）")
    run.add_argument("--tc-cap-bps", type=int, default=1000000000, help="部署现场核准的单链路 tc 速率上限，单位 bit/s")
    run.add_argument("--official-retained-repair", action="store_true",
                     help="联合解不能直接设路时，在保留其他业务占用的单业务预算上再调用同一工具，单列回执")
