#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_repair_instruction.py — 返修派发单指令与问题清单（A28，2026-11-27）。

事故动机（CA_11.2 运行复盘）：返修派发单的 instruction 只有一句
「【定点返修】原因: …。请修改 X.tex 并修复违规项。」，而 ``report_issues``
只搬 code/message 两字段、且不按目标切片过滤——给 sec2 的返修单里塞了 4 条
属于 sec1（早已 fixed）的条目，定位信息全丢。子 Agent 无从下手，每一次返修
都要 Lead 手工重写指令（实测 2729 字符）才能派出去。

覆盖：
    RI-01  ``_repair_instruction``：目标文件/只改一个文件/原因/逐条 [CODE] qid
           message/定位提示全部落到指令里。
    RI-02  硬约束五条齐备（qid 不增删、忠实性、``\ansspace`` 独占一行、
           ``\fillin`` 三参互斥、环境配平、必须有实质字节变化）。
    RI-03  无结构化问题 → 自查话术，不得伪造成「另有 N 条」。
    RI-04  超上限（>20 条）只展开前 20 条并收口提示剩余条数；message 截断。
    RI-05  ``_collect_report_issues`` 按目标切片剔除他节条目；定位不明的保留。
    RI-06  ``_issue_section`` / ``_issue_detail`` 的定位口径。
    RI-07  集成：``node_repair_section`` 生成的挂起单 instruction 直接可用
           （含问题明细，且不含他节条目）。

