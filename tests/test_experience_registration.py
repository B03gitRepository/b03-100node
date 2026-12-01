"""检验通过既有组件配置接入经验版时资产、动作语义和关闭行为均可核验。"""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from component_config import load_components
from knowledge.experience_binding import BINDING,rule_semantics
from knowledge.experience import FEATURE_VERSION,COLUMNS
from knowledge.experience_edition import SCHEMA,canonical

class ExperienceRegistration(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.base=ROOT/"config/components.json"
        default=json.loads(self.base.read_text())
        self.semantics=rule_semantics(ROOT,default["catalog"],default["rules"])
        self.asset={"schema":SCHEMA,"featureVersion":FEATURE_VERSION,"catalogVersion":"b03.tools.v1","toolSemanticsSha256":self.semantics,
                    "sourceManifestSha256":"a"*64,"entries":[]}
        raw=canonical(self.asset)
        (self.root/"edition.json").write_bytes(raw)
        self.config={"extends":str(self.base),"knowledge":{"provenance":{"assets":{"experience":"edition.json"}},
                    "experienceBinding":{"schema":BINDING,"asset":"experience","sha256":hashlib.sha256(raw).hexdigest(),
                                         "maxDistancePermille":0,"minConfidencePermille":1000}}}

    def load(self):
        f=self.root/"components.json"
        f.write_text(json.dumps(self.config))
        return load_components(f)

    def test_default_has_no_experience(self):
        self.assertIsNone(load_components(self.base).experience)

    def test_registered_relative_asset_is_loaded_once(self):
        components=self.load()
        (self.root/"edition.json").write_text("changed")
        answer=components.experience.query({"vector":[None]*len(COLUMNS)},["B","I"],"first-eligible-tool")
        self.assertEqual(answer["reason"],"no-matching-experience")
        with self.assertRaises(ValueError):
            self.load()

    def test_changed_rules_require_matching_semantics(self):
        self.config["rules"]={"version":"test-changed"}
        with self.assertRaises(ValueError):
            self.load()

    def test_undeclared_asset_and_bad_threshold_are_rejected(self):
        b=self.config["knowledge"]["experienceBinding"]
        b["asset"]="unregistered"
        with self.assertRaises(ValueError):self.load()
        b["asset"]="experience";b["maxDistancePermille"]=-1
        with self.assertRaises(ValueError):self.load()
