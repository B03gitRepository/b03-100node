# 工单经验的采集、冻结与使用

本机制用于把已通过严格核验的工单沉淀为**冻结经验版**，供后续工单按配置开启或关闭对照（默认配置 `config/components.json` 保持关闭，常规运行不会写入经验库）。

整条链路分为 4 步：**采集事实（`collect`）→ 冻结生成版本（`freeze`）→ 导出独立部署包（`export` / `check`）→ 在后续工单中开关对照（`run.py run` / `verify`）**。运行工单时，OM 仅根据已送达证据计算八维状态特征并检索落在观测区间内的经验条目，RC 在当前写权限、合法工具目录与决策阶段内复核后决定是否采纳；整条证据链（查到的编号、实际采用的编号、工具或预算参数、设备生效与 OM 读回）都会完整写入工单回执。

---

## 一、1 分钟快速试用（仓内合成样例）

无需准备经验库，仓库内已自带合成样例 `knowledge/experience-r2.json` 以及成对配置 `config/experience-r2-on.json`（开启）和 `config/experience-r2-off.json`（关闭），可直接用于接口自测和试跑：

```bash
# 1. 运行经验流水线专项单元测试（仅需标准库，无需赛事数据）
python -B -m unittest discover -s tests -p test_fact_pipeline.py -v

# 2. 运行带版本化搜索预算的规则组离线自测（并测试导出独立自测包）
python -I -B collab/rules/check.py --edition budget-v1
python -I -B collab/rules/check.py --edition budget-v1 --export-kit ./budget-kit
python -I -B ./budget-kit/collab/rules/check.py --edition budget-v1
```

配置好本地场景数据 `B03_DATA` 后，也可直接用 `config/experience-r2-on.json` 与 `config/experience-r2-off.json` 搭配 `run.py run --policy model` 试跑开关对照。

---

## 二、从已核验工单采集与冻结

以下操作均在仓库根目录执行。正式经验仅从训练集工单构建，开发集工单只用于独立复盘对比。

```bash
# 1. 采集单张已核验工单到经验库
python experience.py collect \
  --registry "$REGISTRY" \
  --registry-sha "$REGISTRY_SHA" \
  --run "$SIGNED_RUN" \
  --proof "$STRICT_PROOF" \
  --store ./private-store

# 2. 查看库内已采集工单数量（或加 --edition <SHA> 查看某个冻结版内容）
python experience.py status --store ./private-store

# 3. 基于库内全部同条件对照证据生成冻结经验版
python experience.py freeze \
  --store ./private-store \
  --kind tool \
  --profile config/experience-selector-v1.json
```

常用参数说明（各子命令也可直接运行 `python experience.py <子命令> --help` 查看）：

| 参数 | 含义 |
|---|---|
| `--registry` | 训练/复盘工单登记索引 JSON 路径（由团队统一维护） |
| `--registry-sha` | 登记索引文件的预期 SHA-256 摘要，用于核对索引版本一致 |
| `--run` | 已完成的工单输出目录（如 `runs/train-01`） |
| `--proof` | 对应工单的严格核验报告 JSON（由 `run.py verify --strict-source --report ...` 生成） |
| `--store` | 本地经验事实库目录路径（重复导入同一归档自动按内容去重） |
| `--kind` | 冻结经验类型：`tool`（选工具建议）或 `budget`（规则搜索预算建议） |
| `--profile` | 配套部署配置模板（工具路线用 `config/experience-selector-v1.json`，预算路线用 `config/experience-budget-v1.json`） |

**采集与冻结的核心口径**：

- **采集复核**：`collect` 逐项检查工单文件完整性、源码提交、严格核验报告、完整排空状态、业务名单与写权限，只导入合规工单。
- **同条件配对比较**：`freeze` 对比同一登记实验的两份工单。两份工单须使用相同的快照、前序动作、写权限、工具语义和计分时间窗。共同归因窗口从双方设备均已确认生效时开始，到任一方出现下一次干扰或达到登记上界时结束。比较**整窗未加权未保障业务秒 `U`**，选取损失较小的方案。
- **准入门槛与回退**：新建议至少需要两个独立物理种子一致支持；缺少对照的单组样本、差异落在测量噪声范围内、正反结论冲突或共同窗口为空的样本会自动跳过，并在审计清单中记明原因。
- **首单比较范围与内容分层**：首次工具建议比较 `B` 与 `I`，首次 `X` 预算建议比较共享预算与同优先级预留预算。加权指标 `W`、原始工单摘要与本机路径仅留在审计清单；运行时条目保存无实体编号的特征区间、建议采用的工具或预算参数，以及支持该建议的种子数（`support`）。两组工单的 `U` 数值留在准入审计记录中。

---

## 三、导出并在后续工单中启用对照

冻结完成后，可将指定版本导出为独立部署包（内含冻结经验文件、技术知识以及开/关两份配置），导出后无需访问原经验事实库即可在其他目录或机器上运行与核验：

```bash
# 1. 导出独立部署包并校验文件与版本摘要
python experience.py export \
  --store ./private-store \
  --edition "$EDITION_SHA" \
  --profile config/experience-selector-v1.json \
  --output ./frozen-kit
python experience.py check --kit ./frozen-kit --edition "$EDITION_SHA"

# 2. 同条件下分别运行开启组与关闭组，并做严格核验
python run.py run --policy model --components ./frozen-kit/on.json --output runs/on
python run.py run --policy model --components ./frozen-kit/off.json --output runs/off
python run.py verify runs/on --components ./frozen-kit/on.json --strict-source --require-complete-drain --report runs/on-verified.json
python run.py verify runs/off --components ./frozen-kit/off.json --strict-source --require-complete-drain --report runs/off-verified.json
```

- **公平对照要求**：开启组（`on.json`）与关闭组（`off.json`）须使用相同的场景数据、时钟设置、业务名单与随机种子。
- **预算路线用法**：将 `freeze` 的 `--kind` 改为 `budget`，将 `freeze` 与 `export` 两处的 `--profile` 改为 `config/experience-budget-v1.json`，运行工单时使用 `--policy X`。
- **可追溯与严格复现**：严格复现需保持原 Git 提交、同版仿真引擎、数据资产及该次导出的配置文件。经验库中的 `train/facts` 按内容寻址，`editions/<SHA>/lineage` 可追查每条冻结建议对应的对照工单、反馈结果、共同窗口与准入原因。

---

## 四、四组联调说明

- **模型组**：可在同目录下替换 `choose` 适配器，读取经 OM/RC 投递且落在合法目录内的经验建议；默认配置不受影响。
- **规则组**：通过 `solve_action` 接收针对目标 `X` 的有界搜索预算；主控校验器仍独立核查原带宽、五项 QoS 与写权限边界。若规则插件更新并参与经验选策，来源绑定步骤见 [docs/KNOWLEDGE.md](KNOWLEDGE.md#规则插件更新后如何使用训练经验)。
- **知识库组**：可独立重建、导出或替换冻结经验版，并通过 `experience.py check` 验证部署包完整性。
- **仿真组**：继续沿用锁定分组引擎、版本化设备动作与逐跳 OM 读回，无需额外适配。

更多四组协作入口见 [四组协作入口](COLLABORATION_zh.md)。
