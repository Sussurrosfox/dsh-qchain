#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_dialogue_preflight.py — WP-6 对话门禁前移回归

事故背景：对话层规则（结构/末句悬置/冲突词/禁宏/防泄露）原本只在 t3 全量
门禁执行，T2 写手不知道这些规则，5 节整层缺失对话 → t3 才发现 → 9 轮
派发+复检空转；其中 2 轮栽在「末句无悬置词」一页纸规则上。WP-6 把确定性
对话预检前移到 T2 语义审读收尾：check_dialogue --sections secN 逐节跑，
对话违规（带行号）并入**同一张**返修单。

覆盖（fix-plan WP-6 验收 ①–⑥ + 两条加固）：
    P01 --sections 作用域裁剪（问题只报 scope 内；含整层缺失事故形态）
    P02 无参数行为与报告字段不变（编程接口等价 + CLI JSON 结构）
    P03 语义通过 + 对话违规 → 同一张返修单 repair_reason 含对话问题+行号
    P04 对话+语义双违规合并成单（reason 同时含两类问题）
    P05 复检对返修产物也跑对话检查（gate REVISE/BLOCK + join 重轮 +
          复检请求 context/instruction 说明会检查对话规则）
    P06 prompt 常量防漂移断言（subagent_prompt.md ↔ check_dialogue 常量）
    P07 补派优先：missing_result 混批本轮跳过对话预检
    P08 预检不可用 fail-open（不烧新熔断，t3 全量门禁兜底）

运行: python -X utf8 scripts\test_dialogue_preflight.py
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
PLUGIN_ROOT = os.path.abspath(os.path.join(HERE, ".."))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

import check_dialogue as cd  # noqa: E402
from workflow.adapters.worker_pool import DispatchResult  # noqa: E402
from workflow.nodes import section_batch_nodes as sbn  # noqa: E402
from workflow.nodes import semantic_nodes as sn  # noqa: E402
from workflow.nodes.semantic_nodes import (  # noqa: E402
    node_t2_join_check,
)

import test_section_batch as tsb  # noqa: E402  (复用治具)
import test_semantic_nodes as tsn  # noqa: E402  (复用治具)

PROMPT_PATH = os.path.join(PLUGIN_ROOT, "prompts", "subagent_prompt.md")
CHECK_SCRIPT = os.path.join(HERE, "check_dialogue.py")

# ---------------------------------------------------------------------------
# 对话层治具
# ---------------------------------------------------------------------------

# 事故形态：dialogue_enabled=true 但整层缺失对话（无任何 dialogue 块）。
# 行 3 是首个入口题 \item（无 `% qid:` 注释）→ 作用域预检两处违规：
#   "sec1.tex: 启用小节缺少 sectiondialogue…"
#   "sec1.tex:3: 首个入口题缺少 `% qid:` 注释，无法绑定 exampledialogue"
VIOLATING_TEX = (
    "\\section*{sec1}\n"
    "\\begin{probchain}\n"
    "\\item 首题\n"
    "\\end{probchain}\n"
)

# 返修后仍坏的形态（内容变了 → 摘要变化，但对话层依旧缺失）。
VIOLATING_TEX2 = (
    "\\section*{sec1}\n"
    "\\begin{probchain}\n"
    "\\item 改写后仍是首题\n"
    "\\end{probchain}\n"
)

# 有对话但末句过早收束 + 冲突词不足（第 4 行断言词；块内仅 1 处冲突词）。
PREMATURE_TEX = (
    "\\section*{sec2}\n"
    "\\begin{sectiondialogue}\n"
    "\\speaker{Psi}{凭什么直接给结论？}\n"
    "\\speaker{gamma}{由此可见显然等于 3。}\n"
    "\\end{sectiondialogue}\n"
    "\\begin{probchain}\n"
    "\\item 首题\n"
    "\\end{probchain}\n"
)


