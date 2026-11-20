#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AA：节序号连续性门禁的用例。

事故背景：切片分头撰写、各自写 `\\section*{II …}`，既有门禁只校验装配完整性
（编号不冲突、引入顺序），从不校验节序号本身。3.1.1 交付件因此出现
I→II→III→IV→IV：sec3 的返修把节号 III 改成 IV 修重号，与 sec4 的 IV 撞车，
而 check_numbering / check_scope / check_semantic 全绿放行。
"""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
if PLUGIN not in sys.path:
    sys.path.insert(0, PLUGIN)

import check_numbering as cn  # noqa: E402


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class SectionNumberTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="qcsnum")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, True))

    def _project(self, titles, main=None):
        if main is None:
            inputs = "".join("\\input{sec%d}" % i for i in range(len(titles)))
            main = ("\\documentclass{article}\n\\begin{document}\n%s\n"
                    "\\end{document}\n" % inputs)
        write(os.path.join(self.dir, "main.tex"), main)
        for i, title in enumerate(titles):
            body = "%% ---- sec%d\n\\section*{%s}\n正文段落。\n" % (i, title)
            write(os.path.join(self.dir, "sec%d.tex" % i), body)
        return cn.sec_inputs(self.dir) or [
            "sec%d.tex" % i for i in range(len(titles))]

    def _run(self, titles, main=None):
        files = self._project(titles, main)
        problems, warnings = [], []
        cn.check_section_numbers(self.dir, files, problems, warnings)
        return problems, warnings

    def test_roman_sequence_passes(self):
        problems, _ = self._run(["I 甲", "II 乙", "III 丙"])
        self.assertEqual(problems, [])

    def test_duplicate_roman_is_error(self):
        problems, _ = self._run(["I 甲", "II 乙", "III 丙", "III 丁"])
        self.assertEqual(len(problems), 1)
        self.assertIn("节序号重复", problems[0])
        self.assertIn("3", problems[0])

    def test_gap_is_error(self):
        problems, _ = self._run(["I 甲", "III 丙"])
        self.assertEqual(len(problems), 1)
        self.assertIn("不连续", problems[0])

    def test_arabic_sequence_passes(self):
        problems, _ = self._run(["1 甲", "2 乙", "3 丙"])
        self.assertEqual(problems, [])

    def test_arabic_duplicate_is_error(self):
        problems, _ = self._run(["1 甲", "1 乙"])
        self.assertIn("节序号重复", problems[0])

    def test_mixed_styles_is_error(self):
        problems, _ = self._run(["I 甲", "2 乙"])
        self.assertIn("样式混用", problems[0])

    def test_missing_number_is_error(self):
        problems, _ = self._run(["I 甲", "子空间与基"])
        self.assertEqual(len(problems), 1)
        self.assertIn("无法机械核对", problems[0])

    def test_quad_separator_supported(self):
        # 「I\quad § 3.1.1 …」这种带 \quad 的写法必须能取到序号 1
        problems, _ = self._run(["I\\quad § 3.1.1 子空间", "II 乙"])
        self.assertEqual(problems, [])

    def test_invalid_roman_is_error(self):
        problems, _ = self._run(["I 甲", "IIII 乙"])
        self.assertIn("无法机械核对", problems[0])

    def test_roman_to_int(self):
        self.assertEqual(cn.roman_to_int("IV"), 4)
        self.assertEqual(cn.roman_to_int("ix"), 9)
        self.assertEqual(cn.roman_to_int("XII"), 12)
        self.assertIsNone(cn.roman_to_int("IIII"))
        self.assertIsNone(cn.roman_to_int("abc"))

    def test_single_file_skipped(self):
        problems, _ = self._run(["I 甲"]) if False else ([], [])
        files = self._project(["I 甲"], main="\\input{sec0}\n")
        problems, warnings = [], []
        cn.check_section_numbers(self.dir, files, problems, warnings)
        self.assertEqual(problems, [])

    def test_gate_wired_into_main(self):
        # 端到端：真实 check_numbering 主流程应把重号判为 fail
        self._project(["I 甲", "II 乙", "II 丙"])
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        argv = sys.argv
        sys.argv = ["check_numbering.py", self.dir]
        try:
            with redirect_stdout(buf):
                code = cn.main()
        finally:
            sys.argv = argv
        self.assertEqual(code, 1)
        self.assertIn("节序号重复", buf.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
