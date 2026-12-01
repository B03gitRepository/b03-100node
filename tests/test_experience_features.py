"""覆盖已送达证据、冷启动缺测、版本稳定及共享向量无实体编号。"""
from copy import deepcopy
import json
import unittest
from knowledge.experience import COLUMNS, FEATURE_VERSION, extract

class CausalFeatures(unittest.TestCase):
    def setUp(self):
        self.state={"now_ns":25,"links":{"edge":{
            "usable":False,"queue_pressure":True,"reports":{"one":{"status":"stale","sampled_at_ns":8,"received_at_ns":12},"two":None}}},
            "services":{"request":{"fresh":True,"observed_at_ns":20,"received_at_ns":22}}}
        self.diagnosis={"services":{"request":{"authorized":True,"status":"observed_pending_admission"}},
                        "networkBaseline":{"linksBelowStartupCapacity":{},"reportedOutsideInitialDefinitions":["request"]}}

    def test_delayed_and_missing_are_explicit(self):
        state=deepcopy(self.state);diag=deepcopy(self.diagnosis);record=extract(state,diag)
        self.assertEqual(record["vector"],[1000,1000,0,1000,1000,1000,500,500])
        self.assertEqual((record["evidence"]["oldestSampleNs"],record["evidence"]["latestArrivalNs"]),(8,22))
        self.assertEqual(record["featureVersion"],FEATURE_VERSION)
        self.assertEqual(len(record["vector"]),len(COLUMNS))
        self.assertEqual((state,diag),(self.state,self.diagnosis))

    def test_future_report_is_rejected(self):
        self.state["links"]["edge"]["reports"]["one"]["received_at_ns"]=26
        with self.assertRaises(ValueError):extract(self.state,self.diagnosis)

    def test_empty_state_preserves_unknown_values(self):
        row=extract({"now_ns":0,"links":{},"services":{}},{"services":{}})
        self.assertEqual(row["vector"],[None]*len(COLUMNS))
        self.assertIsNone(row["evidence"]["latestArrivalNs"])
        self.assertFalse(row["evidence"]["startupAvailable"])

    def test_vector_independent_of_private_names(self):
        baseline=extract(self.state,self.diagnosis)
        self.state["links"]["renamed"]=self.state["links"].pop("edge")
        self.state["services"]["renamed"]=self.state["services"].pop("request")
        self.diagnosis["services"]["renamed"]=self.diagnosis["services"].pop("request")
        self.diagnosis["networkBaseline"]["reportedOutsideInitialDefinitions"]=["renamed"]
        self.assertEqual(extract(self.state,self.diagnosis),baseline)
        self.assertNotIn("renamed",json.dumps(baseline))

    def test_priority_weights_and_outcomes_are_outside_the_projection(self):
        original=extract(self.state,self.diagnosis)
        self.diagnosis["W"]=10**10
        self.diagnosis["futureWinner"]="untrusted"
        self.assertEqual(extract(self.state,self.diagnosis),original)
