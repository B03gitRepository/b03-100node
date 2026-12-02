# 运行官方 HTTP 工单

官方环境由操作员按参赛包说明部署。工单进程使用 Python 3.12 和仓根 `requirements.txt` 中的依赖。操作员向进程提供本队的 `B03_OPEN_TOKEN`、套件、场景、脚本和可写业务名册。使用模型时另提供 `B03_MODEL_API_KEY`。每场使用一个新的输出目录。

```bash
python run.py run --backend official --mode workorder \
  --suite-id "$SUITE" --scenario-id "$SCENE" --script "$SCRIPT" \
  --services "$OPENING_ROSTER" --include-arrivals --policy I \
  --official-retained-repair --end "$WINDOW_SECONDS" --output "$RUN"

python run.py verify "$RUN" --strict-source
```

`OPENING_ROSTER` 是逗号分隔的开局授权业务 ID。`--include-arrivals` 将随后获准的新到业务纳入处置。可用 `--writable-services` 收窄写入子集，`--protected-services` 指定保护名单。环境接受写入的测试业务、工单授权和本步诊断三者共同确定 RC 的写入范围。省略名册和写入子集时，开局仅观测。每项存量业务仍参与全网容量计账。

## OM、RC 与设备确认

OM 从 `/api/open/v1` 获取开局拓扑、分页名册、业务需求与当前路径，随后轮询事件，仅刷新受影响的节点、链路、业务与待证项。接口地址可通过 `--base-url` 或 `B03_OPEN_BASE_URL` 指定。容量按实际拓扑及 `--tc-cap-bps` 计算，默认单链路上限为 1,000,000,000 bit/s。五项原始 QoS 和优先级进入规则求解。RC 接收带状态版本的 A2A 工单，逐项确认当前路径、原始需求、授权及可用容量，再向官方接口提交逐跳路径。遇到频控时沿用原请求号退避重试，重发携带 `X-Retry-Of`。

固定 I 使用现有联合分配工具。增加 `--official-retained-repair` 后，若联合提案需要先撤销其他业务、无法直接通过逐业务设路接口落地，RC 可冻结其他业务的占用，再用同一工具求一条可执行路径。回执分别保存联合提案、补求路径与全网容量复核。模型模式将 `--policy I` 改为 `--policy model`。默认通过 `http://127.0.0.1:10110/v1` 调用冻结的 v18 Q4 模型，可用 `B03_MODEL_BASE_URL` 指向获准网关。模型每次输出一项合法工具，映射为 A 保持、B 优先级贪心、C 有界搜索。实际输入、调用 ID、token 数和耗时保存在本场回执中。网关失败后使用 I 的工单单独记为规则回退。

设路受理和路径生效分别记录。OM 核对业务 ID、路径 ID、逐跳序列和 `source=agent`。新路径确认或业务进入 `finished/stopped` 后，名义账本释放旧占用。接口对物理释放时刻的可见程度单独记录。官方评分结果由工作台按实例号提供。

## 恢复与复验

进程中途退出，使用同一套件、策略、授权和窗口重复运行原命令并指向同一 `RUN`，可从已登记的实例、事件游标和设路操作继续。启动条件记录在 `official-conditions.json`，原生 HTTP 回执、A2A 工单和幂等操作保存在 `official.sqlite3`。正常收口写入 `summary.json` 与 `official-manifest.json`。

```bash
python run.py verify "$RUN" --strict-source --official-source "$ORIGINAL_CHECKOUT" \
  --require-complete-drain --report "$REPORT"
```

原检出目录包含该场使用的完整源码、配置与共享知识。运行目录另行保管，含本队原始场景观测。报告区分实际模型调用、回退、接口受理、已确认路径和待证操作。原分组仿真对照继续使用仓根默认的 `run.py run` 入口。
