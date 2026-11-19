"""test_input_expansion.py — F2 覆盖缺口根因修复（\input 展开）测试。

生产实证（3.1.1 run）：beamer 主文件以 \\input{sections/01-...} 装配真实
内容，旧契约只冻结主文件 → source-inventory 只有骨架级单元 → T1 治理地图
如实判"正文数学内容无 source_id 支撑" → 返修写作者依地图把正文裁空。
expand_input_refs 在 Phase 0 冻结前把引用闭包并入清单，本文件逐条钉死其
行为契约；同时钉死 check_pedagogy 的无题链切片微知识卡豁免（与 subagent_
prompt 开篇模板口径一致）。

运行：python scripts/test_input_expansion.py
"""

import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.abspath(os.path.dirname(__file__))
ENGINE_ROOT = os.path.abspath(os.path.join(HERE, ".."))
if ENGINE_ROOT not in sys.path:
    sys.path.insert(0, ENGINE_ROOT)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from workflow import contracts  # noqa: E402
import check_pedagogy  # noqa: E402


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return path


class T01ExpandInputRefs(unittest.TestCase):

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="qct_expand_")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.root = os.path.join(self.d, "proj")
        os.makedirs(self.root)

    def test_t01_basic_input_expansion_with_tex_default_ext(self):
        """主文件 \\input{sections/01}（无扩展名）→ 补录 sections/01.tex。"""
        _write(os.path.join(self.root, "main.tex"),
               "\\documentclass{article}\n"
               "\\begin{document}\n"
               "\\section{A}\n\\input{sections/01}\n"
               "\\section{B}\n\\input{sections/02.tex}\n"
               "\\end{document}\n")
        _write(os.path.join(self.root, "sections", "01.tex"), "content one\n")
        _write(os.path.join(self.root, "sections", "02.tex"), "content two\n")
        out, notes = contracts.expand_input_refs(self.root, ["main.tex"])
        self.assertEqual(out, ["main.tex", "sections/01.tex", "sections/02.tex"])
        self.assertTrue(any("自动补录 2 个内容文件" in n for n in notes))

    def test_t02_recursive_expansion(self):
        """补录文件自身的 \\input 也递归展开（引用闭包，非单层）。"""
        _write(os.path.join(self.root, "main.tex"), "\\input{a}\n")
        _write(os.path.join(self.root, "a.tex"), "\\input{b}\n")
        _write(os.path.join(self.root, "b.tex"), "deep content\n")
        out, _ = contracts.expand_input_refs(self.root, ["main.tex"])
        self.assertEqual(out, ["main.tex", "a.tex", "b.tex"])

    def test_t03_cycle_proof(self):
        """自引用/互引用不悬挂：双方各补录一次即止。"""
        _write(os.path.join(self.root, "a.tex"), "\\input{b}\n")
        _write(os.path.join(self.root, "b.tex"), "\\input{a}\n")
        out, _ = contracts.expand_input_refs(self.root, ["a.tex"])
        self.assertEqual(sorted(out), ["a.tex", "b.tex"])

    def test_t04_missing_ref_skipped_with_note(self):
        """缺失引用跳过并留痕，不硬拒（条件装配可能合法缺失）。"""
        _write(os.path.join(self.root, "main.tex"), "\\input{nowhere}\n")
        out, notes = contracts.expand_input_refs(self.root, ["main.tex"])
        self.assertEqual(out, ["main.tex"])
        self.assertTrue(any("nowhere" in n and "未找到" in n for n in notes))

    def test_t05_generated_ref_skipped(self):
        """指向生成物（self/ 目录、.toc 后缀）的引用不自动入源。"""
        _write(os.path.join(self.root, "main.tex"),
                "\\input{self/draft}\n\\input{toc-only}\n")
        _write(os.path.join(self.root, "self", "draft.tex"), "generated\n")
        _write(os.path.join(self.root, "toc-only.toc"), "build artifact\n")
        out, notes = contracts.expand_input_refs(self.root, ["main.tex"])
        self.assertEqual(out, ["main.tex"])
        joined = " ".join(notes)
        self.assertIn("生成物", joined)

    def test_t06_out_of_root_ref_skipped(self):
        """逃出工程根的引用跳过（清单一律限制在工程内）。"""
        outside = _write(os.path.join(self.d, "outside.tex"), "external\n")
        _write(os.path.join(self.root, "main.tex"),
               "\\input{%s}\n" % outside.replace("\\", "/"))
        out, notes = contracts.expand_input_refs(self.root, ["main.tex"])
        self.assertEqual(out, ["main.tex"])
        self.assertTrue(any("逃出工程根" in n for n in notes))

    def test_t07_comment_lines_not_parsed(self):
        """整行注释里的 \\input 是废弃草稿，不解析。"""
        _write(os.path.join(self.root, "main.tex"),
               "% \\input{ghost}\n\\input{real}\n")
        _write(os.path.join(self.root, "real.tex"), "real\n")
        _write(os.path.join(self.root, "ghost.tex"), "ghost\n")
        out, _ = contracts.expand_input_refs(self.root, ["main.tex"])
        self.assertEqual(out, ["main.tex", "real.tex"])

    def test_t08_explicit_listing_dedup(self):
        """用户已显式列出的内容文件不会被重复补录（保序）。"""
        _write(os.path.join(self.root, "main.tex"), "\\input{sections/01}\n")
        _write(os.path.join(self.root, "sections", "01.tex"), "content\n")
        out, notes = contracts.expand_input_refs(
            self.root, ["sections/01.tex", "main.tex"])
        self.assertEqual(out, ["sections/01.tex", "main.tex"])
        self.assertEqual([n for n in notes if "自动补录" in n], [])

    def test_t09_include_variant_and_project_root_fallback(self):
        """\\include 同样解析；引用者目录找不到时回落 project_root。"""
        _write(os.path.join(self.root, "sub", "main.tex"), "\\include{shared}\n")
        _write(os.path.join(self.root, "shared.tex"), "shared\n")
        out, _ = contracts.expand_input_refs(self.root, ["sub/main.tex"])
        self.assertEqual(out, ["sub/main.tex", "shared.tex"])

    def test_t10_non_tex_sources_untouched(self):
        """markdown 等非 TeX 源不解析引用，原样返回且零 note。"""
        _write(os.path.join(self.root, "notes.md"), "提到 \\input{x} 只是文字\n")
        out, notes = contracts.expand_input_refs(self.root, ["notes.md"])
        self.assertEqual(out, ["notes.md"])
        self.assertEqual(notes, [])

    def test_t11_expanded_list_feeds_manifest_without_duplicate(self):
        """展开结果直接喂 build_source_manifest：5 条全登记、无重复拒绝。"""
        _write(os.path.join(self.root, "main.tex"), "\\input{sections/01}\n")
        _write(os.path.join(self.root, "sections", "01.tex"), "content\n")
        out, _ = contracts.expand_input_refs(self.root, ["main.tex"])
        m = contracts.build_source_manifest(
            project_root=self.root, source_files=out, title="T")
        self.assertEqual(len(m["sources"]), 2)
        self.assertTrue(all(s["include"] for s in m["sources"]))

    def test_t12_preview_default_sources_shape(self):
        """Phase 0 载荷预演：default_paths 与 expansion notes 可展示。"""
        _write(os.path.join(self.root, "main.tex"), "\\input{s/one}\n")
        _write(os.path.join(self.root, "s", "one.tex"), "content\n")
        pv = contracts.preview_default_sources(self.root, "main.tex")
        self.assertEqual(pv["default_paths"], ["main.tex", "s/one.tex"])
        self.assertTrue(pv["input_expansion_notes"])

    def test_t13_max_depth_cap(self):
        """深度上限生效：超限层不再展开且留痕，不悬挂不抛错。"""
        _write(os.path.join(self.root, "a0.tex"), "\\input{a1}\n")
        for i in range(1, 20):
            _write(os.path.join(self.root, "a%d.tex" % i),
                   "\\input{a%d}\n" % (i + 1))
        _write(os.path.join(self.root, "a20.tex"), "tail\n")
        out, notes = contracts.expand_input_refs(
            self.root, ["a0.tex"], max_depth=5)
        self.assertIn("a5.tex", out)
        self.assertNotIn("a6.tex", out)
        self.assertTrue(any("展开深度达上限" in n for n in notes))


