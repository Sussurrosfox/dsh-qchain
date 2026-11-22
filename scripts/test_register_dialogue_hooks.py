#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_register_dialogue_hooks.py — WP-7：dialogue-hook 承接记录自动登记。

HOOK-01  coverage-map.md 缺失 → 重建骨架 + 「## dialogue-hook 承接记录」
         小节 + 每节一行（含实际对话标题与 qid），台账落
         .pd/repairs/dialogue-hooks.result.json（worker=engine）
HOOK-02  幂等：重复登记 → skipped、coverage-map.md 零字节改动
HOOK-03  标题漂移：.tex 改标题后再登记 → 原位更新该行（行位置不动）
HOOK-04  qid 绑定 + check_dialogue 过检：DIALOGUE_HOOK_RECORD_MISSING 与
         「未在 coverage-map.md 登记」两类问题归零（token 边界合规）
HOOK-05  已有 T1 产物 coverage-map（无小节标题行）→ 原文逐字节保留，
         登记区追加文件末尾；coverage_map_created=False
HOOK-06  节点 patch 形态：成功（T2_ASSEMBLED/PROCEED、汇总数来自台账）/
         失败（HALT + halt_payload cause=infrastructure）
HOOK-07  token 边界：sec1 的登记行不算 sec10 的承接记录（各得一行）

