"""U 的带宽证明、规则 T 的缓存来源与原 QoS 约束。"""
import unittest
from copy import deepcopy
from unittest.mock import patch
from test_official_workorders import qos, requirement
from official_roles import OfficialRoles, diagnose, executable_step
from official_route_skills import OfficialRoutingSkills, observe_skills


def fixture(caps, delays, installed=None, required=4):
    req = {"serviceId": "TSV1", "srcNodeId": "a", "dstNodeId": "b", "serviceType": "data",
           "category": "test", "priority": 2, "requirement": dict(requirement(required), delayMs=20)}
    links = {lid: {"srcNodeId":"a", "dstNodeId":"b", "_online":True,
                   "params":dict(qos(bps),delayMs=delays[lid])} for lid,bps in caps.items()}
    return {"nodes":{x:{"_online":True} for x in ("a","b")}, "links":links, "requests":{"TSV1":req},
            "assignments":{"TSV1":{"nodes":["a","b"],"linkIds":[installed],"allocatedBps":required} if installed else None},
            "stateVersion":"first", "configVersion":"c", "objectiveVersion":"priority-classes-then-min-changes-v1",
            "observedAtSec":1}


def data(s, instance="one", matched=True):
    times = {"TSV1": {"status":"confirmed_path", "pathTsUs":2}} if matched else {}
    return {"instanceId":instance,"snapshot":s,"observationTimes":times,"trigger":{},
            "protected":[],"permitted":["TSV1"]}


def evidence(s, **kwargs):
    packet=data(s,**kwargs)
    d=diagnose(packet)
    d["capacityU"]=observe_skills(packet,d)
    return d


class RouteSkillTest(unittest.TestCase):
    def test_unsplit_cut_and_qualified_single_bandwidth(self):
        for caps,want in [({"p":2,"q":1},"cut_below_demand"),({"p":3,"q":3},"split_only"),
                          ({"p":5,"q":1},"has_single_bandwidth_path")]:
            s=fixture(caps,{"p":40,"q":40})
            diag=evidence(s)
            result=diag["capacityU"]["services"]["TSV1"]
            self.assertEqual(result["class"],want)
            self.assertFalse(diag["capacityU"]["checksQoS"])
            if want != "has_single_bandwidth_path":
                self.assertEqual(result["cut_bps"],sum(caps.values()))
            skill=OfficialRoutingSkills()
            sid,path,trace=skill.repair(s,diag,executable_step)
            self.assertIsNone(path)
            self.assertEqual(trace[0]["status"],"no_path_within_budget" if want=="has_single_bandwidth_path" else "no_full_demand_single_path")

    def test_cache_miss_uses_bounded_search_and_does_not_change_bandwidth(self):
        s=fixture({"primary":10,"backup":10,"new":10},{"primary":1,"backup":3,"new":80},"primary")
        skill=OfficialRoutingSkills()
        skill.remember(s,evidence(s))
        self.assertEqual([p["linkIds"] for p in skill.cache["TSV1"]["paths"]],[["backup"]])
        changed=deepcopy(s)
        changed["stateVersion"]="next"
        changed["links"]["primary"]["_online"]=False
        diag=evidence(changed)
        sid,path,rows=skill.repair(changed,diag,executable_step)
        self.assertEqual((sid,path["linkIds"],rows[0]["status"]),("TSV1",["backup"],"valid_cached_alternative"))
        changed["links"]["backup"]["_online"]=False
        changed["links"]["new"]["params"]["delayMs"]=4
        diag=evidence(changed)
        sid,path,rows=skill.repair(changed,diag,executable_step)
        self.assertEqual((path["linkIds"],path["allocatedBps"],rows[0]["status"]),(["new"],4,"new_valid_path"))
        self.assertEqual(rows[0]["cache"],"miss_after_recheck")
        self.assertLessEqual(rows[0]["expanded"],128)
        self.assertEqual(s["assignments"]["TSV1"]["linkIds"],["primary"])

    def test_cache_is_bound_to_verified_readback_and_instance(self):
        s=fixture({"high":10,"alt":10},{"high":2,"alt":4},"high")
        r=OfficialRoutingSkills()
        r.remember(s,evidence(s,matched=False))
        self.assertEqual(r.cache,{})
        r.remember(s,evidence(s))
        self.assertIn("TSV1",r.cache)
        r.remember(s,evidence(s,instance="two",matched=False))
        self.assertEqual(r.cache,{})

    def test_only_registered_fixed_composite_can_return_t(self):
        with self.assertRaises(ValueError):
            OfficialRoles("model",skills="recover")
        s=fixture({"bad":10,"ok":10},{"bad":90,"ok":1},"bad")
        role=OfficialRoles("I",skills="recover")
        diag=role.handle({"kind":"observe","payload":data(s)})
        with patch("official_roles.solve_action",return_value=(s["assignments"],{"valid":True,"changedServiceIds":[]})):
            out=role.handle({"kind":"control_request","snapshot_id":s["stateVersion"],"payload":{"snapshot":s,"diagnosis":diag}})
        self.assertEqual(out["selection"]["selected"],"T")
        self.assertFalse(out["selection"]["modelCalled"])
        self.assertEqual(out["target"]["TSV1"]["linkIds"],["ok"])
        self.assertEqual(out["catalog"][-1]["limits"]["maxChanges"],1)
        self.assertEqual(out["ruleChain"]["initialTool"],"I")
