"""官方知识的因果来源、时效、单位、RC 引用与默认策略隔离。"""
from copy import deepcopy
import json
import sqlite3
import sys
from pathlib import Path
import unittest
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "src/rules"),
    str(ROOT / "src/rules/vendor/src"),
    str(ROOT / "src/packet"),
]

from official_knowledge import (
    check_native,
    diagnose_knowledge,
    index_native_graph,
    observation,
    rc_basis,
)
from official_roles import OfficialRoles
from test_official_route_skills import fixture


class OfficialKnowledgeTest(unittest.TestCase):
    def setUp(self):
        self.s = fixture({"p": 8}, {"p": 35}, "p")
        self.state = SimpleNamespace(
            nodes={"a": {"status": "online"}, "b": {"status": "online"}},
            links={"p": {"status": "up"}},
            graph_time={"node:a": 88, "node:b": 87, "link:p": 90},
        )
        self.proof = {
            "TSV1": {
                "status": "confirmed_path",
                "detailTsUs": 92,
                "pathTsUs": 94,
                "receivedUs": 96,
            }
        }
        self.q = observation(self.state, self.s, ["TSV1"], 100, 20)

    def result(self, q=None):
        return diagnose_knowledge(self.s, self.proof, q or self.q)

    def test_native_delay_excess_cites_quality_and_nominal_demand(self):
        r = self.result()
        self.assertEqual(set(r["references"]), {"K051", "K053"})
        facts = r["byService"]["TSV1"]["references"]
        self.assertEqual(
            facts[0]["exceeded"], {"delayMs": {"observed": 35, "limit": 20}}
        )
        self.assertEqual(facts[1]["bandwidthBps"], 4)
        self.assertEqual(facts[1]["capacityBasis"], "official_nominal_requirement_bps")

    def test_only_current_explicit_node_state_supports_offline(self):
        q = deepcopy(self.q)
        q["graph"]["node:b"] = {"status": "offline", "sampleUs": 99}
        q["graph"]["link:p"] = {"status": "down", "sampleUs": 1}
        self.assertEqual(
            self.result(q)["byService"]["TSV1"]["references"],
            [{"id": "K052", "nodes": [{"node": "b", "position": "destination"}]}],
        )
        q["graph"]["node:b"]["sampleUs"] = 1
        self.assertEqual(
            self.result(q)["byService"]["TSV1"]["status"], "stale_observation"
        )
        del q["graph"]["node:b"]
        self.assertEqual(
            self.result(q)["byService"]["TSV1"]["status"], "missing_observation"
        )

    def test_known_link_down_does_not_identify_an_offline_endpoint(self):
        self.q["graph"]["link:p"]["status"] = "down"
        self.assertEqual(
            self.result()["byService"]["TSV1"],
            {"status": "observed_link_down", "references": []},
        )

    def test_future_path_or_service_not_received_yet(self):
        self.proof["TSV1"]["receivedUs"] = 101
        self.assertEqual(
            self.result()["byService"]["TSV1"]["status"], "missing_observation"
        )
        self.proof["TSV1"]["status"] = "pending_own_write"
        self.assertEqual(
            self.result()["byService"]["TSV1"]["status"], "path_unconfirmed"
        )

    def test_rc_receives_citations_while_chosen_action_and_authority_match(self):
        roles = OfficialRoles("I")
        packet = {
            "snapshot": self.s,
            "protected": [],
            "permitted": ["TSV1"],
            "observationTimes": self.proof,
            "trigger": {},
        }
        base = roles.handle({"kind": "observe", "payload": packet})
        changed = roles.handle(
            {"kind": "observe", "payload": dict(packet, knowledgeQuery=self.q)}
        )

        def solve(diag):
            return roles.handle(
                {
                    "kind": "control_request",
                    "payload": {"snapshot": self.s, "diagnosis": diag},
                    "snapshot_id": self.s["stateVersion"],
                }
            )

        a, b = solve(base), solve(changed)
        self.assertEqual(base["authority"], changed["authority"])
        self.assertEqual(a["target"], b["target"])
        self.assertEqual(a["selection"]["selected"], b["selection"]["selected"])
        self.assertEqual(b["technicalBasis"], rc_basis(changed["technicalKnowledge"]))
        self.assertNotIn("technicalBasis", a)

    def test_verifier_links_native_receipt_and_rejects_future_or_changed_measurement(
        self,
    ):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("create table calls(record text)")

        def add(resource, ts, arr, data):
            item = {
                "method": "GET",
                "agent": "b03-om",
                "resource": resource,
                "receivedEpochUs": arr,
                "reply": {"code": 0, "tsUs": ts, "data": data},
            }
            db.execute("insert into calls values (?)", (json.dumps(item),))

        add("/nodes/a", 88, 95, {"nodeId": "a", "status": "online"})
        add("/topology", 87, 97, {"nodes": [{"nodeId": "b", "status": "online"}]})
        add(
            "/links?page=1&size=500",
            90,
            98,
            {
                "links": [
                    {
                        "linkId": "p",
                        "status": "up",
                        "params": self.s["links"]["p"]["params"],
                    }
                ]
            },
        )
        indexed = index_native_graph(db)
        check_native(self.q, self.s, indexed)
        early = dict(self.q, asOfUs=97)
        with self.assertRaises(ValueError):
            check_native(early, self.s, indexed)
        modified = deepcopy(self.s)
        modified["links"]["p"]["params"]["delayMs"] = 5
        with self.assertRaises(ValueError):
            check_native(self.q, modified, indexed)

    def test_native_capacity_is_projected_with_registered_tc_limit(self):
        cap = 1_000_000_000
        state = deepcopy(self.s)
        params = dict(state["links"]["p"]["params"], bandwidthBps=7_400_000_000)
        state["links"]["p"]["params"]["bandwidthBps"] = cap
        idx = {("link:p", 90, "up"):(98, params)}
        event = dict(self.q, graph={"link:p":{"sampleUs":90,"status":"up"}})
        check_native(event, state, idx, tc_cap_bps=cap)
        for bad in (cap - 1, cap + 1, 0):
            with self.assertRaises(ValueError):
                check_native(event, state, idx, tc_cap_bps=bad)
        state["links"]["p"]["params"]["delayMs"] += 1
        with self.assertRaises(ValueError):
            check_native(event, state, idx, tc_cap_bps=cap)
        state["links"]["p"]["params"]["delayMs"] -= 1
        below = {("link:p", 90, "up"):(98, dict(params, bandwidthBps=cap // 2))}
        with self.assertRaises(ValueError):
            check_native(event, state, below, tc_cap_bps=cap)

    def test_named_scope_and_empty_scope(self):
        q = observation(self.state, self.s, [], 100, 20)
        result = self.result(q)
        self.assertEqual(q["graph"], {})
        self.assertEqual(result["byService"], {})
        self.assertEqual(rc_basis(result)["references"], [])
