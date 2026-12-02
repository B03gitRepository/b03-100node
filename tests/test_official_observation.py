import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from official_observation import collect, _write_receipt


class Delivered:
    def __init__(self, replies):
        self.log = []
        self.replies = {key: iter(values) for key, values in replies.items()}

    def get(self, path):
        reply = next(self.replies[path])
        self.log.append({"resource": path, "reply": reply})
        return reply


def ok(ts, data):
    return {"code": 0, "tsUs": ts, "data": data}


class OfficialObservationTest(unittest.TestCase):
    def setUp(self):
        self.start = ok(100, {"instanceId": "sample", "t0TsUs": 100})
        self.replies = {
            "/time": [ok(101, {"tsUs": 101})],
            "/topology": [ok(102, {"nodes": [{}], "links": []})],
            "/services": [ok(103, {"services": [{"serviceId": "a", "status": "running"}]})],
            "/services/a": [ok(104, {"serviceId": "a", "status": "running", "requirement": {"bandwidthBps": 9}}),
                            ok(106, {"serviceId": "a", "status": "finished"})],
            "/services/a/path": [ok(105, {"serviceId": "a", "pathId": "p", "segments": [{"type": "link", "id": "l"}]})],
        }

    def test_full_observation_keeps_received_times_and_terminal_release(self):
        result = collect(Delivered(self.replies), self.start, ["a"], 2, 0)
        self.assertEqual(result["nodeCount"], 1)
        self.assertEqual(result["observedServiceIds"], ["a"])
        first, second = result["capacityObservations"]
        self.assertEqual((first["detailTsUs"], first["pathTsUs"]), (104, 105))
        self.assertEqual(second["nominalDeltaBps"], {"l": -9})
        self.assertIsNone(second["physicalReleaseTsUs"])
        self.assertEqual(len(result["requests"]), 6)

    def test_only_queries_services_on_delivered_roster(self):
        with self.assertRaisesRegex(ValueError, "名册"):
            collect(Delivered(self.replies), self.start, ["unauthorized"])

    def test_old_clock_and_other_instance_rejected(self):
        old = dict(self.replies, **{"/time": [ok(99, {"tsUs": 99})]})
        with self.assertRaisesRegex(ValueError, "T0"):
            collect(Delivered(old), self.start, [])
        self.replies["/time"] = [ok(102, {"tsUs": 102, "instanceId": "other"})]
        with self.assertRaisesRegex(ValueError, "实例已变化"):
            collect(Delivered(self.replies), self.start, [])

    def test_malformed_roster_is_rejected(self):
        self.replies["/services"] = [ok(103, {"services": ["a"]})]
        with self.assertRaisesRegex(ValueError, "名册"):
            collect(Delivered(self.replies), self.start, [])

    def test_complete_receipt_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "receipt.json"
            _write_receipt(dest, {"first": 1})
            with self.assertRaises(FileExistsError):
                _write_receipt(dest, {"second": 2})
            self.assertEqual(json.loads(dest.read_text(encoding="utf-8")), {"first": 1})
            self.assertEqual(list(Path(tmp).iterdir()), [dest])
