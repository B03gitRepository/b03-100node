"""Regression through the standard project entry and a local HTTP contract fixture."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
import unittest


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "run.py"
TOKEN = "local-test-value"
PATH = {"serviceId": "fixture-flow", "pathId": "route-2", "segments": [{"type": "link", "id": "edge-1"}]}
TOPOLOGY = {"nodes": [{"nodeId": "node-a"}], "links": []}


def envelope(code, data=None):
    return {"code": code, "msg": "fixture", "data": data, "time": "00:00:01.000001", "tsUs": 1000001}


@contextmanager
def responder(responses, *, retry_headers=None):
    calls = []
    queue = iter(responses)
    finish = Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append((self.command, self.path, self.headers.get("X-Open-Token"), self.headers.get("X-Agent-Id")))
            if retry_headers is not None:
                retry_headers.append(self.headers.get("X-Retry-Of"))
            status, body = next(queue, (500, envelope(2000)))
            if status == "drop":
                return
            if status == "timeout":
                finish.wait(12)
                return
            content = json.dumps(body).encode()
            self.send_response(200 if status == "partial" else status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content[:-2] if status == "partial" else content)

        def log_message(self, fmt, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            finish.set()
            server.shutdown()
            thread.join()


def invoke(url, nodes, *args):
    env = dict(os.environ, B03_OPEN_TOKEN=TOKEN, B03_OPEN_BASE_URL=url, PYTHONDONTWRITEBYTECODE="1")
    cmd = [sys.executable, "-B", str(ENTRY), "official-status", *args]
    proc = subprocess.run(cmd, env=env, capture_output=True, timeout=9)
    if not proc.stdout.strip():
        raise AssertionError(proc.stderr.decode(errors="replace"))
    return proc.returncode, json.loads(proc.stdout)


class OfficialReadbackTests(unittest.TestCase):
    def test_scene_initialization_is_polled_without_starting(self):
        for n in (20, 100):
            with self.subTest(nodes=n), responder([(200, envelope(c)) for c in (2001, 2002)]
                                                  + [(200, envelope(0, TOPOLOGY))]) as (url, calls):
                exit_code, out = invoke(url, n, "--wait-seconds", "3")
                self.assertEqual((exit_code, out["state"], out["nodes"], out["attempts"]), (0, "scene_ready", 1, 3))
                self.assertEqual(calls, [("GET", "/api/open/v1/topology", TOKEN, "b03-status")] * 3)

    def test_adjusting_payload_is_pending_even_if_path_id_matches(self):
        for n in (20, 100):
            with self.subTest(nodes=n), responder([(200, envelope(2003, PATH))]) as (url, calls):
                exit_code, out = invoke(url, n, "--service", "fixture-flow", "--expected-path", "route-2")
                self.assertEqual((exit_code, out["code"], out["state"]), (3, 2003, "path_adjusting"))
                self.assertNotIn("path", out)
                self.assertEqual(len(calls), 1)

    def test_only_successful_readback_confirms_path(self):
        for n in (20, 100):
            with self.subTest(nodes=n), responder([(200, envelope(2003, PATH)), (200, envelope(0, PATH))]) as (url, calls):
                exit_code, out = invoke(url, n, "--service", "fixture-flow", "--expected-path", "route-2",
                                        "--wait-seconds", "2")
                self.assertEqual((exit_code, out["state"], out["path"], out["tsUs"]), (0, "path_confirmed", PATH, 1000001))
                self.assertEqual(calls, [("GET", "/api/open/v1/services/fixture-flow/path", TOKEN, "b03-status")] * 2)

    def test_success_for_another_path_cannot_confirm_requested_path(self):
        with responder([(200, envelope(0, dict(PATH, pathId="previous-route")))]) as (url, _):
            code, out = invoke(url, 20, "--service", "fixture-flow", "--expected-path", "route-2")
            self.assertEqual((code, out["state"], out["observedPathId"]), (1, "path_mismatch", "previous-route"))
            self.assertNotIn("path", out)

    def test_single_probe_and_bounded_wait(self):
        for state, label in [(2001, "scene_not_running"), (2002, "scene_initializing")]:
            with self.subTest(state=state), responder([(200, envelope(state))]) as (url, calls):
                code, out = invoke(url, 20)
                self.assertEqual((code, out["state"], len(calls)), (3, label, 1))
        with responder([(200, envelope(2003, PATH))] * 8) as (url, calls):
            code, out = invoke(url, 100, "--service", "fixture-flow", "--wait-seconds", "0.65")
            self.assertEqual((code, out["state"]), (3, "path_adjusting"))
            self.assertIn(len(calls), (1, 2))

    def test_existing_success_without_enhanced_status(self):
        with responder([(200, envelope(0, PATH))]) as (url, calls):
            code, out = invoke(url + "/api/open/v1/", 20, "--service", "fixture-flow")
            self.assertEqual((code, out["path"]["pathId"], len(calls)), (0, "route-2", 1))

    def test_hard_fault_and_unexpected_payload_do_not_report_success(self):
        cases = [(401, envelope(2003, PATH), "http_error"), (500, envelope(0, PATH), "http_error"),
                 (200, envelope(1002), "api_error"), (200, envelope(2555), "api_error"),
                 (200, envelope(0, dict(PATH, serviceId="wrong-service")), "read_error"),
                 (200, {"data": PATH}, "read_error")]
        for status, body, label in cases:
            with self.subTest(status=status, label=label), responder([(status, body)]) as (url, calls):
                code, out = invoke(url, 100, "--service", "fixture-flow", "--wait-seconds", "2")
                self.assertEqual((code, out["state"], len(calls)), (1, label, 1))
                self.assertNotIn("path", out)

    def test_rate_limit_uses_a_bounded_retry(self):
        markers = []
        with responder([(429, envelope(1005)), (200, envelope(0, TOPOLOGY))], retry_headers=markers) as (url, calls):
            code, out = invoke(url, 100, "--wait-seconds", "2")
            self.assertEqual((code, out["state"], len(calls)), (0, "scene_ready", 2))
            self.assertEqual(markers, [None, None])

    def test_transport_retries_and_adjustment_polls_are_distinct(self):
        sequence = [("drop", None), ("partial", envelope(0, PATH)), (200, envelope(2003, PATH)),
                    ("drop", None), (200, envelope(0, PATH))]
        markers = []
        with responder(sequence, retry_headers=markers) as (url, calls):
            code, out = invoke(url, 100, "--service", "fixture-flow", "--expected-path", "route-2",
                               "--wait-seconds", "7")
        self.assertEqual((code, out["state"], out["attempts"]), (0, "path_confirmed", 5))
        self.assertEqual(calls, [("GET", "/api/open/v1/services/fixture-flow/path", TOKEN, "b03-status")] * 5)
        self.assertIsNone(markers[0])
        self.assertTrue(markers[1])
        self.assertEqual(markers[1], markers[2])
        self.assertIsNone(markers[3])
        self.assertTrue(markers[4])
        self.assertNotEqual(markers[1], markers[4])

    def test_six_second_read_timeout_can_recover_within_wait(self):
        markers = []
        with responder([("timeout", None), (200, envelope(0, TOPOLOGY))], retry_headers=markers) as (url, _):
            code, out = invoke(url, 20, "--wait-seconds", "8")
        self.assertEqual((code, out["state"], out["attempts"]), (0, "scene_ready", 2))
        self.assertIsNone(markers[0])
        self.assertTrue(markers[1])

    def test_single_and_bounded_faults_never_confirm_a_path(self):
        for wait, maximum_calls in (("0", 1), ("0.65", 2)):
            markers = []
            with self.subTest(wait=wait), responder([("drop", None)] * 4, retry_headers=markers) as (url, calls):
                code, out = invoke(url, 100, "--service", "fixture-flow", "--expected-path", "route-2",
                                   "--wait-seconds", wait)
                self.assertEqual((code, out["state"]), (1, "read_error"))
                self.assertNotIn("path", out)
                self.assertEqual(len(calls), out["attempts"])
                self.assertLessEqual(len(calls), maximum_calls)
                self.assertIsNone(markers[0])
                if len(calls) > 1:
                    self.assertTrue(markers[1])


if __name__ == "__main__":
    unittest.main()
