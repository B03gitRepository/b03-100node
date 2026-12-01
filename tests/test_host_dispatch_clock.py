"""在确定性时钟下验证设备守卫及 OM 终签的等待、重授权和重复回调。"""
from pathlib import Path
from unittest.mock import patch
import sys
import unittest
root=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(root/"src"),str(root/"src/packet")]
from host_dispatch import HostStages, SCHEMA, verify_stages


class Loop:
    def __init__(self):
        self.work={"work_id":"w"}
        self.config={"observation_ttl_ns":1000}
        self.confirmed={}
        self.allowed=True
        self.generation=0
        self.demand={"services":{"service":{"observed_at_ns":0,"node_id":"n"}}}
        self.links={"links":{}}
        self.events=[]
        self.issued=[]
        self.scheduled=[]
        self.stages=HostStages(self)
        self.stages.delivered_generation=lambda:self.generation
        self.stages.wake_at=lambda due,serial:self.scheduled.append((due,serial))

    def _planning_inputs(self,links,demands,now):
        return self.allowed, now<=1000

    def _snapshots(self,now):
        return self.links,self.demand

    def _event(self,event,now,**fields):
        self.events.append(dict(fields,event=event,time_ns=now,work_id="w"))

    def _commit_host_stage(self,now,kind,payload,restart):
        self.issued.append((now,kind,restart))


def conditions():
    return {"components":{"simulator":{"planClock":"b03.packet.host-ready.v1","dispatchClock":SCHEMA}}}


class DispatchClockTests(unittest.TestCase):
    def test_device_waits_once_then_issues(self):
        loop=Loop()
        spec={"phase":"install","sid":"service"}
        with patch("host_dispatch.perf_counter_ns",return_value=17):
            loop.stages.prepare("step",20,6,spec,loop.links,loop.demand)
        loop.stages.resume(30)
        self.assertEqual(loop.issued,[])
        loop.stages.resume(31);loop.stages.resume(31)
        self.assertEqual(loop.issued,[(31,"step",False)])
        loop._event("work_step",31,phase="install",service_id="service")
        rec=verify_stages(conditions(),loop.events)
        self.assertEqual(rec["stageWallNs"]["step"],11)
        with self.assertRaises(ValueError):
            verify_stages(conditions(),[dict(r,time_ns=30) if r["event"]=="work_step" else r for r in loop.events])

    def test_new_evidence_rechecked_and_charged_once(self):
        for changed in (False,True):
            loop=Loop()
            with patch("host_dispatch.perf_counter_ns",side_effect=[7,40,44]):
                loop.stages.prepare("step",0,0,{"phase":"release","sid":"service"},loop.links,loop.demand)
                loop.generation+=1
                if changed:loop.allowed=False
                loop.stages.resume(7)
            self.assertFalse(loop.issued)
            loop.stages.resume(11)
            self.assertEqual(loop.issued,[(11,"step",changed)])
            rec=verify_stages(conditions(),loop.events)
            self.assertEqual((rec["rechecks"],rec["stageWallNs"]["step"]),(1,11))

    def test_ttl_expires_without_an_extra_message(self):
        loop=Loop()
        with patch("host_dispatch.perf_counter_ns",side_effect=[9,40,42]):
            loop.stages.prepare("step",995,0,{"phase":"release","sid":"service"},loop.links,loop.demand)
            loop.stages.resume(1004)
        loop.stages.resume(1006)
        self.assertEqual(loop.issued,[(1006,"step",True)])

    def test_signature_waits_for_verification_and_all_prior_work(self):
        loop=Loop()
        with patch("host_dispatch.perf_counter_ns",return_value=14):
            loop.stages.prepare("signature",10,9,{},loop.links,loop.demand,prior_ns=31)
        loop.stages.resume(45)
        self.assertFalse(loop.issued)
        loop.stages.resume(46)
        signature={"evidenceAtNs":10,"durationNs":30,"callerPrepareNs":2,"protocolNs":25,"omComputeNs":3}
        loop._event("work_verified",46,om={"hostVerifyClock":signature})
        self.assertEqual(verify_stages(conditions(),loop.events)["stageWallNs"]["signature"],36)
        signature["protocolNs"]=55;signature["durationNs"]=60
        with self.assertRaises(ValueError):verify_stages(conditions(),loop.events)
