#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""XC：跨切片一致性门禁的用例。

事故背景（2026-11-20 交付件）：五节内容各自验收只审本片，
  * sec3 把节序号 III 改成 IV 与 sec4 撞成 I→II→III→IV→IV；
  * 节序号漂移后正文「§ II」指向了别的节；
  * 同一术语在两节各建一张定义卡；
  * 页首主标题是课程编号、首节标题是教材节号，两者对不上也无人过问。
本门禁只判可机械核对的部分，语义矛盾在 evidence.not_covered 里如实声明。
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
if PLUGIN not in sys.path:
    sys.path.insert(0, PLUGIN)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import check_consistency as xc  # noqa: E402


def write(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class ConsistencyTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="qcxcons")
        self.addCleanup(lambda: shutil.rmtree(self.dir, True))

    def _project(self, sections, config=None):
        """sections: [(标题, 正文)]，按顺序写成 sec0.tex…"""
        inputs = "".join("\\input{sec%d}" % i for i in range(len(sections)))
        write(os.path.join(self.dir, "main.tex"),
              "\\documentclass{article}\n\\begin{document}\n%s\n"
              "\\end{document}\n" % inputs)
        for i, (title, body) in enumerate(sections):
            write(os.path.join(self.dir, "sec%d.tex" % i),
                  "\\section*{%s}\n%s\n" % (title, body))
        if config is not None:
            write(os.path.join(self.dir, "config.yaml"), config)

    def _run(self):
        return xc.run(self.dir)

    # ---- XC-01 跨切片节号引用 ----
    def test_valid_section_ref_passes(self):
        self._project([("I 甲", "详见 § II。"), ("II 乙", "内容。")])
        problems, _warnings, _f, _n = self._run()
        self.assertEqual(problems, [])

    def test_dangling_section_ref_is_error(self):
        # 事故原形：节序号漂移后正文「§ IV」不再存在
        self._project([("I 甲", "详见 § IV。"), ("II 乙", "内容。")])
        problems, _w, _f, _n = self._run()
        self.assertTrue(any("悬空引用" in p for p in problems), problems)

    def test_self_reference_is_warning(self):
        self._project([("I 甲", "本节见 § I。"), ("II 乙", "内容。")])
        problems, warnings, _f, _n = self._run()
        self.assertEqual(problems, [])
        self.assertTrue(any("指向本节自身" in w for w in warnings), warnings)

    def test_invalid_roman_ref_is_error(self):
        self._project([("I 甲", "详见 § IIII。"), ("II 乙", "内容。")])
        problems, _w, _f, _n = self._run()
        self.assertTrue(any("不是合法节号" in p for p in problems), problems)

    def test_arabic_section_ref_supported(self):
        self._project([("1 甲", "详见 § 2。"), ("2 乙", "内容。")])
        problems, _w, _f, _n = self._run()
        self.assertEqual(problems, [])

    # ---- XC-02 相对指代越界 ----
    def test_prev_in_first_section_is_error(self):
        self._project([("I 甲", "上一节已经证明……"), ("II 乙", "内容。")])
        problems, _w, _f, _n = self._run()
        self.assertTrue(any("不存在上一节" in p for p in problems), problems)

    def test_next_in_last_section_is_error(self):
        self._project([("I 甲", "内容。"), ("II 乙", "下一节讨论坐标。")])
        problems, _w, _f, _n = self._run()
        self.assertTrue(any("不存在下一节" in p for p in problems), problems)

    def test_relative_refs_inside_are_fine(self):
        self._project([("I 甲", "下一节讨论线性相关。"),
                       ("II 乙", "上一节给出了子空间。")])
        problems, _w, _f, _n = self._run()
        self.assertEqual(problems, [])

    # ---- XC-03/05 术语卡重复 ----
    def test_duplicate_definition_term_is_warning(self):
        self._project([
            ("I 甲", "\\begin{definition}[秩]\n定义一。\n\\end{definition}"),
            ("II 乙", "\\begin{definition}[秩]\n定义二。\n\\end{definition}"),
        ])
        problems, warnings, _f, _n = self._run()
        self.assertEqual(problems, [])
        self.assertTrue(any("重复定义/前置同一个术语「秩」" in w
                            for w in warnings), warnings)

    def test_generic_box_title_is_exempt(self):
        # 「本节结论」每节一张属正常复现，不得报重复
        self._project([
            ("I 甲", "\\begin{knowledgebox}[本节结论]\n一。\n\\end{knowledgebox}"),
            ("II 乙", "\\begin{knowledgebox}[本节结论]\n二。\n\\end{knowledgebox}"),
        ])
        _p, warnings, _f, _n = self._run()
        self.assertFalse(any("重复定义" in w for w in warnings), warnings)

    def test_comment_blocks_do_not_count(self):
        self._project([
            ("I 甲", "% § IV 悬空引用写在注释里\n正文。"),
            ("II 乙", "内容。"),
        ])
        problems, _w, _f, _n = self._run()
        self.assertEqual(problems, [])

    # ---- XC-04 主标题口径 ----
    def test_main_title_mismatch_is_warning(self):
        self._project(
            [("I § 3.1.1 子空间与基", "正文。"), ("II 线性相关", "内容。")],
            config="main_title: LA.2.1.1 线性空间\nmain_subtitle: ''\n")
        _p, warnings, _f, _n = self._run()
        self.assertTrue(any("主标题口径对不上" in w for w in warnings), warnings)

    def test_main_subtitle_reconciles_titles(self):
        # 真实工程形态：主标题=课程编号，副标题写明对应教材节号
        self._project(
            [("I \\quad § 3.1.1 子空间与基", "正文。"), ("II 线性相关", "内容。")],
            config=("main_title: LA.2.1.1 线性空间\n"
                    "main_subtitle: 对应教材 § 3.1.1 子空间与基\n"))
        problems, warnings, _f, _n = self._run()
        self.assertEqual(problems, [])
        self.assertFalse(any("主标题口径" in w for w in warnings), warnings)

    # ---- 报告与命令行 ----
    def test_report_declares_scope_limit(self):
        self._project([("I 甲", "正文。"), ("II 乙", "内容。")])
        report_path = os.path.join(self.dir, ".pd", "reports", "xc.json")
        old_argv = sys.argv
        sys.argv = ["check_consistency.py", self.dir, "--json", report_path]
        try:
            code = xc.main()
        finally:
            sys.argv = old_argv
        self.assertEqual(code, 0)
        with open(report_path, encoding="utf-8") as f:
            report = json.load(f)
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["tool"], "check_consistency.py")
        self.assertTrue(any("语义级断言互相矛盾" in s
                            for s in report["evidence"]["not_covered"]))
        self.assertEqual(report["evidence"]["section_numbers"]["sec1.tex"], 2)

    def test_fail_exit_code_when_dangling(self):
        self._project([("I 甲", "详见 § IX。"), ("II 乙", "内容。")])
        old_argv = sys.argv
        sys.argv = ["check_consistency.py", self.dir]
        try:
            code = xc.main()
        finally:
            sys.argv = old_argv
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
