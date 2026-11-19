#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
test_math_fillin_split.py — 数学段内嵌 \fillin 的拆分与切点配平回归

事故背景（3.1.1 学案 T3 渲染门禁三连失败）：
  学生/教师版 HTML 报「.qc-math 含 KaTeX 不支持的宏 \fillin, \middle,
  \subsetneqq」「选项按钮 180 < 源级 231」「槽位 span 60 != \fillin 77」。
  真因三条，全在 tex2cards 的数学段处理：

  1) 只有 $...$ 分支拆内嵌 \fillin，\[...\] 与 \(...\) 两支直接把整段
     交给 math_span_html：展示公式里的填空被塞进 qc-math，KaTeX 报
     Undefined control sequence: \fillin，公式与槽位一起丢。
  2) 切点处未配平的定界符使两段公式各自语法错误
     （`\Big(\ \fillin...\ \Big)` 被切成两截，各自缺一半括号）。
  3) \fillin 的答案/选项参数里自带 $...$（如 `\fillin[$W_{\bm v}$]...`），
     旧的数学段结束扫描把参数内的 $ 当作定界符，整段被截断。

  另配 KATEX_MACROS 白名单补齐（\middle / \subsetneqq 等随包 KaTeX
  0.16.9 其实原生支持，此前被判“不支持”属假阳性）。
"""

import os
import sys
import unittest

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import check_render  # noqa: E402
import math_fragments  # noqa: E402
import tex2cards  # noqa: E402

BIG_PAREN_TEX = r"""填写：\[
\bm{u}=\sum_{k=1}^m\Big(\ \fillin[-\lambda_k\lambda_{m+1}^{-1}]{2.4cm}[-\lambda_k\lambda_{m+1}^{-1}/\lambda_k\lambda_{m+1}^{-1}]\ \Big)\bm{v}_k
\]"""

DOLLAR_IN_ARGS_TEX = (
    r"""若 $\mathrm{Span}(\bm v)=\fillin[$W_{\bm v}$]{2.0cm}"""
    r"""[$W_{\bm v}$/$\{\bm 0\}$]$. 结束。""")

LEFT_BRACE_TEX = (
    r"""\[ \left\{ \fillin[\bm 0]{1cm}[\bm 0/\bm v] \;\middle|\; """
    r"""x\in V \right\} \]""")

TWO_SLOTS_TEX = (
    r"""\[ (a,b)=\fillin[\tfrac{a+b}{2}]{1.6cm}[\tfrac{a+b}{2}/a+b]\,\bm f_1"""
    r"""+\fillin[\tfrac{a-b}{2}]{1.6cm}[\tfrac{a+b}{2}/\tfrac{a-b}{2}] \]""")


def _render(tex, prefix="t"):
    ctx = tex2cards.InlineCtx(prefix)
    html = tex2cards.inline_to_html(tex, ctx)
    return html, ctx


class TestMathFillinSplit(unittest.TestCase):
    def _katex(self, html, name="t"):
        frags = math_fragments.extract_math_fragments(html, source=name)
        return math_fragments.validate_fragments(frags)

    def test_t01_display_math_fillin_is_split(self):
        r"""T01 \[...\] 里的 \fillin 必须拆成槽位，且不算解析失败。"""
        html, ctx = _render(BIG_PAREN_TEX, "sec3-03")
        self.assertEqual(len(ctx.slots), 1, "展示公式里的填空槽位被丢弃")
        self.assertEqual(ctx.issues, [])
        self.assertIn('class="qc-slot"', html)

    def test_t01b_no_fillin_inside_math_span(self):
        r"""T01b 逐个数 qc-math 段：任何段内都不得出现 \fillin 源码。"""
        html, _ = _render(BIG_PAREN_TEX, "sec3-03")
        for fr in math_fragments.extract_math_fragments(html, source="sec3-03"):
            self.assertNotIn("\\fillin", fr.text)

    def test_t02_split_points_balance_delimiters(self):
        r"""T02 切点自动补空定界符：两段公式都能通过 KaTeX 严格校验。"""
        html, _ = _render(BIG_PAREN_TEX, "sec3-03")
        res = self._katex(html, "sec3-03")
        self.assertEqual(res["status"], "ok", res.get("failures"))
        self.assertEqual(res["failures"], [])
        joined = "".join(fr.text for fr in
                         math_fragments.extract_math_fragments(html))
        self.assertIn("\\Big.", joined.replace(" ", ""),
                      "左侧段应补空定界符 \\Big. 以配平 \\Big(")

    def test_t03_left_brace_env_is_not_blocked(self):
        r"""T03 \left\{ … \right\} 里的 \fillin 也要拆（曾因定界符字符分组漏字被卡）。"""
        html, ctx = _render(LEFT_BRACE_TEX, "secX")
        self.assertEqual(len(ctx.slots), 1)
        res = self._katex(html, "secX")
        self.assertEqual(res["status"], "ok", res.get("failures"))

    def test_t04_fillin_args_may_contain_dollar(self):
        r"""T04 \fillin 的答案/选项参数里自带 $...$ 时不得截断数学段。"""
        html, ctx = _render(DOLLAR_IN_ARGS_TEX, "sec1-05")
        self.assertEqual(len(ctx.slots), 1)
        self.assertEqual(ctx.issues, [])
        self.assertNotIn("\\fillin", html)
        self.assertTrue(ctx.slots[0]["options"], "选项应完整解析出三段")

    def test_t05_two_slots_in_one_display_formula(self):
        r"""T05 同一展示公式里两个填空：槽位与选项都不丢。"""
        html, ctx = _render(TWO_SLOTS_TEX, "sec3-04")
        self.assertEqual(len(ctx.slots), 2)
        self.assertEqual(sum(len(s["options"]) for s in ctx.slots), 4)
        res = self._katex(html, "sec3-04")
        self.assertEqual(res["status"], "ok", res.get("failures"))

    def test_t06_delimiters_without_fillin_untouched(self):
        r"""T06 无 \fillin 的公式不被切分（避免无谓改写观感）。"""
        tex = r"""$(\bm v_k)_{k=1}^m$ 与 $\{\bm v_k\mid k\in\{1,\dots,m\}\}$ 无关。"""
        html, ctx = _render(tex, "sec1-01")
        self.assertEqual(ctx.slots, [])
        self.assertEqual(ctx.issues, [])
        res = self._katex(html, "sec1-01")
        self.assertEqual(res["status"], "ok", res.get("failures"))

    def test_t07_katex_whitelist_covers_set_and_delimiter_macros(self):
        r"""T07 白名单补齐：\middle/\subsetneqq 等不应再被判“KaTeX 不支持”。"""
        for cmd in ("middle", "subsetneqq", "supsetneqq", "nsubseteq",
                    "leqslant", "geqslant", "xlongequal"):
            self.assertIn(cmd, check_render.KATEX_MACROS,
                          "\\%s 已随包 KaTeX 支持，白名单缺漏会误判整节返修"
                          % cmd)


if __name__ == "__main__":
    unittest.main(verbosity=2)
