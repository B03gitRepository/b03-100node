# B03 通信网络资源管控系统（100 节点）

> 本仓库为 **100 节点** 分组仿真协作基线（与另一规模共用同一套组件接口和评测闭环）。
>
> 核心导航：[三组分工、组件契约与自测](collab/README.md) · [工单经验指南](docs/EXPERIENCE.md) · [实测基线与指标](docs/RELEASE_RESULTS.md) · [完整对接与评分指南](docs/JOINT_OPTIMIZATION.md) · [场景底图、诊断知识与新策略](docs/FOUNDATION.md) · [官方 HTTP 工单与复验](docs/OFFICIAL_HTTP.md)

---

## 一、30 秒看懂系统怎么跑

![B03 通信网络资源管控系统架构全景](docs/architecture.svg)

克隆仓库后可用浏览器打开[交互式流程演示](docs/flow_demo.html)，逐步查看分组工单怎样走完闭环，也可查看三个研发组的职责和系统集成接口。

系统由 **运维智能体（OM）** 和 **资源控制智能体（RC）** 协作，围绕一张工单走完 5 步闭环：

1. **感知与开单（OM）**：分组仿真器推进网络事件，探针经真实网络队列将状态上报给 OM；OM 只读诊断后开立工单，明确**可写业务范围、保护名单与状态版本**。
2. **协议交接（A2A 1.0）**：OM 通过 A2A 协议将工单和当前观测快照交给 RC。
3. **决策与求解（RC → 模型 / 知识库 / 规则库）**：RC 用固定策略或模型在合法目录内选定一个工具，按需查询只读技术知识（如 `K044` 准入核查），再调用规则求解器算出具体路径与带宽分配。
4. **校验与唯一写入（关口 → 执行器）**：校验关口独立检查权限、共享容量、原始 QoS 和状态版本；通过后由**唯一设备执行器**顺序下发，并做**逐跳读回**确认真实生效。
5. **签收与复算（OM → 离线核验）**：读回证据交回 OM 复核签收；完整轨迹落盘后，用 `run.py verify` 离线复算五项赛题指标和 `U / W`。

**统一对照原则**：固定规则（如 `--policy I`）和模型推理（`--policy model`）走完全同一套工单、校验、写入和读回链路，保证各组改进都能在同条件下公平对比。

---

## 二、三个研发组的入口

| 研发组 | 负责的工作 | 分组后端配置示例 | 开工手册 · [当前痛点](docs/team-briefs/README.md) |
|---|---|---|---|
| **技能组** | 逐项诊断失保业务，在原带宽、QoS 和写权限下求解路径，对照读回和业务结果 | `config/collab-rules.json` | [业务诊断与调度规则](collab/rules/README.md) · [本组痛点](docs/team-briefs/skills.md) |
| **模型组** | 根据已送达观测选择合法工具，记录策略版本，比较两种规模上的效果 | `config/collab-selector.json` | [模型选策与采样](collab/model/README.md) · [本组痛点](docs/team-briefs/model.md) |
| **知识库组** | 从实测工单提炼带适用条件与来源的决策短规则，与技能组、模型组对照验证业务效果 | `config/collab-rules-knowledge.json` | [只读检索与知识版本](collab/knowledge/README.md) · [本组痛点](docs/team-briefs/knowledge.md) |

**系统集成与部署**维护 OM/RC、A2A、设备下发与读回，并负责双规模核验与发布。分组后端保留[仿真兼容接口](collab/simulator/README.md)和 `config/collab-simulator.json`。赛事环境使用[官方 HTTP 工单入口](docs/OFFICIAL_HTTP.md)。[联调与对照方法](docs/JOINT_OPTIMIZATION.md) · [部署核查](docs/team-briefs/deployment.md) · [逐业务案例与回执索引](docs/team-briefs/resources.md)

> **组件配置与模型动作目录**
>
> 分组后端在启动时按 `--components` 加载配置。新规则可先用固定工具做同条件对照。需要模型选择新工具时，先登记目录版本、动作语义和模型映射，再用真实工单核验下发与读回。

---

## 三、5 分钟跑通最小闭环

需要 **Python 3.12** 和赛事方分发的官方场景包。分组仿真引擎 **resnet_py 1.1.1** 的源码已内置于 `simulator/resnet_py/`，设置 `B03_DATA` 即可运行。`B03_SIMULATOR` 可选，用于指定外部引擎。详见[资产与路径说明](docs/ASSETS.md)。

