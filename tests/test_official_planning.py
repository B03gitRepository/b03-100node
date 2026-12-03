"""官方工单的失败路径、事件调参、写前重核及冻结输入契约。"""
import json
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock

from test_official_workorders import network, ok, qos, requirement, Replies
from official_gateway import PIN, build_messages
from official_journal import Journal
from official_projection import input_limit
from official_roles import diagnose
from official_snapshot import DeliveredState
from official_workorders import Workorders, relevant
from strong_tools import enumerate_actions


def detail(sid="TSV1", status="running", ids=("link",)):
    return {"serviceId": sid, "status": status, "srcNodeId": "left", "dstNodeId": "right",
            "priority": 2, "serviceType": "data", "requirement": requirement(4),
            "path": {"pathId": "p", "segments": [{"type": "link", "id": i} for i in ids]}}


def path(sid="TSV1", ids=("link",)):
    return {"serviceId": sid, "source": "system", **detail(sid, ids=ids)["path"]}


def state_with_service():
    link = {"linkId": "link", "srcNodeId": "left", "dstNodeId": "right", "status": "up", "params": qos(10)}
    client = Replies(ok(11, {"nodes": [{"nodeId": n, "status": "online"} for n in ("left", "right")],
                              "links": [link]}), ok(12, {"links": [link]}),
                     ok(13, {"services": [{"serviceId": "TSV1"}]}),
                     ok(14, detail()), ok(15, path()))
    state = DeliveredState({"instanceId": "s", "t0TsUs": 10}, client, 100)
    state.initialize()
    return state, link


class ResourceRefreshTest(unittest.TestCase):
    event = {"type": "link_state_changed", "tsUs": 19, "payload": {"linkId": "link", "event": "param_change"}}

    def test_failed_holds_until_confirmed_terminal(self):
        state, _ = state_with_service()
        state.client = Replies(ok(16, detail(status="failed")), ok(17, path()))
        sid, service, route = state.read_service("TSV1")
        result = state.accept_service(sid, service, route)
        self.assertTrue(result["failedPathHeld"])
        self.assertEqual(state.account.occupied_bps(), {"link": 4})
        snap = state.snapshot()
        diag = diagnose({"snapshot": snap, "protected": [], "permitted": [sid], "observationTimes": {}, "trigger": {}})
        self.assertIn(sid, diag["authority"]["protectedServiceIds"])
        self.assertNotIn(sid, diag["authority"]["executableServiceIds"])
        self.assertEqual(diag["evidence"]["health"][sid], "reported_failed")
        state.accept_service(sid, ok(18, detail(status="finished")), None)
        self.assertEqual(state.account.occupied_bps(), {})

    def test_failed_with_conflicting_or_missing_path_preserves_previous_charge(self):
        state, _ = state_with_service()
        for stamp, evidence in ((16, None), (18, ok(19, path(ids=("other",))))):
            state.accept_service("TSV1", ok(stamp, detail(status="failed")), evidence)
            self.assertIn("TSV1", state.incomplete)
            self.assertEqual(state.account.occupied_bps(), {"link": 4})
            with self.assertRaises(ValueError):
                state.snapshot()

    def test_pure_parameter_change_reuses_full_charge_and_refreshes_link(self):
        state, link = state_with_service()
        state.client = Replies(ok(22, dict(link, params=qos(3))))
        ok_read, affected = state.refresh_events([self.event], reuse_reservations=True)
        self.assertTrue(ok_read)
        self.assertEqual(affected, {"TSV1"})
        self.assertEqual(state.client.calls, ["/links/link"])
        self.assertEqual(state.account.occupied_bps(), {"link": 4})
        self.assertEqual(state.snapshot()["links"]["link"]["params"]["bandwidthBps"], 3)

    def test_mixed_event_or_link_down_refreshes_service(self):
        for events, status in (([self.event], "down"), ([self.event, {"type": "service_state_changed",
                   "payload": {"serviceId": "TSV1", "status": "finished"}}], "up")):
            state, link = state_with_service()
            state.client = Replies(ok(22, dict(link, status=status)), ok(23, detail(status="finished")))
            state.refresh_events(events, reuse_reservations=True)
            self.assertEqual(state.client.calls, ["/links/link", "/services/TSV1"])
            self.assertEqual(state.account.occupied_bps(), {})

    def test_unknown_or_pending_changes_never_use_fast_path(self):
        for kwargs in ({"pending": True}, {"unknown": True}, {"fresh": False}):
            state, link = state_with_service()
            if kwargs.get("pending"):
                state.pending_paths["TSV1"] = (None, ("link",))
            e = dict(self.event, payload=dict(self.event["payload"], event="other" if kwargs.get("unknown") else "param_change"))
            state.client = Replies(ok(22, link), ok(23, detail()), ok(24, path()))
            state.refresh_events([e], reuse_reservations=kwargs.get("fresh", True))
            self.assertEqual(len(state.client.calls), 3)
            self.assertEqual(state.account.occupied_bps(), {"link": 4})

    def test_incomplete_poll_and_mixed_read_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            j = Journal(tmp, {"instanceId": "s", "t0TsUs": 1})
            self.assertFalse(j.recent_complete_poll())
            j.note_poll(True)
            self.assertTrue(j.recent_complete_poll())
            j.note_poll(False)
            self.assertFalse(j.recent_complete_poll())
            j.close()
        state, _ = state_with_service()
        e = {"type": "service_state_changed", "tsUs": 15, "payload": {"serviceId": "TSV1"}}
        self.assertTrue(relevant(state, e))


