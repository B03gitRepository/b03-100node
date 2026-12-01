"""核验经验资产确实受比较范围、合法工具、支持信息与规则预算边界约束。"""
import unittest
from copy import deepcopy
from knowledge.experience import COLUMNS,FEATURE_VERSION
from knowledge.experience_edition import SCHEMA,ExperienceEdition,entry_id

class EditionTests(unittest.TestCase):
    def setUp(self):
        self.vec=[0]*len(COLUMNS)
        self.payload={"tool":"I"}
        self.scope="first-eligible-tool"
        self.symbols=["B","I"]
        self.semantic="a"*64
        row={"vector":self.vec,"payload":self.payload,"scope":self.scope,"comparedTools":self.symbols,
             "support":2,"confidencePermille":950,"id":entry_id(self.vec,self.payload,self.scope,self.symbols)}
        self.asset={"schema":SCHEMA,"catalogVersion":"b03.tools.v1","featureVersion":FEATURE_VERSION,
                    "sourceManifestSha256":"b"*64,"toolSemanticsSha256":self.semantic,"entries":[row]}
    def query(self,*,legal=None,vector=None,scope=None,confidence=900):
        instance=ExperienceEdition(self.asset,self.symbols,self.semantic)
        return instance.retrieve(self.vec if vector is None else vector,self.symbols if legal is None else legal,
                                 scope=scope or self.scope,max_distance=25,min_confidence=confidence)
    def test_neighbor_returns_measured_tool(self):
        self.assertEqual(self.query(vector=[8]*len(self.vec))["payload"],{"tool":"I"})
    def test_absent_or_uncompared_tool_abstains(self):
        self.assertEqual(self.query(legal=["B"])["reason"],"tool-not-legal")
        self.assertEqual(self.query(legal=["I"])["reason"],"comparison-tool-not-legal")
    def test_uncertain_or_different_stage_abstains(self):
        self.assertEqual(self.query(confidence=975)["reason"],"low-confidence")
        self.assertEqual(self.query(scope="reassessment")["reason"],"no-matching-experience")
    def test_incomparable_missingness_abstains(self):
        self.assertEqual(self.query(vector=[None]*len(self.vec))["reason"],"no-matching-experience")
    def test_tied_conflicting_neighbors_abstain(self):
        row=deepcopy(self.asset["entries"][0]);row["payload"]={"tool":"B"}
        row["id"]=entry_id(row["vector"],row["payload"],self.scope,self.symbols)
        self.asset["entries"].append(row)
        self.assertEqual(self.query()["reason"],"ambiguous-nearest")
    def test_semantics_and_independent_rule_budget(self):
        with self.assertRaises(ValueError):ExperienceEdition(self.asset,self.symbols,"e"*64)
        row=self.asset["entries"][0];row["payload"]={"pathLimit":10}
        row["id"]=entry_id(row["vector"],row["payload"],self.scope,self.symbols)
        with self.assertRaises(ValueError):ExperienceEdition(self.asset,self.symbols,self.semantic,max_path_limit=4)
        edition=ExperienceEdition(self.asset,self.symbols,self.semantic,max_path_limit=10)
        self.assertEqual(len(edition.entries),1)
