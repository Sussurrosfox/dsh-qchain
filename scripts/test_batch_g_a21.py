r"""批次 G / A21：检修报告③ 门禁修复的回归钉（2026-11-19 检修批）。

钉住的行为（各自对应修复项）：
  * H2  check_numbering 幽灵换行——\fillin 选项问题的行号必须与真实
        文件行号一致（旧实现 readlines 行尾 \n + join 再叠一个换行，
        lineno=text.count("\n") 恒错位 ≈2N-1，返修指引指错行）；
  * m5  numbering / pedagogy / dialogue 三处"无 main.tex 退化路径"
        均须排除 sec_template.tex（模板不是内容切片）；
  * H3  check_pedagogy 读切片按行剥注释——注释掉的 knowledgebox 不再
        抵消"缺失章节末知识总结框"判定（作者不能用一行注释绕过门禁）；
  * m3  has_numeric 两出口判定一致——算例关键词+数字通道命中后，
        通用分支不再重复告警（旧实现同切片放行+告警自相矛盾）；
  * M3/M4  check_dialogue coverage 承接行 / qid 登记 token 级匹配
        （sec1⊂sec10、sec1-q1⊂sec1-q10 不再误判"已登记"漏检）；
  * M11  对话答案泄露扫描覆盖多小问题的全部嵌套子问（旧实现在
        第一个嵌套 \item 截断题目块，后半小问答案全数漏检）。

用法：python -B -m pytest scripts/test_batch_g_a21.py -q
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import check_dialogue as cd   # noqa: E402
import check_numbering as cn  # noqa: E402
import check_pedagogy as cp   # noqa: E402

PY = sys.executable


class _Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="qchain-a21-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, name, content):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            f.write(content)


# ─────────────────── H2：幽灵换行行号失真 ───────────────────

class TestNumberingLinenoFaithful(_Tmp):
    def test_fillin_problem_reports_true_line(self):
        tex = "\n".join([
            "\\section*{第一节}",
            "\\begin{probchain}",
            "% 注释行：strip 后无尾换行，旧 join 实现的行号从此漂移",
            "\\item 填空：\\fillin[B]{1cm}[a/b/]",
            "\\end{probchain}",
        ]) + "\n"
        self.write("sec1.tex", tex)
        problems, warnings = [], []
        cn.check_file(self.dir, "sec1.tex", problems, warnings, {})
        # \fillin 位于真实第 4 行；旧幽灵换行实现在这里报 6
        self.assertTrue(
            any("sec1.tex:4" in p and "选项存在空项" in p for p in problems),
            problems)
        self.assertFalse(
            any("sec1.tex:6" in p for p in problems), problems)

    def test_lineno_exact_after_plain_lines(self):
        tex = "\n".join([
            "\\section*{S}",
            "\\begin{probchain}",
            "\\item 甲。",
            "\\item 乙。",
            "\\item \\fillin[答案]{1cm}[a/b]",   # 第 5 行：选项数 < 3
            "\\end{probchain}",
        ]) + "\n"
        self.write("sec2.tex", tex)
        problems, warnings = [], []
        cn.check_file(self.dir, "sec2.tex", problems, warnings, {})
        self.assertTrue(
            any("sec2.tex:5" in p and "至少 3 个" in p for p in problems),
            problems)


# ─────────────── m5：退化路径排除 sec_template.tex ───────────────

class TestDegradedPathExcludesTemplate(_Tmp):
    def test_numbering_degraded_inputs_exclude_template(self):
        self.write("sec1.tex", "\\section*{S}\n\\begin{probchain}\n"
                   "\\item 甲。\n\\end{probchain}\n")
        self.write("sec_template.tex", "% 模板不是内容切片\n")
        out = os.path.join(self.dir, "report.json")
        subprocess.run(
            [PY, "-X", "utf8", os.path.join(HERE, "check_numbering.py"),
             self.dir, "--json", out],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace")
        with open(out, encoding="utf-8") as f:
            report = json.load(f)
        # 只钉退化路径的扫描清单：模板不是内容切片，绝不能进 files
        # （内容合规性问题与本钉无关，exit code 不作断言）
        self.assertEqual(report["scope"]["files"], ["sec1.tex"])

    def test_pedagogy_degraded_inputs_exclude_template(self):
        self.write("sec1.tex",
                   r"\begin{microknowledge}[记号]记 $x$。" + "\n"
                   "\\begin{probchain}\n\\item 计算 $(3,4)$。\n\\end{probchain}\n"
                   r"\begin{knowledgebox}[本节结论]略。\end{knowledgebox}" + "\n")
        self.write("sec_template.tex", "% 模板不是内容切片\n")
        files, problems, warnings, stats = cp.scan_project_pedagogy(self.dir)
        self.assertEqual(files, ["sec1.tex"])
        self.assertFalse(
            any("sec_template.tex" in p for p in problems), problems)


# ─────────────── H3：注释掉的教学动作不算数 ───────────────

class TestPedagogyCommentStripping(_Tmp):
    def test_commented_knowledgebox_does_not_satisfy_gate(self):
        tex = "\n".join([
            r"\begin{microknowledge}[记号]记 $x$。\end{microknowledge}",
            "\\begin{probchain}",
            "\\item 计算 $(3,4)$ 与原点 $(0,0)$ 的距离。",
            "\\end{probchain}",
            "% \\begin{knowledgebox}[本节结论]",
            "% 被注释掉的知识总结框不算教学动作",
            "% \\end{knowledgebox}",
        ]) + "\n"
        self.write("sec1.tex", tex)
        files, problems, warnings, stats = cp.scan_project_pedagogy(self.dir)
        # 注释行剥除后：学生可见区无 knowledgebox → 缺失判定必须照常触发
        self.assertTrue(
            any("缺失章节末知识总结框" in p for p in problems), problems)
        self.assertEqual(stats["sec1.tex"]["knowledgebox_count"], 0)

    def test_real_knowledgebox_still_passes(self):
        tex = "\n".join([
            r"\begin{microknowledge}[记号]记 $x$。\end{microknowledge}",
            "\\begin{probchain}",
            "\\item 计算 $(3,4)$ 与原点 $(0,0)$ 的距离。",
            "\\end{probchain}",
            r"\begin{knowledgebox}[本节结论]距离公式。\end{knowledgebox}",
        ]) + "\n"
        self.write("sec1.tex", tex)
        files, problems, warnings, stats = cp.scan_project_pedagogy(self.dir)
        self.assertFalse(
            any("缺失章节末知识总结框" in p for p in problems), problems)
        self.assertEqual(stats["sec1.tex"]["knowledgebox_count"], 1)


# ─────────────── m3：has_numeric 两出口一致 ───────────────

class TestPedagogyNumericConsistency(unittest.TestCase):
    def test_keyword_digit_channel_not_rewarned(self):
        """算例关键词+数字通道命中 has_numeric 后，通用分支不再告警。

        旧实现 elif not RE_NUMERIC_EXAMPLE.search(text)：$x=2$ 不匹配
        RE_NUMERIC_EXAMPLE 的四种子模式，但"试算"+数字已让 has_numeric
        为真——核心分支放行、通用分支照告警，同切片自相矛盾。
        """
        problems, warnings = [], []
        text = ("\\begin{probchain}\n"
                "\\item 试算 $x=2$ 时代的值：\\fillin[4]{1cm}\n"
                "\\end{probchain}\n")
        cp.check_pedagogy_slice("secx", text, problems, warnings)
        for bucket in (problems, warnings):
            self.assertFalse(
                any("演练算例" in msg for msg in bucket), bucket)


# ─────────────── M3/M4：coverage 承接 token 级匹配 ───────────────

_CONFIG = ("dialogue_enabled: true\n"
           "dialogue_section_opening: true\n"
           "dialogue_example_opening: true\n"
           "dialogue_require_coverage_hook: true\n"
           "dialogue_max_section_turns: 8\n"
           "dialogue_max_example_turns: 8\n")

# 满足悬置/冲突密度等全部其余规则的合规小节（不引入无关噪音）
_SEC_TEX = "\n".join([
    "\\section*{第一节}",
    "\\begin{sectiondialogue}[交换两列，值变不变]",
    "\\speaker{$\\Psi$}{两个矩阵为何偏偏不一样？难道只是记号？}",
    "\\speaker{$\\gamma$}{未必，我们动笔验算一下？}",
    "\\end{sectiondialogue}",
    "% dialogue: qid=sec1-q1",
    "\\begin{exampledialogue}[引例]",
    "\\speaker{$\\Psi$}{这题的分子凭什么记得住？}",
    "\\speaker{$\\gamma$}{未必，我们代入验算？}",
    "\\end{exampledialogue}",
    "\\begin{probchain}",
    "% qid: sec1-q1",
    "\\item \\qtype{进入题} 计算分子。",
    "\\begin{solution}略。\\end{solution}",
    "\\end{probchain}",
]) + "\n"

# 模板里故意放一个坏绑定：若退化路径误扫模板，必产 sec_template.tex 问题
_TEMPLATE_TEX = ("% dialogue: qid=tpl-q9\n"
                 "\\begin{exampledialogue}\n"
                 "\\speaker{A}{难道错位了？为何？}\n"
                 "\\end{exampledialogue}\n")

# 只登记了 sec10 与 sec1-q10 —— sec1 与 sec1-q1 都是子串级"伪命中"
_COV_SUBSTRING_TRAP = ("# 对话承接\n"
                       "- dialogue-hook sec10 交换引入\n"
                       "- sec1-q10 引例对话\n")
_COV_PROPER = ("# 对话承接\n"
               "- dialogue-hook sec1 交换引入\n"
               "- sec1-q1 引例\n")


class TestDialogueCoverageTokenMatch(_Tmp):
    def _check_with_coverage(self, cov):
        self.write("config.yaml", _CONFIG)
        self.write("sec1.tex", _SEC_TEX)
        self.write("sec_template.tex", _TEMPLATE_TEX)
        self.write("coverage-map.md", cov)
        return cd.check(self.dir)[0]

    def test_substring_trap_does_not_count_as_registered(self):
        problems = self._check_with_coverage(_COV_SUBSTRING_TRAP)
        self.assertTrue(
            any("缺少本小节的 dialogue-hook 承接记录" in p for p in problems),
            problems)
        self.assertTrue(
            any("未在 coverage-map.md 登记" in p for p in problems),
            problems)

    def test_proper_registration_passes_and_template_not_scanned(self):
        problems = self._check_with_coverage(_COV_PROPER)
        self.assertFalse(
            any("缺少本小节的 dialogue-hook 承接记录" in p for p in problems),
            problems)
        self.assertFalse(
            any("未在 coverage-map.md 登记" in p for p in problems),
            problems)
        # m5（dialogue 侧）：模板不是内容切片，退化路径不得扫它
        self.assertFalse(
            any("sec_template.tex" in p for p in problems), problems)


# ─────────────── M11：嵌套小问的答案全数纳入泄露扫描 ───────────────

_NESTED_TEX = "\n".join([
    "% dialogue: qid=sec1-q1",
    "\\begin{exampledialogue}[引例]",
    "\\speaker{$\\Psi$}{第二小问算出来就是 $7+5$。}",
    "\\end{exampledialogue}",
    "\\begin{probchain}",
    "% qid: sec1-q1",
    "\\item \\qtype{综合题} 两小问：",
    "\\begin{enumerate}",
    "\\item (a) 先算：\\fillin[4]{1cm}[4/5/6]",
    "\\item (b) 再算：\\fillin[7+5]{1cm}[7+5/8/9]",
    "\\end{enumerate}",
    "\\end{probchain}",
]) + "\n"


class TestDialogueNestedSubpartLeak(_Tmp):
    def _leak_problems(self, tex):
        self.write("sec1.tex", tex)
        s = cd.scan_file(self.dir, "sec1.tex")
        with open(os.path.join(self.dir, "sec1.tex"), encoding="utf-8") as f:
            lines = f.readlines()
        problems = []
        cd.check_fillin_leak("sec1.tex", s, lines, problems)
        return problems

    def test_second_subpart_answer_scanned_for_leak(self):
        """旧实现在第一个嵌套 \\item 截断题目块——(b) 小问的 7+5 全数漏检。"""
        problems = self._leak_problems(_NESTED_TEX)
        self.assertTrue(
            any("dialogue-answer-leak" in p and "7+5" in p for p in problems),
            problems)

    def test_clean_speech_no_leak(self):
        tex = _NESTED_TEX.replace("$7+5$。", "$x+y$。")
        problems = self._leak_problems(tex)
        self.assertFalse(
            any("dialogue-answer-leak" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main(verbosity=2)
