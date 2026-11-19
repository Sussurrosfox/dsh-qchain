# -*- coding: utf-8 -*-
"""T: 编译失败消息必须自带定位（切片 + 行号 + 该行源码）。

背景：3.1.1 的 sec3 有一处 \\item 里多写一个 $，xelatex 只回「Missing $
inserted.」，而 build.py 原先把整条消息压成「PDF 编译失败」——返修专员
拿不到行号，连续两轮返修都没改到那一行。这里锁定新的定位行为。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build as B  # noqa: E402

SEC3_LINE3 = (r"\item 按定义，$(\bm{e}_k)_{k=1}^n$ 是 $V$ 的一组基当且仅当它"
              r" \fillin[线性无关]{1.2cm}[含零向量/线性无关/线性相关] 且 $V=$"
              r" \fillin[\mathrm{Span}(\bm{e}_k)_{k=1}^n]{2.4cm}"
              r"[\mathrm{Span}(\bm{e}_k)_{k=1}^n/\{\bm{0}\}/S 本身]$；这与后文同义。")

# TeX 回显会截断错误行，前缀以「...」示意——夹具必须照抄这个形态。
FAKE_STDOUT = (
    "This is XeTeX, Version 3.141592653-2.6-0.999995 (MiKTeX)\n"
    "(./student.tex\n"
    "LaTeX2e <2023-11-01>\n"
    "(./sec3.tex\n"
    "! Missing $ inserted.\n"
    "<inserted text>\n"
    "                $\n"
    "l.131 ...{2.4cm}[\\mathrm{Span}(\\bm{e}_k)_{k=1}^n/\\{\\bm{0}\\}/S 本身]$；这与\n"
    "No pages of output.\n"
)


class CompileDiagnosis(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        files = {
            "sec2.tex": "\\section*{II}\n第一行\n",
            "sec3.tex": "a\nb\n" + SEC3_LINE3 + "\n",
        }
        for name, body in files.items():
            with open(os.path.join(self.d, name), "w", encoding="utf-8") as f:
                f.write(body)

    def test_TA01_locates_section_and_line(self):
        desc = B.describe_tex_failure(FAKE_STDOUT, self.d, "student")
        self.assertIn("Missing $ inserted", desc)
        self.assertIn("sec3.tex:3", desc)          # 归属切片与真实行号
        self.assertIn("该行源码", desc)

    def test_TA02_collect_issue_attaches_artifact(self):
        report = {"issues": []}
        desc = B.describe_tex_failure(FAKE_STDOUT, self.d, "student")
        B.collect_issue(report, "student", "error", desc)
        item = report["issues"][0]
        self.assertEqual(item["code"], "LATEX_SYNTAX_ERROR")
        self.assertEqual(item["artifact"], "sec3.tex")   # 路由据此派定点返修

    def test_TA03_unlocated_falls_back_to_assembly_line(self):
        stdout = "! Undefined control sequence.\nl.42 \\foo\n"
        desc = B.describe_tex_failure(stdout, self.d, "teacher")
        self.assertIn("teacher.tex:42", desc)
        self.assertIn("未能归属", desc)

    def test_TA04_no_error_keeps_plain_message(self):
        self.assertEqual(B.describe_tex_failure("all good\n", self.d), "PDF 编译失败")

    def test_TA05_empty_workdir_does_not_crash(self):
        desc = B.describe_tex_failure(FAKE_STDOUT, "", "student")
        self.assertIn("Missing $ inserted", desc)

    def test_TA06_truncated_snippet_still_matches(self):
        """TeX 截断后只剩尾段时，仍要能靠尾段反查到切片。"""
        line = "x" * 120
        with open(os.path.join(self.d, "sec9.tex"), "w", encoding="utf-8") as f:
            f.write("one\n" + line + "$tail 后文\n")
        stdout = ("! Missing $ inserted.\n"
                  "l.77 ...x" + "x" * 20 + "$tail 后文\n")
        desc = B.describe_tex_failure(stdout, self.d, "student")
        self.assertIn("sec9.tex:2", desc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
