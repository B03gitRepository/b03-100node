"""官方经验版只用原始授权、合法动作和实际未加权损失，覆盖缺证、冲突和工单归属。"""
import hashlib
import json
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from test_official_route_skills import data, fixture
from official_experience import SCHEMA, FrozenAdvice, advice_catalog, archive_edition, attribution, freeze, semantics, state_key
from official_journal import digest, encode
from official_roles import OfficialRoles, diagnose
from strong_tools import enumerate_actions


def sample():
    snap=fixture({"slow":12,"alternative":12},{"slow":55,"alternative":1},"slow")
    diag=diagnose(data(snap))
    diag["technicalKnowledge"]={"editionSha256":"1"*64,"byService":{"TSV1":{"status":"observed_path_quality_excess"}},
                               "querySha256":"e"*64, "references":{}}
    tools=enumerate_actions(snap,diag["authority"],diag["config"])
    return snap,diag,tools


def pair(key, group, won, tools="a"*64):
    return {"state":key, "tools":tools, "group":group, "windowUs":30_000_000,
            "lossUs":{"B":5 if won=="B" else 10,"C":5 if won=="C" else 10}}


def index(rows):
    value=freeze(rows)
    return FrozenAdvice(value,hashlib.sha256(encode(value).encode()).hexdigest())


class ExperienceTest(unittest.TestCase):
    def test_reference_has_two_alternatives_and_independent_sources(self):
        s,d,cat=sample(); key,status=state_key(s,d,cat)
        self.assertEqual("complete",status)
        rows=[pair(key,"train-01","B"),pair(key,"train-02","B")]
        frozen=index(rows+rows)
        query=frozen.query(s,d,cat,"a"*64)
        self.assertEqual((query["status"],query["recommended"],query["matchedGroups"]),("matched","B",2))
        self.assertEqual(query,index(list(reversed(rows))).query(s,d,cat,"a"*64))
        self.assertEqual(index(rows[:1]).query(s,d,cat,"a"*64)["status"],"one_source_only")

    def test_conflict_tie_or_changed_rule_abstains(self):
        s,d,cat=sample();key=state_key(s,d,cat)[0]
        rows=[pair(key,"train-01","B"),pair(key,"train-02","C")]
        x=index(rows).query(s,d,cat,"a"*64)
        self.assertEqual((x["recommended"],x["status"]),(None,"conflicting_or_tied"))
        self.assertEqual(x,index(rows[::-1]).query(s,d,cat,"a"*64))
        tied=pair(key,"train-02","tie")
        self.assertIsNone(index([rows[0],tied]).query(s,d,cat,"a"*64)["recommended"])
        self.assertIsNone(index(rows).query(s,d,cat,"b"*64)["recommended"])
        changed=deepcopy(cat);changed[1]["budget"]="different"
        self.assertNotEqual(key,state_key(s,d,changed)[0])

    def test_all_safety_prerequisites_must_match(self):
        s,d,cat=sample(); key=state_key(s,d,cat)[0]
        for c in ("missing_observation","stale_observation","path_unconfirmed"):
            dd=deepcopy(d);dd["technicalKnowledge"]["byService"]["TSV1"]["status"]=c
            self.assertEqual(state_key(s,dd,cat),(None,"missing_or_stale"))
        dd=deepcopy(d);dd["authority"]["executableServiceIds"]=[]
        self.assertEqual(state_key(s,dd,cat),(None,"no_write_authority"))
        dd=deepcopy(d);dd["authority"]["protectedServiceIds"]=["TSV1"]
        self.assertEqual(state_key(s,dd,cat),(None,"invalid_scope"))
        for field,multiplier in (("bandwidthBps",2),("delayMs",2)):
            s2=deepcopy(s);s2["requests"]["TSV1"]["requirement"][field]*=multiplier
            self.assertNotEqual(key,state_key(s2,d,cat)[0])

    def test_weight_changes_do_not_touch_query_or_model_output(self):
        s,d,cat=sample();key=state_key(s,d,cat)[0]
        rows=[pair(key,"train-01","B"),pair(key,"train-02","B")]
        rr=index(rows);expected=rr.query(s,d,cat,"a"*64)
        s2=deepcopy(s);s2["requests"]["TSV1"]["evaluationWeight"]=100000000
        s2["links"]["slow"]["params"]["weightedLoss"]=999
        dd=deepcopy(d);dd["evidence"]["weightedUnmetServiceNs"]=40000
        self.assertEqual(expected,rr.query(s2,dd,cat,"a"*64))
        for field in ("meanWeightedUnmetServiceNs","winnerByWeightedLoss","id"):
            bad=dict(rows[0],**{field:7})
            with self.assertRaises(ValueError):freeze([bad])

    def test_one_arm_and_unknown_tool_are_not_selected(self):
        s,d,cat=sample();key=state_key(s,d,cat)[0]
        bad=pair(key,"train-01","B");bad["lossUs"]={"B":0}
        with self.assertRaises(ValueError):freeze([bad])
        bad["lossUs"]={"C":1,"X":0}
        other=dict(bad,group="train-02")
        result=index([bad,other]).query(s,d,cat,"a"*64)
        self.assertIsNone(result["recommended"])
        self.assertEqual(result["status"],"catalog_changed")

    def test_artifact_hash_and_only_u_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            f=Path(tmp)/"edition.json";f.write_text(encode(freeze([])),encoding="utf8")
            sha=hashlib.sha256(f.read_bytes()).hexdigest()
            loaded,raw=FrozenAdvice.load(f,sha)
            self.assertEqual(loaded.sha,sha)
            f.write_text(encode(dict(freeze([]),score=1)),encoding="utf8")
            with self.assertRaises(ValueError):FrozenAdvice.load(f,sha)
            with self.assertRaises(ValueError):FrozenAdvice.load(f,hashlib.sha256(f.read_bytes()).hexdigest())
        with self.assertRaises(ValueError):semantics({},False,"off")

    def test_archive_restart_reuses_original_bytes_and_prevents_conflicts(self):
        from concurrent.futures import ThreadPoolExecutor
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "official-experience.json"
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda _: archive_edition(path, b"first"), range(8)))
            with self.assertRaises(ValueError):
                archive_edition(path, b"other")
            self.assertEqual(path.read_bytes(), b"first")
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_role_keeps_recommendation_and_model_action_distinct(self):
        s,d,_=sample();cat=advice_catalog(s,d,"model")
        self.assertEqual({a["id"] for a in cat},{"A","B","C"})
        key=state_key(s,d,cat)[0]
        rr=index([pair(key,"train-01","B"),pair(key,"train-02","B")])
        class Gateway:
            def select(self,*args):
                return "C",{"method":"fixture_frozen_choice","modelCalled":True,"selected":"C"}
        packet={"kind":"control_request","snapshot_id":s["stateVersion"],"payload":{"snapshot":s,"diagnosis":d}}
        plain=OfficialRoles("model",Gateway()).handle(packet)
        assisted=OfficialRoles("model",Gateway(),experience=rr,experience_tools="a"*64).handle(packet)
        self.assertEqual(plain["target"],assisted["target"])
        self.assertEqual(assisted["experienceAdvice"]["recommended"],"B")
        self.assertEqual(assisted["experienceAdvice"]["decision"]["actualModelChoice"],"C")
        self.assertNotIn("experienceAdvice",plain)
        self.assertTrue(assisted["experienceAdvice"]["queryWallNs"]>0)
        fallback=attribution({"selection":{"method":"fallback_after_gateway_error","selected":"I","modelCalled":False}})
        self.assertIsNone(fallback["actualModelChoice"])
