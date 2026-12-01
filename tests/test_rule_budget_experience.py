"""覆盖规则预算的来源、解析、工单状态回退与对真实补丁的反事实核验。"""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/"src")]
from knowledge.experience import FEATURE_VERSION
from knowledge.experience_edition import SCHEMA
from knowledge.rule_experience import (BudgetEdition,CONSUMER,MATCHING,MODULES,VALUES,check_consumption,
                                      combined_context,parameter_id,projection)
from experience_budget_rule import ExperienceBudgetRouter


class RuleBudgetTests(unittest.TestCase):
    def setUp(self):
        self.vector=[100]*8
        self.providers={name:"b"*64 for name in MODULES}
        self.payload={"targetTool":"X","parameters":{"perTierSearchBudget":"reserve-within-priority"}}
        entry={"id":parameter_id(self.vector,self.vector,self.payload),"lower":self.vector,"upper":self.vector,
               "scope":"first-eligible-tool","payload":self.payload,"support":2,"agreementPermille":1000,
               "comparedValues":list(VALUES)}
        self.asset={"schema":SCHEMA,"featureVersion":FEATURE_VERSION,"matching":MATCHING,"sourceManifestSha256":"a"*64,
                    "toolSemanticsSha256":"c"*64,"catalogVersion":"test.v1","providerSha256":self.providers,"entries":[entry]}
        self.reg={"entrypoint":"experience_budget_rule:build_rules","contractVersion":"b03.rules.patch.v2",
                  "options":{"acceptKnowledge":True,"customTools":{"X":{}},"experienceContract":CONSUMER}}
        self.msg=json.loads((ROOT/"collab/rules/case.json").read_bytes())["solve"]

    def edition(self,asset=None):
        return BudgetEdition(self.asset if asset is None else asset,["X"],"c"*64,"test.v1",self.providers)

    def hit(self):
        return self.edition().retrieve(self.vector,["X"],scope="first-eligible-tool",max_distance=0,min_confidence=1000)

    def test_bound_asset_requires_json_object_in_live_and_receipt_paths(self):
        from hashlib import sha256
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import patch
        from knowledge.experience_binding import BINDING, ExperiencePort
        raw = b"[]"
        binding = {"schema": BINDING, "asset": "toy", "sha256": sha256(raw).hexdigest(),
                   "maxDistancePermille": 0, "minConfidencePermille": 1000}
        with TemporaryDirectory() as directory:
            asset = Path(directory) / "toy.json"
            asset.write_bytes(raw)
            components = SimpleNamespace(knowledge={"experienceBinding": binding, "provenance": {"assets": {"toy": str(asset)}}},
                                         catalog={"version": "test.v1"}, symbols=["X"], rules=self.reg)
            with patch("knowledge.experience_binding.rule_semantics", return_value="c" * 64):
                with self.assertRaisesRegex(ValueError, "结构化对象"):
                    ExperiencePort(components)
        with self.assertRaisesRegex(ValueError, "结构化对象"):
            ExperiencePort.from_receipt(binding, raw, ["X"], "c" * 64, "test.v1")

    def test_invalid_source_support_or_parameter_rejected(self):
        for key,val in (("support",1),("agreementPermille",999),("payload",{"targetTool":"X","parameters":{"maxHops":500}})):
            aset=deepcopy(self.asset);aset["entries"][0][key]=val
            with self.assertRaises(ValueError):self.edition(aset)
        aset=deepcopy(self.asset);aset["providerSha256"][MODULES[0]]="d"*64
        with self.assertRaises(ValueError):self.edition(aset)

    def test_scope_missing_observation_and_withdrawn_authority(self):
        for vec,tools,scope in ((self.vector,["B"],"first-eligible-tool"),([None]*8,["X"],"first-eligible-tool"),
                                (self.vector,["X"],"reassessment"),([101]*8,["X"],"first-eligible-tool")):
            self.assertIsNone(self.edition().retrieve(vec,tools,scope=scope,max_distance=0,min_confidence=1000)["id"])
        self.assertIsNone(projection(self.hit(),self.reg,"B"))
        self.assertIsNone(projection(self.hit(),dict(self.reg,options={}),"X"))

    def test_projection_budget_executes_and_tampering_is_rejected(self):
        item=projection(self.hit(),self.reg,"X")
        self.msg["knowledgeContext"]=combined_context(self.msg.get("knowledgeContext"),item)
        row={"selected":"X","row":item}
        out=ExperienceBudgetRouter().solve_action(self.msg)
        self.assertEqual(check_consumption(row,self.reg,{"input":self.msg,"output":out},replay=True),
                         {"effective":"reserve-within-priority","used":[item["id"]]})
        for field,val in (("budgetMode","shared"),("ruleExperienceUsed",[]),("expanded",999)):
            bad=deepcopy(out);bad["audit"][field]=val
            with self.assertRaises(ValueError):
                check_consumption(row,self.reg,{"input":self.msg,"output":bad},replay=True)
        bad=deepcopy(out);bad["patch"]={"madeup":None}
        with self.assertRaises(ValueError):
            check_consumption(row,self.reg,{"input":self.msg,"output":bad},replay=True)
        with self.assertRaises(ValueError):combined_context([item],item)

    def test_reference_audit_and_explicit_budget_are_both_reproducible(self):
        from collab_patch_rule import Router, build_rules
        original = json.loads((ROOT / "collab/rules/case.json").read_bytes())
        legacy = build_rules(config=original["registration"]).solve_action(deepcopy(original["solve"]))
        self.assertEqual(legacy, original["output"])
        specified = Router("shared").solve_action(deepcopy(original["solve"]))
        self.assertEqual(specified["patch"], legacy["patch"])
        self.assertEqual(specified["audit"]["budgetMode"], "shared")
        self.assertEqual(specified["audit"]["cappedServices"], 0)

    def test_empty_bound_context_preserves_default(self):
        self.msg.pop("knowledgeContext",None)
        out=ExperienceBudgetRouter().solve_action(self.msg)
        self.assertEqual(check_consumption({"selected":"X","row":None},self.reg,{"input":self.msg,"output":out},replay=True),
                         {"effective":"shared","used":[]})
