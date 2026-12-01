"""工单采集、证据隔离、区间蒸馏、版本冻结及可携带性回归。用例均为构造的网络状态。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import sys
import tempfile
import unittest
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"src"),str(ROOT)]
from component_config import load_components
from experience_selector import Selector
from knowledge import experience_flow as flow
from knowledge.experience import FEATURE_VERSION
from knowledge.experience_edition import canonical
from knowledge.experience_range import evidence_id, ObservedRangeEdition
from knowledge.fact_distill import build_edition, comparison, first_candidate, FIRST
from knowledge.fact_intake import confirmed_effect
from knowledge.fact_store import commit_facts, digest, load_facts, read
from knowledge.frozen_export import Deployment, check_kit, export, freeze

PROFILE=ROOT/"config/experience-selector-v1.json"


def fact(dep, seed, action):
    vector=[seed,0,10,42,99,100,seed,0]
    ident="s"+str(seed)
    order={"work":"sample-"+action,"snapshot":ident,"prefix":digest([]),"timeNs":0,"scope":FIRST,"authority":"allow",
           "granted":["svc"],"legal":["B","I"],"action":action,"ruleSignature":dep.semantics,"limits":"equal",
           "target":action,"confirmedNs":1,"executed":True,"endNs":5,"budget":None,
           "features":{"featureVersion":FEATURE_VERSION,"vector":vector,"evidence":{"snapshotNs":0}},
           "slices":[[0,5,["svc"] if action=="B" else []]]}
    return {"split":"train","comparison":"tool","family":"demo","sourceScope":"synthetic-"+str(seed),
            "seed":seed,"block":"same","conditions":{"seed":seed},"U_ns":9 if action=="B" else 1,"noiseNs":1,
            "audit":{"source":"release","archiveSha256":digest([seed,action]),"W":100}, "continuation":"B","facts":[order],
            "contract":{"catalog":dep.catalog,"coreSha256":dep.core}}


class FactContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.deployment=Deployment(PROFILE,"tool")

    def setUp(self):
        self.pairs=[fact(self.deployment,s,a) for s in (1,2) for a in ("B","I")]

    def build(self, samples=None):
        rows=self.pairs if samples is None else samples
        return build_edition(((digest(x),x) for x in rows),"tool",self.deployment)

    def test_history_weight_never_enters_asset_label_rank_or_choice(self):
        changed=deepcopy(self.pairs)
        for obj in changed:
            obj["audit"].update(W=7,archiveSha256=digest(obj["audit"]))
        left,right=self.build()[0],self.build(list(reversed(changed)))[0]
        self.assertEqual(canonical(left),canonical(right))
        feature=self.pairs[0]["facts"][0]["features"]["vector"]
        def select(asset):
            ed=ObservedRangeEdition(asset,["B","I"],self.deployment.semantics,self.deployment.catalog["version"])
            advice=ed.retrieve(feature,["I","B"],scope=FIRST,max_distance=0,min_confidence=1000)
            observation={"legalActions":["B","I"],"services":{"svc":{"priority":3}},"experienceContext":advice}
            return observation,Selector({"fallbackSymbols":["B"]},["B","I"]).choose(observation)
        self.assertEqual(select(left),select(right))
        self.assertEqual(select(left)[1][0],"I")
        self.assertEqual(select(left)[0]["services"]["svc"]["priority"],3)

    def test_development_prefix_missing_action_or_wrong_provider_cannot_promote(self):
        for field,change in (("split","review"),("prefix","other"),("executed",False),("ruleSignature","other")):
            cases=deepcopy(self.pairs)
            if field=="split":cases[-1][field]=change
            else:cases[-1]["facts"][0][field]=change
            with self.subTest(field=field):
                self.assertEqual(self.build(cases)[0]["entries"],[])

    def test_common_window_and_noise_require_actual_device_difference(self):
        a,b=self.pairs[:2]
        def compare(): return comparison((a,a["facts"][0]),(b,b["facts"][0]),"tool",1)["reason"]
        self.assertEqual(compare(),"supported")
        b["U_ns"]=a["U_ns"];self.assertEqual(compare(),"within-noise");b["U_ns"]=1
        f=b["facts"][0];f["slices"]=[[0,5,["svc"]]]
        self.assertEqual(compare(),"no-attributed-device-difference")
        f["endNs"]=1;self.assertEqual(compare(),"empty-common-window")
        f["confirmedNs"]=None;self.assertEqual(compare(),"missing-device-confirmation")

    def test_no_write_needs_signed_previous_generation(self):
        state={"now_ns":4,"confirmed":{"svc":{"epoch":2,"confirmed_at_ns":2,"decision":{"accepted":True}}}}
        proof={"configuration_matches":True,"matched":["svc"]}
        rs={("svc","node",2)}
        self.assertTrue(confirmed_effect(set(),set(),rs,["svc"],state,proof))
        for actual in (set(),{("svc","node",1)}):
            self.assertFalse(confirmed_effect(set(),set(),actual,["svc"],state,proof))
        self.assertFalse(confirmed_effect(set(),set(),rs,["svc"],state,None))

    def test_dissent_beyond_first_page_and_changed_order(self):
        asset=self.build()[0]; original=asset["entries"][0]; rows=[]
        for x in range(3,20):
            row=deepcopy(original);row["lower"][0]=0;row["upper"][0]=x
            row["id"]=evidence_id(row["lower"],row["upper"],row["payload"],FIRST,["B","I"])
            rows.append(row)
        last=deepcopy(original);last["payload"]={"tool":"B"}
        last["id"]=evidence_id(last["lower"],last["upper"],last["payload"],FIRST,["B","I"])
        fv=self.pairs[0]["facts"][0]["features"]["vector"]
        for order in ([*rows,last],[last,*reversed(rows)]):
            asset["entries"]=order
            ed=ObservedRangeEdition(asset,["B","I"],self.deployment.semantics,self.deployment.catalog["version"])
            answer=ed.retrieve(fv,["B","I"],scope=FIRST,max_distance=0,min_confidence=1000,legal_before_conflicts=True)
            self.assertEqual(answer["reason"],"conflicting-observed-support")

    def test_duplicate_recovery_independent_store_and_pinned_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp); first=base/"first"; second=base/"second"
            with ThreadPoolExecutor(max_workers=3) as pool:
                keys=list(pool.map(lambda x:commit_facts(first,x),[self.pairs[0]]*6))
            self.assertEqual(len(set(keys)),1)
            # 模拟对象已提交而索引发布中断。
            (first/"train/index.json").unlink()
            for store in (first,second):
                for f in self.pairs:commit_facts(store,f)
            pins=[]
            for store in (first,second):
                asset,links=build_edition(load_facts(store),"tool",self.deployment)
                pins.append(freeze(store,asset,links))
            self.assertEqual(*pins)
            kit=base/"kit";export(first,pins[0],PROFILE,kit)
            cap=load_components(kit/"on.json").experience
            asset["entries"]=[];new=freeze(first,asset,links)
            self.assertNotEqual(new,pins[0]);self.assertEqual(cap.raw_sha256,pins[0])
            first.rename(base/"disconnected")
            self.assertEqual(check_kit(kit,pins[0])["editionSha256"],pins[0])
            for candidate in ("assets/experience.json","off.json"):
                member=kit/candidate;original=member.read_bytes();member.unlink()
                with self.assertRaises((ValueError,OSError)):check_kit(kit,pins[0])
                member.write_bytes(b"{}")
                with self.assertRaises(ValueError):check_kit(kit,pins[0])
                member.write_bytes(original)

    def test_observed_hits_cannot_be_invented_by_rc(self):
        asset,links=self.build()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);pin=freeze(root,asset,links);kit=root/"kit";export(root,pin,PROFILE,kit)
            port=load_components(kit/"on.json").experience
            feats=self.pairs[0]["facts"][0]["features"]
            msg={"schema":flow.OBSERVATION,"work":"job","snapshotId":"s","timeNs":0,"assetSha256":pin,
                 "features":feats,"wallNs":1,"arrivedCandidates":[]}
            with self.assertRaises(ValueError):flow.query(port,msg,"job","s",0,["I","B"],FIRST)
            msg["arrivedCandidates"]=flow.arrived_candidates(port,feats["vector"])
            self.assertEqual(flow.query(port,msg,"job","s",0,["I","B"],FIRST)["result"]["id"],asset["entries"][0]["id"])
            self.assertIsNone(flow.query(port,msg,"job","s",0,["I"],FIRST)["result"]["id"])
