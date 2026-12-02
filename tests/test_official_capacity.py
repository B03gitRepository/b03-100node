import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from official_capacity import OfficialLinkAccount


def detail(ts, status="running", sid="a"):
    return {"code": 0, "tsUs": ts, "data": {"serviceId": sid, "status": status,
            "requirement": {"bandwidthBps": 24}}}


def route(ts, name, links, code=0, sid="a"):
    return {"code": code, "tsUs": ts, "data": {"serviceId": sid, "pathId": name,
            "segments": [{"type":"link", "id":link} for link in links], "source":"agent"}}


class OfficialAccountTest(unittest.TestCase):
    def setUp(self):
        self.acct = OfficialLinkAccount("sim-1")
        self.acct.observe("sim-1","a",detail(1),route(2,"r1",["shared","old"]))

    def test_confirmed_reroute_releases_only_old_links_once(self):
        obs = self.acct.observe("sim-1","a",detail(3),route(4,"r2",["shared","new"]), expected_path=("r2",["shared","new"]))
        self.assertEqual(obs["nominalDeltaBps"], {"new":24, "old":-24})
        self.assertIsNone(obs["physicalReleaseTsUs"])
        self.assertEqual(self.acct.available_bps("old",24,complete_service_ids=["a"]),24)
        replay = self.acct.observe("sim-1","a",detail(3),route(4,"r2",["shared","new"]))
        self.assertFalse(replay["nominalDeltaBps"])
        self.acct.observe("sim-1","b",detail(6,sid="b"),route(7,"r3",["old"],sid="b"))
        self.assertEqual(self.acct.occupied_bps(), {"old":24,"shared":24,"new":24})

    def test_each_terminal_status_releases_without_a_device_clock(self):
        for status in ("finished","stopped"):
            acct=OfficialLinkAccount("i")
            acct.observe("i","a",detail(10),route(11,"p",["old"]))
            obs=acct.observe("i","a",detail(12,status))
            self.assertEqual(obs["nominalDeltaBps"],{"old":-24})
            self.assertIsNone(obs["physicalReleaseTsUs"])
            self.assertEqual(acct.available_bps("old",24,complete_service_ids=["a"]),24)
            self.assertFalse(acct.observe("i","a",detail(10),route(11,"p",["old"]))["nominalDeltaBps"])
            self.assertFalse(acct.occupied_bps())

    def test_pending_accepted_mismatch_and_partial_roster(self):
        for ts,path in [(4,route(4,"r2",["new"],2003)),
                        (6,{"code":0,"tsUs":6,"data":{"result":"accepted","pathId":"r2"}}),
                        (8,route(8,"unexpected",["new"])),
                        (10,route(10,"r2",["different"]))]:
            self.acct.observe("sim-1","a",detail(ts-1),path,expected_path=("r2",["new"]))
            self.assertEqual(self.acct.occupied_bps()["old"],24)
            self.assertIsNone(self.acct.available_bps("old",24,complete_service_ids=["a"]))
        self.acct.observe("sim-1","a",detail(11),route(12,"r2",["new"]))
        self.assertIsNone(self.acct.available_bps("old",24,complete_service_ids=["a","unknown"]))
        self.assertIsNone(self.acct.available_bps("old",24,complete_service_ids=None))

    def test_wrong_instance_and_wrong_service_do_not_release(self):
        with self.assertRaises(ValueError):
            self.acct.observe("other","a",detail(3,"finished"))
        self.acct.observe("sim-1","a",detail(3,"finished",sid="b"))
        self.assertEqual(self.acct.occupied_bps()["old"],24)
        self.acct.observe("sim-1","a",detail(4,"failed"))
        self.assertEqual(self.acct.occupied_bps()["old"],24)

    def test_readbacks_must_agree_and_link_segments_must_be_expanded(self):
        previous=detail(4);previous["data"]["path"]={"pathId":"p-before"}
        self.acct.observe("sim-1","a",previous,route(5,"r2",["new"]))
        node_only=route(7,"p",["n"])
        node_only["data"]["segments"][0]["type"]="node"
        self.acct.observe("sim-1","a",detail(6),node_only)
        self.assertEqual(self.acct.occupied_bps()["old"],24)
        self.assertIsNone(self.acct.available_bps("old",24,complete_service_ids=[]))

    def test_unresolved_business_omitted_from_roster_does_not_free_capacity(self):
        self.acct.observe("sim-1", "b", detail(3,sid="b"), route(4,"p",["old"],code=2003,sid="b"))
        self.assertIsNone(self.acct.available_bps("old",100,complete_service_ids=["a"]))
