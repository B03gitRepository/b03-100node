"""官方业务的写前实测保护、丢回执恢复和原始查询核验。使用小型人工网络。"""
import json
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from test_official_workorders import network, ok
from official_journal import Journal
from official_roles import diagnose
from official_snapshot import REQUEST_FIELDS
from official_verify import verify_prewrite_reads
from official_workorders import Workorders


class MeasuredHealthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.snap = network()
        state = self.state = Mock()
        state.instance = "test"
        state.t0 = time.time_ns() // 1000
        state.roster = dict.fromkeys(self.snap["requests"], {})
        state.details = dict.fromkeys(state.roster, {"status": "running"})
        state.snapshot.return_value = self.snap
        state.evidence = {}
        state.incomplete = set()
        state.pending_paths = {}
        self.measured = {"h": True, "s": False}
        state.paths = {sid: self.route(sid, "old", ["a", "congested"]) for sid in state.roster}
        self.observed = dict(state.paths)
        self.journal = Journal(self.tmp.name, {"instanceId": "test", "t0TsUs": state.t0})
        self.addCleanup(self.journal.close)
        self.tick = state.t0
        state.read_service.side_effect = self.read
        self.rc, self.bus = Mock(), Mock()
        args = SimpleNamespace(protected_services=None, writable_services=None, services="all",
                               include_arrivals=False, policy="I", end=1800)
        self.worker = Workorders(state, self.journal, self.rc, self.bus, args)
        self.diag = diagnose({"snapshot": self.snap, "protected": [], "permitted": ["s", "h"],
                              "trigger": {}, "observationTimes": {}})
        self.target = dict(self.snap["assignments"]["s"], linkIds=["a", "free"])
        self.body = {"requestId": "one-request", "srcNodeId": "start", "dstNodeId": "end",
                     "segments": self.route("s", "new", self.target["linkIds"])["segments"]}
        self.guard = {"directWriteGuard": "b03.official.actual-qos.v1"}

    @staticmethod
    def route(sid, path_id, links):
        return {"serviceId": sid, "pathId": path_id, "source": "agent",
                "segments": [{"type": "link", "id": link} for link in links]}

    def read(self, sid):
        self.tick += 2
        detail = ok(self.tick, dict(self.snap["requests"][sid], status="running",
                                    actual={"qosMeet": self.measured[sid]}))
        path = ok(self.tick + 1, self.observed[sid])
        for resource, reply in ((f"/services/{sid}", detail), (f"/services/{sid}/path", path)):
            self.journal.record({"agent": "b03-om", "method": "GET", "resource": resource, "reply": reply})
        return sid, detail, path

    def plan(self, changed):
        result = {"audit": {"changedServiceIds": list(changed)}, "target": dict.fromkeys(changed, self.target)}
        self.bus.exchange.side_effect = [(self.diag, {"message_id": "om"}), (result, {"message_id": "rc"})]
        self.rc.submit.return_value = {"code": 1004}
        return self.worker.plan({"kind": "initial"}, set(changed), 0)

    def dispatch(self):
        prior = {"pathId": "old", "links": ["a", "congested"],
                 "request": {k: self.snap["requests"]["s"][k] for k in REQUEST_FIELDS}}
        self.journal.intent("s", self.body, prior=prior)
        self.journal.mark_write(self.body["requestId"], "dispatched")

    def test_measured_healthy_holds_one_service_and_processes_the_other(self):
        receipt = self.plan(["h", "s"])
        self.assertEqual(set(receipt["retainedByActualQoS"]), {"h"})
        self.assertEqual([a["service"] for a in receipt["actions"]], ["s"])
        self.assertEqual(self.rc.submit.call_args.args[0], "/services/s/path")
        verify_prewrite_reads(self.journal.db, receipt, self.guard)

    def test_only_healthy_service_closes_without_any_write(self):
        receipt = self.plan(["h"])
        self.assertEqual(receipt["status"], "no_change")
        self.assertEqual(receipt["deferredServiceIds"], [])
        self.assertEqual(self.journal.counts()["writes"], 0)
        self.rc.submit.assert_not_called()
        verify_prewrite_reads(self.journal.db, receipt, self.guard)

    def test_unproven_flag_does_not_become_measured_health(self):
        self.measured["h"] = "true"
        receipt = self.plan(["h"])
        self.assertNotIn("retainedByActualQoS", receipt)
        self.assertEqual(self.rc.submit.call_count, 1)
        verify_prewrite_reads(self.journal.db, receipt, self.guard)

    def test_borrowed_detail_or_path_cannot_prove_a_healthy_hold(self):
        r = self.plan(["h"])
        r["retainedByActualQoS"]["h"]["pathSha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "证据顺序或摘要"):
            verify_prewrite_reads(self.journal.db, r, self.guard)
        r["retainedByActualQoS"]["h"]["throughCall"] = 1
        with self.assertRaisesRegex(ValueError, "两次成功"):
            verify_prewrite_reads(self.journal.db, r, self.guard)

    def test_observed_target_without_the_original_ack_remains_pending(self):
        self.dispatch()
        self.observed["s"] = self.route("s", "someone-else", self.target["linkIds"])
        self.worker.recover(force=True)
        self.rc.submit.assert_not_called()
        row, = self.journal.unresolved()
        self.assertEqual(json.loads(row["readback"])["waitingForAck"], "target_observed_without_ack")

    def test_healthy_old_path_and_third_party_path_are_read_only_at_close(self):
        self.dispatch()
        self.measured["s"] = True
        self.worker.recover(force=True, allow_submit=False)
        self.assertEqual(json.loads(self.journal.unresolved()[0]["readback"])["waitingForAck"], "healthy_old_path")
        self.measured["s"] = False
        self.observed["s"] = self.route("s", "different-id", ["a", "congested"])
        self.worker.recover(force=True)
        self.assertEqual(json.loads(self.journal.unresolved()[0]["readback"])["waitingForAck"], "other_path_observed")
        self.rc.submit.assert_not_called()
        self.assertEqual(self.state.read_service.call_count, 2)

    def test_changed_original_demand_does_not_retry_or_clear_inflight(self):
        self.dispatch()
        self.snap["requests"]["s"]["requirement"]["bandwidthBps"] += 1
        self.worker.recover(force=True)
        self.rc.submit.assert_not_called()
        self.assertEqual(self.journal.unresolved()[0]["state"], "dispatched")
        self.assertIn("s", self.state.pending_paths)

    def test_native_ack_and_matching_fresh_path_close_the_original_write(self):
        from official_roles import confirmed_write
        self.dispatch()
        ack = ok(self.tick, {"result": "accepted", "pathId": "issued", "effectiveTsUs": self.tick})
        self.journal.record({"operation": self.body["requestId"], "resource": "/services/s/path", "method": "POST",
                             "agent": "b03-rc", "body": self.body, "reply": ack})
        self.observed["s"] = self.route("s", "issued", self.target["linkIds"])
        self.bus.exchange.side_effect = lambda kind, work, cut, payload, **kw: (confirmed_write(payload), {})
        self.state.accept_service.return_value = {"state": "confirmed_path"}
        self.worker.recover(force=True, allow_submit=False)
        self.rc.submit.assert_not_called()
        self.assertEqual(self.journal.unresolved(), [])
        state, encoded = self.journal.db.execute("SELECT state,readback FROM writes").fetchone()
        self.assertEqual(state, "verified")
        self.assertTrue(json.loads(encoded)["proof"]["confirmed"])

    def test_legacy_intent_recovers_original_constraints_from_its_parent(self):
        self.journal.order("old", {"snapshot": self.snap, "actions": [{"service": "s", "body": self.body}]})
        self.assertEqual(self.journal.request_at_dispatch("s", self.body), self.snap["requests"]["s"])
        self.assertIsNone(self.journal.request_at_dispatch("s", dict(self.body, requestId="unrelated")))

    def test_persisted_native_ack_is_recovered_read_only(self):
        self.dispatch()
        ack = ok(self.tick, {"result": "accepted", "pathId": "issued", "effectiveTsUs": self.tick})
        call = {"operation": self.body["requestId"], "resource": "/services/s/path", "method": "POST",
                "agent": "b03-rc", "body": self.body, "reply": ack}
        self.journal.record(dict(call, body=dict(self.body, dstNodeId="other")))
        self.assertIsNone(self.journal.recorded_acceptance("s", self.body))
        self.journal.record(call)
        self.worker.verify = Mock()
        self.worker.recover(force=True, allow_submit=False)
        self.worker.verify.assert_called_once()
        self.assertEqual(self.worker.verify.call_args.args[:3], ("s", self.body, ack))
        self.assertEqual(json.loads(self.journal.unresolved()[0]["acknowledgement"]), ack)
        self.rc.submit.assert_not_called()
