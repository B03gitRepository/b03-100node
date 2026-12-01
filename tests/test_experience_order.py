"""核查经验区间、反例回退、合法目录和既有冻结权重的隔离。"""
import copy
import json
from pathlib import Path
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from component_config import load_components
from experience_selector import Selector
from knowledge import experience_flow as flow
from knowledge.experience_range import ObservedRangeEdition, evidence_id


class ExperienceOrderTests(unittest.TestCase):
    def setUp(self):
        self.components=load_components(ROOT/"config/experience-r2-on.json")
        self.port=self.components.experience
        self.asset=json.loads(self.port.raw)
        self.item=self.asset["entries"][0]
        self.low=self.item["lower"]
        self.high=self.item["upper"]
        self.legal=["A","B","I"]

    def query(self,vector,legal=None,scope="first-eligible-tool"):
        return self.port.query({"vector":vector},self.legal if legal is None else legal,scope)

    def test_supported_measurements_and_stable_disposition(self):
        midpoint=[(a+b)//2 for a,b in zip(self.low,self.high)]
        for vector in (self.low,midpoint,self.high):
            self.assertEqual(self.query(vector)["id"],self.item["id"])

    def test_no_extrapolation_or_change_in_demand(self):
        outside=list(self.high);outside[0]+=1
        changed=list(self.high);changed[3]=0
        for row in (outside,changed):
            self.assertIsNone(self.query(row)["id"])

    def test_missing_evidence_reassessment_and_legal_filter(self):
        unknown=list(self.low);unknown[2]=None
        self.assertEqual(self.query(unknown)["reason"],"missing-decision-evidence")
        self.assertIsNone(self.query(self.low,scope="reassessment")["id"])
        self.assertIsNone(self.query(self.low,legal=["I"])["id"])

    def test_box_cannot_expand_nonprobe_dimensions(self):
        data=copy.deepcopy(self.asset)
        data["entries"][0]["lower"][4]-=1
        with self.assertRaises(ValueError):
            ObservedRangeEdition(data,self.components.symbols,self.port.semantics,self.components.catalog["version"])

    def test_conflicting_overlap_abstains(self):
        data=copy.deepcopy(self.asset);other=copy.deepcopy(data["entries"][0])
        other["payload"]={"tool":"B"}
        other["id"]=evidence_id(other["lower"],other["upper"],other["payload"],other["scope"],other["comparedTools"])
        data["entries"].append(other)
        ed=ObservedRangeEdition(data,self.components.symbols,self.port.semantics,self.components.catalog["version"])
        self.assertEqual(ed.retrieve(self.low,self.legal,scope="first-eligible-tool",max_distance=0,min_confidence=1000)["reason"],
                         "conflicting-observed-support")

    def test_same_provider_and_asset_disabled_by_one_field(self):
        inactive=load_components(ROOT/"config/experience-r2-off.json")
        self.assertIsNone(flow.port_for(inactive))
        self.assertEqual(self.port.raw,inactive.experience.raw)
        self.assertEqual(self.components.model,inactive.model)
        self.assertEqual(self.components.rules,inactive.rules)
        a,b=copy.deepcopy(self.components.knowledge),copy.deepcopy(inactive.knowledge)
        a["experienceBinding"].pop("enabled");b["experienceBinding"].pop("enabled")
        self.assertEqual(a,b)
        self.assertIsNone(load_components(ROOT/"config/components.json").experience)
        self.assertFalse(flow.model_accepts(self.components.model,{"kind":"frozen-model"}))

    def test_actual_use_and_abstention(self):
        from model_component import load_model
        selector,identity=load_model(self.components.activate("model"),None,None,"cpu",None)
        self.assertEqual(self.components.model["symbols"],self.components.symbols if isinstance(self.components.symbols,list) else list(self.components.symbols))
        self.assertTrue(flow.model_accepts(self.components.model,identity))
        answer=self.query(self.low)
        obs={"legalActions":self.legal,"experienceContext":answer}
        tool,note=selector.choose(obs)
        choice={"observation":obs,"selected":tool,**note}
        self.assertEqual(flow.check_model_use({"result":answer},choice,True),[answer["id"]])
        with self.assertRaises(ValueError):
            flow.check_model_use({"result":answer},dict(choice,selected="B"),True)
        fallback=selector.choose({"legalActions":self.legal})
        self.assertEqual((fallback[0],fallback[1]["usedKnowledge"]),("B",[]))

    def test_mismatched_work_and_snapshot_do_not_pass(self):
        from knowledge.experience import FEATURE_VERSION
        msg={"schema":flow.OBSERVATION,"work":"job1","snapshotId":"a"*64,"timeNs":10,"assetSha256":self.port.raw_sha256,
             "features":{"featureVersion":FEATURE_VERSION,"vector":self.low,"evidence":{"snapshotNs":10}},"wallNs":3}
        for work,snap,now in (("job2","a"*64,10),("job1","b"*64,10),("job1","a"*64,11)):
            with self.assertRaises(ValueError):
                flow.check_envelope(msg,self.port,work,snap,now)
