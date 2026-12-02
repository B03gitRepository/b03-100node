"""用人工最小实例验证官方 HTTP 工单的授权恢复、封存与设备读回。"""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/"src"), str(ROOT/"src/rules"), str(ROOT/"src/rules/vendor/src"), str(ROOT/"src/packet")]
from official_gateway import GatewayChoice
from official_journal import Journal, digest
from official_verify import corroborate_order, seal, verify
from official_workorders import Workorders


def write(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def small_order():
    obs = {"service": {"receivedUs": 5}}
    first = {"kind":"observe", "work_id":"order", "snapshot_id":"cut", "message_id":"om",
             "parent_message_id":None, "task_readback_matched":True}
    second = dict(first, kind="control_request", message_id="rc", parent_message_id="om")
    return {"workId":"order", "instanceId":"unit", "actions":[], "a2a":[first,second], "observationTimes":obs,
            "snapshot":{"stateVersion":"cut","requests":{}}, "diagnosis":{"snapshotId":"cut","evidenceSha256":digest(obs),
            "authority":{"protectedServiceIds":[],"executableServiceIds":[]}}, "result":{"catalog":[],
            "selection":{"method":"no_authorized_changes","modelCalled":False}, "audit":{"valid":True}}}


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        start = {"instanceId":"unit","t0TsUs":1}
        write(self.path/"start.json", {"code":0, "data":start})
        self.cfg = {"instance":"unit", "t0TsUs":1, "sourceManifest":{"run.py":"unit-only"},
                    "sourceHash":digest({"run.py":"unit-only"}), "initialRoster":["TSV1"],
                    "rosterMode":"named", "includeArrivals":True, "evidenceManifestRequired":True}
        write(self.path/"official-conditions.json", self.cfg)
        self.journal = Journal(self.path,start)
        self.journal.opening_roster(["TSV1","BGV1"])
        self.journal.order("order",small_order())
        write(self.path/"summary.json",{"instance":"unit","t0TsUs":1,"counts":self.journal.counts(),
                                      "unresolvedWrites":[],"unconfirmedServices":[]})
        self.journal.close()
        seal(self.path)

    def test_complete_seal_and_strict_code(self):
        result = verify(self.path)
        self.assertTrue(result["drainComplete"] and result["sealedEvidence"])
        self.assertEqual(result["actualModelCalls"],0)
        with self.assertRaisesRegex(ValueError, "源码"):
            verify(self.path, strict_source=True)

    def test_tampered_order_detected(self):
        with sqlite3.connect(self.path/"official.sqlite3") as db:
            db.execute("UPDATE orders SET receipt=replace(receipt, 'no_authorized_changes','changed')")
        db.close()
        with self.assertRaisesRegex(ValueError,"摘要"):
            verify(self.path)

    def test_missing_manifest_is_detected(self):
        (self.path/"official-manifest.json").unlink()
        with self.assertRaisesRegex(ValueError,"封存"):
            verify(self.path)

    def test_arrival_keeps_authority_after_reopen(self):
        journal=Journal(self.path,{"instanceId":"unit","t0TsUs":1})
        try:
            self.assertEqual(journal.opening_roster(["TSV1","BGV1","TSV2"]),{"TSV1","BGV1"})
        finally:journal.close()

    def test_background_and_broken_parent_are_rejected(self):
        rec=small_order()
        rec["diagnosis"]["authority"]["executableServiceIds"]=["BGV1"]
        with self.assertRaisesRegex(ValueError,"非测试"):
            corroborate_order(rec,"order","unit",self.cfg,{"TSV1","BGV1"})
        rec=small_order();rec["a2a"][1]["parent_message_id"]="different"
        with self.assertRaisesRegex(ValueError,"消息链"):
            corroborate_order(rec,"order","unit",self.cfg,{"TSV1","BGV1"})

    def test_changed_input_hash_is_rejected(self):
        rec=small_order();rec["snapshot"]["requests"]["TSV1"]={}
        rec["result"]["catalog"]=[{"id":"C"}];rec["diagnosis"]["authority"]["executableServiceIds"]=["TSV1"]
        rec["result"]["selection"]={"method":"gateway","modelCalled":True,"completionId":"mock-response",
                                    "selected":"C","usage":{"prompt_tokens":2,"completion_tokens":1},"legal":["C"],
                                    "inputMessages":[{"role":"user","content":"人工测试"}], "inputSha256":"altered"}
        with self.assertRaisesRegex(ValueError,"模型调用"):
            corroborate_order(rec,"order","unit",self.cfg,{"TSV1"})


class DeviceBoundaryTest(unittest.TestCase):
    def test_unspecified_opening_writes_and_explicit_subset(self):
        args=SimpleNamespace(protected_services="",writable_services=None,services=None,include_arrivals=False,
                             policy="I",end=30)
        state=SimpleNamespace(t0=1,roster={"TSV1":{},"BGV1":{}})
        journal=MagicMock();journal.opening_roster.return_value=set(state.roster)
        self.assertEqual(Workorders(state,journal,None,None,args).permitted(),set())
        args.writable_services="BGV1,TSV1"
        self.assertEqual(Workorders(state,journal,None,None,args).permitted(),{"TSV1"})
        args.protected_services="TSV1"
        self.assertEqual(Workorders(state,journal,None,None,args).permitted(),set())


    def test_terminal_can_close_unconfirmed_change_without_path_credit(self):
        s=SimpleNamespace(pending_paths={"TSV1":("p",("q",))},incomplete={"TSV1"},details={})
        terminal={"code":0, "tsUs":20, "data":{"serviceId":"TSV1","status":"finished"}}
        s.read_service=MagicMock(return_value=("TSV1",terminal,None))
        s.accept_service=MagicMock(return_value={"state":"terminal_status","physicalReleaseTsUs":None})
        w=Workorders.__new__(Workorders);w.state=s;w.journal=MagicMock();w.bus=MagicMock()
        w.bus.exchange.return_value=({"confirmed":False,"reason":"read_pending"}, {})
        r=w.verify("TSV1",{"requestId":"r","segments":[]},{"data":{"pathId":"p"}},"o","s",None)
        self.assertFalse(r["proof"]["confirmed"])
        self.assertEqual(r["proof"]["reason"],"terminal_before_confirmation")
        self.assertNotIn("TSV1",s.pending_paths)
        self.assertNotIn("TSV1",s.incomplete)
        self.assertIsNone(r["capacity"]["physicalReleaseTsUs"])
        self.assertEqual(w.journal.mark_write.call_args.args,("r","terminal_before_confirmation"))
        bad=dict(terminal,data={"status":"finished","serviceId":"TSV2"})
        self.assertIsNone(w.terminal_readback("TSV1",bad))

    def test_gateway_sends_only_valid_trained_action_tokens(self):
        c=GatewayChoice("http://localhost:10110/v1","local-synthetic-key")
        pin=c.pin["symbols"];items=[{"id":i,"tool":pin[i]["tool"]} for i in list(pin)[:2]]
        output=items[0]["id"]
        import io
        body={"id":"test-local","model":"unit-model","choices":[{"message":{"content":output}}],
              "usage":{"prompt_tokens":3,"completion_tokens":1}}
        c.opener=MagicMock()
        c.opener.open.return_value=io.BytesIO(json.dumps(body).encode())
        with patch("official_gateway.observation",return_value={"synthetic":True}):
            sel,proof=c.select({}, {}, {}, {}, items+[{"id":"I","tool":"synthetic mismatch"}])
        self.assertEqual(sel,output)
        req=c.opener.open.call_args.args[0];payload=json.loads(req.data)
        self.assertEqual(set(payload["logit_bias"]),{str(pin[i["id"]]["token"]) for i in items})
        self.assertEqual(proof["inputSha256"],digest(payload["messages"]))
        self.assertEqual(proof["usage"]["completion_tokens"],1)


if __name__=="__main__":
    unittest.main()
