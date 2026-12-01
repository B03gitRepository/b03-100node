"""对独占耗时、相互包含的测量和原生设备时间实施可反驳的检查。"""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
import host_clock as clock


def fixture():
    parts = dict(snapshotCopyNs=5, controllerPrepareNs=10, outerExchangeNs=100, omBeforeRcNs=11,
                 innerExchangeNs=70, rcHandlerNs=50, omAfterRcNs=9, controllerAcceptNs=6,
                 deviceGuardNs=7, sampleCopyNs=3)
    plan = {"event":"b03_rc_plan","work_id":"w","snapshot_id":"s","time_ns":1000,
            "solver_wall_ns":24, "tool_choice":{"selectionWallNs":8},"component_timing":{"sampleCopyWallNs":3},
            "host_clock":{"schema":clock.SCHEMA,"workId":"w","snapshotId":"s","parts":parts,"legacyRoleSubtotalNs":35}}
    clock.finish(plan,7)
    rpc = [{"event":"b03_a2a","kind":kind,"work_id":"w","snapshot_id":"s","message_id":msg,
            "parent_message_id":parent,"wall_ns":ns}
           for kind,msg,parent,ns in (("observe","o",None,94),("control_request","r","o",60))]
    return plan, rpc


class HostClockTests(unittest.TestCase):
    def test_disjoint_fault_injection(self):
        base,_ = fixture()
        p = base["host_clock"]["parts"]
        self.assertEqual(clock.check(base), dict(hostComputeNs=95, outerProtocolNs=10, innerProtocolNs=20, readyDurationNs=125))
        for affected, shift in (
            (("snapshotCopyNs",), 4), (("controllerPrepareNs",), 4),
            (("omBeforeRcNs","outerExchangeNs"), 4),
            (("rcHandlerNs","innerExchangeNs","outerExchangeNs"), 4),
            (("omAfterRcNs","outerExchangeNs"), 4), (("outerExchangeNs","innerExchangeNs"), 4),
            (("outerExchangeNs",), 4), (("controllerAcceptNs",), 4), (("deviceGuardNs",), 4),
            (("rcHandlerNs","innerExchangeNs","outerExchangeNs","sampleCopyNs"), 0),
        ):
            with self.subTest(affected=affected):
                changed=dict(p)
                for key in affected:changed[key]+=4
                self.assertEqual(clock.totals(changed)["readyDurationNs"],125+shift)

    def test_reject_double_or_missing_charge_and_early_device_event(self):
        p,rpc=fixture()
        c={"components":{"simulator":{"planClock":clock.SCHEMA}}}
        event={"event":"work_started","work_id":"w","snapshot_id":"s","solver_ready_at_ns":1125}
        issue={"event":"work_step","work_id":"w","time_ns":1125}
        self.assertEqual(clock.verify_plans(c,[*rpc,p,event,issue])["plans"],1)
        for delta in (-1,20):
            copy=deepcopy(p);copy["decision_wall_ns"]+=delta
            with self.assertRaises(ValueError):clock.check(copy)
        with self.assertRaises(ValueError):clock.verify_plans(c,[*rpc,p,event,dict(issue,time_ns=1124)])
        with self.assertRaises(ValueError):clock.verify_plans(c,[rpc[0],dict(rpc[1],parent_message_id="other"),p])
        with self.assertRaises(ValueError):clock.verify_plans(c,[rpc[0],dict(rpc[1],wall_ns=75),p])
        with self.assertRaises(ValueError):clock.verify_plans(c,[*rpc,p,dict(event,solver_ready_at_ns=1124)])

    def test_old_edition_and_void_orders(self):
        p,rpc=fixture()
        old=deepcopy(p);old.pop("host_clock")
        self.assertIsNone(clock.verify_plans({},[old]))
        with self.assertRaises(ValueError):clock.verify_plans({},[p])
        with self.assertRaises(ValueError):clock.verify_plans({"components":{"simulator":{"planClock":clock.SCHEMA}}},[old])
        p["solver_wall_ns"]=p["tool_choice"]["selectionWallNs"]=p["host_clock"]["legacyRoleSubtotalNs"]=0
        self.assertGreater(clock.check(p)["readyDurationNs"],0)
