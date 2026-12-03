"""官方 HTTP 开发工单的契约回归。场景与业务均为小型人工算例。"""
from contextlib import contextmanager
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "src/rules"), str(ROOT / "src/rules/vendor/src"), str(ROOT / "src/packet")]
from official_http import OfficialReadClient
from official_journal import Journal, poll_page
from official_roles import confirmed_write, diagnose, executable_step
from official_snapshot import DeliveredState, checked_rows, walk_path


def ok(t, data):
    return {"code": 0, "tsUs": t, "data": data}


def qos(bps):
    return {"bandwidthBps": bps, "delayMs": 1, "jitterMs": 0, "ber": 0, "packetLossRate": 0}


def requirement(bps):
    return dict(qos(bps), delayMs=100)


class Response(io.BytesIO):
    status = 200


class Replies:
    def __init__(self, *values):
        self.values = iter(values)
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        row = next(self.values)
        if isinstance(row, Exception):
            raise row
        return Response(json.dumps(row).encode())

    def get(self, path):
        self.calls.append(path)
        return next(self.values)


class OfficialClientTest(unittest.TestCase):
    def test_rate_limit_retries_same_body_and_association(self):
        waits = []
        c = OfficialReadClient("http://localhost:10100", "local-test", sleep=waits.append)
        c.opener = Replies({"code": 1005}, ok(20, {"result": "accepted"}))
        body = {"requestId": "immutable-key", "segments": []}
        self.assertEqual(c.submit("/services/s/path", body)["code"], 0)
        first, retry = [x[0] for x in c.opener.calls]
        self.assertEqual(first.data, retry.data)
        self.assertNotIn("x-retry-of", {k.lower() for k, _ in first.header_items()})
        self.assertEqual({k.lower(): v for k, v in retry.header_items()}["x-retry-of"], body["requestId"])
        self.assertEqual(waits, [.5])
        self.assertEqual(c.log[-1]["agent"], "b03-om")
        self.assertNotIn("local-test", json.dumps(c.log))

    def test_path_write_has_a_separate_response_deadline(self):
        c = OfficialReadClient("http://localhost", "local-test")
        c.opener = Replies(ok(10, {}), ok(11, {}), ok(12, {}))
        c.get("/services/s/path")
        c.submit("/simulation/start", {"requestId": "start"})
        c.submit("/services/s/path", {"requestId": "route"})
        self.assertEqual([timeout for _, timeout in c.opener.calls], [6, 6, 20])
        self.assertEqual([r["responseTimeoutSeconds"] for r in c.log], [6, 6, 20])

    def test_missing_route_reply_returns_to_workorder_before_retry(self):
        c = OfficialReadClient("http://localhost", "local-test", sleep=lambda _: self.fail("unexpected retry"))
        c.opener = Replies(TimeoutError(), ok(20, {"result": "accepted"}))
        body = {"requestId": "same-operation"}
        with self.assertRaises(ConnectionError):
            c.submit("/services/s/path", body)
        self.assertEqual(len(c.opener.calls), 1)
        self.assertEqual(c.log[0]["fault"], "TimeoutError")
        self.assertEqual(c.submit("/services/s/path", body, resume=True)["code"], 0)
        self.assertEqual([r["retryOf"] for r in c.log], [None, body["requestId"]])
        self.assertEqual(c.opener.calls[0][0].data, c.opener.calls[1][0].data)

    def test_recovery_keeps_the_same_pending_write_after_a_second_disconnect(self):
        from unittest.mock import Mock
        from official_workorders import Workorders
        from official_snapshot import REQUEST_FIELDS
        snap = network()
        sid = "s"
        req = snap["requests"][sid]
        old = {"serviceId": sid, "pathId": "old",
               "segments": [{"type": "link", "id": i} for i in ("a", "congested")]}
        body = {"requestId": "kept-id", "srcNodeId": req["srcNodeId"], "dstNodeId": req["dstNodeId"],
                "segments": [{"type": "link", "id": i} for i in ("a", "free")]}
        s = Mock()
        s.next_verify = {}
        s.end_us = 10**18
        s.permitted.return_value = {sid}
        s.state.pending_paths = {}
        s.state.incomplete = set()
        s.state.details = {}
        s.state.snapshot.return_value = snap
        s.state.read_service.return_value = (sid, ok(12, dict(req, status="running", actual={"qosMeet": False})), ok(13, old))
        s.observe.return_value = (diagnose({"snapshot": snap, "permitted": [sid], "protected": ["h"],
                                            "observationTimes": {}, "trigger": {}}), {})
        s.journal.unresolved.return_value = [{"id": body["requestId"], "service": sid,
            "state": "dispatched", "body": json.dumps(body), "acknowledgement": None}]
        s.journal.recorded_acceptance.return_value = None
        s.journal.prior_path.return_value = {"pathId": "old", "links": ["a", "congested"],
                                             "request": {k: req[k] for k in REQUEST_FIELDS}}
        s.rc.submit.side_effect = ConnectionError()
        Workorders.recover(s, force=True)
        s.state.read_service.assert_called_once_with(sid)
        s.rc.submit.assert_called_once_with("/services/s/path", body, resume=True)
        s.journal.mark_write.assert_not_called()
        self.assertEqual(s.state.pending_paths[sid], (None, ("a", "free")))
        Workorders.recover(s)
        self.assertEqual(s.rc.submit.call_count, 1)

    def test_query_timeout_and_adjusting_return_are_real_retries(self):
        c = OfficialReadClient("http://localhost", "local-test", sleep=lambda _: None)
        c.opener = Replies(TimeoutError("test"), {"code": 2003}, ok(9, {}))
        c.get("/services/s/path")
        self.assertEqual(len(c.log), 3)
        self.assertIsNone(c.log[0]["retryOf"])
        self.assertEqual(c.log[1]["retryOf"], c.log[2]["retryOf"])

    def test_permanent_rejection_is_not_retried(self):
        c = OfficialReadClient("http://localhost", "local-test", sleep=lambda _: self.fail("unexpected retry"))
        c.opener = Replies({"code": 1004})
        self.assertEqual(c.submit("/services/s/path", {"requestId": "one"})["code"], 1004)
        self.assertEqual(len(c.log), 1)

    def test_hundred_node_roster_retrieves_fifth_page(self):
        client = Replies(*[ok(5 + offset, {"services": [{"serviceId": str(i)} for i in range(offset, min(220, offset+50))]})
                           for offset in range(0, 220, 50)])
        self.assertEqual(len(checked_rows(client, "services", "services", "serviceId")), 220)
        self.assertTrue(client.calls[-1].endswith("page=5&size=50"))

    def test_duplicate_roster_is_detected(self):
        client = Replies(ok(5, {"services": [{"serviceId": "s"}]}), ok(6, {"services": [{"serviceId": "s"}]}))
        with self.assertRaises(ValueError):
            checked_rows(client, "services", "services", "serviceId", 1)