def clean_dlg_tex(sec, qid):
    """全绿对话层切片（已对 check_dialogue 实测通过）。

    sectiondialogue 末句含悬置词「代入/验算」且以 ！ 结尾；两块冲突词
    各 ≥2（凭什么/难道/矛盾；为何/偏偏）；exampledialogue 绑定注释
    在 `\begin{exampledialogue}` 之前、位于被绑定入口题之前。
    """
    return (
        "\\section*{" + sec + "}\n"
        "\\begin{sectiondialogue}\n"
        "\\speaker{Psi}{同学们，这个变换凭什么保平行？难道不会出矛盾？}\n"
        "\\speaker{alpha}{直观上显然保直线，究竟谁对？}\n"
        "\\speaker{gamma}{那代入定义验算便知！}\n"
        "\\end{sectiondialogue}\n"
        "% dialogue: qid=" + qid + "\n"
        "\\begin{exampledialogue}\n"
        "\\speaker{beta}{这题为何要从定义检查？}\n"
        "\\speaker{gamma}{偏偏要看看有无破绽，动笔写写！}\n"
        "\\end{exampledialogue}\n"
        "\\begin{probchain}\n"
        "% qid: " + qid + "\n"
        "\\item 入口题一\n"
        "\\end{probchain}\n"
    )


def write_dlg_config(d, enabled="true"):
    with open(os.path.join(d, "config.yaml"), "w", encoding="utf-8") as f:
        f.write("dialogue_enabled: %s\n" % enabled)


