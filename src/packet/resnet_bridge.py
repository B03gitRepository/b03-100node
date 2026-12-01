"""将原生 resnet_py 仿真引擎桥接到 B03 的时钟、观测、设备执行与计量端口。"""
from collections import Counter
from copy import deepcopy
from functools import partial
from types import SimpleNamespace

from resnet.control.diagnosis import is_active_demand
from resnet.control.interfaces import validate_policy_result
from resnet.control.loop import ControlLoop
import b03_formulas as formula
from resnet.simulation.simulation import Simulation

from simulator_ports import Ports, ack_record, execution_record, meter_record
from packet_measure import BusinessMeter, request_row
from packet_device_readback import rule_fields


def validate_install_choice(choice, service, links, now, qos_profile):
    """在主控最终下发关口校验原生完整业务载荷速率与五项原始 QoS 上限。"""
    validate_policy_result({"decided_at_ns": now, "decisions": [choice]}, service, links, now_ns=now)
    if not choice["accepted"] or choice["reserved_bps"] != service.required_bps:
        raise ValueError("original_full_payload_rate_required")
    if qos_profile == "official":
        _, violations = formula.packet_quality(service, choice["link_path"], links["links"], qos_profile="official")
        if violations:
            raise ValueError("original_qos:" + ",".join(violations))


class ReportingExecutor:
    """将全部指令委托给原生节点执行器，仅在本地只读查询成功时附带采样设备转发状态。"""

    def __init__(self, executor, read_local):
        self.executor = executor
        self.read_local = read_local
        self.samples = {}

    def __getattr__(self, name):
        return getattr(self.executor, name)

    def receive(self, command, received_at_ns, packet_uid, source_node_id):
        ack = self.executor.receive(command, received_at_ns, packet_uid, source_node_id)
        action = command.get("action", {}) if isinstance(command, dict) else {}
        if not isinstance(action, dict) or action.get("op") != "query":
            return ack
        cid = ack["command_id"]
        if ack["status"] == "applied":
            sid, epoch = action["service_id"], action["epoch"]
            self.samples[cid] = {
                "service_id": sid, "epoch": epoch, "observed_at_ns": ack["executed_at_ns"],
                "request_packet_uid": packet_uid, "result": self.read_local(sid, epoch),
            }
        if ack["status"] == "applied" or (
            ack["status"] == "duplicate" and ack["original_status"] == "applied"
        ):
            # 重复到达的查询指令直接重放首次采集的样本及其原始时钟与分组编号。
            ack["b03_readback"] = deepcopy(self.samples[cid])
        return ack


class ControlPort:
    """向工单循环暴露的只读/唯一写入端口：仅提供已送达观测缓存和唯一分组指令发送器。"""

    def __init__(self, controller):
        self.link_reports = SimpleNamespace(snapshot=controller.link_reports.snapshot)
        self.service_reports = SimpleNamespace(snapshot=controller.service_reports.snapshot,
                                               get_spec=controller.service_reports.get_spec)
        self.send_command = controller.send_command
        self.log_control = controller._controller_log
        self.options = deepcopy(controller.options)


def installed_path(sim, sid):
    source, spec = sim.sources[sid], sim.services[sid]
    if not source.active or source.rate_bps <= 0 or not source.epoch:
        return None
    nodes, links = [spec.src_node_id], []
    while nodes[-1] != spec.dst_node_id:
        key = nodes[-1], sid, source.epoch
        if key in sim.retired or key not in sim.rules:
            return None
        peer, link = sim.rules[key]
        if peer in nodes or peer not in sim.links[link].endpoints or nodes[-1] not in sim.links[link].endpoints:
            return None
        nodes.append(peer)
        links.append(link)
    return {"nodes": nodes, "linkIds": links, "allocatedBps": source.rate_bps, "epoch": source.epoch}


def attach_device_readers(sim):
    """在仿真时钟首次推进前，为每个节点接入本地只读状态采集器。"""

    def port(node, executor):
        def read(sid, epoch):
            key = (node, sid, epoch)
            route = sim.rules.get(key)
            local_source = None
            if node == executor.service_specs[sid].src_node_id:
                source, demand = sim.sources[sid], executor.demand_state(sid)
                local_source = {
                    "enabled": executor.source_enabled.get(sid, False),
                    "active_epoch": executor.active_epochs.get(sid, 0),
                    "epoch": source.epoch, "rate_bps": source.rate_bps, "active": source.active,
                    "demand_revision": demand["revision"], "demand_active": demand["active"],
                    "registered": demand["registered"],
                }
            return {
                "prepared": rule_fields(executor.prepared.get((sid, epoch))),
                "installed": rule_fields(executor.installed.get((sid, epoch))),
                "forwarding": None if route is None else {"next_node_id": route[0], "link_id": route[1]},
                "retired": key in sim.retired, "source": local_source,
            }
        return read

    for node, executor in list(sim.control.node_executors.items()):
        sim.control.node_executors[node] = ReportingExecutor(executor, port(node, executor))


