# 三个研发组的协作入口

从本组的合成用例开始。模型、规则、知识和仿真四项接口自测均只需 Python 标准库。真实工单的依赖与场景数据放置方式见[仓库首页](../README.md)。

| 研发组 | 系统提供 | 本组交付 | 开始开发 |
|---|---|---|---|
| 技能组 | 业务观测、原始需求、授权、所选工具和预算 | 逐业务失保诊断、获准的配置变更及搜索审计，附同条件业务对照 | [规则契约与差量方案](rules/README.md) |
| 模型组 | RC 已送达的观测、业务优先级和合法工具目录 | 合法工具 ID 与策略版本，在线抽样另记真实行为概率 | [模型观测与回合接口](model/README.md) |
| 知识库组 | 条目 ID 或主题、知识版本和启用的接入环节 | 带来源、适用条件的知识条目与检索结果，附可复核证据 | [只读检索与接入配置](knowledge/README.md) |

**系统集成与部署**负责[仿真兼容接口](simulator/README.md)。锁定的分组引擎推进时钟，接口覆盖事件、观测、设备与计量。赛事服务通过[官方 HTTP 后端](../docs/OFFICIAL_HTTP.md)接入。

```sh
python collab/model/check.py
python collab/rules/check.py
python collab/knowledge/check.py
python collab/simulator/check.py
```

**系统集成组**维护接口版本、目录映射、回执和公平对照。同一场景比较时固定数据、授权、原始需求、时钟窗口、随机种子和设备流程；将组件清单传给 `run.py run --components ...`，再用 `run.py verify RUN --strict-source --components ...` 复核。双规格的默认工具、OM/RC、A2A、设备写入与读回都走标准运行入口。新工单以 `b03.packet.workorder.v3` 归档使用的公式版、参数和成员索引。[口径查询](../docs/KNOWLEDGE.md) · [历史回执核验](../docs/PROVENANCE.md)