def run_cli(*args):
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", CHECK_SCRIPT] + [str(a) for a in args],
        capture_output=True, text=True, encoding="utf-8", cwd=HERE)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def load_report(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# P01/P02：--sections 作用域裁剪 + 无参行为不变（纯检查器接口）
# ---------------------------------------------------------------------------

class ScopedCheckTests(unittest.TestCase):
    """①作用域裁剪（问题只报 scope 内）②无参行为与报告字段不变。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.addCleanup(self.tmp.cleanup)
        write_dlg_config(self.d)

    # ---- ① 事故形态：整层缺失对话 ----

    def test_incident_all_missing_scoped_falls_through(self):
        """scoped 模式不走「无对话块」早退——事故形态必须逐节报出来。"""
        tsn.write_sec(self.d, "sec1", VIOLATING_TEX)
        tsn.write_sec(self.d, "sec2", VIOLATING_TEX.replace("sec1", "sec2"))
        # 无参（1.4 既有行为）：全局一条，不逐节展开
        full = cd.check(self.d)
        self.assertEqual(len(full[0]), 1)
        self.assertIn("全部小节均无对话块", full[0][0])
        # scoped：早退旁路，逐节报出（带行号）
        p1 = cd.check(self.d, ["sec1"])[0]
        self.assertEqual(len(p1), 2)
        self.assertTrue(all(p.startswith("sec1.tex:") for p in p1))
        joined = "\n".join(p1)
        self.assertIn("启用小节缺少 sectiondialogue", joined)
        self.assertIn("sec1.tex:3", joined)
        self.assertIn("% qid:", joined)
        p2 = cd.check(self.d, ["sec2"])[0]
        self.assertEqual(len(p2), 2)
        self.assertTrue(all(p.startswith("sec2.tex:") for p in p2))

    def test_scope_trims_other_sections(self):
        """两节各自违规 → 作用域只报本节，不串报其他节。"""
        tsn.write_sec(self.d, "sec1", VIOLATING_TEX)
        tsn.write_sec(self.d, "sec2", PREMATURE_TEX)
        p1 = cd.check(self.d, ["sec1"])[0]
        self.assertTrue(p1)
        self.assertTrue(all(p.startswith("sec1.tex:") for p in p1))
        j1 = "\n".join(p1)
        self.assertIn("缺少 sectiondialogue", j1)
        self.assertNotIn("sec2.tex", j1)
        self.assertNotIn("premature-resolution", j1)

        p2 = cd.check(self.d, ["sec2"])[0]
        self.assertTrue(p2)
        self.assertTrue(all(p.startswith("sec2.tex:") for p in p2))
        j2 = "\n".join(p2)
        self.assertIn("dialogue-premature-resolution", j2)
        # 行号是 check_suspension_ending 的「近似行号」（近似定位，非精确），
        # 断言带行号前缀即可，不锁死具体行数。
        self.assertRegex(j2, r"sec2\.tex:\d+: \[ERROR\] dialogue-premature-resolution")
        self.assertIn("由此可见", j2)
        self.assertIn("dialogue-conflict-density", j2)
        self.assertNotIn("sec1.tex", j2)

        both = cd.check(self.d, ["sec1", "sec2"])[0]
        self.assertEqual(len(both), len(p1) + len(p2))

    def test_cli_sections_scoped_and_pass_exit(self):
        """CLI --sections：违规节 exit 1（issues 全为该节）；不存在节通过。"""
        tsn.write_sec(self.d, "sec1", VIOLATING_TEX)
        tsn.write_sec(self.d, "sec2", PREMATURE_TEX)
        jpath = os.path.join(self.d, "r1.json")
        code, _ = run_cli(self.d, "--sections", "sec1", "--json", jpath)
        self.assertEqual(code, 1)
        rep = load_report(jpath)
        self.assertEqual(rep["scope"]["sections"], ["sec1"])
        self.assertEqual(rep["status"], "fail")
        self.assertTrue(rep["issues"])
        self.assertTrue(all(it["artifact"] == "sec1.tex" for it in rep["issues"]))
        code99, out99 = run_cli(self.d, "--sections", "sec99")
        self.assertEqual(code99, 0)
        self.assertIn("通过", out99)

    def test_cli_sections_blank_rejected(self):
        """空/纯空白作用域显式报错（不静默退化成全量）。"""
        tsn.write_sec(self.d, "sec1", VIOLATING_TEX)
        code, out = run_cli(self.d, "--sections", " ")
        self.assertEqual(code, 2)
        self.assertIn("sections", out)

    # ---- ② 无参数行为与字段不变 ----

    def test_noarg_equals_explicit_none(self):
        """无参调用 == 显式 None：三元组逐项相等。"""
        tsn.write_sec(self.d, "sec1", VIOLATING_TEX)
        tsn.write_sec(self.d, "sec2", PREMATURE_TEX)
        a = cd.check(self.d)
        b = cd.check(self.d, None)
        c = cd.check(self.d, sections=None)
        self.assertEqual(a[0], b[0])
        self.assertEqual(a[0], c[0])
        self.assertEqual(a[1], c[1])
        self.assertEqual(a[2], c[2])
        # 与作用域调用相比：无参= 全局问题 + 两节问题；scoped= 只有本节
        p1 = cd.check(self.d, ["sec1"])[0]
        self.assertTrue(all(p.startswith("sec1.tex:") for p in p1))
        full = "\n".join(a[0])
        self.assertTrue(any(not p.startswith("sec") for p in a[0]))  # 全局问题在场
        self.assertFalse(any(not p.startswith("sec1.tex:") for p in p1))

    def test_cli_report_fields_unchanged(self):
        """无参 JSON 报告字段与既有消费方一致；--sections 才出现 sections 键。"""
        tsn.write_sec(self.d, "sec1", VIOLATING_TEX)
        j_noarg = os.path.join(self.d, "noarg.json")
        code, _ = run_cli(self.d, "--json", j_noarg)
        self.assertEqual(code, 1)
        rep = load_report(j_noarg)
        for key in ("schema_version", "tool", "tool_version", "scope",
                    "status", "issues", "evidence"):
            self.assertIn(key, rep)
        self.assertEqual(rep["tool"], "check_dialogue.py")
        self.assertEqual(rep["tool_version"], cd.TOOL_VERSION)
        self.assertIn("workdir", rep["scope"])
        self.assertNotIn("sections", rep["scope"])

        j_scoped = os.path.join(self.d, "scoped.json")
        code2, _ = run_cli(self.d, "--sections", "sec1", "--json", j_scoped)
        self.assertEqual(code2, 1)
        rep2 = load_report(j_scoped)
        self.assertEqual(rep2["scope"]["sections"], ["sec1"])
        for key in ("schema_version", "tool", "tool_version", "scope",
                    "status", "issues", "evidence"):
            self.assertIn(key, rep2)
        # 作用域内问题均带 code/artifact（issue 形态与无参一致）
        self.assertTrue(all(
            {"severity", "code", "message", "artifact"} <= set(it)
            for it in rep2["issues"]))


# ---------------------------------------------------------------------------
# P03/P04/P07/P08 公共治具：T2 join 收尾（语义审读收尾跑对话预检）
# ---------------------------------------------------------------------------

class JoinPreflightBase(unittest.TestCase):
    """T04 式 join 治具：sec1 对话违规、sec2 对话全绿，双 PASS 审读。"""

    def setUp(self):
        self.addCleanup(sbn._reset_pool)
        self.addCleanup(tsb.register_capable_worker(4))
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.addCleanup(self.tmp.cleanup)
        tsb.write_config(self.d, agent_dispatch="fast", dialogue_enabled=True)
        tsn.write_sec(self.d, "sec1", VIOLATING_TEX)
        tsn.write_sec(self.d, "sec2", clean_dlg_tex("sec2", "Q2"))
        self.state = tsn.make_check_state(
            self.d, sections=("sec1", "sec2"),
            statuses={"sec1": "staged", "sec2": "staged"})
        self.plan_patch, _ = tsn.run_plan_check(self.state)
        self.state.update(self.plan_patch)
        self.batch_id = self.state["batch_id"]
        self.requests = self.state["dispatch_plan"]["requests_full"]
        self.state["dispatch_results"] = tsn.author_results(self.requests)

    def _install_pool(self, results, stats=None):
        pool = tsb.FakePool(results=results, stats=stats)
        sbn._POOL_STATE["pool"] = pool
        sbn._POOL_STATE["batch_id"] = self.batch_id
        return pool

    @staticmethod
    def _ok_results(requests):
        return {req["dispatch_id"]: DispatchResult(
            dispatch_id=req["dispatch_id"], scope=req["scope"],
            status="ok", output={"files": {}}, attempts=1)
            for req in requests}

    def _pass_pool(self, ok=2):
        stats = {"deferred": 0, "ok": ok, "max_in_flight": ok}
        return self._install_pool(self._ok_results(self.requests), stats=stats)


class DialogueFailTicketTests(JoinPreflightBase):
    """③语义通过+对话违规→同一张返修单 ④双违规合并。"""

    def test_semantic_pass_dialogue_fail_single_ticket(self):
        """③：双 PASS 审读 → join 对话预检逮住 sec1 → 纯对话返修单。"""
        for sec in ("sec1", "sec2"):
            tsn.write_check_result(self.d, sec)
        self._pass_pool()
        patch = node_t2_join_check(self.state)
        # 同一张返修单：REPAIR_SECTION 指向 sec1，无补派审读
        self.assertEqual(patch["routing_action"], "REPAIR_SECTION")
        self.assertEqual(patch["repair_target"], "sec1")
        self.assertEqual(patch["stage"], "REPAIR_LOOP")
        self.assertNotIn("semantic_repair_target", patch)
        reason = patch["repair_reason"]
        # 纯对话失败不得伪装成「语义审读未通过」
        self.assertIn("对话层预检未通过", reason)
        self.assertIn("check_dialogue --sections", reason)
        self.assertNotIn("语义审读未通过", reason)
        # 对话问题 + 行号并入返修单
        self.assertIn("sec1.tex:", reason)
        self.assertIn("sec1.tex:3", reason)
        self.assertIn("缺少 sectiondialogue", reason)
        # 派发度量在预检前完成 → 口径不变
        self.assertEqual(patch["dispatch_metrics"]["ok"], 2)
        # 留痕：预检发现问题的 history 行
        self.assertTrue(any("对话预检发现" in h for h in patch["history"]))

    def test_dialogue_and_semantic_double_violation_merged(self):
        """④：sec1 语义 REVISE 且对话违规 → 两类问题进同一张返修单。"""
        tsn.write_check_result(
            self.d, "sec1", conclusion="REVISE",
            issues=[tsn.blocking_issue("PROOF_DIVISION_BY_ZERO")])
        tsn.write_check_result(self.d, "sec2")
        self._pass_pool()
        patch = node_t2_join_check(self.state)
        self.assertEqual(patch["routing_action"], "REPAIR_SECTION")
        self.assertEqual(patch["repair_target"], "sec1")
        self.assertNotIn("semantic_repair_target", patch)  # revise=写作者的错
        reason = patch["repair_reason"]
        # 混合批次沿用语义前缀，对话问题经 details 并入同一 reason
        self.assertIn("语义审读未通过", reason)
        self.assertIn("PROOF_DIVISION_BY_ZERO", reason)
        self.assertIn("对话预检未通过", reason)
        self.assertIn("sec1.tex:3", reason)
        self.assertIn("缺少 sectiondialogue", reason)


class RedispatchPriorityTests(JoinPreflightBase):
    """⑦（加固）：缺结果混批本轮跳过预检，补派轮自然补上。"""

    def test_missing_result_skips_preflight_round(self):
        tsn.write_check_result(self.d, "sec1")      # sec2 缺审读结果
        self._pass_pool()
        patch = node_t2_join_check(self.state)
        self.assertEqual(patch["routing_action"], "REPAIR_SECTION")
        self.assertEqual(patch["semantic_repair_target"], "sec2")
        reason = patch["repair_reason"]
        # sec1 对话违规本轮不并单（补派优先，避免混合补丁路由歧义）
        self.assertNotIn("对话预检未通过", reason)
        self.assertNotIn("缺少 sectiondialogue", reason)
        self.assertIn("sec2=missing_result", reason)
        self.assertTrue(any("跳过对话预检" in h for h in patch["history"]))


class PreflightFailOpenTests(JoinPreflightBase):
    """⑧（加固）：预检自身异常 → fail-open 放行留痕，不新增熔断。"""

    def test_preflight_exception_fail_open(self):
        for sec in ("sec1", "sec2"):
            tsn.write_check_result(self.d, sec)
        self._pass_pool()
        orig = cd.check

        def _boom(workdir, sections=None):
            raise RuntimeError("预检演练异常")

        cd.check = _boom
        try:
            patch = node_t2_join_check(self.state)
        finally:
            cd.check = orig
        # fail-open：语义全过 → 放行，t3 全量对话门禁兜底
        self.assertEqual(patch["routing_action"], "PROCEED")
        self.assertEqual(patch["stage"], "T2_SECTIONS_STAGED")
        self.assertIsNone(patch["semantic_repair_target"])
        self.assertTrue(any("对话预检不可用" in h for h in patch["history"]))


# ---------------------------------------------------------------------------
# P05：复检节点对返修产物也跑对话检查
# ---------------------------------------------------------------------------

class RecheckOnRepairedProductsTests(unittest.TestCase):
    """⑤：返修产物重进 T2 → gate/join 两级都跑作用域对话检查。"""

    def setUp(self):
        self.addCleanup(sbn._reset_pool)
        self.addCleanup(tsb.register_capable_worker(4))
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.addCleanup(self.tmp.cleanup)
        tsb.write_config(self.d, agent_dispatch="fast", dialogue_enabled=True)
        tsn.write_sec(self.d, "sec1", VIOLATING_TEX)
        # PASS 审读结果绑定「违规版」摘要
        tsn.write_check_result(self.d, "sec1")

    def _plan_round(self):
        state = tsn.make_check_state(
            self.d, sections=("sec1",), statuses={"sec1": "staged"})
        plan_patch, _ = tsn.run_plan_check(state)
        state.update(plan_patch)
        requests = state["dispatch_plan"]["requests_full"]
        state["dispatch_results"] = tsn.author_results(requests)
        return state, requests

    def _join_round(self, state, requests):
        stats = {"deferred": 0, "ok": 1, "max_in_flight": 1}
        results = {req["dispatch_id"]: DispatchResult(
            dispatch_id=req["dispatch_id"], scope=req["scope"],
            status="ok", output={"files": {}}, attempts=1)
            for req in requests}
        sbn._POOL_STATE["pool"] = tsb.FakePool(results=results, stats=stats)
        sbn._POOL_STATE["batch_id"] = state["batch_id"]
        return node_t2_join_check(state)

    def test_gate_revise_on_dialogue_then_block_after_rewrite(self):
        """⑤a/⑤b：gate 对违规产物 REVISE（带对话问题+行号）；改稿后 BLOCK 补派。"""
        verdict, reason = sn.semantic_gate_verdict(self.d, "sec1")
        self.assertEqual(verdict, "REVISE")
        self.assertIn("对话层预检未通过", reason)
        self.assertIn("sec1.tex:3", reason)
        self.assertIn("缺少 sectiondialogue", reason)
        # 写作者返修（对话修好）→ 摘要过期 → BLOCK → 补派审读重轮
        tsn.write_sec(self.d, "sec1", clean_dlg_tex("sec1", "Q1"))
        verdict2, reason2 = sn.semantic_gate_verdict(self.d, "sec1")
        self.assertEqual(verdict2, "BLOCK")
        self.assertIn("stale", reason2)

    def test_recheck_request_declares_dialogue_rules(self):
        """⑤e：复检请求 context/instruction 说明会检查对话规则。"""
        tsn.write_sec(self.d, "sec1", clean_dlg_tex("sec1", "Q1"))  # 返修产物
        state, requests = self._plan_round()
        self.assertEqual(len(requests), 1)
        req = requests[0]
        self.assertEqual(req["context"]["dialogue_preflight"],
                         "check_dialogue --sections sec1")
        self.assertIn("对话层预检", req["instruction"])
        self.assertIn("--sections sec1", req["instruction"])

    def test_join_recheck_clean_repair_proceeds(self):
        """⑤c：返修产物对话全绿 → 复检轮预检干净 → 放行。"""
        tsn.write_sec(self.d, "sec1", clean_dlg_tex("sec1", "Q1"))
        state, requests = self._plan_round()
        # 补派审读落地：PASS 绑定返修后摘要
        tsn.write_check_result(self.d, "sec1")
        patch = self._join_round(state, requests)
        self.assertEqual(patch["routing_action"], "PROCEED")
        self.assertEqual(patch["stage"], "T2_SECTIONS_STAGED")
        self.assertIsNone(patch["semantic_repair_target"])

    def test_join_recheck_bad_repair_refails_with_line_numbers(self):
        """⑤d：返修产物对话仍坏 → 复检轮预检逮住 → 再开对话返修单。"""
        tsn.write_sec(self.d, "sec1", VIOLATING_TEX2)  # 改了内容但没修对话
        state, requests = self._plan_round()
        tsn.write_check_result(self.d, "sec1")  # 审读 PASS（绑定新摘要）
        patch = self._join_round(state, requests)
        self.assertEqual(patch["routing_action"], "REPAIR_SECTION")
        self.assertEqual(patch["repair_target"], "sec1")
        reason = patch["repair_reason"]
        self.assertIn("对话层预检未通过", reason)
        self.assertIn("sec1.tex:3", reason)
        self.assertNotIn("语义审读未通过", reason)


# ---------------------------------------------------------------------------
# P06：prompt 常量防漂移（写手/返修提示词 ↔ check_dialogue 常量同源）
# ---------------------------------------------------------------------------

class PromptAntiDriftTests(unittest.TestCase):
    """⑥：subagent_prompt.md 必须逐字含 check_dialogue 当前常量内容。"""

    def test_prompt_contains_current_gate_constants(self):
        with open(PROMPT_PATH, encoding="utf-8") as f:
            prompt = f.read()
        # 悬置词表（14 词逐字）
        for w in cd._SUSPENSION_WORDS:
            self.assertIn(w, prompt, "悬置词 %s 未烘焙进提示词" % w)
        # 过早收束黑名单（8 短语逐字）
        for w in cd._PREMATURE_RESOLUTION_WORDS:
            self.assertIn(w, prompt, "断言标志词 %s 未烘焙进提示词" % w)
        # 认知冲突词表（10 词逐字）
        for w in cd._CONFLICT_WORDS_LIST:
            self.assertIn(w, prompt, "冲突词 %s 未烘焙进提示词" % w)
        # 禁用宏（环境宏与裸宏两种形态）
        for macro in cd.FORBIDDEN_BEGIN_MACROS:
            self.assertIn("\\begin{%s}" % macro, prompt)
        for macro in cd.FORBIDDEN_TOKEN_MACROS:
            self.assertIn("\\%s" % macro, prompt)
        self.assertIn("\\dlgteacher", prompt)
        # speaker 轮次上限键名 + 当前数值
        self.assertIn("dialogue_max_section_turns", prompt)
        self.assertIn(str(cd.Cfg.max_section_turns), prompt)
        self.assertIn("dialogue_max_example_turns", prompt)
        self.assertIn(str(cd.Cfg.max_example_turns), prompt)
        # 放置与绑定锚点
        self.assertIn("\\section*", prompt)
        self.assertIn("% dialogue: qid=", prompt)
        for env in ("probchain", "microknowledge", "knowledgebox"):
            self.assertIn(env, prompt)
        # 自检命令与作用域入口
        self.assertIn("check_dialogue.py", prompt)
        self.assertIn("--sections", prompt)
        # T2 收尾说明：对话问题会并入同一张返修单
        self.assertIn("返修单", prompt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
