"""官方后端命令行参数。默认分组工单启动时无须加载官方求解器或网络服务。"""
import os
from pathlib import Path


def add_arguments(run):
    run.add_argument("--backend", choices=("packet", "official"), default="packet",
                     help="分组引擎，或通过赛事公开 HTTP 接口运行工单")
    run.add_argument("--base-url", default=os.getenv("B03_OPEN_BASE_URL", "http://127.0.0.1:10100"),
                     help="赛事观测、工单和设路 HTTP 服务的根地址，可用 B03_OPEN_BASE_URL 配置")
    run.add_argument("--suite-id", help="官方启动请求使用的获准套件编号")
    run.add_argument("--scenario-id", help="官方启动请求使用的获准场景编号")
    run.add_argument("--no-start", action="store_true", help="通过启动回执附接已经运行的同一实例")
    run.add_argument("--start-receipt", type=Path, help="附接时提供该实例的官方启动响应")
    run.add_argument("--poll-seconds", type=float, default=1.0, help="官方事件查询间隔（秒）")
    run.add_argument("--tc-cap-bps", type=int, default=1000000000, help="部署现场核准的单链路 tc 速率上限，单位 bit/s")
    run.add_argument("--official-om-url", help="部署双容器时，指定仅在容器网内可达的 OM A2A 地址")
    run.add_argument("--official-experience", type=Path, help="启用冻结经验旁路，记录建议和实际工具归属")
    run.add_argument("--official-experience-sha256", help="本场固定的经验文件 SHA-256")
    run.add_argument("--official-knowledge", choices=("off","diagnostic-v4"), default="off",
                     help="选择官方工单的 K051–K053 只读诊断版")
    run.add_argument("--official-knowledge-max-age",type=int,default=30,metavar="SECONDS",
                     help="知识解释接受的最大观测年龄，单位为秒")
    run.add_argument("--official-route-skills", choices=("off", "diagnose", "recover", "retained-relief", "peak-relief"), default="off",
                     help="diagnose 核对容量；recover 由固定 I 转入 T；retained-relief 减轻原路径过载；peak-relief 寻找避开原路径最高超订的合法替代")
    run.add_argument("--official-dynamic-tools", action="store_true",
                     help="model 策略从当前授权的技能菜单按需选策，包含容量诊断和 K051–K053 读回依据")
    run.add_argument("--official-compact-choice", action="store_true",
                     help="向冻结模型投递全部获准业务、其当前及有界备选路径，保留全业务占用与完整工单")
    run.add_argument("--official-continue-after-readback", action="store_true",
                     help="一笔换路延迟确认后，重新核权并求解同工单仍待处理的路径")
    run.add_argument("--official-revisit-resources", action="store_true",
                     help="确认原路径释放、可用容量或链路质量改善后，立即把原授权内等待业务交给工单复查")
    run.add_argument("--official-opening-details", action="store_true",
                     help="初次建账可采用已送达业务详情中的完整路径，更新和设备确认仍单独读回路径")
    run.add_argument("--official-incremental-reservations", action="store_true",
                     help="连续收到完整事件页时，链路单纯调参沿用已确认的业务占用，写前仍逐项核验")
    run.add_argument("--official-retained-repair", action="store_true",
                     help="联合解不能直接设路时，在保留其他业务占用的单业务预算上再调用同一工具，单列回执")
