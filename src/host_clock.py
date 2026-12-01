"""工单主机时钟。使用每个角色自身的单调时钟时长，独立计算嵌套 A2A 的独占部分。"""

SCHEMA = "b03.packet.host-ready.v1"
PARTS = ("snapshotCopyNs", "controllerPrepareNs", "outerExchangeNs", "omBeforeRcNs", "innerExchangeNs",
         "rcHandlerNs", "omAfterRcNs", "controllerAcceptNs", "deviceGuardNs", "sampleCopyNs")
TOTALS = ("hostComputeNs", "outerProtocolNs", "innerProtocolNs", "readyDurationNs")


def enabled(simulator):
    selected = simulator.get("planClock")
    if selected is not None and selected != SCHEMA:
        raise ValueError("未知的工单计时版本")
    return selected == SCHEMA


def totals(parts):
    if set(parts) != set(PARTS) or any(type(v) is not int or v < 0 for v in parts.values()):
        raise ValueError("工单计时区间缺失或非法")
    outer = parts["outerExchangeNs"] - parts["omBeforeRcNs"] - parts["innerExchangeNs"] - parts["omAfterRcNs"]
    inner = parts["innerExchangeNs"] - parts["rcHandlerNs"]
    if min(outer, inner) < 0 or parts["sampleCopyNs"] > parts["rcHandlerNs"]:
        raise ValueError("角色处理时长超出调用方往返区间")
    used = sum(parts[key] for key in ("snapshotCopyNs","controllerPrepareNs","omBeforeRcNs","rcHandlerNs",
                                     "omAfterRcNs","controllerAcceptNs","deviceGuardNs")) - parts["sampleCopyNs"]
    return {"hostComputeNs": used, "outerProtocolNs": outer, "innerProtocolNs": inner,
            "readyDurationNs": used + outer + inner}


def finish(plan, device_guard_ns):
    clock = plan["host_clock"]
    clock["parts"]["deviceGuardNs"] = device_guard_ns
    clock["totals"] = totals(clock["parts"])
    plan["decision_wall_ns"] = clock["totals"]["readyDurationNs"]
    if "lifecycle_wall_ns" in plan:
        plan["lifecycle_wall_ns"] = plan["decision_wall_ns"]


def check(plan):
    clock = plan["host_clock"]
    if (set(clock) != {"schema","workId","snapshotId","parts","totals","legacyRoleSubtotalNs"}
            or clock["schema"] != SCHEMA or clock["workId"] != plan["work_id"]
            or clock["snapshotId"] != plan["snapshot_id"]):
        raise ValueError("计时回执未绑定本工单和快照")
    sums = totals(clock["parts"])
    legacy = clock["legacyRoleSubtotalNs"]
    timing = plan.get("component_timing", {})
    selection = plan["tool_choice"]["selectionWallNs"]
    solver = plan["solver_wall_ns"]
    if (clock["totals"] != sums or plan["decision_wall_ns"] != sums["readyDurationNs"]
            or type(legacy) is not int or not 0 <= solver + selection <= legacy <= sums["hostComputeNs"]
            or clock["parts"]["sampleCopyNs"] != timing.get("sampleCopyWallNs",0)):
        raise ValueError("原生求解、主机计算与独占交接无法对账")
    return sums


def verify_plans(conditions, events):
    expect = enabled((conditions.get("components") or {}).get("simulator", {}))
    plans = [r for r in events if r["event"] == "b03_rc_plan"]
    if any(("host_clock" in row) != expect for row in plans):
        raise ValueError("工单计时版本与已封存的组件登记不符")
    if not expect:
        return None
    seen, accounted, by_id = set(), {key: 0 for key in TOTALS}, {}
    for row in plans:
        key = row["work_id"]
        if key in seen:
            raise ValueError("重复的工单就绪回执")
        seen.add(key)
        values = check(row)
        for k in TOTALS:
            accounted[k] += values[k]
        by_id[key] = (row["snapshot_id"], row["time_ns"] + values["readyDurationNs"])
    calls = {}
    for row in events:
        if row["event"] == "b03_a2a" and row["kind"] in ("observe", "control_request"):
            key = (row["work_id"], row["kind"])
            if key in calls:
                raise ValueError("同一工单出现重复的角色往返回执")
            calls[key] = row
    for row in plans:
        wid = row["work_id"]
        om = calls.get((wid, "observe"))
        rc = calls.get((wid, "control_request"))
        parts = row["host_clock"]["parts"]
        if (om is None or rc is None or rc["parent_message_id"] != om["message_id"]
                or any(c["snapshot_id"] != row["snapshot_id"] for c in (om, rc))
                or not parts["rcHandlerNs"] <= rc["wall_ns"] <= parts["innerExchangeNs"]
                or not parts["omBeforeRcNs"] + parts["innerExchangeNs"] + parts["omAfterRcNs"] <= om["wall_ns"] <= parts["outerExchangeNs"]):
            raise ValueError("角色分段与实际父子 A2A 回执不符")
    for row in events:
        kind, key = row["event"], row.get("work_id")
        if kind == "work_started":
            if key not in by_id or by_id[key] != (row["snapshot_id"], row["solver_ready_at_ns"]):
                raise ValueError("实际发单门槛与角色时钟不同")
        if key in by_id and (kind == "work_step" or (kind == "readback_requested" and row.get("independent"))):
            if row["time_ns"] < by_id[key][1]:
                raise ValueError("写入或只读查询提前执行")
    return {"schema": SCHEMA, "plans": len(plans), "totals": accounted}