只使用临时目录与内存构造的 state；不启动流水线、不派发真实 Agent。
"""

import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
PLUGIN_ROOT = os.path.abspath(os.path.join(HERE, ".."))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from workflow import issues as issues_mod  # noqa: E402
from workflow.nodes import repair_nodes as rn  # noqa: E402


def _issue(code, message, **kw):
    issue = {"code": code, "message": message}
    issue.update(kw)
    return issue


class RI01InstructionContent(unittest.TestCase):

    def setUp(self):
        self.text = rn._repair_instruction(
            "sec2.tex", "sec2", "教学验收未通过: REVISE", [
                _issue("TASK_INVALIDATED_ANSWER", "第 1 题 (a)–(f) 答案在正上方逐字给出",
                       qid="sec2-q1", severity="error", artifact="sec2.tex",
                       detail="sec2.tex:22-30"),
                _issue("NUMBERING_DUPLICATE", "小节标题「四、」重复", qid="sec2-q4",
                       detail="line=155"),
            ])

    def test_states_target_file_and_scope(self):
        self.assertIn("目标文件：sec2.tex", self.text)
        self.assertIn("只改这一个文件", self.text)
        self.assertIn("目标切片：sec2", self.text)
        self.assertIn("教学验收未通过: REVISE", self.text)

    def test_lists_each_issue_with_code_and_qid(self):
        self.assertIn("需要逐条修复的 2 条问题", self.text)
        self.assertIn("[TASK_INVALIDATED_ANSWER] sec2-q1", self.text)
        self.assertIn("[NUMBERING_DUPLICATE] sec2-q4", self.text)
        # 定位提示逐条跟随（子 Agent 不必再翻 .pd 报告）
        self.assertIn("定位/提示：sec2.tex:22-30", self.text)
        self.assertIn("定位/提示：line=155", self.text)

    def test_message_fallback_when_blank(self):
        text = rn._repair_instruction(
            "sec1.tex", "sec1", "渲染质量门禁未通过: REJECT",
            [_issue("RENDER_MATH_BROKEN", "")])
        self.assertIn("报告未给出 message", text)


class RI02HardConstraints(unittest.TestCase):

    def setUp(self):
        self.text = rn._repair_instruction("sec1.tex", "sec1", "门禁未通过", [])

    def test_all_constraints_present(self):
        for needle in (
            "题号锚点", "不增不删",          # qid 稳定
            "忠实性",                        # 不引入原稿外内容
            r"\ansspace{<高度>}",            # A27 排版坑
            "独占一行",                      # 不尾随 \\
            r"\fillin[答案]{宽度}[干扰1/干扰2/干扰3]",
            "答案必须是选项之一",
            "必须成对闭合",
            "实质字节变化",                  # 防 no-change 熔断
            "完工回报",
        ):
            self.assertIn(needle, self.text, "缺硬约束: %s" % needle)

    def test_no_trailing_double_backslash_advice_is_explicit(self):
        # 事故真身：教师分支 \ansspace 内含 \par，尾随 \\ 直接炸编译
        self.assertIn("不要尾随", self.text)


class RI03EmptyIssues(unittest.TestCase):

    def test_self_check_wording_without_fake_count(self):
        text = rn._repair_instruction("sec1.tex", "sec1", "门禁未通过", [])
        self.assertIn("请按失败门禁的类别逐项自查", text)
        self.assertNotIn("需要逐条修复的", text)
        self.assertNotIn("另有", text)


class RI04Truncation(unittest.TestCase):

    def test_caps_expanded_issues_and_truncates_message(self):
        issues = [_issue("C%02d" % i, "问题 %d" % i, qid="sec1-q%d" % i)
                  for i in range(rn._INSTRUCTION_ISSUES + 5)]
        issues[0]["message"] = "长" * 900
        text = rn._repair_instruction("sec1.tex", "sec1", "门禁未通过", issues)
        self.assertIn("需要逐条修复的 %d 条问题" % len(issues), text)
        self.assertIn("[C00]", text)
        self.assertNotIn("[C25]", text, "超出上限的条目不再逐条展开")
        self.assertIn("另有 5 条同类问题未展开", text)
        self.assertIn("见派发单 context.report_issues", text)
        self.assertLess(text.count("长"), 401, "message 必须截断（400 字）")


class RI05ClosedIssueFiltering(unittest.TestCase):
    """A28 核心：已关闭条目不得混进返修单，但他节**未修**线索必须保留。

    契约（2026-11-27 二次校准）：只按 issue 的 `status` 判定是否还活着，
    **不**按切片整类剔除——WP-13 的误路由自纠（test_dispatch_interrupt 的
    w13_e/f/g）正是靠「报告点名了别的切片」这条线索，整类剔除等于把误路由
    检测废掉。事故原件：CA.11.2 给 sec2 的返修单里塞了 4 条 sec1 的
    `status=fixed` 验收条目。
    """

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ri-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.d, True))
        self.state = {
            "self_dir": self.d,
            "activity_log": [],
            "history": [],
            "render_gate": {
                "gate_name": "check_render", "status": "REJECT",
                "raw_report": {"issues": [
                    {"code": "SEC1_ALREADY_FIXED", "severity": "error",
                     "message": "sec1 的历史问题（已 fixed）", "scope": "sec1",
                     "qid": "sec1-q1", "status": "fixed"},
                    {"code": "SEC1_STILL_OPEN", "severity": "error",
                     "message": "sec1 仍未修好（可能是误路由线索）",
                     "scope": "sec1", "qid": "sec1-q2", "status": "open"},
                    {"code": "SEC2_STILL_BROKEN", "severity": "error",
                     "message": "sec2 的问题", "scope": "sec2",
                     "qid": "sec2-q1",
                     "evidence": {"raw": {"line": 42, "hint": "把答案搬进解答环境"}}},
                    {"code": "NO_SECTION_HINT", "severity": "warn",
                     "message": "定位不明的条目"},
                ]},
            },
        }

    def test_drops_closed_issues_regardless_of_scope(self):
        got = rn._collect_report_issues(
            self.state, "渲染质量门禁未通过: REJECT", self.d, target_scope="sec2")
        codes = [i["code"] for i in got]
        self.assertIn("SEC2_STILL_BROKEN", codes)
        self.assertNotIn("SEC1_ALREADY_FIXED", codes, "已 fixed 的条目必须剔除")
        self.assertIn("NO_SECTION_HINT", codes, "定位不明的一律保留（宁可多给线索）")
        self.assertIn("SEC1_STILL_OPEN", codes,
                      "他节**未修**条目必须保留：WP-13 误路由自纠就靠它")

    def test_without_target_scope_keeps_everything(self):
        got = rn._collect_report_issues(
            self.state, "渲染质量门禁未通过: REJECT", self.d)
        codes = [i["code"] for i in got]
        self.assertEqual(sorted(codes),
                         ["NO_SECTION_HINT", "SEC1_STILL_OPEN",
                          "SEC2_STILL_BROKEN"],
                         "不传 target_scope 也不放宽「已关闭」这条硬过滤")

    def test_carries_severity_artifact_and_detail(self):
        got = rn._collect_report_issues(
            self.state, "渲染质量门禁未通过: REJECT", self.d, target_scope="sec2")
        entry = [i for i in got if i["code"] == "SEC2_STILL_BROKEN"][0]
        self.assertEqual(entry["severity"], "error")
        self.assertEqual(entry["qid"], "sec2-q1")
        self.assertIn("line=42", entry["detail"])
        self.assertIn("把答案搬进解答环境", entry["detail"])

    def test_missing_report_is_empty_not_fatal(self):
        self.assertEqual(
            rn._collect_report_issues({"self_dir": self.d}, "无对应门禁的原因",
                                      self.d, target_scope="sec2"), [])


class RI06IssueLocators(unittest.TestCase):

    def test_issue_section_reads_scope_artifact_and_location(self):
        self.assertEqual(rn._issue_section({"scope": "sec2"}), "sec2")
        self.assertEqual(rn._issue_section({"artifact": "sec1.tex"}), "sec1")
        self.assertEqual(rn._issue_section({"repair_target": "sec3"}), "sec3")
        self.assertIsNone(rn._issue_section({"scope": "main.tex"}))

    def test_issue_detail_falls_back_to_qid(self):
        self.assertEqual(rn._issue_detail({"qid": "sec1-q7"}), "qid=sec1-q7")
        self.assertEqual(rn._issue_detail({}), "")


class RI07IntegrationRepairSection(unittest.TestCase):
    """真跑 node_repair_section：挂起单的 instruction 必须可直接使用。"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ri-int-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.d, True))
        os.makedirs(os.path.join(self.d, ".pd", "agent-requests"), exist_ok=True)
        with open(os.path.join(self.d, "sec2.tex"), "w", encoding="utf-8") as f:
            f.write("% qid: sec2-q1\nbody\n")
        self.state = {
            "self_dir": self.d,
            "run_id": "20261127-083551-8880",
            "thread_id": "ri-test",
            "graph_version": "legacy-v1",
            "execution_profile": "legacy",
            "history": [],
            "activity_log": [],
            "retry_count": 0,
            "expected_sections": ["sec1", "sec2"],
            "routing_action": "REPAIR_SECTION",
            "repair_target": "sec2",
            "repair_reason": "教学验收未通过: REVISE",
            "stage": "REPAIR_LOOP",
            "acceptance_gate": {
                "gate_name": "check_acceptance", "status": "REVISE",
                "raw_report": {"issues": [
                    {"code": "TASK_INVALIDATED_ANSWER", "severity": "error",
                     "scope": "sec2", "qid": "sec2-q1",
                     "message": "第 1 题答案在题干正上方逐字给出"},
                    {"code": "SEC1_FIXED_ALREADY", "severity": "error",
                     "scope": "sec1", "qid": "sec1-q1",
                     "status": "fixed",
                     "message": "sec1 已修好的历史条目"},
                ]},
            },
        }

    def test_pending_dispatch_instruction_is_actionable(self):
        patch = rn.node_repair_section(dict(self.state))
        req = patch.get("pending_dispatch")
        self.assertIsInstance(req, dict, "返修单必须落到 pending_dispatch")
        instr = req["instruction"]
        self.assertIn("目标文件：sec2.tex", instr)
        self.assertIn("TASK_INVALIDATED_ANSWER", instr)
        self.assertIn("第 1 题答案在题干正上方逐字给出", instr)
        self.assertNotIn("SEC1_FIXED_ALREADY", instr,
                         "status=fixed 的历史条目不得混入（CA.11.2 事故）")
        self.assertIn(r"\ansspace{<高度>}", instr)
        # context 仍携带结构化清单（run_dispatch 的 no-change 分歧器依赖它）
        self.assertTrue(req["context"].get("report_issues"))

    def test_request_file_on_disk_matches(self):
        patch = rn.node_repair_section(dict(self.state))
        req = patch["pending_dispatch"]
        path = os.path.join(self.d, ".pd", "agent-requests",
                            req["dispatch_id"] + ".json")
        self.assertTrue(os.path.isfile(path), "派发单必须落盘（供 Lead 核对）")
        with open(path, encoding="utf-8") as f:
            on_disk = json.load(f)
        self.assertIn("目标文件：sec2.tex", on_disk["instruction"])