def bind_work_loop(sim, roles, emit, *, defer_unreachable_cleanup=True):
    """在 Simulation 构造完成后、首次推进时钟前立即绑定工单执行循环。"""
    from packet_device import WorkLoop
    control = sim.control
    if (sim.config.get("mode") != "control" or control is None or sim.now != 0
            or not isinstance(control.loop, ControlLoop) or isinstance(control.loop, WorkLoop)
            or control.loop.command_count or control.loop.last_decision_ns != -10**18):
        raise ValueError("requires a fresh control-mode Simulation")
    if not callable(emit) or not callable(getattr(roles, "plan", None)) or not callable(getattr(roles, "verify", None)):
        raise TypeError("expected an event sink and plan/verify roles")
    loop = WorkLoop(ControlPort(control), roles, emit, defer_unreachable_cleanup=defer_unreachable_cleanup)
    if loop.host_stages is not None:
        # 此端口只传递已接收缓存是否更新，以及控制器在线时的原生唤醒。
        sim._host_delivery_generation = 0
        loop.host_stages.delivered_generation = lambda: sim._host_delivery_generation

        def wake_at(when, serial):
            def complete():
                stage = loop.host_stages.pending
                if (stage is not None and stage["id"] == serial and loop.work is not None
                        and sim.state.node_online[control.controller_id]):
                    loop.now_ns = sim.now
                    loop._advance_work(sim.now)
            sim.schedule(when, complete)
        loop.host_stages.wake_at = wake_at
    attach_device_readers(sim)
    control.loop = loop
    return loop


class MeasurementMixin:
    """扩展基类（Mixin）：观测原生事件与状态转换，并支持在测试回合中按需注入单次收包故障。"""
    def __init__(self, *args, drop_install_ack=False, **kwargs):
        self.meter = None
        self._meter_at = None
        self.drop_install_ack = drop_install_ack
        self.dropped_ack = None
        super().__init__(*args, **kwargs)

    def connect_work_order(self, roles, emit, *, defer_unreachable_cleanup=True):
        return bind_work_loop(self, roles, emit, defer_unreachable_cleanup=defer_unreachable_cleanup)

    def meter_snapshot(self):
        sim = self
        nodes = {n: {"_online": online} for n, online in sim.state.node_online.items()}
        links = {}
        for lid, native in sim.links.items():
            p = native.parameters
            a, b = native.endpoints
            links[lid] = {"linkId": lid, "srcNodeId": a, "dstNodeId": b, "_online": native.effective_up,
                          "params": {"bandwidthBps": p["capacity_bps"], "delayMs": p["delay_ms"],
                                     "jitterMs": p["jitter_ms"], "ber": p["ber"], "packetLossRate": p["packet_loss_rate"]}}
        requests = {sid: request_row(sim.services[sid]) for sid, demand in sim.demands.items() if demand["registered"] and demand["active"]}
        assignments = {sid: installed_path(sim, sid) for sid in requests}
        return nodes, links, requests, assignments

    def payload_wire_bps(self, rate):
        return formula.wire_bps(rate, self.config["payload_bytes"])

    def meter_interval(self, row):
        pass

    def finish_meter(self):
        return self.meter.close()

    def close_meter(self):
        self.meter.file.close()

    def start_meter(self, directory, solver):
        self.meter = BusinessMeter(self, directory, solver)
        self.schedule(self.start_ns, self.meter.sample, priority=10)
        self.schedule(self.end_ns, self.meter.sample, priority=10)

    def log(self, name, row):
        super().log(name, row)
        if name == "controller" and hasattr(self, "_host_delivery_generation"):
            event = row["event"]
            if event == "ack_received" or (event in {"observation","service_observation"} and row["result"]["accepted"]):
                self._host_delivery_generation += 1
        if self.meter is not None and name in {"batches", "executions", "source-state", "service-local", "routes"}:
            if self.start_ns <= self.now < self.end_ns and self._meter_at != self.now:
                self._meter_at = self.now
                self.schedule(self.now, self.meter.sample, priority=10)

    def _link_arrival(self, packet, peer_node_id, link_id):
        msg = packet.message if packet.kind == "control" else None
        if (self.drop_install_ack and self.dropped_ack is None and msg and msg.get("kind") == "ack"
                and msg.get("status") == "applied" and msg.get("reason") == "install"
                and peer_node_id == packet.dst_node_id and packet.src_node_id != peer_node_id):
            self.dropped_ack = {"event": "withhold_received_ack", "time_ns": self.now, "packet_uid": packet.uid,
                                "node": packet.src_node_id, "last_link": link_id, "command_id": msg["command_id"],
                                "plan_id": msg["plan_id"], "device_effect_ns": msg["executed_at_ns"]}
            self.log("fault", self.dropped_ack)
            self._drop(packet, "b03_receiver_fault_single_ack", link_id)
            return
        super()._link_arrival(packet, peer_node_id, link_id)