class OfficialEventsTest(unittest.TestCase):
    def event(self, time, object_id):
        return {"eventId": "same", "type": "node_state_changed", "tsUs": time,
                "payload": {"instanceId": "example", "nodeId": object_id}}

    def test_same_id_different_payload_at_one_time_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            start = {"instanceId": "example", "t0TsUs": 2}
            journal = Journal(tmp, start)
            a, b, c = (self.event(14, n) for n in "abc")
            client = Replies(ok(31, {"events": [a,b], "nextSinceTsUs": 14}),
                             ok(32, {"events": [a,b,c], "nextSinceTsUs": 14}))
            poll_page(client, journal, limit=2)
            self.assertEqual(len(journal.pending()), 3)
            journal.done([1]);journal.close()
            journal = Journal(tmp, start)
            poll_page(Replies(ok(33, {"events": [a,b,c], "nextSinceTsUs": 14})), journal)
            self.assertEqual([r[1]["payload"]["nodeId"] for r in journal.pending()], ["b","c"])
            self.assertEqual(journal.cursor(), 14)
            journal.close()

    def test_reordered_full_page_preserves_records_and_replays_boundary_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            start = {"instanceId": "example", "t0TsUs": 2}
            a, b, c, d = (self.event(t, k) for t, k in ((10, "a"), (40, "b"), (30, "c"), (30, "d")))
            journal = Journal(tmp, start)
            poll_page(Replies(ok(50, {"events": [a, b, c], "nextSinceTsUs": 30})), journal, limit=3)
            self.assertEqual([row for _, row in journal.pending()], [a, b, c])
            self.assertEqual(journal.cursor(), 10)
            self.assertFalse(journal.recent_complete_poll())
            journal.close()
            journal = Journal(tmp, start)
            client = Replies(ok(55, {"events": [a, b, c, d], "nextSinceTsUs": 30}))
            poll_page(client, journal)
            self.assertEqual(client.calls, ["/events?sinceTsUs=9&limit=100"])
            self.assertEqual([row for _, row in journal.pending()], [a, b, c, d])
            self.assertEqual(journal.cursor(), 30)
            self.assertTrue(journal.recent_complete_poll())
            journal.close()

    def test_cursor_smaller_than_events_without_matching_tail_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(tmp, {"instanceId": "example", "t0TsUs": 2})
            events = [self.event(40, "a"), self.event(30, "b")]
            with self.assertRaisesRegex(ValueError, "游标"):
                poll_page(Replies(ok(50, {"events": events, "nextSinceTsUs": 20})), journal)
            self.assertEqual(journal.pending(), [])
            self.assertEqual(journal.cursor(), 0)
            journal.close()

    def test_saturated_identical_pages_do_not_advance_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(tmp, {"instanceId":"example","t0TsUs":2})
            page = ok(31, {"events":[self.event(14,"a"),self.event(14,"b")],"nextSinceTsUs":14})
            with self.assertRaisesRegex(RuntimeError, "上限"):
                poll_page(Replies(page,page), journal, limit=2)
            self.assertEqual(journal.cursor(), 0)
            journal.close()

    def test_intent_survives_restart_and_conflicting_body_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            start = {"instanceId": "example", "t0TsUs": 3}
            journal = Journal(tmp, start);body = {"requestId":"stable","segments":[]}
            journal.intent("s", body, prior=["old"]);journal.mark_write("stable", "dispatched");journal.close()
            journal = Journal(tmp, start);self.assertEqual(journal.unresolved()[0]["state"],"dispatched")
            self.assertEqual(journal.prior_path("stable"), ["old"])
            with self.assertRaises(ValueError):
                journal.intent("s",dict(body,segments=[{"type":"link","id":"new"}]),prior=[])
            journal.close()


