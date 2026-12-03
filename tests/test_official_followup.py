"""复现联合工单的首条路径晚确认，核对之后重新授权、只读保护、断进程恢复及重复交付。"""
from copy import deepcopy
import json
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import Mock

from official_followup import remaining, validate_order
from official_journal import Journal
from official_roles import diagnose
from official_workorders import Workorders
from test_official_workorders import network, ok, qos


class ConfirmedFollowupTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory=tmp.name
        self.started={"instanceId":"test-late","t0TsUs":time.time_ns()//1000}
        self.journal=Journal(self.directory,self.started)
        self.addCleanup(lambda:self.journal.close())
        self.op="issued"
        self.parent="first-work"
        self.s1="TSV-DEMO-B";self.s2="TSV-DEMO-A"
        self.origin={"sourceWork":self.parent,"services":[self.s2]}
        self.body={"requestId":self.op,"segments":[{"type":"link","id":"D"}]}

    def arm(self):
        self.journal.intent(self.s1,self.body,prior={"followup":self.origin})
        self.journal.order(self.parent,{"actions":[{"service":self.s1,"body":self.body,"status":"readback_unconfirmed"}],
            "result":{"audit":{"changedServiceIds":[self.s1,self.s2]},"target":{self.s1:{"linkIds":["D"]},self.s2:{"linkIds":["F"]}}},
            "diagnosis":{"authority":{"executableServiceIds":[self.s1,self.s2]}}})
        self.journal.mark_write(self.op,"accepted",acknowledgement=ok(100,{"result":"accepted","pathId":"P2"}))

    def confirm(self):
        path=ok(160,{"pathId":"P2","serviceId":self.s1,"source":"agent","segments":self.body["segments"]})
        self.journal.record({"agent":"b03-om","method":"GET","resource":"/services/"+self.s1+"/path",
                             "reply":path,"receivedEpochUs":170})
        self.journal.mark_write(self.op,"verified",readback={"path":path,"proof":{"confirmed":True}})

    def next_receipt(self,actions=None):
        return {"workId":"next","trigger":{"confirmedWriteFollowups":self.journal.confirmed_followups(),"followupAsOfUs":195},
                "actions":actions or [],"afterReadbackSettlements":{self.op:"rechecked"}}

    def test_only_verified_write_becomes_ready_across_process_reopen(self):
        self.arm()
        for st in ("dispatched","accepted","unconfirmed","terminal_before_confirmation","rejected"):
            self.journal.mark_write(self.op,st)
            self.assertEqual(self.journal.confirmed_followups(),[])
        self.confirm()
        self.journal.close()
        self.journal=Journal(self.directory,self.started)
        self.assertEqual(self.journal.confirmed_followups(),
                         [{**self.origin,"operation":self.op,"pathReadUs":160}])
        rec=self.next_receipt()
        self.journal.order(rec["workId"],rec)
        validate_order(self.journal.db,rec,True)
        self.assertEqual(self.journal.confirmed_followups(),[])
        self.journal.order(rec["workId"],rec)
        with self.assertRaisesRegex(ValueError,"已处置"):
            self.journal.order("duplicate",dict(rec,workId="duplicate"))

    def test_rejects_new_authority_and_future_or_unbound_path(self):
        self.arm();self.confirm();rec=self.next_receipt();self.journal.order("next",rec)
        for field,value in (("services",[self.s2,"BGV-DEMO-X"]),("sourceWork","other"),("pathReadUs",159)):
            forged=deepcopy(rec);forged["trigger"]["confirmedWriteFollowups"][0][field]=value
            with self.assertRaises(ValueError):validate_order(self.journal.db,forged,True)
        forged=deepcopy(rec);forged["trigger"]["followupAsOfUs"]=165
        with self.assertRaisesRegex(ValueError,"尚未送达"):validate_order(self.journal.db,forged,True)
        with self.assertRaises(ValueError):validate_order(self.journal.db,rec,False)
        omitted=deepcopy(rec)
        omitted.update(snapshot={"requests":{self.s2:{}}},diagnosis={"capacityU":{"permittedAtOM":[]},"authority":{"protectedServiceIds":[]}})
        with self.assertRaisesRegex(ValueError,"重新核查"):
            validate_order(self.journal.db,omitted,True)
        omitted["diagnosis"]["authority"]["protectedServiceIds"]=[self.s2]
        validate_order(self.journal.db,omitted,True)

    def test_new_evidence_does_not_consume_outstanding_review(self):
        self.arm();self.confirm()
        rec=self.next_receipt([{"service":self.s2,"status":"new_evidence_requires_replanning"}])
        rec.pop("afterReadbackSettlements")
        self.journal.order(rec["workId"],rec)
        validate_order(self.journal.db,rec,True)
        self.assertEqual(len(self.journal.confirmed_followups()),1)

    def test_only_original_real_path_targets_are_carried(self):
        target={self.s1:{"linkIds":["D"]},self.s2:{"linkIds":["F"]},"TSV0":None,"BGV2":{"linkIds":["P"]}}
        diag={"executableServiceIds":[self.s1,self.s2,"TSV0"]}
        self.assertEqual(remaining({"target":target},list(target),self.s1,diag),[self.s2])

    def test_actual_plan_persists_other_authorized_path_before_delayed_ack(self):
        s=network()
        s["links"]["D"]={"srcNodeId":"start","dstNodeId":"end","_online":True,"params":qos(12)}
        services={self.s1:"s",self.s2:"h"}
        s["requests"]={sid:dict(s["requests"][old],serviceId=sid,priority=8 if sid==self.s1 else 6) for sid,old in services.items()}
        s["assignments"]={sid:s["assignments"][old] for sid,old in services.items()}
        state=Mock()
        state.instance=self.started["instanceId"];state.t0=self.started["t0TsUs"];state.snapshot.return_value=s
        state.roster=dict.fromkeys(services,{});state.incomplete=set();state.pending_paths={};state.evidence={}
        old_path=lambda sid:{"serviceId":sid,"pathId":"old","segments":[{"id":k,"type":"link"} for k in ("a","congested")]}
        state.paths={sid:old_path(sid) for sid in services}
        state.read_service.side_effect=lambda sid:(sid,ok(100,dict(s["requests"][sid],actual={"qosMeet":False},status="running")),ok(100,old_path(sid)))
        bus=Mock();rc=Mock();rc.submit.return_value=ok(105,{"result":"accepted","pathId":"new","effectiveTsUs":108})
        args=SimpleNamespace(services="all",protected_services=None,writable_services=None,include_arrivals=False,
                             official_continue_after_readback=True,policy="I",end=1800)
        worker=Workorders(state,self.journal,rc,bus,args)
        worker.verify=Mock(return_value={"proof":{"confirmed":False,"reason":"path_not_matched"}})
        proposal={"audit":{"changedServiceIds":list(services)},
                  "target":{sid:{"nodes":["start","end"],"linkIds":["D"],"allocatedBps":4} for sid in services}}
        def exchange(kind,work,cut,payload,**kw):
            return (diagnose(payload) if kind=="observe" else proposal),{"message_id":kind}
        bus.exchange.side_effect=exchange
        result=worker.plan({"kind":"initial"},set(services),0)
        self.assertEqual([a["service"] for a in result["actions"]],[self.s1])
        self.assertEqual(result["deferredServiceIds"],[self.s2])
        op=result["actions"][0]["body"]["requestId"]
        (prior,)=self.journal.db.execute("SELECT prior FROM writes WHERE id=?",(op,)).fetchone()
        self.assertEqual(json.loads(prior)["followup"],{"services":[self.s2],"sourceWork":result["workId"]})
        self.assertEqual(self.journal.confirmed_followups(),[])
        rc.submit.assert_called_once()