用临时目录直跑 register_hooks/main 与 node 函数（FakeScriptRunner 内联
委托真实登记逻辑）；不启动真实流水线、不派 Agent。
"""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
PLUGIN_ROOT = os.path.abspath(os.path.join(HERE, ".."))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

import register_dialogue_hooks as rdh  # noqa: E402
import check_dialogue  # noqa: E402
from workflow.nodes import hook_register_nodes as hrn  # noqa: E402


def _sec_tex(sec_title, exa_title, qid, head):
    return (
        f"\\section*{{{head}}}\n"
        f"\\begin{{sectiondialogue}}[{sec_title}]\n"
        "\\speaker{老师} 我们出发。\n"
        "\\end{sectiondialogue}\n"
        f"% dialogue: qid={qid}\n"
        f"\\begin{{exampledialogue}}[{exa_title}]\n"
        "\\speaker{老师} 试试看。\n"
        "\\end{exampledialogue}\n"
        "\\begin{probchain}\n"
        f"% qid: {qid}\n"
        "\\item 题 1。\n"
        "\\end{probchain}\n"
    )


SEC1_TEX = _sec_tex("当映射遇上加法", "把两个映射加起来试试", "sec1-q1",
                    "映射的加法")
SEC1_LINE = ("- dialogue-hook sec1: 当映射遇上加法（sectiondialogue）"
             "＋把两个映射加起来试试（exampledialogue，绑定 qid=sec1-q1）")


def _problem_msgs(problems):
    for p in problems:
        yield p.get("message", "") if isinstance(p, dict) else str(p)


def _problem_codes(problems):
    codes = set()
    for p in problems:
        if isinstance(p, dict):
            codes.add(str(p.get("code") or ""))
        else:
            codes.add(check_dialogue.problem_code(str(p)))
    return codes


class RegisterDialogueHooksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="reg-hooks-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.self_dir = os.path.join(self.tmp, "self")
        os.makedirs(self.self_dir, exist_ok=True)
        self.cov = os.path.join(self.self_dir, "coverage-map.md")

    # -- helpers ----------------------------------------------------------
    def _write(self, rel, text):
        path = os.path.join(self.self_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        return path

    def _cov_text(self):
        with open(self.cov, encoding="utf-8") as f:
            return f.read()

    def _cov_bytes(self):
        with open(self.cov, "rb") as f:
            return f.read()

    def _ledger(self):
        path = os.path.join(self.self_dir, ".pd", "repairs",
                            "dialogue-hooks.result.json")
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def _run_main(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            return rdh.main([self.self_dir]), buf.getvalue()

    # -- HOOK-01 ----------------------------------------------------------
    def test_first_registration_creates_map_heading_and_lines(self):
        self._write("sec1.tex", SEC1_TEX)
        code, out = self._run_main()
        self.assertEqual(code, 0)
        text = self._cov_text()
        self.assertIn("## dialogue-hook 承接记录", text)
        self.assertIn(SEC1_LINE, text)
        self.assertIn("重建", text)  # 骨架注释标记
        rec = self._ledger()
        self.assertEqual(rec["schema_version"], 1)
        self.assertEqual(rec["worker"], "engine")
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["registered"], 1)
        self.assertEqual(rec["updated"], 0)
        self.assertEqual(rec["skipped"], 0)
        self.assertTrue(rec["coverage_map_created"])
        self.assertEqual(rec["sections"][0]["section"], "sec1")
        self.assertEqual(rec["sections"][0]["action"], "registered")
        self.assertEqual(rec["sections"][0]["sectiondialogue_title"],
                         "当映射遇上加法")
        self.assertEqual(rec["sections"][0]["example_qids"], ["sec1-q1"])
        self.assertEqual(rec["written"][0]["path"], "coverage-map.md")
        self.assertTrue(rec["applied_at"])

    # -- HOOK-02 ----------------------------------------------------------
    def test_rerun_is_idempotent_skip_with_zero_byte_change(self):
        self._write("sec1.tex", SEC1_TEX)
        self._run_main()
        before = self._cov_bytes()
        code, _out = self._run_main()
        self.assertEqual(code, 0)
        self.assertEqual(self._cov_bytes(), before)  # 零字节改动
        rec = self._ledger()
        self.assertEqual(rec["registered"], 0)
        self.assertEqual(rec["updated"], 0)
        self.assertEqual(rec["skipped"], 1)
        self.assertFalse(rec["coverage_map_created"])
        # 进程内口径一致（write=False 预览不改盘面）
        preview = rdh.register_hooks(self.self_dir, write=False)
        self.assertEqual(preview["skipped"], 1)
        self.assertEqual(self._cov_bytes(), before)

    # -- HOOK-03 ----------------------------------------------------------
    def test_title_drift_updates_line_in_place(self):
        self._write("sec1.tex", SEC1_TEX)
        self._run_main()
        before_lines = self._cov_text().splitlines(True)
        idx_before = [i for i, ln in enumerate(before_lines)
                      if "dialogue-hook" in ln and "sec1" in ln][0]
        # .tex 后改了标题（门禁保留校验职责：register 负责跟注）
        self._write("sec1.tex", SEC1_TEX
                    .replace("当映射遇上加法", "映射相遇之后")
                    .replace("把两个映射加起来试试", "试着定义映射的和"))
        code, _out = self._run_main()
        self.assertEqual(code, 0)
        rec = self._ledger()
        self.assertEqual(rec["updated"], 1)
        self.assertEqual(rec["registered"], 0)
        self.assertEqual(rec["skipped"], 0)
        after_lines = self._cov_text().splitlines(True)
        # 原位更新：同一行下标，其他行字节不动
        self.assertEqual(len(after_lines), len(before_lines))
        for i, (a, b) in enumerate(zip(after_lines, before_lines)):
            if i == idx_before:
                self.assertNotEqual(a, b)
                self.assertIn("映射相遇之后", a)
                self.assertIn("绑定 qid=sec1-q1", a)
            else:
                self.assertEqual(a, b)

    # -- HOOK-04 ----------------------------------------------------------
    def test_registered_lines_pass_check_dialogue_hook_checks(self):
        self._write("sec1.tex", SEC1_TEX)
        self._write("config.yaml", "dialogue_enabled: true\n")
        self._run_main()
        problems, _warnings, _ev = check_dialogue.check(self.self_dir)
        codes = _problem_codes(problems)
        self.assertNotIn("DIALOGUE_HOOK_RECORD_MISSING", codes)
        self.assertFalse(any("未在 coverage-map.md 登记" in m
                             for m in _problem_msgs(problems)))
        # 对白内容质量类问题（冲突密度等）不属本登记器职责，允许存在

    # -- HOOK-05 ----------------------------------------------------------
    def test_existing_t1_map_prefix_is_preserved_and_section_appended(self):
        original = "| SRC-1 | 结论框：承接映射加法的直觉 |\n"
        self._write("coverage-map.md", original)
        self._write("sec1.tex", SEC1_TEX)
        code, _out = self._run_main()
        self.assertEqual(code, 0)
        text = self._cov_text()
        self.assertTrue(text.startswith(original))  # T1 产物逐字节保留
        self.assertEqual(text, original + "\n## dialogue-hook 承接记录\n"
                         + SEC1_LINE + "\n")
        rec = self._ledger()
        self.assertFalse(rec["coverage_map_created"])

    # -- HOOK-07 ----------------------------------------------------------
    def test_token_boundary_sec1_line_does_not_cover_sec10(self):
        self._write("sec1.tex", SEC1_TEX)
        self._write("sec10.tex", _sec_tex("第十节开篇", "第十节入口",
                                          "sec10-q1", "第十节"))
        code, _out = self._run_main()
        self.assertEqual(code, 0)
        rec = self._ledger()
        self.assertEqual(rec["registered"], 2)
        text = self._cov_text()
        self.assertIn(SEC1_LINE, text)
        self.assertIn("- dialogue-hook sec10: 第十节开篇（sectiondialogue）"
                      "＋第十节入口（exampledialogue，绑定 qid=sec10-q1）",
                      text)


class NodeRegisterHooksTest(unittest.TestCase):
    """HOOK-06：node_t2_register_hooks 的 patch 形态。"""

    class DelegatingRunner:
        """替身：args 形状照抄真实 ScriptRunner 契约，登记逻辑内联委托
        真实 register_hooks（不落 subprocess，也不 mock 掉行为）。"""

        calls = []
        exit_code = 0
        fail_error = ""

        def __init__(self, self_dir):
            self.self_dir = self_dir

        def run_script(self, script_name, args):
            NodeRegisterHooksTest.DelegatingRunner.calls.append(
                (script_name, list(args)))
            if NodeRegisterHooksTest.DelegatingRunner.exit_code != 0:
                return (NodeRegisterHooksTest.DelegatingRunner.exit_code, "",
                        NodeRegisterHooksTest.DelegatingRunner.fail_error)
            try:
                rec = rdh.register_hooks(self.self_dir)
                if "--json" in args:
                    ledger_abs = args[args.index("--json") + 1]
                    os.makedirs(os.path.dirname(ledger_abs), exist_ok=True)
                    with open(ledger_abs, "w", encoding="utf-8") as f:
                        json.dump(rec, f, ensure_ascii=False, indent=2)
                return (0, "[register_dialogue_hooks] ok", "")
            except Exception as exc:  # pragma: no cover
                return (1, "", str(exc))

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="reg-hooks-node-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.self_dir = os.path.join(self.tmp, "self")
        os.makedirs(self.self_dir, exist_ok=True)
        with open(os.path.join(self.self_dir, "sec1.tex"), "w",
                  encoding="utf-8", newline="\n") as f:
            f.write(SEC1_TEX)
        self._orig = hrn.ScriptRunner
        hrn.ScriptRunner = self.DelegatingRunner
        self.addCleanup(self._restore)

    def _restore(self):
        hrn.ScriptRunner = self._orig

    def _reset(self):
        self.DelegatingRunner.calls = []
        self.DelegatingRunner.exit_code = 0
        self.DelegatingRunner.fail_error = ""

    def _state(self):
        return {"self_dir": self.self_dir, "history": []}

    def test_success_patch_form(self):
        self._reset()
        patch = hrn.node_t2_register_hooks(self._state())
        self.assertEqual(patch["stage"], "T2_ASSEMBLED")
        self.assertEqual(patch["routing_action"], "PROCEED")
        dh = patch["dialogue_hooks"]
        self.assertEqual(dh["worker"], "engine")
        self.assertEqual(dh["status"], "registered")
        self.assertEqual(dh["registered"], 1)
        self.assertEqual(dh["updated"], 0)
        self.assertEqual(dh["skipped"], 0)
        self.assertTrue(dh["coverage_map_created"])
        self.assertEqual(dh["ledger"], hrn.HOOK_LEDGER_REL)
        # 调用形状：脚本名 + self_dir + --json 台账
        self.assertEqual(len(self.DelegatingRunner.calls), 1)
        script, args = self.DelegatingRunner.calls[0]
        self.assertEqual(script, "register_dialogue_hooks.py")
        self.assertEqual(args[0], self.self_dir)
        self.assertIn("--json", args)
        self.assertEqual(
            args[args.index("--json") + 1],
            os.path.join(self.self_dir, ".pd", "repairs",
                         "dialogue-hooks.result.json"))
        # 路由透明 + history 叙事
        self.assertTrue(any("承接记录登记完成" in h for h in patch["history"]))
        # 原断言恒真（在只等于 assembled_main_tex 的列表里找 "stage"）：改为钉住
        # 「登记节点只推进到 T2_ASSEMBLED、绝不回写主装配文稿」这两条真约束。
        self.assertEqual(patch["stage"], "T2_ASSEMBLED")
        self.assertNotIn("assembled_main_tex", patch)

    def test_success_then_rerun_is_idempotent_through_node(self):
        self._reset()
        hrn.node_t2_register_hooks(self._state())
        self._reset()
        patch = hrn.node_t2_register_hooks(self._state())
        dh = patch["dialogue_hooks"]
        self.assertEqual(dh["status"], "registered")
        self.assertEqual(dh["registered"], 0)
        self.assertEqual(dh["skipped"], 1)
        self.assertFalse(dh["coverage_map_created"])

    def test_failure_halts_with_structured_infrastructure_payload(self):
        self._reset()
        self.DelegatingRunner.exit_code = 1
        self.DelegatingRunner.fail_error = "[register_dialogue_hooks] 崩了"
        patch = hrn.node_t2_register_hooks(self._state())
        self.assertEqual(patch["stage"], "HALTED")
        self.assertEqual(patch["routing_action"], "HALT")
        dh = patch["dialogue_hooks"]
        self.assertEqual(dh["worker"], "engine")
        self.assertEqual(dh["status"], "failed")
        self.assertEqual(dh["exit_code"], 1)
        self.assertEqual(dh["detail"], "[register_dialogue_hooks] 崩了")
        self.assertEqual(dh["ledger"], hrn.HOOK_LEDGER_REL)
        # HALT 结构化信息：infrastructure cause，人工经 pdstate recover 处置
        payload = patch["halt_payload"]
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["cause"], "infrastructure")
        self.assertEqual(payload["gate"], "register_dialogue_hooks.py")
        self.assertIn("retry_gate", [a["action"] for a in payload["actions"]])
        self.assertIn("register_dialogue_hooks.py 失败 (exit 1)",
                      patch["error_message"])
        self.assertTrue(any("登记失败" in h for h in patch["history"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
