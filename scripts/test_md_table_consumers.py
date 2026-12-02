#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
test_md_table_consumers.py — A30：Markdown 表格竖线切分的唯一真源与四个消费方回归

背景（CA_11.2 实测）：coverage-map.md 的单元格里写 LaTeX 范数/绝对值
``\|a×b\|``、``\|r'(t)\|`` 时，朴素的 ``.split("|")`` 会多切出列、整行右移 →
carrier_qid 列读到相邻的 delivery_role 值（"core"），check_budget 误报「顺序兜底」。
task-1/task-5 已在 coverage_map / estimate_minutes 收口；本文件覆盖 A30
把**其余同款实现**统一到 ``scripts/md_table.py`` 之后的行为：

1. ``md_table.split_row`` 规则直测（``\|`` / ``\\|`` / 已是 ``‖`` / 普通行）；
2. 逐消费方「含 ``\|`` 的最小表格不错位」：
   - ``check_fidelity.parse_coverage_map``（N0 报错不再误触发、source_ids/action 读对）；
   - ``patch_artifact`` 的 ``ensure_table_row``（写入器：key 列在转义竖线之后时
     不得认错行而重复插行）；
   - ``section_batch_nodes._parse_dependency_map``（前置节点不被右移吞掉）；
   - ``fast_mapping_nodes._table_rows``（映射表列不错位）；
3. 一致性：同一行文本经 ``md_table.split_row`` 与
   ``coverage_map.split_coverage_row`` 输出逐字相等。
"""

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, PLUGIN_ROOT)

import check_fidelity  # noqa: E402
import coverage_map  # noqa: E402
import md_table  # noqa: E402
import patch_artifact  # noqa: E402
from workflow.nodes import fast_mapping_nodes, section_batch_nodes  # noqa: E402

#: 含转义竖线的最小 coverage-map 表格：reason 列里是 LaTeX 范数 ``\|a×b\|``
COVERAGE_TABLE = """# 覆盖表

| source_ids | action | new_objects | scope | reason |
|---|---|---|---|---|
| SRC-001 | EXPLAIN | 无 | sec1 | 说明 $\\|a×b\\|$ 的几何意义 |
"""

#: 含转义竖线的 dependency-map 表格：前置节点在范数单元格**之后**，右移即丢失
DEPENDENCY_TABLE = """# 依赖表

