"""验证峰值补搜的原权限、等额预算、QoS 以及可复验的工单动作。"""
from copy import deepcopy
import unittest
from unittest.mock import patch

from test_official_relief import overloaded
from test_official_route_skills import data, evidence
from official_roles import OfficialRoles, executable_step
from official_route_skills import PEAK_VERSION, peak_relief
from official_verify import verify_relief


def unequal_peak():
    snapshot=overloaded()
    # 先前安装在两条边上的背景业务保持原位，旧边多占 4 单位。
    snapshot["requests"]["BG2"]["requirement"]["bandwidthBps"]=12
    snapshot["assignments"]["BG2"]["allocatedBps"]=12
    return snapshot


class PeakReliefTest(unittest.TestCase):
    def test_route_reduces_worst_edge_and_retains_other_allocations(self):
        state=unequal_peak()
        original=deepcopy(state)
        sid,path,rows=peak_relief(state,evidence(state),executable_step)
        self.assertEqual((sid,path["linkIds"],path["allocatedBps"]),("TSV1",["kept","new1","new2"],4))
        result=rows[-1]
        self.assertEqual((result["oldPeakBps"],result["peakLowerBoundBps"]),(8,4))
        self.assertLessEqual(result["expanded"],result["budget"])
        self.assertEqual(result["admission"]["retainedOverloadedLinks"],["kept"])
        self.assertEqual(state,original)

    def test_unchanged_maximum_and_budget_exhaustion(self):
        equal=overloaded()
        self.assertIsNone(peak_relief(equal,evidence(equal),executable_step)[1])
        state=unequal_peak()
        diag=evidence(state)
        diag["config"]["search_budget"]=1
        sid,path,rows=peak_relief(state,diag,executable_step)
        self.assertIsNone(path)
        self.assertEqual(sum(r["expanded"] for r in rows),1)

    def test_original_qos_and_permission(self):
        for mode in ("delay","jitter","protected","frozen","insufficient"):
            with self.subTest(mode=mode):
                state=unequal_peak()
                if mode=="delay":
                    state["links"]["new1"]["params"]["delayMs"]=1000
                if mode=="jitter":
                    state["links"]["new1"]["params"]["jitterMs"]=1000
                if mode=="insufficient":
                    state["links"]["new1"]["params"]["bandwidthBps"]=3
                diag=evidence(state)
                if mode in ("protected","frozen"):
                    field="protectedServiceIds" if mode=="protected" else "frozenHealthyServiceIds"
                    diag["authority"][field]=["TSV1"]
                self.assertIsNone(peak_relief(state,diag,executable_step)[1])

    def test_receipt_rejects_altered_peak_or_algorithm_and_honors_hold(self):
        class Model:
            def __init__(self,selection):
                self.selection=selection
            def select(self,*_):
                return self.selection,{"method":"gateway","selected":self.selection,"modelCalled":True}
        for label in ("A","C","I"):
            with self.subTest(label=label):
                state=unequal_peak()
                role=OfficialRoles("I" if label=="I" else "model",Model(label),skills="peak-relief")
                diag=role.handle({"kind":"observe","payload":data(state)})
                with patch("official_roles.solve_action",return_value=(state["assignments"],{"valid":True,"changedServiceIds":[]})):
                    receipt=role.handle({"kind":"control_request","snapshot_id":state["stateVersion"],
                                         "payload":{"snapshot":state,"diagnosis":diag}})
                verify_relief({"routeSkills":"peak-relief"},state,diag,receipt)
                self.assertEqual(receipt["selection"]["selected"],label)
                if label=="A":
                    self.assertNotIn("reliefRule",receipt)
                    self.assertEqual(receipt["target"],state["assignments"])
                    continue
                self.assertEqual(receipt["reliefRule"]["version"],PEAK_VERSION)
                self.assertEqual(receipt["audit"]["changedServiceIds"],["TSV1"])
                invalid=deepcopy(receipt)
                invalid["reliefRule"]["trace"][0]["oldPeakBps"]+=1
                with self.assertRaises(ValueError):
                    verify_relief({"routeSkills":"peak-relief"},state,diag,invalid)
                with self.assertRaises(ValueError):
                    verify_relief({"routeSkills":"retained-relief"},state,diag,receipt)