```bash
# 1. 指向本地官方数据目录
export B03_DATA=/path/to/b03-data
export PYTHONDONTWRITEBYTECODE=1

# 2. 创建环境并安装基础依赖
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt

# 3. 跑通默认工单并离线核验（每次请使用新的输出目录）
python run.py run --output runs/first
python run.py verify runs/first --report runs/first-check.json
```

- **本仓默认配置**：对应官方场景 `data/scenarios/sce20261012-conf01/sce03/`、默认脚本 **`01`**（3 条授权业务、固定工具 `I`、残余准入）；默认参考权重为 **`v372（动作映射 A–L）`**。全量业务可加 `--services all`，更多参数见 `python run.py run --help`。
- **训练与采样入口**：20 / 100 节点统一通过 `episode.py sample` 与 `episode.py evaluate` 采样工单轨迹并获取 `U / W` 评价，模型组可自由接入自家训练器（详见 [collab/model/README.md](collab/model/README.md)）；本仓同时内置 `train.py step` / `train.py restore` 在线 PPO 参考入口（面向 `v374` 与脚本 `04/05`，详见 [docs/MODEL.md](docs/MODEL.md)）。
- **工单经验**：支持从已核验工单显式采集并冻结经验，在后续工单中按配置开启或关闭对比（默认关闭），详见 [工单经验采集与使用指南](docs/EXPERIENCE.md)。
- **官方 HTTP 后端（T146.5）**。默认 `run.py run` 使用分组仿真（`--backend packet`）。`--backend official` 接入赛事 Docker HTTP 服务，提供五项官方技能（`A / I / T / R1 / R2`）、只读容量诊断 `U` 和 `K051–K053` 诊断知识，并处理慢确认及乱序事件。五动作模型需显式启用 `--policy model --official-dynamic-tools` 并提供匹配的分词器。[启动与复验](docs/OFFICIAL_HTTP.md)
- **源码单测**：运行 `python -B -m unittest discover -s tests`。

**进阶用法按需查阅**（不在首页堆命令）：
- 切换组件、运行独立规则 `M`、对比五项指标 → [联合优化指南](docs/JOINT_OPTIMIZATION.md)
- 跑冻结模型、CPU 动态 INT8 或在线 PPO 恢复 → [docs/MODEL.md](docs/MODEL.md)
- 导出真实组件 I/O 样例（`run.py examples`）与严格依赖溯源（`--strict-source`） → [docs/PROVENANCE.md](docs/PROVENANCE.md)
- 对接赛事官方 Docker HTTP 接口、五项强技能、动态菜单与离线复验 → [docs/OFFICIAL_HTTP.md](docs/OFFICIAL_HTTP.md)
- 查看当前验收实测数据与已知边界 → [docs/RELEASE_RESULTS.md](docs/RELEASE_RESULTS.md)

---

## 四、目录速览与协作约定

```text
├── run.py / episode.py / train.py / experience.py  # 运行核验、采样评价、参考训练与经验采集入口
├── collab/                         # 三组开工手册、仿真兼容接口及四项组件自测
├── config/                         # 默认组件清单 (components.json) 及各组替换示例配置
├── src/                            # OM/RC、A2A、唯一设备执行、逐跳读回与各组件适配器实现
├── simulator/                      # 分组网络仿真引擎 resnet_py 源码
├── knowledge/                      # 版本化技术知识、计算公式与经验采集/冻结模块
├── docs/                           # 架构图、工单演示和组件接口说明
└── tests/                          # 源码与契约回归测试
```

**三点协作约定**：
1. **分支开发**：从 `main` 切自己分支，通过 `config/` 扩展配置切换自家组件；**每次对比尽量只换 1 个组件**。
2. **PR 交付物**：附上配置差异、复现命令，以及同条件下的 `run.py verify` 对照表（动作、U/W、耗时、设备生效与读回数）。
3. **数据说明**：赛事方无公开许可，具体业务场景数据暂不上传 GitHub；大体积模型权重与运行日志按需保存在本地或服务器即可。

<details>
<summary>关键核心源码文件直达（供系统集成与联调查阅）</summary>

- [OM / RC 角色与工单鉴权](src/packet/packet_roles.py)
- [A2A 1.0 通信传输](src/packet/packet_a2a.py)
- [唯一设备写入执行](src/packet/packet_device.py)
- [逐跳配置读回](src/packet/packet_device_readback.py)
- [分组与业务指标统计](src/packet/packet_measure.py)

</details>