def network():
    # 业务 s 和 h 共用一个原已超载的接入链路 a；s 可从 congested 迁移到 free。
    links = {lid: {"_online": True, "srcNodeId": a, "dstNodeId": b, "params": qos(cap)}
             for lid,a,b,cap in [("a","start","mid",5),("congested","mid","end",5),("free","mid","end",8)]}
    old = {"nodes":["start","mid","end"],"linkIds":["a","congested"],"allocatedBps":4}
    req = {"srcNodeId":"start","dstNodeId":"end","serviceType":"data","category":"test","priority":1,"requirement":requirement(4)}
    return {"nodes":{n:{"_online":True} for n in ("start","mid","end")},"links":links,
            "requests":{n:dict(req,serviceId=n) for n in ("s","h")},
            "assignments":{n:dict(old) for n in ("s","h")},"observedAtSec":1,"stateVersion":"v","configVersion":"c",
            "objectiveVersion":"priority-classes-then-min-changes-v1"}


class OfficialReplacementTest(unittest.TestCase):
    def test_shared_existing_load_is_retained_and_new_links_fit(self):
        s = network();d = diagnose({"snapshot":s,"permitted":["s"],"protected":["h"],"observationTimes":{},"trigger":{}})
        dest = dict(s["assignments"]["s"], linkIds=["a","free"])
        ok, result = executable_step(s,d,"s",dest)
        self.assertTrue(ok)
        self.assertEqual(result["retainedOverloadedLinks"],["a"])
        self.assertLess(result["nominalExcessAfterBps"], result["nominalExcessBeforeBps"])
        self.assertFalse(result["predictedSatisfied"])
        self.assertFalse(executable_step(s,d,"h",dest)[0])
        s["links"]["free"]["params"]["bandwidthBps"] = 3
        self.assertFalse(executable_step(s,d,"s",dest)[0])

    def test_rejects_missing_release_and_preserves_original_five_qos(self):
        s=network();d=diagnose({"snapshot":s,"permitted":["s"],"protected":[],"observationTimes":{},"trigger":{}})
        self.assertFalse(executable_step(s,d,"s",None)[0])
        target=dict(s["assignments"]["s"],linkIds=["a","free"],allocatedBps=3)
        self.assertFalse(executable_step(s,d,"s",target)[0])
        target["allocatedBps"]=4;s["links"]["free"]["params"]["ber"]=.5
        self.assertFalse(executable_step(s,d,"s",target)[0])

    def test_received_agent_path_and_accepted_id_must_agree(self):
        segment=[{"id":"a","type":"link"}]
        payload={"service":"s","ack":ok(9,{"result":"accepted","pathId":"new","effectiveTsUs":10}),
                 "body":{"segments":segment},"path":ok(12,{"serviceId":"s","pathId":"new","segments":segment,"source":"agent"})}
        self.assertTrue(confirmed_write(payload)["confirmed"])
        for path in [dict(payload["path"],code=2003),ok(12,dict(payload["path"]["data"],source="system")),
                     ok(12,dict(payload["path"]["data"],pathId="old")),dict(payload["path"],tsUs=8)]:
            self.assertFalse(confirmed_write(dict(payload,path=path))["confirmed"])

    def test_delivered_topology_extra_endpoint_and_tc_ceiling(self):
        old={"serviceId":"s","status":"running","requirement":requirement(4),"srcNodeId":"base","dstNodeId":"extra",
             "serviceType":"data","priority":2}
        link={"linkId":"attached","srcNodeId":"base","dstNodeId":"extra","status":"up","params":qos(300)}
        client=Replies(ok(11,{"nodes":[{"nodeId":n,"status":"online"} for n in ("base","extra")],"links":[link]}),
                       ok(12,{"links":[link]}),ok(13,{"services":[{"serviceId":"s"}]}),ok(14,old),
                       ok(15,{"serviceId":"s","pathId":"p","source":"system","segments":[{"type":"link","id":"attached"}]}))
        state=DeliveredState({"instanceId":"instance","t0TsUs":10},client,100)
        state.initialize();snapshot=state.snapshot()
        self.assertIn("extra",snapshot["nodes"])
        self.assertEqual(snapshot["links"]["attached"]["params"]["bandwidthBps"],100)
        self.assertEqual(snapshot["requests"]["s"]["requirement"],old["requirement"])
        self.assertIsNone(state.accept_service("s",ok(18,dict(old,status="finished")),None)["physicalReleaseTsUs"])
        self.assertEqual(state.account.occupied_bps(),{})
