from copy import deepcopy
from pathlib import Path
import sys
import unittest
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
import work_profile as profile


class WorkProfileTests(unittest.TestCase):
    def test_one_additional_query_charged_once(self):
        once=[{"operation":"experience.query","from":7,"to":12,"returned":True}]
        again={"operation":"experience.query","from":20,"to":27,"returned":False}
        self.assertEqual(profile.knowledge_ns(once+[again])-profile.knowledge_ns(once),7)
        with self.assertRaises(ValueError):profile.knowledge_ns(once+once)

    def test_rule_delivery_and_consumption_are_charged_once(self):
        work = {"experience_work_order": {"ruleDelivery": {"prepareNs": 2, "auditNs": 4}}}
        calls = [{"operation":"experience.rule-deliver", "from":2, "to":5, "returned":False},
                 {"operation":"experience.rule-audit", "from":10, "to":15, "returned":False}]
        profile.verify_rule_calls(work, calls)
        self.assertEqual(profile.knowledge_ns(calls), 8)
        profile.verify_rule_calls({}, [])
        for incorrect in (calls[:1], calls[::-1], calls + calls[1:]):
            with self.assertRaises(ValueError):
                profile.verify_rule_calls(work, incorrect)
        with self.assertRaises(ValueError):
            profile.verify_rule_calls({}, calls)
        work["experience_work_order"]["ruleDelivery"]["auditNs"] = 6
        with self.assertRaises(ValueError):
            profile.verify_rule_calls(work, calls)

    def test_forbidden_trace_without_real_clock(self):
        self.assertFalse(profile.enabled({}))
        with self.assertRaises(ValueError):profile.enabled({"workTrace":profile.SCHEMA})

    def test_non_monotone_local_counters_rejected(self):
        p={k:i*10 for i,k in enumerate(profile.POINTS)}
        v=profile.seal("w","s",p,[],0)
        self.assertEqual(v["pointsNs"]["legalChoice"],60)
        v["pointsNs"]["legalChoice"]=-2
        env={"components":{"simulator":{"workTrace":profile.SCHEMA,"planClock":"b03.packet.host-ready.v1","dispatchClock":"b03.packet.host-dispatch.v1"}}}
        plan={"event":"b03_rc_plan","work_id":"w","snapshot_id":"s","real_solver_calls":1,"work_profile":v}
        with self.assertRaises(ValueError):profile.verify(env,[plan])