class MeasuredSimulation(MeasurementMixin, Simulation):
    """附带共享业务计量器的标准原生分组仿真类。"""


class PublicSimulation(MeasurementMixin, Simulation):
    """对外暴露四类纯数据回调端口的分组仿真包装类。"""

    def __init__(self, *args, port_provider=None, **kwargs):
        self.ports = Ports(port_provider)
        self._drained = False
        super().__init__(*args, **kwargs)

    def advance(self, until_ns):
        if self.ports.terminal:
            raise RuntimeError("Physical simulation finished before post-drain delivery")
        super().advance(until_ns)
        self._drained = until_ns == self.stop_ns

    def finish_meter(self):
        if not self._drained or self.ports.terminal:
            raise RuntimeError("Complete all events through the drain boundary before replaying evaluator data")
        result = super().finish_meter()
        self.ports.finish(self.stop_ns)
        return result

    def close(self):
        try:
            self.ports.close()
        finally:
            super().close()

    def meter_interval(self, row):
        self.ports.observe("meter", meter_record(row))

    def _physical_batch(self, row):
        now = row["time_ns"]
        if self.control is None or not self.start_ns <= now < self.end_ns:
            return
        changes = []
        nodes = set()
        for operation in row["operations"]:
            if operation["kind"] != "official_event":
                continue
            data = operation["payload"]
            if data["eventType"] in ("link_state", "link_param_change"):
                lid = data["attrs"]["linkId"]
                endpoints = sorted(self.links[lid].endpoints)
                changes.append({"type": data["eventType"], "linkId": lid, "endpointIds": endpoints})
                nodes.update(endpoints)
        if not changes:
            return
        # 仅对可见链路变化批次递增序号，避免需求事件通过序号间接暴露给尚未收到上报的策略。
        event = {"sequence": self.ports.counts["event"] + 1, "timeNs": now, "changes": changes,
                 "probeNodes": sorted(nodes), "remainingNs": self.end_ns - now}
        for node, delay in self.ports.event(event):
            details = {"sequence": row["sequence"], "nodeId": node, "changedAtNs": now, "dueNs": now + delay}
            self.log("simulator-events", {"event": "probe_requested", **details})
            self.schedule(now + delay, partial(self._sample_port, details))

    def _sample_port(self, details):
        node = details["nodeId"]
        online = self.state.node_online[node]
        self.log("simulator-events", {**details, "event": "probe_sampled" if online else "probe_skipped_offline",
                                      "timeNs": self.now})
        if online:
            self.control.send_probes(node)

    def log(self, name, row):
        super().log(name, row)
        if name == "batches":
            self._physical_batch(row)
        elif name == "controller" and row["event"] in ("observation", "service_observation"):
            msg = row["probe"] if row["event"] == "observation" else row["message"]
            self.ports.observe("observation", {
                "kind": msg["kind"], "sampledAtNs": msg["observed_at_ns"], "arrivedAtNs": row["time_ns"],
                "packetUid": row["packet_uid"], "nodeId": msg["node_id"], "sequence": msg["seq"],
                "accepted": row["result"]["accepted"], "reason": row["result"]["reason"], "message": msg,
            })
        elif name == "executions":
            self.ports.observe("device", execution_record(row))
        elif name == "controller" and row["event"] == "ack_received":
            self.ports.observe("device", ack_record(row))


def public_type(registration, factory):
    if factory is None:
        return PublicSimulation

    class RegisteredSimulation(PublicSimulation):
        def __init__(self, *args, **kwargs):
            settings = deepcopy(registration.get("settings", {}))
            provider = factory(settings)
            identity = (getattr(provider, "id", None), getattr(provider, "version", None),
                        getattr(provider, "contractVersion", None))
            if identity != (registration["id"], registration["version"], registration["contractVersion"]):
                raise ValueError("Public simulator identity differs from its registration")
            super().__init__(*args, port_provider=provider, **kwargs)

    return RegisteredSimulation
