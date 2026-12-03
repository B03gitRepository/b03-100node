"""复核官方独立技能经过 OM/RC 的权限、确定性选路和逐单历史核验。"""
from copy import deepcopy
import unittest
from unittest.mock import patch

from test_official_route_skills import data, fixture
from test_official_relief import overloaded
from test_official_peak_relief import unequal_peak
from official_roles import OfficialRoles
from official_route_skills import OfficialRoutingSkills
from official_verify import verify_fixed_native


def work(role, state, *, protected=()):
    packet = data(state)
    packet["protected"] = list(protected)
    diag = role.handle({"kind": "observe", "payload": packet})
    with patch("official_roles.solve_action", side_effect=AssertionError("独立技能调用了其他分配算法")):
        result = role.handle({"kind": "control_request", "snapshot_id": state["stateVersion"],
                              "payload": {"snapshot": state, "diagnosis": diag}})
    return {"snapshot": state, "diagnosis": diag, "result": result}


class IndependentOfficialSkillsTest(unittest.TestCase):
    def test_t_reuses_previous_verified_healthy_route(self):
        role = OfficialRoles("T")
        history = OfficialRoutingSkills()
        state = fixture({"first": 8, "backup": 8}, {"first": 1, "backup": 3}, "first")
        initial = work(role, state)
        verify_fixed_native(initial, "T", history)
        self.assertEqual(initial["result"]["selection"]["method"], "no_authorized_changes")
        changed = deepcopy(state)
        changed["links"]["first"]["_online"] = False
        changed["stateVersion"] = "after-fault"
        repaired = work(role, changed)
        verify_fixed_native(repaired, "T", history)
        result = repaired["result"]
        self.assertEqual(result["target"]["TSV1"]["linkIds"], ["backup"])
        self.assertEqual(result["fixedSkill"]["trace"][0]["status"], "valid_cached_alternative")
        self.assertFalse(result["selection"]["modelCalled"])
        with self.assertRaises(ValueError):
            verify_fixed_native(repaired, "T", OfficialRoutingSkills())

    def test_two_relief_methods_are_independent_and_replayable(self):
        for policy, state in (("retained-relief", overloaded()), ("peak-relief", unequal_peak())):
            with self.subTest(policy=policy):
                receipt = work(OfficialRoles(policy, skills="diagnose"), state)
                verify_fixed_native(receipt, policy, None)
                result = receipt["result"]
                self.assertEqual(result["audit"]["changedServiceIds"], ["TSV1"])
                self.assertEqual(result["selection"]["selected"], policy)
                self.assertEqual(result["target"]["TSV1"]["linkIds"], ["kept", "new1", "new2"])
                self.assertEqual(result["target"]["TSV1"]["allocatedBps"], 4)
                for sid in ("BG1", "BG2"):
                    self.assertEqual(result["target"][sid], state["assignments"][sid])
                damaged = deepcopy(receipt)
                damaged["result"]["fixedSkill"]["trace"].clear()
                with self.assertRaises(ValueError):
                    verify_fixed_native(damaged, policy, None)

    def test_identical_competing_bottlenecks_distinguish_relief_objectives(self):
        state = overloaded()
        total = work(OfficialRoles("retained-relief"), state)["result"]
        peak = work(OfficialRoles("peak-relief"), state)["result"]
        self.assertEqual(total["audit"]["changedServiceIds"], ["TSV1"])
        self.assertEqual(peak["audit"]["changedServiceIds"], [])
        self.assertEqual(peak["target"], state["assignments"])

    def test_protected_service_remains_read_only_for_each_direct_skill(self):
        for policy in ("T", "retained-relief", "peak-relief"):
            with self.subTest(policy=policy):
                state = unequal_peak()
                receipt = work(OfficialRoles(policy), state, protected=("TSV1",))
                verify_fixed_native(receipt, policy, OfficialRoutingSkills() if policy == "T" else None)
                self.assertEqual(receipt["result"]["target"], state["assignments"])
                self.assertNotIn("fixedSkill", receipt["result"])
