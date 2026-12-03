# 分组仿真适配器

系统集成与部署通过本接口复核分组工单。业务诊断与调度规则见[技能组手册](../collab/rules/README.md)，赛事服务接入见[官方 HTTP 工单指南](OFFICIAL_HTTP.md)。

默认工单使用 `b03.resnet` 适配器和锁定的 `resnet-simulation` 1.1.1 分组引擎。引擎在纳秒级 SimPy 时钟上执行官方拓扑、需求与事件。OM/RC 通过 A2A 交换已隔离的观测。指令、回执和逐节点配置查询均经过仿真分组网络，主控计量器独立核算已生效路径、QoS 与实际需求。

## 公开扩展接口

新扩展请从[四个公开数据接口、独立样例与测试](../collab/simulator/README.md)开始。工单主控使用已送达快照和唯一的指令发送器。后端桥接层负责接入原生控制环、采集节点本地读回、接入物理时钟和评价快照。队列、传输及设备状态机由分组引擎提供。

## 后端实现边界

原生桥接层统一接入控制环与设备执行器、读取生效的转发状态，并将物理事件批次映射为公开事件。更换回调提供方时使用四个公开输入。更换原生后端时须保留以下面向主控的操作。

| 操作 | 主控使用方式 |
| --- | --- |
| 时钟与交付 | `advance(until_ns)` 按原生次序处理事件，包括同时刻优先级。`start_ns`、`end_ns`、`stop_ns` 和 `now` 均为整数纳秒。`summary()` 返回评价及排空边界的分组、设备及守恒计数。 |
| 已送达证据 | `connect_work_order(roles, emit, ...)` 将一个工单循环绑定到指定时刻的只读链路及需求快照、已送达需求规格、控制日志及唯一指令发送器。OM/RC 沿用原有的隔离输入。 |
| 设备 | 原生指令路径完成序列化、传输、执行和应答。桥接层为每个节点连接一个本地读取器。重复查询重放首次样本和分组标识。 |
| 计量 | `start_meter(directory, solver)` 在同一时刻的原生变化后采集评分快照。`meter_snapshot()` 仅向评价器提供物理节点、链路、活动原业务及端到端生效配置。`payload_wire_bps(rate)` 核算线速。执行至排空终点并包含该时刻事件后，`finish_meter()` 关闭动作入口、回放终态设备和计量记录，并输出 U/W、分母及连通度。`close_meter()`、`close()` 释放资源。 |

## 原生 v1 接口兼容

`B03_DATA` 指向官方场景目录、解压目录或原始压缩包。默认引擎在当前仓库的 `simulator/resnet_py/`。可用 `--simulator` 或 `B03_SIMULATOR` 选择外部版本，命令行参数优先。每次运行请使用新输出目录。

```sh
python run.py run --output runs/periodic
python run.py run --components config/example-simulator.json --output runs/local-probes
python run.py verify runs/local-probes
python run.py verify runs/local-probes --strict-source \
  --components config/example-simulator.json
```

示例实现设备本地链路变化检测。链路参数或管理状态变化后，两端各等待配置的检测间隔、采样本地端口，再发出原生探测分组。示例默认间隔为 200,000,000 ns。离线节点无法发送。网络队列、丢包、两端报告、观测新鲜度及设备读回均保留在工单中。基线继续原有周期探测。对照 `SUMMARY.json` 和 `controller.jsonl` 中的事件及两端已收到的报告，可分别比较检测耗时、U/W、分组开销和配置完成情况。

## 原生 v1 提供方接口

原生 v1 仿真组件登记 `id`、`version`、`contractVersion`、`entrypoint` 和可选 JSON 对象 `settings`，契约为 `b03.packet-simulator.v1`，入口为可导入的 Python 初始化函数。新接入优先使用上文四个公开端口。

```json
{
  "extends": "components.json",
  "simulator": {
    "id": "example.local-port-probes",
    "version": "1.0.0",
    "contractVersion": "b03.packet-simulator.v1",
    "entrypoint": "example_simulator:build",
    "settings": {"detectionDelayNs": 200000000}
  }
}
```

`build(settings)` 接收隔离的对象，返回所选引擎 `resnet.simulation.simulation.Simulation` 的子类。其 `adapter_id`、`adapter_version` 和 `contract_version` 必须与清单一致。构造函数接收原生场景、仿真配置、运行目录及 `decision_policy` 关键字。运行时依赖原生 SimPy 时钟、分组链路与队列、控制器、节点执行器、指令和查询接口、状态、计数及 `advance`、`summary`、`log`、`close`。提供方保留这些接口及交付语义，主控在其上接入计量钩子和设备闭环。[提供方样例](../src/example_simulator.py) · [适配器与身份检查](../src/simulator_component.py)

物理事件、真实链路及设备状态供仿真器与评价器使用。设备探针采样本地状态，控制器以分组到达时刻标记观测。OM/RC 只取得作用域、已送达报告及查询回复的副本。提供方以本地 Python 模块形式与引擎同进程运行。角色接口只提供相应观测与权限。

## 使用兼容的引擎版本

外部提供的源码版可放在仓库外。主控从其 `src` 导入 `resnet`。更换版本时，在仿真器的 `provenance.assets.engineLock` 登记完整引擎锁，其路径相对声明它的清单解析。提供方的软件包、辅助模块和资产沿用模型与规则组件的来源登记方式。[提供方与依赖记录](PROVENANCE.md)

