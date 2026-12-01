"""经验使用真实规则来源，兼容原内置资产与离线封存回执。"""
from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
from component_config import load_components
from knowledge.experience import FEATURE_VERSION
from knowledge.experience_binding import BINDING, rule_semantics
from knowledge.experience_edition import SCHEMA, canonical
from knowledge.experience_replay import archived_port
from knowledge.experience_rule_source import BINDING_V2, archived_rule_source, live_rule_source
from provenance import capture_provenance
from test_provenance import wheel


class RuleSourceBindingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        sys.path.insert(0,str(self.folder))
        self.addCleanup(sys.path.remove,str(self.folder))
        self.entry = self.folder/"b03_kb_test_rule.py"
        self.helper = self.folder/"b03_kb_test_helper.py"
        self.entry.write_text("def build(*, config):\n    return config\n")
        self.helper.write_text("version = 'one'\n")
        asset = self.folder/"rule-costs.txt"
        asset.write_text("1\n")
        self.manifest=self.folder/"components.json"
        self.cfg={"extends":str(ROOT/"config/components.json"),"rules":{
            "id":"test.source-bound","version":"1","entrypoint":self.entry.stem+":build","contractVersion":"b03.rules.patch.v2",
            "provenance":{"localModules":[self.entry.stem,self.helper.stem],"assets":{"cost":"rule-costs.txt"}}}}
        self.save()

    def save(self):
        self.manifest.write_text(json.dumps(self.cfg))

    def register(self, version=BINDING_V2):
        component = load_components(self.manifest)
        function = live_rule_source if version==BINDING_V2 else rule_semantics
        pin=function(ROOT,component.catalog,component.rules)
        edition={"schema":SCHEMA,"featureVersion":FEATURE_VERSION,"catalogVersion":component.catalog["version"],
                 "toolSemanticsSha256":pin,"sourceManifestSha256":"d"*64,"entries":[]}
        raw=canonical(edition)
        (self.folder/"empty.json").write_bytes(raw)
        self.cfg["knowledge"]={"provenance":{"assets":{"experience":"empty.json"}},"experienceBinding":{
            "schema":version,"asset":"experience","sha256":hashlib.sha256(raw).hexdigest(),
            "maxDistancePermille":0,"minConfidencePermille":1000}}
        self.save()
        return pin

    def test_source_and_declared_resources_each_invalidate_the_old_edition(self):
        pin=self.register()
        self.assertEqual(load_components(self.manifest).experience.semantics,pin)
        for member in (self.entry,self.helper,self.folder/"rule-costs.txt"):
            with self.subTest(member=member.name):
                original=member.read_bytes()
                member.write_bytes(original+b"\n")
                with self.assertRaises(ValueError):
                    load_components(self.manifest)
                member.write_bytes(original)
                self.assertEqual(load_components(self.manifest).experience.semantics,pin)

    def test_registry_can_move_without_changing_rule_edition(self):
        pin=self.register()
        target=self.folder/"moved"
        target.mkdir()
        for name in ("components.json","empty.json"):
            shutil.copyfile(self.folder/name,target/name)
        shutil.copyfile(self.folder/"rule-costs.txt",target/"renamed-costs.txt")
        value=deepcopy(self.cfg);value["rules"]["provenance"]["assets"]["cost"]="renamed-costs.txt"
        (target/"components.json").write_text(json.dumps(value))
        self.assertEqual(load_components(target/"components.json").experience.semantics,pin)

    def test_live_legacy_and_archived_legacy_use_separate_contracts(self):
        pin=self.register(BINDING)
        with self.assertRaisesRegex(ValueError,"v2"):
            load_components(self.manifest)
        self.cfg["knowledge"]["experienceBinding"]["enabled"]=False
        self.save()
        self.assertFalse(load_components(self.manifest).experience.enabled)
        self.assertIsNotNone(load_components(ROOT/"config/experience-r2-on.json").experience)
        self.assertEqual(len(pin),64)

    def test_normal_run_archive_reconstructs_rule_source_without_live_modules(self):
        pin=self.register()
        comp=load_components(self.manifest).activate("I")
        p=capture_provenance(ROOT,comp,policy="I",runtime=[])
        conditions={"components":comp.identity,"provenance":p,"implementationSha256":p["checkoutFiles"]}
        self.entry.unlink();self.helper.unlink();(self.folder/"rule-costs.txt").unlink()
        self.assertEqual(archived_port(conditions).semantics,pin)
        self.assertEqual(archived_rule_source(comp.identity,p),pin)

    def test_uncertified_workorder_catalog_is_rejected_before_sampling(self):
        self.cfg["rules"].pop("contractVersion")
        self.save(); self.register()
        comp=load_components(self.manifest)
        self.assertIsNotNone(comp.activate("knowledge").experience)
        with self.assertRaisesRegex(ValueError,"可独立核验的 v2 工具目录"):
            comp.activate("model")

    def test_advisory_lookup_and_later_policy_activation_have_separate_dependencies(self):
        from tech_knowledge import query
        pin = self.register()
        original = self.helper.read_bytes()
        self.helper.unlink()
        isolated = load_components(self.manifest, policy="knowledge")
        self.assertIsNone(isolated.experience)
        items = query(isolated, topic="QoS")
        self.assertTrue(any(item["id"] == "K044" and item["version"] and item["sources"] for item in items))
        actual = subprocess.check_output(
            [sys.executable, "-B", str(ROOT / "run.py"), "knowledge", "--components", str(self.manifest), "--topic", "QoS"],
            cwd=self.folder, text=True)
        self.assertEqual(json.loads(actual), items)
        with self.assertRaises((ValueError, FileNotFoundError)):
            isolated.activate("model")
        self.helper.write_bytes(original)
        self.assertEqual(isolated.activate("model").experience.semantics, pin)

    def test_changed_provider_between_load_and_run_is_detected(self):
        self.register()
        comp=load_components(self.manifest).activate("I")
        self.helper.write_text("version = 'two'\n")
        with self.assertRaisesRegex(ValueError,"经验加载后"):
            capture_provenance(ROOT,comp,policy="I",runtime=[])

    def test_rule_wheel_uses_only_its_own_transitive_dependencies(self):
        for name,deps in (("b03-kb-leaf",()),("b03-kb-root",("b03-kb-leaf==1.0",))):
            archive=wheel(self.folder,name,{name.replace("-","_")+".py":"flag = 1\n"},requires=deps)
            with ZipFile(archive) as bundle:
                bundle.extractall(self.folder)  # 本测试刚生成的标准 wheel。
        importlib.invalidate_caches()
        self.cfg["rules"]["provenance"]["distributions"]=["b03-kb-root"]
        self.save();pin=self.register()
        comp=load_components(self.manifest).activate("I")
        p=capture_provenance(ROOT,comp,policy="I",runtime=[])
        self.assertEqual(set(p["ruleDistributionClosure"]),{"b03-kb-root","b03-kb-leaf"})
        p["distributions"]["unrelated-model-only"]={"name":"model","version":"1","files":{}}
        self.assertEqual(archived_rule_source(comp.identity,p),pin)
        old=deepcopy(p);old.pop("ruleDistributionClosure")
        with self.assertRaisesRegex(ValueError,"发行包清单"):
            archived_rule_source(comp.identity,old)
        (self.folder/"b03_kb_leaf.py").write_text("flag = 2\n")
        with self.assertRaises(ValueError):
            load_components(self.manifest)
