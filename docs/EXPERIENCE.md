# 从工单事实生成冻结经验

工单启动时固定一个经验版本。OM 从已送达的端点与业务证据计算八维特征，列出落在观测区间内的条目。RC 在当前写权限、合法工具和本次决策阶段内复核。工单分别存下查到的编号、实际使用的编号、工具或预算参数、设备生效和 OM 读回。配置 `config/components.json` 沿用默认流程；显式运行下列采集命令才会写入经验库。

## 采集与冻结

从仓根目录运行。登记文件由赛事项目的数据保管方提供，其外部 SHA-256 应按交付渠道核对。正式经验只读取训练索引。开发工单可登记为独立复盘，盲集由保管方留存。

```bash
python experience.py collect --registry "$REGISTRY" --registry-sha "$REGISTRY_SHA" --run "$SIGNED_RUN" --proof "$STRICT_PROOF" --store ./private-store
python experience.py status --store ./private-store
python experience.py freeze --store ./private-store --kind tool --profile config/experience-selector-v1.json
```

采集时逐件复核原生归档、来源提交、严格签证、完整排空、业务名册和权限。冻结器在同快照、同前序动作、同授权、同工具语义和同窗口下比较，由两臂较晚的设备确认到最早的下一次干扰归因，以整窗未加权 U 选择。单臂、低于自配噪声、相反证据或共同时间窗为空会留下原因。首次工具建议比较 B/I，首次 X 预算比较共享与同优先级预留。新建议需至少两个物理种子一致支持。W、原归档摘要和内部路径只留在审计清单。按已观测区间检索，支持数表示训练证据覆盖。

## 把冻结版交给后续工单

```bash
python experience.py export --store ./private-store --edition "$EDITION_SHA" --profile config/experience-selector-v1.json --output ./frozen-kit
python experience.py check --kit ./frozen-kit --edition "$EDITION_SHA"
python run.py run --policy model --components ./frozen-kit/on.json --output runs/on
python run.py run --policy model --components ./frozen-kit/off.json --output runs/off
python run.py verify runs/on --components ./frozen-kit/on.json --strict-source --require-complete-drain
```

两臂应使用同一外部数据、时钟、服务名册和种子。预算路线把 `--kind` 改为 `budget`，两处 `--profile` 改用 `config/experience-budget-v1.json`，工单指定 `--policy X`。导出包带冻结经验、技术知识和两份配置，无需访问共享事实库。严格复现使用原 Git 提交、同版引擎、资产与该次导出的配置。源库中 `train/facts` 按内容寻址，`editions/<SHA>/lineage` 可追到双方工单、反馈、共同窗口和准入原因。

## 各组自测

模型组可替换同目录下的 `choose` 适配器。规则组通过 `solve_action` 接收目标 X 的预算，仍由校验器核准原带宽、QoS 与写入范围。仿真组继续使用锁定引擎、版本化设备动作和 OM 读回。知识组可独立重建、导出或替换冻结版。

```bash
python -B -m unittest discover -s tests -p test_fact_pipeline.py -v
python -I -B collab/rules/check.py --edition budget-v1
python -I -B collab/rules/check.py --edition budget-v1 --export-kit ./budget-kit
python -I -B ./budget-kit/collab/rules/check.py --edition budget-v1
```

公开合成样例 `knowledge/experience-r2.json` 供接口自测，试跑可用 `config/experience-r2-on.json` 与 `config/experience-r2-off.json`。[四组开工说明](COLLABORATION_zh.md)
