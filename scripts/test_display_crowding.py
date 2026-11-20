#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""check_numbering.check_fillin_display_crowding 的回归用例。

背景（3.1.1 现场）：学生版第 1 页右栏与教师版第 2 页的 (a)(b)(d) 行，
同一 \\[...\\] 显示公式内并列两个带长选项组的 \\fillin，选项组越过版心右
边界被裁切；而 build.py 以 300pt 为 Overfull 阈值、只记 warning，check_render
也不检查版心越界 → 该缺陷在全部门禁 pass 的情形下流到交付。本检测把
「显示行内并列多个长选项组」这一不可断行结构升级为 numbering 门禁问题，
从而按既有路由（NUMBERING_FILLIN_OPTIONS → section）派给作者返修。

覆盖：
  T01 两组长选项同处一个显示行 → 报问题（sec1 现场形态）
  T02 两组短选项（合计 < 40 字符）→ 不报（不误伤合法排布）
  T03 只一个 \\fillin（即使选项很长）→ 不报（单组可在栏内折行）
  T04 两组分别在两个显示行 → 不报
  T05 行号指向显示公式起始行（返修指错行会白跑一轮）
  T06 消息机器码可被 issues.problem_code 归到 NUMBERING_FILLIN_OPTIONS
"""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import check_numbering as CN  # noqa: E402


def crowding(text):
    problems = []
    CN.check_fillin_display_crowding("secX.tex", text, problems)
    return problems


CROWDED = (
    "\\item 计算\n"
    "\\[\n"
    "\\bm u+\\bm v=\\fillin[(-2,7,0)]{2.4cm}[(-2,7,1)/(-2,7,0)/(2,7,0)],\\qquad\n"
    "-2\\bm u=\\fillin[(-2,-4,0)]{2.4cm}[(-2,-4,1)/(-2,-4,0)/(2,4,0)].\n"
    "\\]\n"
)

SHORT = (
    "\\[\n"
    "a=\\fillin[1]{0.8cm}[1/2],\\quad b=\\fillin[3]{0.8cm}[3/4]\n"
    "\\]\n"
)

SINGLE = (
    "\\[\n"
    "\\lambda\\bm u+\\mu\\bm v=\\big(\\fillin[\\lambda\\xi_1+\\mu\\xi_2]{2.2cm}"
    "[\\lambda\\mu\\xi_1\\xi_2/\\xi_1+\\xi_2/\\lambda\\xi_1+\\mu\\xi_2]\\big)\n"
    "\\]\n"
)

SPLIT = (
    "\\[\n"
    "a=\\fillin[1]{2.4cm}[(1,2)/(1,3)/(2,3)]\n"
    "\\]\n"
    "\\[\n"
    "b=\\fillin[4]{2.4cm}[(4,5)/(4,6)/(5,6)]\n"
    "\\]\n"
)


class TestDisplayCrowding(unittest.TestCase):
    def test_t01_two_long_option_groups_in_one_display(self):
        problems = crowding(CROWDED)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("并列 2 个带选项组", problems[0])

    def test_t02_short_options_not_flagged(self):
        self.assertEqual(crowding(SHORT), [])

    def test_t03_single_fillin_not_flagged_even_if_long(self):
        self.assertEqual(crowding(SINGLE), [])

    def test_t04_groups_in_separate_displays_not_flagged(self):
        self.assertEqual(crowding(SPLIT), [])

    def test_t05_line_number_points_at_display_start(self):
        text = "% 前言\n\n" + CROWDED
        problems = crowding(text)
        self.assertTrue(problems)
        self.assertIn("secX.tex:4:", problems[0])

    def test_t06_message_maps_to_numbering_code(self):
        sys.path.insert(0, os.path.join(os.path.dirname(HERE), "workflow"))
        import issues  # noqa: E402

        problems = crowding(CROWDED)
        self.assertEqual(issues.infer_code_from_message("numbering", problems[0]),
                         "NUMBERING_FILLIN_OPTIONS")
        route = issues.CODE_ROUTES["NUMBERING_FILLIN_OPTIONS"]
        self.assertEqual(route.repair_kind, "agent")
        self.assertEqual(route.repair_target, issues.SECTION)

    # ---- V 修复：align/gather 等多行显示环境必须按“行”判定 ----
    def test_t07_align_row_with_two_long_groups_flagged(self):
        """align* 的同一行并列两组长选项 → 报（3.1.1 sec1 q1(2) 现场形态）。"""
        text = (
            "\\begin{align*}\n"
            "\\bm u+\\bm v&=\\fillin[(-2,7,0)]{2.4cm}[(-2,7,1)/(-2,7,0)/(2,7,0)],\\qquad\n"
            "\\lambda\\bm u+\\mu\\bm v&=\\fillin[\\lambda\\xi_1+\\mu\\xi_2]{2.2cm}"
            "[\\lambda\\xi_1\\xi_2/\\xi_1+\\xi_2/\\lambda\\xi_1+\\mu\\xi_2],\\\\\n"
            "\\lambda\\bm u&=\\fillin[\\lambda\\xi_1+\\mu\\xi_2]{2.2cm}"
            "[\\lambda\\xi_1\\xi_2/\\xi_1+\\xi_2/\\lambda\\xi_1+\\mu\\xi_2].\n"
            "\\end{align*}\n"
        )
        problems = crowding(text)
        self.assertEqual(len(problems), 1, problems)

    def test_t08_align_groups_on_different_rows_not_flagged(self):
        """align 两行各一组（合计字符再多）→ 不报，避免误伤正常分行排版。"""
        text = (
            "\\begin{align}\n"
            "a&=\\fillin[(1,2)]{2.4cm}[(1,2)/(1,3)/(2,3)],\\\\\n"
            "b&=\\fillin[(4,5)]{2.4cm}[(4,5)/(4,6)/(5,6)].\n"
            "\\end{align}\n"
        )
        self.assertEqual(crowding(text), [])

    def test_t09_gather_env_flagged_and_line_points_at_row(self):
        text = (
            "% 前言\n"
            "\\begin{gather*}\n"
            "x=\\fillin[(1,2,3)]{2.4cm}[(1,2,3)/(1,3,4)/(2,3,4)]\\quad "
            "y=\\fillin[(4,5,6)]{2.4cm}[(4,5,6)/(4,6,7)/(5,6,7)]\n"
            "\\end{gather*}\n"
        )
        problems = crowding(text)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("secX.tex:3:", problems[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