class RI08IssueMessageFallback(unittest.TestCase):
    r"""A32：验收记录那类条目没有 ``message`` 键，陈述得从别的字段捞出来。

    事故现场：``.pd/acceptance/sec2.json`` 的 issue 形如
    ``{id, qid, part, code, evidence, status, resolution, verified_digest,
    claim, line, severity}``——没有 message/detail。旧 ``normalize_issue``
    只会取 ``message`` / ``detail``，于是 C2 化之后 message 恒为空，派发单里
    只剩一行 ``[CODE] qid=…``，子 Agent 完全不知道要改什么。
    """

    def test_claim_used_when_message_absent(self):
        issue = issues_mod.normalize_issue({
            "code": "FIDELITY_FORMULA_BLOCK_ABSENT", "qid": "sec2-q1",
            "claim": "原文 223–239 行的隐式曲面四式没有进入学生可见正文",
            "evidence": "对照原件 L223", "line": 223,
        }, gate="check_acceptance")
        self.assertEqual(
            issue["message"],
            "原文 223–239 行的隐式曲面四式没有进入学生可见正文")

    def test_evidence_string_used_as_last_resort(self):
        issue = issues_mod.normalize_issue({
            "code": "X_OTHER", "evidence": "第 7 行小节标题重复「四、」",
        }, gate="check_acceptance")
        self.assertEqual(issue["message"], "第 7 行小节标题重复「四、」")

    def test_file_line_used_when_only_location_known(self):
        issue = issues_mod.normalize_issue({
            "code": "X_LOC", "artifact": "sec2.tex", "line": 155,
        }, gate="check_build")
        self.assertEqual(issue["message"], "sec2.tex:155")

    def test_explicit_message_still_wins(self):
        issue = issues_mod.normalize_issue({
            "code": "X", "message": "显式消息", "claim": "claim 不该覆盖",
        }, gate="check_build")
        self.assertEqual(issue["message"], "显式消息")

    def test_empty_everything_stays_empty(self):
        issue = issues_mod.normalize_issue({"code": "X_ONLY"}, gate="check_build")
        self.assertEqual(issue["message"], "")

    def test_build_report_issue_without_message_reaches_instruction(self):
        """端到端：无 message 键的验收条目也要出现在返修指令里。"""
        state = {
            "scopes": ["sec2"], "expected_sections": ["sec2"],
            "repair_target": "sec2", "semantic_repair_target": None,
            "source_inventory": {}, "stage": "REPAIR_SECTION",
            "repair_reason": "教学验收未通过: REVISE",
            "acceptance_gate": {
                "gate_name": "check_acceptance", "status": "REVISE",
                "raw_report": {"issues": [
                    {"code": "NUMBERING_DUPLICATE_HEADING",
                     "severity": "error", "scope": "sec2", "qid": "sec2-q1",
                     "claim": "小节标题「四、」重复出现，读者会以为有两节",
                     "evidence": "sec2.tex:155", "line": 155},
                ]},
            },
        }
        with tempfile.TemporaryDirectory() as d:
            state["self_dir"] = d
            patch = rn.node_repair_section(dict(state))
            instr = patch["pending_dispatch"]["instruction"]
        self.assertIn("NUMBERING_DUPLICATE_HEADING", instr)
        self.assertIn("小节标题「四、」重复出现", instr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
