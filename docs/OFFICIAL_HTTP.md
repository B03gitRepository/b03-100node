# 运行官方 HTTP 工单（T146.5）

官方环境由操作员按参赛包说明部署。工单进程使用 Python 3.12 和仓根 `requirements.txt` 中的依赖。操作员向进程提供本队的 `B03_OPEN_TOKEN`、套件、场景、脚本和可写业务名册。调用模型网关时另提供 `B03_MODEL_API_KEY`。每场使用一个新的输出目录。

```bash
python run.py run --backend official --mode workorder \
  --suite-id "$SUITE" --scenario-id "$SCENE" --script "$SCRIPT" \
  --services "$OPENING_ROSTER" --include-arrivals --policy I \
  --official-retained-repair --end "$WINDOW_SECONDS" --output "$RUN"

python run.py verify "$RUN" --strict-source
```

`OPENING_ROSTER` 是逗号分隔的开局授权业务 ID。`--include-arrivals` 将随后加入授权范围的新到业务一并纳入处置。可用 `--writable-services` 收窄写入子集，`--protected-services` 指定保护名单。环境接受写入的测试业务、工单授权和本步诊断三者共同确定 RC 的写入范围。省略名册和写入子集时，开局仅观测。每项存量业务仍参与全网容量核算。

## OM、RC 与设备确认

OM 从 `/api/open/v1` 获取开局拓扑、分页名册、业务需求与当前路径，随后轮询事件，仅刷新受影响的节点、链路、业务与待证项。接口地址可通过 `--base-url` 或 `B03_OPEN_BASE_URL` 指定（默认 `http://127.0.0.1:10100`）。容量按实际拓扑及 `--tc-cap-bps` 计算，默认单链路上限为 1,000,000,000 bit/s。五项原始 QoS 和优先级进入规则求解。RC 接收带状态版本的 A2A 工单，逐项确认当前路径、原始需求、授权及可用容量，再向官方接口提交逐跳路径。遇到频控时沿用原请求号退避重试，重发携带 `X-Retry-Of`。

针对百节点与重负载官方场景，T146.5 已包含四项执行稳定性能力：
- 保留已双读回确认的 `failed` 状态存量业务名义占用，防止开局建账阻塞；
- 为官方逐跳设路提交采用独立慢确认等待，启用 `--official-continue-after-readback` 时，晚到确认后重新核权并续办剩余业务；
- 按官方续页游标完整接收存在轻微时间戳交错的事件页；
- 支持可选 `--official-opening-details` 与 `--official-incremental-reservations` 降低冗余查询开销。

## 官方强技能目录与动态模型选策

T146.5 在官方后端提供经多场景对照验证的五项强技能目录（`config/official-tools-v2.json`，契约 `b03.official-tools.v2`）与只读容量诊断 `U`。固定策略使用 `--official-route-skills diagnose` 可记录 U。五动作模型模式会自动启用 U。
- **`A`（保持）**：避免无把握或代价过高的切换，保护高优媒体业务；
- **`I`（联合重排）**：统筹竞争业务，配合 `--official-retained-repair` 在保留其他业务占用下补求单业务可执行路径；
- **`T`（缓存修复）**：健康期记忆可靠备路，失效后按预算补搜完整单路；
- **`R1`（`retained-relief`）**：重拥塞时允许保留拥塞共用边，优先降低全网名义超载总和；
- **`R2`（`peak-relief`）**：重拥塞时优先降低最严重单链路超载峰值，同时保留其他业务占用。

### 运行五动作模型

在工单使用的 Python 环境安装 `tokenizers==0.22.1`，并将 `TOKENIZER_DIR` 指向与 `config/official-model.json` 的 `tokenizerSha256` 匹配的分词器目录。将 `MODEL_RUN` 设为本次工单的新目录。网关默认地址为 `http://127.0.0.1:10110/v1`，可用 `B03_MODEL_BASE_URL` 覆盖。网关需加载配置中的 `b03-upstream-1p5b-q4`。

```bash
export B03_OFFICIAL_TOKENIZER="$TOKENIZER_DIR/tokenizer.json"
python run.py run --backend official --mode workorder \
  --suite-id "$SUITE" --scenario-id "$SCENE" --script "$SCRIPT" \
  --services "$OPENING_ROSTER" --include-arrivals \
  --policy model --official-dynamic-tools --official-continue-after-readback \
  --end "$WINDOW_SECONDS" --output "$MODEL_RUN"
python run.py verify "$MODEL_RUN" --strict-source --require-complete-drain
```

五动作模式检查分词器指纹，按当单授权、原带宽、容量诊断和近 30 秒的 QoS 观测筛选可执行动作。无权或可确定选择时直接处理。需要模型时发送 500–1,500 token 的输入，只接收一个合法符号。回执区分真实调用、确定性选择和网关异常后的规则回退。

双容器入口以 `B03_DYNAMIC_TOOLS=1` 启用五动作，RC 容器内同样需要可读的 `B03_OFFICIAL_TOKENIZER`。续办开关为 `B03_CONTINUE_AFTER_READBACK=1`。单独使用 `--policy model` 走历史 v18 的 A/B/C 三动作映射，见 `config/official-model-v18.json`。

设路受理和路径生效分别记录。OM 核对业务 ID、路径 ID、逐跳序列和 `source=agent`。新路径确认或业务进入 `finished/stopped` 后，名义账本释放旧占用。接口对物理释放时刻的可见程度单独记录。官方评分结果由工作台按实例号提供。

## 恢复、复验与可选诊断知识

进程中途退出，使用同一套件、策略、授权和窗口重复运行原命令并指向同一 `RUN`，可从已登记的实例、事件游标和设路操作继续。启动条件记录在 `official-conditions.json`，原生 HTTP 回执、A2A 工单和幂等操作保存在 `official.sqlite3`。正常收口写入 `summary.json` 与 `official-manifest.json`。

```bash
python run.py verify "$RUN" --strict-source --official-source "$ORIGINAL_CHECKOUT" \
  --require-complete-drain --report "$REPORT"
```

原检出目录包含该场使用的完整源码、配置与共享知识。运行目录另行保管，含本队原始场景观测。报告区分实际模型调用、确定性短路、回退、接口受理、已确认路径和待证操作。

在同一官方工单命令后加 `--official-knowledge diagnostic-v4`，OM 会查询知识组冻结的 1.3.0 版（`knowledge/technical-v4.json`）并把依据送到 RC：K051 列出时延、抖动、误码或丢包超限的实际值与业务上限，K052 区分源端、目的端和中途节点的明确离线报告，K053 解释原带宽和配置级 QoS。诊断观测有效期默认 30 秒，可用 `--official-knowledge-max-age` 调整。原分组仿真对照继续使用仓根默认的 `run.py run` 入口（`--backend packet`），与前期基线保持完全兼容。
