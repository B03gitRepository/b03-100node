"""核验终态、真实路径读回、原工单名册及等待业务的重新评估。"""
from copy import deepcopy
import unittest
from test_official_relief import overloaded
from official_reallocation import opportunity, registered_services, verify_native_releases


class OfficialResourceChangeTest(unittest.TestCase):
    def sample(self):
        old = overloaded()
        new = deepcopy(old)
        del new["requests"]["BG2"],new["assignments"]["BG2"]
        new["stateVersion"] = "after"
        history = {"BG2":{"status":"terminal_status","detailTsUs":230}}
        return old,new,history

    def test_terminal_release_is_reconsidered_with_positive_residual(self):
        old,new,history = self.sample()
        proof = opportunity(old,new,history,{"TSV1","BG1"})
        self.assertEqual(proof["waiting"],["TSV1"])
        link = proof["links"]["old"]
        self.assertEqual((link["beforeFreeBps"],link["afterFreeBps"]), (0,4))
        self.assertEqual(link["releasedBy"],[{"service":"BG2","releasedBps":8,"basis":"terminal_status","tsUs":230}])
        verify_native_releases(proof,new,history,{("BG2","detail",230):("finished",8)})
        for bad in ({}, {("BG2","detail",230):("failed",8)}, {("BG2","detail",229):("finished",8)}):
            with self.assertRaisesRegex(ValueError,"终态"):
                verify_native_releases(proof,new,history,bad)
        self.assertIsNone(opportunity(old,new,{},{"TSV1"}))

    def test_restore_can_reopen_waiting_even_when_old_route_did_not_use_link(self):
        old = overloaded()
        old["links"]["new1"]["_online"] = False
        new = deepcopy(old)
        new["links"]["new1"]["_online"] = True
        proof = opportunity(old,new,{},{"TSV1"})
        self.assertTrue(proof["links"]["new1"]["restored"])
        self.assertEqual(proof["waiting"],["TSV1"])
        self.assertNotIn("new1",old["assignments"]["TSV1"]["linkIds"])
        self.assertIsNone(opportunity(new,old,{},{"TSV1"}))
        self.assertIsNone(opportunity(old,old,{},{"TSV1"}))

    def test_path_change_needs_matching_get_before_using_released_residual(self):
        old=overloaded();new=deepcopy(old)
        new["assignments"]["BG2"]={"nodes":["c","d","b"],"linkIds":["new1","new2"],"allocatedBps":8}
        times={"BG2":{"status":"confirmed_path","detailTsUs":200,"pathTsUs":208}}
        p=opportunity(old,new,times,{"TSV1"})
        raw={("BG2","path",208):("new1","new2"),("BG2","detail",200):("running",8)}
        verify_native_releases(p,new,times,raw)
        raw["BG2","path",208]=("old",)
        with self.assertRaisesRegex(ValueError,"新路径"):
            verify_native_releases(p,new,times,raw)

    def test_overload_cleared_at_zero_headroom_rechecks_only_affected_holders(self):
        old=overloaded()
        # 原持有人 TSV1 占 4，两个背景各占 4，共用边上限 8。
        for sid in ("BG1","BG3"):
            old["requests"][sid]=dict(old["requests"]["BG1"],serviceId=sid,requirement=dict(old["requests"]["BG1"]["requirement"],bandwidthBps=4))
            old["assignments"][sid]={"nodes":["a","c"],"linkIds":["kept"],"allocatedBps":4}
        old["requests"]["TSV-other"]=dict(old["requests"]["TSV1"],serviceId="TSV-other")
        old["assignments"]["TSV-other"]=None
        # 原来的第二跳即使换路前也没有容量债，区分仍须改路与自然恢复。
        old["links"]["old"]["params"]["bandwidthBps"]=20
        for delay,reported,want in ((55,None,["TSV1"]),(1,None,[]),(1,"failed",[])):
            with self.subTest(delay=delay,status=reported):
                old["links"]["old"]["params"]["delayMs"]=delay
                new=deepcopy(old)
                del new["requests"]["BG3"],new["assignments"]["BG3"]
                if reported:
                    new["requests"]["TSV1"]["observedStatus"]=reported
                proof=opportunity(old,new,{"BG3":{"status":"terminal_status","detailTsUs":100}},{"TSV1","TSV-other"})
                row=proof["links"]["kept"]
                self.assertEqual((row["beforeFreeBps"],row["afterFreeBps"]),(0,0))
                self.assertTrue(row["overloadCleared"])
                self.assertEqual(proof["waiting"],want)
                self.assertEqual(proof["recheckedAuthorizedHolders"],["TSV1"])

    def test_scope_filters_health_permission_arrivals_and_failed(self):
        old,new,hist=self.sample()
        cfg={"rosterMode":"named","initialRoster":["TSV1"],"includeArrivals":True,
             "protectedServices":["TSV-held"],"writableServices":["TSV1","TSV-held","TSV-new"]}
        for sid in ["TSV-held","TSV-new","TSV-other"]:
            new["requests"][sid]=dict(new["requests"]["TSV1"],serviceId=sid)
            new["assignments"][sid]=None
        names=registered_services(new,cfg,set(old["requests"]))
        self.assertEqual(names,{"TSV1","TSV-new"})
        new["requests"]["TSV1"]["observedStatus"]="failed"
        self.assertEqual(opportunity(old,new,hist,names)["waiting"],["TSV-new"])
