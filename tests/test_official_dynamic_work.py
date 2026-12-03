"""核对动态工具在原 OM/RC 工单内的授权、固定技能、网关归属及逐单复验。"""
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest

from test_official_route_skills import data, fixture
from test_official_relief import overloaded
from official_choice_evidence import capture
from official_choice_verify import Replay
from official_dynamic import DynamicSession, PIN, active_model
from official_journal import Journal
from official_roles import OfficialRoles
from official_workorders import Workorders


class ActiveModelConfiguration(unittest.TestCase):
    def test_active_catalog_and_legacy_gateway_have_their_own_model(self):
        from official_gateway import PIN as legacy
        tools = active_model()
        self.assertEqual(tools["model"], "b03-upstream-1p5b-q4")
        self.assertEqual(tools["proposalScreen"], "fresh-qos-first-step.v1")
        self.assertFalse(tools.get("includeProposalHints", False))
        self.assertEqual(json.loads(legacy.read_bytes())["model"], "b03-v18-q4")

    def test_changed_catalog_or_wrong_model_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            catalog, model = root / PIN.name, root / "official-model.json"
            catalog.write_bytes(PIN.read_bytes())
            model.write_bytes((PIN.parent / model.name).read_bytes())
            self.assertEqual(active_model(root), active_model())
            catalog.write_bytes(catalog.read_bytes() + b" ")
            with self.assertRaisesRegex(ValueError, "冻结目录"):
                active_model(root)
            catalog.write_bytes(PIN.read_bytes())
            record = json.loads(model.read_bytes())
            record["weightsSha256"] = "0" * 64
            model.write_text(json.dumps(record), encoding="utf8")
            with self.assertRaisesRegex(ValueError, "权重"):
                active_model(root)


class TokenFixture:
    """无模型资产的单测通过固定词表检查掩码，真实词表在双规模工单另验。"""
    encoded={"A":32,"C":34,"I":40,"T":51,"1":16,"2":17}

    def __init__(self, length=736):
        self.length=length

    def encode(self,text,add_special_tokens=False):
        tokens=[self.encoded[text]] if text in self.encoded else [9]*self.length
        return SimpleNamespace(ids=tokens)

    def decode(self,ids):
        return next(k for k,v in self.encoded.items() if [v]==ids)


class DynamicWorkTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.journal=Journal(self.tmp.name,{"instanceId":"one","t0TsUs":1})
        self.addCleanup(self.journal.close)
        self.pin=json.loads(PIN.read_bytes())
        # 基础选策用例也覆盖筛选加入前的配置。筛选专用用例显式恢复该项。
        self.pin.pop("proposalScreen", None)
        self.tokenizer=TokenFixture()
        self.answer="1"
        self.session=DynamicSession(self.pin,self.tokenizer,self.gateway)
        self.session.record=self.journal.record
        self.roles=OfficialRoles("model",dynamic=self.session,skills="diagnose")

    def gateway(self,body,*,timeout):
        self.assertLess(timeout,5)
        return {"id":"response-one","model":body["model"],"usage":{"prompt_tokens":self.tokenizer.length,"completion_tokens":1},
                "choices":[{"message":{"content":self.answer}}]}

    def order(self,snap=None,protected=False,measured=False,as_of=20):
        s=overloaded() if snap is None else snap
        packet=data(s)
        packet["observationTimes"]["TSV1"].update(detailTsUs=10,receivedUs=14)
        detail={"serviceId":"TSV1","status":"running","actual":{"qosMeet":measured}}
        state=SimpleNamespace(evidence=packet["observationTimes"],details={"TSV1":detail})
        packet["selectionEvidence"]=capture(state,packet["permitted"],as_of)
        self.journal.record({"resource":"/services/TSV1","method":"GET","agent":"b03-om","receivedEpochUs":12,
                             "reply":{"code":0,"tsUs":10,"data":detail}})
        if protected:packet["protected"]=["TSV1"]
        diag=self.roles.handle({"kind":"observe","payload":packet})
        control={"kind":"control_request","work_id":"w","snapshot_id":s["stateVersion"],"payload":{"snapshot":s,"diagnosis":diag}}
        return {"workId":"w","observationTimes":packet["observationTimes"],"snapshot":s,"diagnosis":diag,
                "result":self.roles.handle(control)}

    def verify(self,rec):
        replay=Replay(self.journal.db,self.pin,session=DynamicSession(self.pin,self.tokenizer))
        replay.verify(rec)
        replay.finish()

    def test_real_fixed_relief_given_digit_native_om_and_device_plan(self):
        row=self.order()
        result=row["result"]
        self.assertEqual((result["selection"]["selected"],result["fixedSkill"]["id"]),("R1","retained-relief"))
        self.assertEqual(result["target"]["TSV1"]["linkIds"],["kept","new1","new2"])
        self.assertEqual(result["dynamicDecision"]["input"]["actualQos"],"-")
        self.assertTrue(result["selection"]["modelCalled"])
        self.assertTrue(set(result["selection"]["legal"])<={a["id"] for a in result["catalog"]})
        self.verify(row)
        altered=deepcopy(row);altered["result"]["target"]["TSV1"]["linkIds"]=["kept","old"]
        with self.assertRaisesRegex(ValueError,"重算"):self.verify(altered)
        forged=deepcopy(row);forged["diagnosis"]["selectionEvidence"]["services"]["TSV1"]["qosMeet"]=True
        with self.assertRaisesRegex(ValueError,"读数"):self.verify(forged)
        self.journal.db.execute("DELETE FROM calls WHERE json_extract(record,'$.resource')='/v1/chat/completions'")
        with self.assertRaisesRegex(ValueError,"原始网关"):self.verify(row)

    def test_protected_order_has_no_model_no_fixed_rule_and_no_qos_exposure(self):
        row=self.order(protected=True)
        self.assertFalse(row["result"]["selection"]["modelCalled"])
        self.assertEqual(row["result"]["dynamicDecision"]["method"],"no_authorized_changes")
        self.assertEqual(row["diagnosis"]["selectionEvidence"]["services"],{})
        self.assertEqual(row["result"]["target"],row["snapshot"]["assignments"])
        self.verify(row)

    def test_overlength_routes_to_registered_legal_fallback_without_gateway(self):
        self.tokenizer.length=1501
        row=self.order();choice=row["result"]["dynamicDecision"]
        self.assertEqual((choice["method"],choice["modelAttempted"],choice["inputTokens"]),
                         ("fallback_input_outside_profile",False,1501))
        self.assertIn(choice["selected"],choice["menuPruning"]["legal"])
        self.verify(row)

    def test_writable_but_one_physical_choice_short_circuits(self):
        row=self.order(fixture({"p":3,"q":3},{"p":1,"q":2}))
        self.assertEqual(row["result"]["selection"]["method"],"deterministic_pruned")
        self.assertEqual(row["result"]["selection"]["selected"],"A")
        self.verify(row)

    def test_gateway_timeout_is_audited_and_not_counted_as_valid_model_choice(self):
        def timeout(body,*,timeout):
            raise TimeoutError()
        self.session.post=timeout
        row=self.order()
        self.assertEqual(row["result"]["dynamicDecision"]["method"],"fallback_transport_error")
        self.assertFalse(row["result"]["selection"]["modelCalled"])
        self.assertTrue(row["result"]["selection"]["attemptedModel"])
        self.verify(row)

    def test_restore_memory_from_all_prior_observed_orders(self):
        row=self.order(fixture({"p":9,"q":9},{"p":1,"q":2},installed="p"))
        self.journal.order("w",row)
        recovered=DynamicSession(self.pin,self.tokenizer)
        recovered.restore(self.journal.db)
        self.assertEqual(self.session.rules["T"].routing.cache,recovered.rules["T"].routing.cache)
        self.assertTrue(recovered.rules["T"].routing.cache)


    def test_screen_keeps_the_real_first_step_and_reuses_its_plan(self):
        from unittest.mock import patch
        self.pin["proposalScreen"] = "fresh-qos-first-step.v1"
        selected = self.session.rules["R1"]
        with patch.object(selected, "_choose", wraps=selected._choose) as solve:
            row = self.order()
            self.assertEqual(solve.call_count, 1)
        decision = row["result"]["dynamicDecision"]
        self.assertEqual(decision["selected"], "R1")
        first = decision["proposalScreen"]["proposals"]["R1"]["first"]
        self.assertEqual((first["service"], first["observedQos"]), ("TSV1", "-"))
        self.assertIn("R1", decision["menuPruning"]["legal"])
        self.assertNotIn("firstStepHints", decision["input"])
        self.verify(row)
        tampered = deepcopy(row)
        tampered["result"]["dynamicDecision"]["proposalScreen"]["proposals"]["R1"]["first"]["service"] = "other"
        with self.assertRaisesRegex(ValueError, "重算"):
            self.verify(tampered)

    def test_screen_holds_a_recently_healthy_service_without_calling_model(self):
        self.pin["proposalScreen"] = "fresh-qos-first-step.v1"
        row = self.order(measured=True)
        choice = row["result"]["dynamicDecision"]
        self.assertEqual((choice["method"], choice["selected"], choice["modelAttempted"]),
                         ("deterministic_pruned", "A", False))
        self.assertEqual(choice["proposalScreen"]["proposals"]["R1"]["recentHealthy"], ["TSV1"])
        self.assertEqual(row["result"]["target"], row["snapshot"]["assignments"])
        self.verify(row)

    def test_screen_keeps_stale_health_distinct_from_recent_health(self):
        self.pin["proposalScreen"] = "fresh-qos-first-step.v1"
        row = self.order(measured=True, as_of=31_000_020)
        decision = row["result"]["dynamicDecision"]
        self.assertTrue(decision["modelAttempted"])
        self.assertEqual(decision["proposalScreen"]["proposals"]["R1"]["first"]["observedQos"], "~+")
        self.verify(row)

    def test_screen_replays_optional_hint_omission_at_token_boundary(self):
        self.pin["proposalScreen"] = "fresh-qos-first-step.v1"
        self.pin["includeProposalHints"] = True
        raw_encode = self.tokenizer.encode
        def long_hint(text, add_special_tokens=False):
            if "firstSteps" in text:
                return SimpleNamespace(ids=[9] * 1501)
            return raw_encode(text, add_special_tokens=add_special_tokens)
        self.tokenizer.encode = long_hint
        row = self.order()
        selection = row["result"]["dynamicDecision"]
        self.assertEqual((selection["method"], selection["input"]["firstStepHints"]),
                         ("gateway", "optional_first_steps_outside_token_profile"))
        self.verify(row)

    def test_screen_respects_no_authority_and_rejects_unknown_version(self):
        self.pin["proposalScreen"] = "fresh-qos-first-step.v1"
        row = self.order(protected=True)
        choice = row["result"]["dynamicDecision"]
        self.assertFalse(choice["modelAttempted"])
        self.assertNotIn("proposalScreen", choice)
        self.verify(row)
        with self.assertRaisesRegex(ValueError, "首步提示"):
            DynamicSession(dict(self.pin, proposalScreen=None, includeProposalHints=True), self.tokenizer)
        with self.assertRaisesRegex(ValueError, "筛选版本"):
            DynamicSession(dict(self.pin, proposalScreen="other"), self.tokenizer)

    def test_writable_symbols_must_bind_to_the_right_single_token(self):
        wrong=deepcopy(self.pin);wrong["symbols"]["I"]["token"]=32
        with self.assertRaisesRegex(ValueError,"单 token"):DynamicSession(wrong,self.tokenizer)
