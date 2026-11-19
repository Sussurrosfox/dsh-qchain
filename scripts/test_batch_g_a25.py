r"""批次 G / A25：compare_versions 选项区“字形骨架”容错掩蔽与降级。

事故：3.1.1 学案 T3 卡在 compare REVIEW，两条疑似项（CMP-03c06c3d116d /
CMP-c250671ef8ec）都是假阳性——学生版 PDF 里命中的“泄露文本”其实就印在
该空自己的选项组括号内：

    这一步的依据是：（某个Wi含0/W≠∅/每个Wi都含0）

A23 已把选项区掩蔽做成“整组字面串 replace”，但源里 `$W\ne\varnothing$`
经 normalize_answer 只剩 `W`（\\ne\\varnothing 被当命令剥掉），而 PDF
渲染成 `W≠∅` —— 字面串永远对不上，掩蔽必然失效；另外排版还会把后文
段落并进最后一个分项（`…/非空/3.先算…Wi⊂W）`），整组等值比对同样失效。

本测试钉住四条：
  1. option_skeletons 用“只留字/字母/数字”的骨架，渲染差异（≠∅）不再影响判等；
  2. mask_option_groups 能抹掉字形有差、或末项混入排版噪声的整组选项区；
  3. inside_option_group 对“落在选项组括号内”的命中给出结构证据（≥2 项对上）；
  4. **正文里单独出现的答案仍然不算选项区命中**（C2 红线：不因容错而放过真泄露）。
"""
import os
import sys
import unittest

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import compare_versions as cv  # noqa: E402

SEC = r"""% qid: sec1-q2
\section*{第一节}

\begin{probchain}
\begin{enumerate}
\item 下列哪条不是子空间的条件？\fillin[每个 $W_i$ 都含 $\bm 0$]{2.4cm}
[某个 $W_i$ 含 $\bm 0$/$W\ne\varnothing$/每个 $W_i$ 都含 $\bm 0$]
\item 若 $W$ 对加法封闭呢？\fillin[对加法封闭]{2.0cm}
[仅对数乘封闭/对加法封闭/非空]
\item 再问一档：\fillin[对加法和数乘封闭]{2.4cm}
[对加法和数乘封闭/非空/$W_i\subset W$]
\end{enumerate}
\end{probchain}
"""


class TestA25OptionSkeletonMask(unittest.TestCase):
    def test_option_skeletons_survive_render_glyphs(self):
        sets = cv.option_skeletons(SEC)
        self.assertEqual(len(sets), 3)
        joined = [s for s in sets]
        self.assertTrue(any("每个Wi都含0" in s for s in joined),
                        "数学选项归一化后应保留字/字母/数字骨架")
        self.assertTrue(any("W" in s and "某个Wi含0" in s for s in joined))

    def test_mask_whole_group_even_if_glyphs_differ(self):
        r"""PDF 形态 `（某个Wi含0/W≠∅/每个Wi都含0）`：字面不等，骨架相等 → 仍掩蔽。"""
        text = "依据是：（某个Wi含0/W≠∅/每个Wi都含0）可表示为整数线性组合。"
        sets = cv.option_skeletons(SEC)
        out = cv.mask_option_groups(text, sets)
        self.assertNotIn("每个Wi都含0", out)
        self.assertIn("可表示为整数线性组合", out, "选项区以外的正文必须原样保留")

    def test_mask_group_with_tail_noise(self):
        r"""排版把后文并进末项（`…/非空/3.先算…Wi⊂W）`）时也要掩蔽。"""
        text = "则αu∈Wi由Wi（对加法和数乘封闭/非空/3.先算具体向量组的表出。Wi⊂W）得到，从而αu∈W。"
        sets = cv.option_skeletons(SEC)
        out = cv.mask_option_groups(text, sets)
        self.assertNotIn("对加法和数乘封闭/非空", out)
        self.assertIn("从而αu∈W", out)

    def test_untouched_when_no_group_matches(self):
        text = "（甲/乙/丙）与本题无关。"
        out = cv.mask_option_groups(text, cv.option_skeletons(SEC))
        self.assertEqual(out, text)


class TestA25InsideOptionGroup(unittest.TestCase):
    def setUp(self):
        self.groups = cv.option_groups(SEC)

    def test_hit_inside_group_is_flagged_visible(self):
        flat = "这一步的依据是：（某个Wi含0/W≠∅/每个Wi都含0）可表示为整数线性组合。"
        idx = flat.find("每个Wi都含0")
        self.assertTrue(cv.inside_option_group(flat, idx, "每个Wi都含0", self.groups))

    def test_hit_inside_group_with_tail_noise(self):
        flat = "则αu∈Wi由Wi（对加法和数乘封闭/非空/3.先算具体向量组的表出。Wi⊂W）得到。"
        idx = flat.find("对加法和数乘封闭")
        self.assertTrue(cv.inside_option_group(flat, idx, "对加法和数乘封闭", self.groups))

    def test_real_leak_in_stem_is_not_option_region(self):
        r"""C2 红线：正文里单蹦的答案不得被误判成“印在选项组里”。"""
        flat = "由子空间定义可知，每个Wi都含0，故 0∈W，这与假设矛盾。"
        idx = flat.find("每个Wi都含0")
        self.assertFalse(cv.inside_option_group(flat, idx, "每个Wi都含0", self.groups))

    def test_leak_inside_unrelated_parentheses_not_excused(self):
        r"""括号里只有答案本身、对不上同组干扰项 → 不算选项区（防借容错洗白）。"""
        flat = "（每个Wi都含0）"
        idx = flat.find("每个Wi都含0")
        self.assertFalse(cv.inside_option_group(flat, idx, "每个Wi都含0", self.groups))

    def test_hit_with_nested_parens_inside_option_text(self):
        r"""选项正文自身带小括号（`gcd(a,b)`）时不得因括号嵌套而漏判。"""
        flat = ("特别地，gcd(a,b)每个Wi都含0）可表示为整数线性组合。"
                "此处（某个Wi含0/gcd(a,b)W≠∅/每个Wi都含0）为选项组。")
        idx = flat.rfind("每个Wi都含0")
        self.assertTrue(cv.inside_option_group(flat, idx, "每个Wi都含0", self.groups))

    def test_unterminated_group_still_recognised(self):
        r"""分栏/换行切断导致外层闭括号丢失时，仍按斜杠分项认定选项区。"""
        flat = "至此W是子空间。（对加法和数乘封闭/非空/3.先算两个具体向量组的表出（矩阵乘法尚未讲授"
        idx = flat.find("对加法和数乘封闭")
        self.assertTrue(cv.inside_option_group(flat, idx, "对加法和数乘封闭", self.groups))

    def test_any_inside_option_group_scans_later_occurrence(self):
        r"""同一答案在页面上多处出现时，任一处在选项区即认定设计可见。"""
        flat = ("由子空间定义可知，对加法和数乘封闭意味着 αu+βv∈W。"
                "再看（对加法和数乘封闭/非空/Wi⊂W）这一组选项。")
        self.assertTrue(cv.any_inside_option_group(flat, "对加法和数乘封闭", self.groups))

    def test_any_inside_option_group_keeps_c2_red_line(self):
        r"""C2 红线：通篇没有选项区时，正文里的答案一律不豁免。"""
        flat = "由子空间定义可知，对加法和数乘封闭意味着 αu+βv∈W，故结论成立。"
        self.assertFalse(cv.any_inside_option_group(flat, "对加法和数乘封闭", self.groups))


if __name__ == "__main__":
    unittest.main(verbosity=2)