```json
{
  "extends": "../config/example-simulator.json",
  "simulator": {"provenance": {"assets": {"engineLock": "partner.lock.json"}}}
}
```

锁包含 `distribution`、`version`、`files` 和 `runtimeSha256`。文件表使用相对发布根目录的 POSIX 路径和小写 SHA-256 摘要。纳入 `src` 下所有可导入文件、原生 `configs/common.json`、`pyproject.toml` 及替代引擎实际读取的其他输入或实现文件。项目名、版本需与锁一致。按下式从排序后的文件表计算运行时摘要。

```python
hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
```

使用合作方清单及实际引擎路径运行，通过 `--data` 或 `B03_DATA` 显式提供官方数据。运行前后均核对所选引擎。归档内容包括引擎锁原字节、适配器身份、运行时指纹、原输入及分组回执。档案核验直接读取这些记录，严格核验还对照已安装引擎、源码、登记资产及依赖。

含 `node_move` 的官方脚本通过 `--data` 载入时使用 `endpoint_at_event`。原生事件批次在事件时刻把节点放到指定终点坐标。官方输入未提供移动持续区间，链路变化由脚本提供的链路事件及引擎设备状态驱动。评价器轨迹中的坐标只属于物理事件证据。角色观测仍须由分组送达。

## 暂缓清理不可达设备

正式工单默认使用 v2 挂起失联清理。以下命令显式选择历史 v1 等待行为，原归档沿用其记录的恢复版本。

```sh
python run.py run --mode workorder --no-defer-unreachable-cleanup --output runs/legacy-cleanup
python run.py verify runs/legacy-cleanup
```

当停源或清理命令超时且读回仍不可达，v2 记录指令、目标设备、旧配置代次和已保留的线速。被挂起的业务保持占用，尚未开始的同单业务退回下一轮重算。健康业务仍可依照剩余容量使用共享链路。来自本节点或邻居的新鲜可达证据可唤醒补查，确认释放后才归还容量。终态记录在 `b03LoopStatus.deferred_cleanups`。

引擎探针同时记录本端及对端状态。同一端口连续两份新鲜报告达到队列包数上限的 75% 时进入拥堵状态，降至 50% 后退出。对于已有配置的业务，OM/RC 可以根据可核验的新鲜相邻节点报告对离线目的端执行停源。多项同时符合时优先处理占用线速最大的业务。[底图与信道运行方式](FOUNDATION.md)

## 正式排空验收

100 节点 01 工况各策略使用相同窗口参数 `--start 170 --end 219 --drain 60`。219 秒停止计分，设备控制最多继续至 279 秒。实测求解时间仍在下发前进入仿真时钟。释放沿用停源、保留期、逐跳清理与读回。离线或失联可能在期限内无法确认。

`SUMMARY.json` 的 `drainStatus` 登记已读回释放数、待释放业务、挂起与未完成工单，以及仍有有效观测表明业务活跃的配置。`unresolvedDemandIds` 表示欠缺可判定的需求证据。正式验收使用以下命令，排空未完成或历史档案缺少该项证据时返回非零状态。

```sh
python run.py verify runs/official --require-complete-drain --report runs/official-verified.json
```

## 工单下发前的只读配置查询

当多条业务同时需要重新确认原配置时，控制器分别向各业务当前代次的整条路径发送只读查询。同一业务的所有回包须在有效期内，符合最近已送达的设备版本和需求。证据齐全会触发下一次 OM/RC 授权。查询结果本身不能停源、归还带宽或签收工单。已发出的其他业务查询可在各自期限内继续，缺失端口有新鲜可达证据或重试时间到达后可以再查。配置写入、联合部署终验和整单 OM 签收仍走原分组通道。

新回执的 `verification.independentConfigurationRefresh` 记录已发起、匹配、未确认和待回包的业务查询次数。`drainStatus.unresolvedConfigurationRefreshes` 给出尚无结论的业务、代次、工单和缺失节点。`pendingReleaseIds` 单列待释放义务，`awaitingOmReleaseIds` 单列已取得设备读回、尚待 OM 签收的业务。

## 官方 HTTP 状态查询

接入赛事线上仿真服务时，通过环境变量 `B03_OPEN_BASE_URL`（服务地址，默认 `http://127.0.0.1:10100`，也可用 `--base-url` 覆盖）和 `B03_OPEN_TOKEN`（访问令牌）配置目标实例：

```sh
# 1. 查询场景是否就绪（最多等待 5 秒轮询）
python run.py official-status --wait-seconds 5

# 2. 核验指定业务是否已切换到目标路径 pathId
python run.py official-status --service SERVICE_ID --expected-path PATH_ID --wait-seconds 8
```

查询结果以 JSON 输出；本地参数或令牌配置有误时，命令向标准错误输出用法说明。

| 退出码 | 含义 |
|---:|---|
| `0` | 场景已就绪，或已读到业务的生效路径；给出 `--expected-path` 时还会核对路径是否一致 |
| `3` | 实例仍在初始化、路径调整中或触发限流，需继续等待 |
| `1` | 请求失败、服务端拒绝鉴权或生效路径与预期不匹配 |
| `2` | 本地参数或令牌配置有误，例如缺少 `B03_OPEN_TOKEN`、等待秒数为负，或只给出 `--expected-path` |

启用 `--wait-seconds` 时：若发生读取超时或连接中断，客户端会在剩余时间内自动重传，并在同一条查询的重传请求中复用 `X-Retry-Of` 请求头；收到初始化、路径调整或限流响应后的后续轮询则按新一轮正常查询计数。
