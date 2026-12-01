"""快表与已封存模型输入格式之间的逐字节契约。"""
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from frozen_policy import canonical, detached_json, fast_indexed_table, indexed_table


class TableEquality(unittest.TestCase):
    def test_json_identity_and_modal_ties(self):
        rows = [[i, v, 2-i%4] for i, v in enumerate([
            None, False, 0, -0.0, 0.0, 1, 1.0, True, "1", "中", [], [1], {"b": 2, "a": 1},
            None, False, 0, -0.0, 0.0, 1, 1.0, True, "1", "中", [], [1], {"a": 1, "b": 2}])]
        cols = ["id","mixed","ties"]
        for sample in ([], rows, list(reversed(rows)), rows[:1], rows[1::2]):
            self.assertEqual(canonical(indexed_table(cols,sample)), canonical(fast_indexed_table(cols,sample)))

    def test_nonfinite_rejected(self):
        for v in (float("nan"), float("inf"), -float("inf"), {"value": float("inf")}):
            with self.assertRaises(ValueError):
                fast_indexed_table(["id", "v"], [[1, v]])

    def test_adapter_cannot_mutate_retained_json_evidence(self):
        source = {"legal": ["B", "I"], "services": [{"priority": 3, "limits": [0.0, -0.0]}]}
        copied = detached_json(source)
        self.assertEqual(canonical(copied), canonical(source))
        copied["legal"].pop()
        copied["services"][0]["limits"][0] = 9
        self.assertEqual(source["legal"], ["B", "I"])
        self.assertEqual(canonical(source["services"][0]["limits"]), "[0.0,-0.0]")