class T02PedagogyNoProbchainExemption(unittest.TestCase):
    """check_pedagogy：无题链切片豁免强制微知识卡（保留 knowledgebox 恒阻断）。"""

    def _slice(self, mk=True, kb=True, prob=False):
        parts = []
        if kb:
            parts.append("\\begin{knowledgebox}[本节结论]\n结论收束\n"
                         "\\end{knowledgebox}")
        if mk:
            parts.append("\\begin{microknowledge}[预备]\n卡片\n"
                         "\\end{microknowledge}")
        if prob:
            parts.append("\\begin{probchain}\n\\item 题\n"
                         "\\fillin[答]{1cm}\n\\end{probchain}")
        return "\n\n".join(parts)

    def test_t01_no_probchain_no_mk_warns_only(self):
        problems, warnings = [], []
        check_pedagogy.check_pedagogy_slice(
            "sec0", self._slice(mk=False, prob=False), problems, warnings)
        self.assertEqual(problems, [])
        self.assertTrue(any("豁免" in w for w in warnings))

    def test_t02_with_probchain_no_mk_still_blocks(self):
        """有题目就必须有前置卡：豁免只针对无题链切片。"""
        problems, warnings = [], []
        check_pedagogy.check_pedagogy_slice(
            "sec1", self._slice(mk=False, prob=True), problems, warnings)
        self.assertTrue(any("缺失前置微知识卡" in p for p in problems))

    def test_t03_knowledgebox_still_mandatory_without_probchain(self):
        problems, _ = [], []
        check_pedagogy.check_pedagogy_slice(
            "sec0", self._slice(mk=False, kb=False, prob=False), problems, [])
        self.assertTrue(any("缺失章节末知识总结框" in p for p in problems))

    def test_t04_mk_before_first_probchain_unchanged(self):
        """有题链切片的前置卡位置检查原语义保留。"""
        text = (self._slice(mk=False, prob=True) + "\n\n"
                + self._slice(mk=True, prob=False))
        problems, _ = [], []
        check_pedagogy.check_pedagogy_slice("sec1", text, problems, [])
        self.assertTrue(any("出现在题目之后" in p for p in problems))


if __name__ == "__main__":
    unittest.main(verbosity=1)