class PlanningTest(unittest.TestCase):
    def test_event_arriving_during_final_read_prevents_write(self):
        snapshot = network()
        diag = diagnose({"snapshot": snapshot, "protected": ["h"], "permitted": ["s"], "observationTimes": {}, "trigger": {}})
        state = Mock(instance="instance", t0=1, evidence={}, last_refresh={}, graph_time={"link:a": 2})
        state.snapshot.return_value = snapshot
        state.roster = {"s": {}, "h": {}}
        keep = {"serviceId": "s", "pathId": "old", "segments": [{"type": "link","id": lid} for lid in ("a", "congested")]}
        state.paths = {"s": keep}
        state.read_service.return_value = ("s", ok(100, dict(snapshot["requests"]["s"], status="running")), ok(101, keep))
        journal, rc, bus = Mock(), Mock(), Mock()
        journal.opening_roster.return_value = {"s", "h"}
        event = {"type": "link_state_changed", "tsUs": 3, "payload": {"linkId": "a"}}
        journal.pending.side_effect = [[], [(2, event)]]
        args = SimpleNamespace(protected_services=None, writable_services=None, services="all", include_arrivals=False,
                               policy="I", end=1800, official_incremental_reservations=True)
        worker = Workorders(state, journal, rc, bus, args)
        worker.permitted = lambda: {"s"}
        target = dict(snapshot["assignments"]["s"], linkIds=["a", "free"])
        bus.exchange.side_effect = [(diag, {"message_id":"o"}),
                                    ({"audit": {"changedServiceIds": ["s"]}, "target": {"s": target}}, {"message_id":"c"})]
        result = worker.plan({}, {"s"}, 1)
        self.assertEqual(result["actions"][0]["status"], "new_evidence_requires_replanning")
        rc.submit.assert_not_called()
        journal.intent.assert_not_called()

    def test_projection_keeps_original_constraints_and_all_other_held_load(self):
        s = network()
        diag = diagnose({"snapshot": s, "protected": ["h"], "permitted": ["s"], "observationTimes": {}, "trigger": {}})
        auth, cfg, evidence = diag["authority"], diag["config"], diag["evidence"]
        actions = enumerate_actions(s, auth, cfg)
        pin = json.loads(PIN.read_bytes())
        legal, msgs, proof = build_messages(s, auth, evidence, cfg, actions, pin, compact=True)
        obs = json.loads(msgs[1]["content"])
        self.assertEqual([a["id"] for a in legal], ["A","B","C"])
        self.assertEqual(proof["serviceIds"], ["s"])
        self.assertEqual(proof["allServiceCount"], 2)
        def rows(table):
            out = {}
            for idx, mask, *values in table["rows"]:
                values = iter(values)
                row = [next(values) if mask & (1 << j) else val for j, val in enumerate(table["defaults"])]
                out[idx] = dict(zip(table["columns"][1:], row))
            return out
        demand = rows(obs["services"])[0]
        self.assertEqual([demand[k] for k in ("payloadBps","maxDelayS","maxJitterS","maxBer","maxLoss","priority","writable")],
                         [4,.1,0,0,0,1,True])
        self.assertEqual(rows(obs["links"])[proof["linkIds"].index("a")]["heldWireBps"], 8)
        self.assertIn("free", proof["linkIds"])
        self.assertLess(input_limit(msgs, 8192, "")["inputAndOutputAtMost"], 8192)
        self.assertEqual(build_messages(s, auth, evidence, cfg, actions, pin, compact=True)[1], msgs)
