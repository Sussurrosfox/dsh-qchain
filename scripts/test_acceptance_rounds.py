#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""独立教学验收（T4）轮次上限的回归用例。

背景：delivery_nodes 原先把 ``rounds > 3`` 写死。一轮内容返修必然走
repair → T2 语义审读 → T4 复审，切片级联返修时 3 轮不够用：真跑时 sec0 单独
修了 5 次，等它 PASS，sec2/sec4 的额度已被烧光，流水线在「验收结论持续
REVISE」处熔断——产物本身没有任何违规，纯粹被轮次上限按死。

本用例锁定新的解析口径（workflow/repair_budget.resolve_acceptance_round_limit）：
优先级 ops_override > frozen execution_config > state > config.yaml > 默认 3，
且非法值（0/负数/bool/杂串）一律不得生效。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from workflow import repair_budget  # noqa: E402


class AcceptanceRoundLimitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qchain-accept-")
        os.makedirs(os.path.join(self.tmp, ".pd"), exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _state(self, **kw):
        base = {"self_dir": self.tmp}
        base.update(kw)
        return base

    def _write_config(self, text):
        with open(os.path.join(self.tmp, "config.yaml"), "w", encoding="utf-8") as f:
            f.write(text)

    def _write_ops(self, data):
        with open(os.path.join(self.tmp, ".pd", "repair-ops-override.json"),
                  "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def test_t01_default_is_three(self):
        limit, source = repair_budget.resolve_acceptance_round_limit(self._state())
        self.assertEqual(limit, 3)
        self.assertEqual(source, "default")

    def test_t02_frozen_wins_over_config(self):
        self._write_config("acceptance_max_rounds: 4\n")
        limit, source = repair_budget.resolve_acceptance_round_limit(
            self._state(execution_config={"acceptance_max_rounds": 6}),
            repair_budget.load_repair_overrides(self.tmp),
        )
        self.assertEqual((limit, source), (6, "frozen"))

    def test_t03_config_channel(self):
        self._write_config("acceptance_max_rounds: 5\n")
        limit, source = repair_budget.resolve_acceptance_round_limit(
            self._state(), repair_budget.load_repair_overrides(self.tmp))
        self.assertEqual((limit, source), (5, "config"))

    def test_t04_state_over_config(self):
        self._write_config("acceptance_max_rounds: 5\n")
        limit, source = repair_budget.resolve_acceptance_round_limit(
            self._state(acceptance_max_rounds="9"),
            repair_budget.load_repair_overrides(self.tmp),
        )
        self.assertEqual((limit, source), (9, "state"))

    def test_t05_ops_override_wins_over_frozen(self):
        self._write_ops({"acceptance_round_limit": 8, "approved_by": "用户",
                         "reason": "切片级联返修"})
        limit, source = repair_budget.resolve_acceptance_round_limit(
            self._state(execution_config={"acceptance_max_rounds": 6}))
        self.assertEqual((limit, source), (8, "ops_override"))

    def test_t06_invalid_values_ignored(self):
        self._write_ops({"acceptance_round_limit": 0})
        for bad in (0, -2, True, "abc", None):
            limit, source = repair_budget.resolve_acceptance_round_limit(
                self._state(acceptance_max_rounds=bad))
            self.assertEqual((limit, source), (3, "default"), msg=repr(bad))

    def test_t07_broken_ops_file_falls_back(self):
        path = os.path.join(self.tmp, ".pd", "repair-ops-override.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json")
        limit, source = repair_budget.resolve_acceptance_round_limit(self._state())
        self.assertEqual((limit, source), (3, "default"))

    def test_t08_delivery_node_uses_resolver(self):
        """节点源码不得再出现写死的 `rounds > 3`（否则解析通道形同虚设）。"""
        with open(os.path.join(ROOT, "workflow", "nodes", "delivery_nodes.py"),
                  encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("rounds > 3", src)
        self.assertIn("resolve_acceptance_round_limit", src)
        self.assertIn("round_limit_source", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
