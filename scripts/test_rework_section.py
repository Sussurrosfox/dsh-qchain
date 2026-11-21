#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""RL：按切片局部重做通道的用例。

事故背景（2026-11-20 交付后勘误）：sec4 节序号 IV 与 sec3 重号，只需改一个字，
但交付后改内容会让该节的语义审读、教学验收、溯源血缘全部失效（设计如此），
当时只能走 retry_gate 把图从 T4_DELIVERED 拨回 T3，整链五节重跑门禁与验收。
本工具把「只重做某一节」收敛为一次原子动作：搬走该节失效证据 + 可选重开图。
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
for p in (PLUGIN, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import rework_section as rw  # noqa: E402


def write(path, text="x"):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class ReworkSectionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="qcrework")
        self.addCleanup(lambda: shutil.rmtree(self.dir, True))
        write(os.path.join(self.dir, "sec3.tex"), "\\section*{IV 甲乙}\n")
        write(os.path.join(self.dir, "sec4.tex"), "\\section*{IV 丙丁}\n")
        write(os.path.join(self.dir, ".pd", "semantic", "sec4.json"),
              json.dumps({"status": "pass"}))
        write(os.path.join(self.dir, ".pd", "semantic", "sec3.json"),
              json.dumps({"status": "pass"}))
        write(os.path.join(self.dir, ".pd", "semantic", "sec4-round2.json"),
              json.dumps({"status": "pass"}))
        write(os.path.join(self.dir, ".pd", "acceptance", "sec4.json"),
              json.dumps({"status": "PASS"}))
        write(os.path.join(self.dir, ".pd", "acceptance",
                           "sec4-source-vs-output.md"), "核对表")

    # ---- 计划 ----
    def test_section_stem_normalizes(self):
        self.assertEqual(rw.section_stem("sec4"), "sec4")
        self.assertEqual(rw.section_stem("sec4.tex"), "sec4")
        self.assertEqual(rw.section_stem("self\\sec4.tex"), "sec4")

    def test_plan_collects_only_that_section(self):
        plan = rw.plan_rework(self.dir, "sec4")
        paths = sorted(e["path"] for e in plan["evidence"])
        self.assertEqual(paths, [
            ".pd/acceptance/sec4-source-vs-output.md",
            ".pd/acceptance/sec4.json",
            ".pd/semantic/sec4-round2.json",
            ".pd/semantic/sec4.json",
        ])
        self.assertFalse(plan["missing_section"])
        self.assertEqual(len(plan["section_sha256"]), 64)

    def test_missing_section_is_reported_not_guessed(self):
        plan = rw.plan_rework(self.dir, "sec9")
        self.assertTrue(plan["missing_section"])
        self.assertEqual(plan["evidence"], [])

    def test_dry_run_does_not_touch_disk(self):
        ledger = rw.apply_rework(self.dir, "sec4", "试跑", dry_run=True)
        self.assertTrue(ledger["dry_run"])
        self.assertEqual(len(ledger["would_move"]), 4)
        self.assertTrue(os.path.exists(
            os.path.join(self.dir, ".pd", "semantic", "sec4.json")))
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".pd", "rework")))

    # ---- 执行 ----
    def test_apply_moves_evidence_and_writes_ledger(self):
        ledger = rw.apply_rework(
            self.dir, "sec4", "节序号 IV→V", approved_by="用户")
        self.assertFalse(os.path.exists(
            os.path.join(self.dir, ".pd", "semantic", "sec4.json")))
        # 只动目标切片：sec3 的证据必须原地保留
        self.assertTrue(os.path.exists(
            os.path.join(self.dir, ".pd", "semantic", "sec3.json")))
        moved = sorted(item["path"] for item in ledger["moved"])
        self.assertEqual(len(moved), 4)
        index = os.path.join(self.dir, ledger["ledger_path"])
        self.assertTrue(os.path.exists(index))
        with open(index, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["schema_version"], rw.SCHEMA)
        self.assertEqual(saved["section"], "sec4")
        self.assertEqual(saved["approved_by"], "用户")
        self.assertEqual(saved["reason"], "节序号 IV→V")
        self.assertFalse(saved["reopened"])
        # 证据是搬走留档，不是删除
        for item in saved["moved"]:
            self.assertTrue(os.path.exists(
                os.path.join(self.dir, item["moved_to"])))
            self.assertEqual(len(item["sha256"]), 64)

    def test_reason_required(self):
        with self.assertRaises(ValueError):
            rw.apply_rework(self.dir, "sec4", "   ")

    def test_missing_section_raises(self):
        with self.assertRaises(ValueError):
            rw.apply_rework(self.dir, "sec9", "不存在")

    def test_reopen_requires_human_signature(self):
        # 重开图必须真人署名：Agent 不得自我豁免
        with self.assertRaises(ValueError):
            rw.apply_rework(self.dir, "sec4", "重开", reopen=True, approved_by="")

    def test_cli_dry_run_exit_zero(self):
        code = rw.main([self.dir, "--section", "sec4.tex", "--reason", "试跑",
                        "--dry-run"])
        self.assertEqual(code, 0)

    def test_cli_requires_reason(self):
        code = rw.main([self.dir, "--section", "sec4"])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
