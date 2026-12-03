"""用相同的服务器回复验证开局建账与设备写后读回的不同职责。"""
from copy import deepcopy
import json
import sqlite3
import unittest

from test_official_workorders import DeliveredState, ok, qos
from official_verify import native_opening_details, verify_opening_details


SID = "TSVa"
HOPS = [{"type":"link","id":"L"}]


class Client:
    def __init__(self, status="running", path=None):
        self.detail = {"serviceId": SID, "srcNodeId":"a", "dstNodeId":"b", "priority":2,
                       "serviceType":"data","category":"test","status":status,"requirement":qos(40),
                       "path": {"pathId":"P","segments":deepcopy(HOPS)} if path is None else path}
        self.log=[]
        self.clock=15

    def get(self, url):
        self.log.append(url)
        self.clock+=2
        if url.endswith("/path"):
            return ok(self.clock,{"serviceId":SID,"pathId":"P","source":"system","segments":deepcopy(HOPS)})
        return ok(self.clock,deepcopy(self.detail))


def fixture(status="running",path=None):
    c=Client(status,path)
    s=DeliveredState({"instanceId":"demo","t0TsUs":10},c,1_000_000_000)
    s.nodes={k:{"status":"online"} for k in ("a","b")}
    s.links={"L":{"linkId":"L","srcNodeId":"a","dstNodeId":"b","status":"up","params":qos(100)}}
    s.roster={SID:{"status":status}}
    return c,s


class OpeningDetailsTest(unittest.TestCase):
    def test_one_native_get_and_same_demand_as_two_gets(self):
        c,short=fixture()
        d,long=fixture()
        short.refresh_services([SID],opening_details=True)
        long.refresh_services([SID])
        self.assertEqual(c.log,["/services/"+SID])
        self.assertEqual(d.log,["/services/"+SID,"/services/"+SID+"/path"])
        self.assertEqual(short.account.occupied_bps(),long.account.occupied_bps())
        self.assertEqual(short.snapshot()["assignments"],long.snapshot()["assignments"])
        self.assertEqual(short.evidence[SID]["pathObservation"],"service_detail.path")
        self.assertNotIn("source",short.paths[SID])
        short.refresh_services([SID])
        self.assertEqual(c.log[-1],"/services/"+SID+"/path")
        self.assertNotIn("pathObservation",short.evidence[SID])

    def test_dedicated_fallback_for_failed_or_incomplete_embedded_path(self):
        for status,path in [("failed",None),("pending",None),("running",{}),
                            ("running",{"pathId":"P","segments":[{"id":"else","type":"link"}]})]:
            c,state=fixture(status,path)
            state.refresh_services([SID],opening_details=True)
            self.assertEqual(c.log[-1],"/services/"+SID+"/path")
            self.assertNotIn("pathObservation",state.evidence[SID])

    def test_new_detail_cannot_confirm_own_write_or_release_previous_capacity(self):
        c,s=fixture();s.refresh_services([SID],opening_details=True)
        initial=dict(s.account.occupied_bps())
        c.detail["path"]["pathId"]="P2"
        reply=c.get("/services/"+SID)
        blocked=s.account.observe("demo",SID,reply,None,expected_path=("P2",["L"]),opening_detail=True)
        self.assertEqual(blocked["state"],"dedicated_read_required")
        self.assertEqual(initial,s.account.occupied_bps())
        s.pending_paths[SID]=("P2",("L",))
        sid,detail,path=s.read_service(SID,opening_details=True)
        self.assertIsNotNone(path)
        self.assertEqual(s.accept_service(sid,detail,path,opening_details=True)["state"],"pending_own_write")
        self.assertIn(SID,s.incomplete)

    def test_strict_audit_ties_source_and_received_time_to_original_path(self):
        c,s=fixture();s.refresh_services([SID],opening_details=True)
        r={"snapshot":s.snapshot(),"observationTimes":s.evidence}
        with sqlite3.connect(":memory:") as d:
            d.execute("create table calls (ordinal integer primary key,record text)")
            for i,demand in enumerate((40,50)):
                raw=deepcopy(c.detail);raw["requirement"]["bandwidthBps"]=demand
                rec={"method":"GET","agent":"b03-om","resource":"/services/"+SID,"reply":ok(17+i,raw),
                     "receivedEpochUs":19+i}
                d.execute("insert into calls(record) values(?)",(json.dumps(rec),))
            ix=native_opening_details(d)
        verify_opening_details(r,{SID},ix)
        for r2,opening,idx in [(r,set(),ix),(r,{SID},None)]:
            with self.assertRaises(ValueError):verify_opening_details(r2,opening,idx)
        for field,value in [("linkIds",["other"]),("allocatedBps",50)]:
            r2=deepcopy(r);r2["snapshot"]["assignments"][SID][field]=value
            with self.assertRaises(ValueError):verify_opening_details(r2,{SID},ix)
        r2=deepcopy(r);r2["observationTimes"][SID]["receivedUs"]=18
        with self.assertRaises(ValueError):verify_opening_details(r2,{SID},ix)