| 节点编号 | 必须先知道什么 | 学案中首次出现位置 | 是否已闭合 |
|---|---|---|---|
| sec2 | sec1 | 第 2 节 | 是 |
| sec3 | $\\|a×b\\|$、sec1 | 第 3 节 | 否 |
"""


class MdTableTestBase(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def _write(self, rel_path, content):
        path = os.path.join(self.test_dir, rel_path)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        return path


class TestMdTableSplitRow(MdTableTestBase):
    """1. md_table.split_row 的规则直测（语义与 coverage_map 历史实现逐字一致）。"""

    def test_escaped_pipe_becomes_norm_char(self):
        r"""``\|x\|`` → 单元格内字面量 ``‖x‖``（U+2016）。"""
        self.assertEqual(md_table.split_row(r"| a | \|x\| | c |"),
                         ["a", "‖x‖", "c"])
        self.assertEqual(md_table.PIPE_LITERAL, "\u2016")

    def test_double_backslash_pipe_still_separates(self):
        r"""``\\|``（偶数个反斜杠）：反斜杠保留为内容，竖线仍是列分隔符。"""
        self.assertEqual(md_table.split_row(r"| a | \\ | c |"), ["a", "\\\\", "c"])

    def test_norm_char_row_kept_verbatim(self):
        """已经写成 ``‖x‖`` 的历史产物原样保留（向后兼容 patch_artifact）。"""
        self.assertEqual(md_table.split_row("| a | ‖x‖ | c |"), ["a", "‖x‖", "c"])

    def test_plain_row_and_non_table_line(self):
        """普通行、无尾随竖线、非表格行。"""
        self.assertEqual(md_table.split_row("| a | b | c |"), ["a", "b", "c"])
        self.assertEqual(md_table.split_row("| a | b"), ["a", "b"])
        self.assertEqual(md_table.split_row("正文不是表格"), [])
        self.assertEqual(md_table.split_row(""), [])


class TestConsumers(MdTableTestBase):
    r"""2. 四个消费方：含 ``\|`` 的最小表格都不错位。"""

    def test_check_fidelity_parse_coverage_map(self):
        r"""check_fidelity：``\|a×b\|`` 不触发 N0 格式报错，source_ids/action 读对。"""
        self._write("coverage-map.md", COVERAGE_TABLE)
        rows, warnings = check_fidelity.parse_coverage_map(self.test_dir)
        self.assertIsNotNone(rows, f"表头应被识别，warnings={warnings}")
        self.assertEqual(len(rows), 1, f"应解析 1 行，实际 {rows}")
        self.assertEqual(rows[0]["source_ids"], "SRC-001")
        self.assertEqual(rows[0]["action"], "EXPLAIN")
        self.assertEqual(rows[0]["new_objects"], "无")
        self.assertEqual(rows[0]["scope"], "sec1")
        # A30：转义竖线已由 md_table 解析 → 不再落到 N0 的「多于表头列」报错
        codes = {w.get("code") for w in warnings}
        self.assertNotIn("FIDELITY_COVERAGE_FORMAT", codes,
                         f"不应再有格式报错：{warnings}")

    def test_patch_artifact_ensure_table_row_dedupes_after_escaped_pipe(self):
        r"""patch_artifact（写入器）：key 列在 ``\|`` 之后时必须认出既有行、不重复插。

        旧实现朴素切分时该行会多切两格，key_column=2 取到的是 `a×b\` 而不是
        `K-1` → 认错行 → ensure_table_row 重复插入（产物累积脏行）。
        """
        self._write("coverage-map.md", (
            "| a | note | key | d |\n"
            "|---|---|---|---|\n"
            r"| SRC-1 | 面积 $\|a×b\|$ | K-1 | x |" "\n"))
        cov = os.path.join(self.test_dir, "coverage-map.md")
        with open(cov, "rb") as f:
            before = hashlib.sha256(f.read()).hexdigest()
        plan = {"ops": [{
            "op": "ensure_table_row", "path": "coverage-map.md",
            "expect_before_sha256": before,
            "table_header_prefix": "| a |",
            "row": "| SRC-1 | 更新 | K-1 | y |", "key_column": 2}]}
        patch_artifact.apply_plan(self.test_dir, plan)
        with open(cov, encoding="utf-8") as f:
            text = f.read()
        self.assertEqual(text.count("K-1"), 1,
                         f"同键不得重复插行，实际：\n{text}")
        self.assertEqual(text.count("SRC-1"), 1, f"同键不得重复插行，实际：\n{text}")

    def test_section_batch_dependency_map(self):
        r"""section_batch_nodes：``\|`` 之后的 sec1 不能被右移吞掉。"""
        self._write(os.path.join(".pd", "dependency-map.md"), DEPENDENCY_TABLE)
        deps = section_batch_nodes._parse_dependency_map(self.test_dir)
        self.assertEqual(deps.get("sec2"), ["sec1"])
        self.assertEqual(deps.get("sec3"), ["sec1"],
                         f"转义竖线不得吞掉同格里的 sec1，实际 {deps}")
        # 直测切分：4 列不变、范数留在第二格
        cells = section_batch_nodes._split_dependency_row(
            r"| sec3 | $\|a×b\|$、sec1 | 第 3 节 | 否 |")
        self.assertEqual(len(cells), 4, cells)
        self.assertEqual(cells[1], "$‖a×b‖$、sec1")

    def test_fast_mapping_table_rows(self):
        r"""fast_mapping_nodes：映射表行在 ``\|`` 处不错位。"""
        text = ("| 节点 | 来源 | 动作 |\n"
                "|---|---|---|\n"
                r"| n1 | $\|a×b\|$ | EXPLAIN |" "\n")
        header, rows = fast_mapping_nodes._table_rows(text, header_hint="节点")
        self.assertEqual(header, ["节点", "来源", "动作"])
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0], ["n1", "$‖a×b‖$", "EXPLAIN"],
                         "转义竖线不得切开单元格")

    def test_single_source_consistency(self):
        """同一行文本经 md_table 与 coverage_map 公开别名输出逐字相等。"""
        samples = [
            r"| SRC-048–SRC-053 | sec1 | 用 \|a×b\| 求面积 | core | sec1-q6 | 12 |",
            "| a | ‖b‖ | c |",
            r"| a | \\ | c |",
            "| a | b",
            "",
            "非表格行",
        ]
        for line in samples:
            self.assertEqual(md_table.split_row(line),
                             coverage_map.split_coverage_row(line),
                             f"切分口径分叉：{line!r}")
            # 委托壳必须指向同一实现对象（不是另一份拷贝）
            self.assertEqual(coverage_map._split_row(line),
                             md_table.split_row(line))


if __name__ == "__main__":
    unittest.main(verbosity=2)
