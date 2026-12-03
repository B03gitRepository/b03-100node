"""保留原路径共用边的逐项换路，核对授权、真实动作归属和全网容量。"""
import unittest
from copy import deepcopy
from unittest.mock import patch

from test_official_route_skills import data, evidence, fixture
from test_official_workorders import qos
from official_roles import OfficialRoles, executable_step
from official_route_skills import retained_relief
from official_verify import verify_relief


def overloaded():
    s = fixture({"kept": 8, "old": 8, "new1": 8, "new2": 8},
                {"kept": 1, "old": 55, "new1": 2, "new2": 2})
    endpoints = {"kept": ("a", "c"), "old": ("c", "b"), "new1": ("c", "d"), "new2": ("d", "b")}
    s["nodes"] = {n: {"_online": True} for n in "abcd"}
    for link, (a, b) in endpoints.items():
        s["links"][link].update(srcNodeId=a, dstNodeId=b)
    s["assignments"]["TSV1"] = {"nodes": ["a", "c", "b"], "linkIds": ["kept", "old"], "allocatedBps": 4}
    for label, link in (("BG1","kept"), ("BG2","old")):
        a,b = endpoints[link]
        s["requests"][label] = dict(s["requests"]["TSV1"], serviceId=label, category="background",
                                    srcNodeId=a, dstNodeId=b, requirement=dict(qos(8),delayMs=100))
        s["assignments"][label] = {"nodes": [a,b], "linkIds": [link], "allocatedBps": 8}
    return s


class ReliefRuleTest(unittest.TestCase):
    def test_retained_edge_allows_real_excess_reduction_original_bandwidth(self):
        s = overloaded()
        d = evidence(s)
        self.assertEqual(d["capacityU"]["services"]["TSV1"]["class"], "cut_below_demand")
        sid, path, trace = retained_relief(s, d, executable_step)
        self.assertEqual((sid,path["linkIds"],path["allocatedBps"]), ("TSV1",["kept","new1","new2"],4))
        facts = trace[-1]["admission"]
        self.assertFalse(facts["predictedSatisfied"])
        self.assertEqual((facts["nominalExcessBeforeBps"],facts["nominalExcessAfterBps"]), (8,4))
        self.assertEqual(facts["retainedOverloadedLinks"], ["kept"])
        self.assertEqual(s["assignments"]["TSV1"]["linkIds"], ["kept","old"])

    def test_reject_changed_grant_raw_capacity_qos_or_insufficient_new_edges(self):
        for scenario in ("no_grant", "raw_capacity", "new_edge", "qos", "budget"):
            with self.subTest(scenario=scenario):
                s = overloaded()
                if scenario == "raw_capacity":
                    s["links"]["kept"]["params"]["bandwidthBps"] = 3
                if scenario == "new_edge":
                    s["links"]["new1"]["params"]["bandwidthBps"] = 3
                if scenario == "qos":
                    s["links"]["new1"]["params"]["jitterMs"] = 1
                d = evidence(s)
                if scenario == "no_grant":
                    d["authority"]["executableServiceIds"] = []
                if scenario == "budget":
                    d["config"]["search_budget"] = 0
                self.assertIsNone(retained_relief(s, d, executable_step)[1])

    def test_model_keeps_choice_and_replay_verifies_all_other_allocations(self):
        class Frozen:
            def __init__(self, choice):
                self.choice = choice

            def select(self, *args):
                return self.choice, {"selected": self.choice, "method": "gateway", "modelCalled": True}

        for original in ("A", "C", "I"):
            with self.subTest(original=original):
                s = overloaded()
                role = OfficialRoles("I" if original == "I" else "model", Frozen(original), skills="retained-relief")
                d = role.handle({"kind":"observe","payload":data(s)})
                with patch("official_roles.solve_action", return_value=(s["assignments"],{"valid":True,"changedServiceIds":[]})):
                    result = role.handle({"kind":"control_request", "snapshot_id":s["stateVersion"],
                                          "payload":{"snapshot":s,"diagnosis":d}})
                self.assertEqual(result["selection"]["selected"],original)
                self.assertEqual(result["selection"]["modelCalled"],original != "I")
                self.assertNotIn("T",[a["id"] for a in result["catalog"]])
                config = {"routeSkills":"retained-relief"}
                verify_relief(config,s,d,result)
                if original == "A":
                    self.assertNotIn("reliefRule",result)
                    self.assertEqual(result["target"],s["assignments"])
                    continue
                self.assertEqual(result["reliefRule"]["upstream"],original)
                self.assertEqual(result["audit"]["changedServiceIds"],["TSV1"])
                for change in ("path", "ledger", "other", "upstream", "missing"):
                    with self.subTest(change=change):
                        bad = deepcopy(result)
                        if change == "path":
                            bad["target"]["TSV1"]["allocatedBps"] -= 1
                        if change == "ledger":
                            bad["reliefRule"]["trace"][-1]["admission"]["nominalExcessAfterBps"] = 0
                        if change == "other":
                            bad["target"]["BG2"] = None
                        if change == "upstream":
                            bad["reliefRule"]["upstream"] = "T"
                        if change == "missing":
                            del bad["reliefRule"]
                        with self.assertRaises(ValueError):
                            verify_relief(config,s,d,bad)
