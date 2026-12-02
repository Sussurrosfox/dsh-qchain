#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
test_coverage_pipe_tolerance.py — coverage-map 表格竖线转义（\| / ‖）容差回归

背景（CA_11.2 实测）：coverage-map.md 的单元格里写 LaTeX 范数/绝对值
``\|a×b\|``、``\|r'(t)\|`` 时，朴素的 ``line.split("|")`` 会多切出列，整行
右移 → carrier_qid 读到相邻列的 delivery_role（"core"）→ check_budget 报
「coverage-map 节点 SRC-048–SRC-053 的 qid 'core' 在 sec1 中未精确匹配，顺序
兜底到第 1 道题」并 fail，流水线被误判 REPLAN。

覆盖：
1. ``_split_row`` 逐条规则：``\|`` 进单元格并规范化成 ``‖``(U+2016)、
   ``\\|`` 仍是列分隔、无尾随竖线、首列边界竖线；
2. 单元格内 ``\|x\|`` 时列数正确、carrier_qid 精确读出（15 列不错位）；
3. 已规范化成 ``‖x‖`` 的写法同样正确（向后兼容 patch_artifact 的产物）；
4. 普通表格（单元格内无竖线）行为不变；
5. 真实事故行最小复现：15 列 / 16 边界竖线，朴素切分必然错位成 19 列；
6. 表头与数据行共用同一解析入口（``_split_row``）；
7. check_budget 兜底文案：qid 位置读到 delivery_role 词汇时给出竖线转义定位提示；
8. estimate_minutes 侧同一病根（第二份朴素切分）已收口：``\|`` 行同样解析出正确
   carrier_qid/分钟数，且该模块与 coverage_map 共用同一解析入口。
"""

import os
import shutil
import sys
import tempfile
import unittest

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS_DIR)

import check_budget  # noqa: E402
import estimate_minutes  # noqa: E402
import coverage_map  # noqa: E402

#: 真实事故文件的表头（15 列，取自 CA_11 self/coverage-map.md 第 14 行）
HEADER = (
    "| 原文节点 | 学案位置 | 学习目标 | 对应问题 | delivery_role | practice_mode "
    "| carrier_qid | planned_minutes | 推荐讲法 | 易错点 | source_ids | action "
    "| new_objects | reason | tier |"
)
DIVIDER = "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"

#: 真实事故行（CA_11 coverage-map.md 第 21 行，SRC-048–SRC-053）的最小复现：
#: 学习目标与易错点两个单元格各含一对范数竖线，{norm} 处填入 ``\|a×b\|``
#: 或等价写法 ``‖a×b‖``。
INCIDENT_ROW_TPL = (
    "| SRC-048–SRC-053 | sec1 | 能按行列式展开写出叉乘三个分量（第 2 分量带负号），"
    "并用 a×b=0 判共线、用 {norm} 求平行四边形面积 | §三 叉乘定义与三条几何性质（sec1-q6） "
    "| core | 例题演练 | sec1-q6 | 12 | 用 (1,0,0)×(0,1,0)=(0,0,1) 校验右手定则；"
    "把“划列—交叉差—第 2 分量添负号”做成三步口令让学生口算 | 第 2 分量漏负号；"
    "把 {norm} 直接当三角形面积；共线判据误写成 a·b=0 | SRC-048,SRC-049,SRC-050 "
    "| EXPLAIN | 无 | 定义、三分量式与三条性质原样保留 | core |"
)

#: 普通表格（无单元格内竖线），与被测解析器的既有行为对照
PLAIN_TABLE = """# 覆盖表

| 原文节点 | 学案位置 | 学习目标 | 对应问题 | delivery_role | practice_mode | carrier_qid | planned_minutes |
|---|---|---|---|---|---|---|---|
| node_1 | sec1 | 运算基础 | t-core-1 | core | guided | t-core-1 | 5 |
| node_2 | sec1 | 概念阅读 | t-support-1 | support | 概念精读 | t-support-1 | 8 |
"""


class PipeToleranceTestBase(unittest.TestCase):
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

    def _coverage_map(self, row):
        return self._write("coverage-map.md", "\n".join(
            ["# 覆盖表", "", HEADER, DIVIDER, row, ""]))

    def _parse_single_row(self, row):
        rows = coverage_map.parse_coverage_map(self._coverage_map(row))
        self.assertEqual(len(rows), 1, f"应解析出 1 行，实际 {len(rows)} 行")
        return rows[0]


class TestSplitRow(PipeToleranceTestBase):
    """1. _split_row 的单条切分规则。"""

    def test_escaped_pipe_is_cell_content_and_normalized(self):
        r"""``\|x\|`` 留在单元格内并规范化为 ``‖x‖``（U+2016）。"""
        cells = coverage_map._split_row(r"| a | \|x\| | c |")
        self.assertEqual(cells, ["a", "‖x‖", "c"])
        self.assertIn("\u2016", cells[1])

    def test_escaped_pipe_with_math_content(self):
        r"""真实写法 ``\|r'(t)\|``：撇号/括号不影响切分。"""
        cells = coverage_map._split_row(r"| ds=\|r'(t)\|dt | 尾列 |")
        self.assertEqual(cells, ["ds=‖r'(t)‖dt", "尾列"])

    def test_double_backslash_keeps_pipe_as_separator(self):
        """``\\|``（偶数个反斜杠）→ 反斜杠是内容，竖线仍是列分隔符。"""
        cells = coverage_map._split_row(r"| a \\| b |")
        self.assertEqual(len(cells), 2)
        self.assertEqual(cells[0], "a \\\\")
        self.assertNotIn("\u2016", cells[0])

    def test_no_trailing_pipe(self):
        """尾随竖线可缺省，不产生空单元格。"""
        self.assertEqual(coverage_map._split_row("| a | b"), ["a", "b"])

    def test_empty_and_non_table_lines(self):
        """非表格行/空行不产生单元格（保持原解析器的跳过语义）。"""
        self.assertEqual(coverage_map._split_row("普通文本"), [])
        self.assertEqual(coverage_map._split_row(""), [])
        self.assertEqual(coverage_map._split_row("|"), [])

    def test_norm_char_is_untouched(self):
        """已经是 ``‖`` 的内容原样保留（向后兼容 patch_artifact 产物）。"""
        self.assertEqual(
            coverage_map._split_row("| ‖a×b‖ | b |"), ["‖a×b‖", "b"])


class TestCoverageMapAlignment(PipeToleranceTestBase):
    """2-5. 真实表格的列对齐与向后兼容。"""

    def test_escaped_pipe_row_keeps_columns_aligned(self):
        r"""② 单元格内 ``\|a×b\|`` 时 15 列不错位，carrier_qid 精确读出。"""
        row = self._parse_single_row(INCIDENT_ROW_TPL.format(norm=r"\|a×b\|"))
        self.assertEqual(row["node_id"], "SRC-048–SRC-053")
        self.assertEqual(row["section"], "sec1")
        self.assertEqual(row["delivery_role"], "core")
        self.assertEqual(row["practice_mode"], "例题演练")
        self.assertEqual(row["carrier_qid"], "sec1-q6")
        self.assertEqual(row["planned_minutes"], 12)
        # 规范化：单元格内的 \| 变成 ‖，不会把反斜杠留在正文里
        self.assertIn("‖a×b‖", row["objective"])
        self.assertIn("‖a×b‖", row["pitfall"])

    def test_norm_char_row_keeps_columns_aligned(self):
        """③ 已写成 ``‖a×b‖`` 的行同样正确（向后兼容）。"""
        row = self._parse_single_row(INCIDENT_ROW_TPL.format(norm="‖a×b‖"))
        self.assertEqual(row["carrier_qid"], "sec1-q6")
        self.assertEqual(row["delivery_role"], "core")
        self.assertEqual(row["planned_minutes"], 12)
        self.assertIn("‖a×b‖", row["objective"])

    def test_plain_table_unchanged(self):
        """④ 普通表格行为不变（无单元格内竖线）。"""
        rows = coverage_map.parse_coverage_map(
            self._write("coverage-map.md", PLAIN_TABLE))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["node_id"], "node_1")
        self.assertEqual(rows[0]["carrier_qid"], "t-core-1")
        self.assertEqual(rows[0]["delivery_role"], "core")
        self.assertEqual(rows[0]["planned_minutes"], 5)
        self.assertEqual(rows[1]["delivery_role"], "support")
        self.assertEqual(rows[1]["carrier_qid"], "t-support-1")
        self.assertEqual(rows[1]["planned_minutes"], 8)

    def test_real_incident_row_15_columns_16_pipes(self):
        """⑤ 真实事故行最小复现：朴素切分必然错位，容差切分恰好 15 列。"""
        row_line = INCIDENT_ROW_TPL.format(norm=r"\|a×b\|")
        # 事故形态：15 列 + 2 对转义竖线；朴素 split 切出 19 个单元格 →
        # carrier_qid 索引 6 恰好落到 delivery_role（"core"），即实测症状。
        naive = [c.strip() for c in row_line.split("|")[1:-1]]
        self.assertEqual(len(naive), 19)
        self.assertEqual(naive[6], "core")

        tolerant = coverage_map._split_row(row_line)
        self.assertEqual(len(tolerant), 15)
        self.assertEqual(tolerant[6], "sec1-q6")

        # 事故行「15 列 16 个边界竖线」：4 根转义竖线 + 16 根分隔竖线
        self.assertEqual(row_line.count("\\|"), 4)
        self.assertEqual(len(tolerant), 15)

    def test_header_and_data_rows_share_one_splitter(self):
        """⑥ 表头与数据行共用 ``_split_row``（单一解析入口）。"""
        sentinel = "t-support-1"
        calls = []
        original = coverage_map._split_row

        def counting(line):
            calls.append(line)
            return original(line)

        try:
            coverage_map._split_row = counting
            rows = coverage_map.parse_coverage_map(
                self._write("coverage-map.md", PLAIN_TABLE))
            coverage_map._split_row = original
        finally:
            coverage_map._split_row = original

        self.assertTrue(rows)
        # 表头 + 分割线 + 两条数据行
        self.assertGreaterEqual(len(calls), 4)
        self.assertTrue(any("原文节点" in c for c in calls), "表头必须走同一入口")
        self.assertTrue(any(sentinel in c for c in calls), "数据行必须走同一入口")

class TestFallbackMessage(PipeToleranceTestBase):
    """8. check_budget 的 qid 兜底文案（列错位定位提示）。"""

    def test_detect_non_qid_role_tokens(self):
        self.assertTrue(check_budget.looks_like_non_qid_token("core"))
        self.assertTrue(check_budget.looks_like_non_qid_token(" Support "))
        self.assertTrue(check_budget.looks_like_non_qid_token("task"))
        self.assertTrue(check_budget.looks_like_non_qid_token("推导精讲", ["推导精讲"]))
        self.assertFalse(check_budget.looks_like_non_qid_token("sec1-q6"))
        self.assertFalse(check_budget.looks_like_non_qid_token(""))
        self.assertFalse(check_budget.looks_like_non_qid_token("q12"))

    def test_role_vocab_from_rows(self):
        rows = [{"delivery_role": "core", "practice_mode": "例题演练"},
                {"delivery_role": "support", "practice_mode": ""}]
        vocab = check_budget.role_vocab_from_rows(rows)
        self.assertEqual(vocab, {"core", "support", "例题演练"})

    def test_message_points_at_pipe_escaping(self):
        """读出 "core" → 文案必须点名竖线转义，而不是让人猜 qid 拼写。"""
        fb = {"node_id": "SRC-048–SRC-053", "section": "sec1",
              "expected_qid": "core", "fallback_qid": "sec1-q1",
              "fallback_index": 0}
        msg = check_budget.format_fallback_message(fb, ["core", "support"])
        self.assertIn("顺序兜底到第 1 道题", msg)
        self.assertIn("疑似表格竖线转义导致列错位", msg)
        self.assertIn("`\\|a×b\\|`", msg)
        self.assertIn("‖", msg)
        self.assertIn("SRC-048–SRC-053", msg)

    def test_message_unchanged_for_real_qid_typo(self):
        """普通 qid 拼写兜底保持原文案（不误报列错位）。"""
        fb = {"node_id": "SRC-001–SRC-012", "section": "sec1",
              "expected_qid": "sec1-q66", "fallback_qid": "sec1-q1",
              "fallback_index": 2}
        msg = check_budget.format_fallback_message(fb, ["core", "support"])
        self.assertIn("顺序兜底到第 3 道题", msg)
        self.assertIn("请检查 qid 拼写或补充 carrier_qid 显式复用", msg)
        self.assertNotIn("疑似表格竖线转义", msg)


class TestEstimateMinutesSide(PipeToleranceTestBase):
    """9. estimate_minutes 侧的第二份朴素切分（真正病根）已改为共用同一入口。"""

    def _legacy_rows(self):
        return estimate_minutes.parse_coverage_map(
            self._coverage_map(INCIDENT_ROW_TPL.format(norm=r"\|a×b\|")))

    def test_legacy_escaped_pipe_row_parses(self):
        r"""``\|a×b\|`` 行：estimate_minutes 读出 carrier_qid=sec1-q6 / 12 分钟。

        旧实现（``s.split("|")[1:-1]``）在这行上读出 carrier_qid="core"、
        planned_minutes="例题演练"，于是 check_budget 报「qid 'core' 顺序兜底」。
        """
        rows = self._legacy_rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["node_id"], "SRC-048–SRC-053")
        self.assertEqual(row["carrier_qid"], "sec1-q6")
        self.assertEqual(row["raw_planned_minutes"], "12")
        self.assertEqual(row["delivery_role"], "core")
        self.assertEqual(row["practice_mode"], "例题演练")
        self.assertEqual(row["qid"], "sec1-q6")
        # 错位读出的角色词不应再出现在 qid 位置上（check_budget 兜底的前置条件）
        self.assertFalse(check_budget.looks_like_non_qid_token(row["carrier_qid"]))

    def test_norm_char_row_parses_identically(self):
        """已写成 ``‖a×b‖`` 的行与 ``\\|a×b\\|`` 行逐字段一致（向后兼容）。"""
        legacy = self._legacy_rows()
        path = self._coverage_map(INCIDENT_ROW_TPL.format(norm="‖a×b‖"))
        normalized = estimate_minutes.parse_coverage_map(path)
        self.assertEqual(legacy, normalized)
        self.assertEqual(normalized[0]["carrier_qid"], "sec1-q6")
        self.assertEqual(normalized[0]["raw_planned_minutes"], "12")

    def test_plain_table_fields_unchanged(self):
        """普通表格（无单元格内竖线）逐字段解析结果不变。"""
        rows = estimate_minutes.parse_coverage_map(
            self._write("coverage-map.md", PLAIN_TABLE))
        self.assertEqual([r["node_id"] for r in rows], ["node_1", "node_2"])
        self.assertEqual([r["carrier_qid"] for r in rows],
                         ["t-core-1", "t-support-1"])
        self.assertEqual([r["raw_planned_minutes"] for r in rows], ["5", "8"])
        self.assertEqual([r["delivery_role"] for r in rows], ["core", "support"])
        self.assertEqual(rows[1]["practice_mode"], "概念精读")

    def test_estimate_minutes_reuses_single_entry(self):
        """estimate_minutes 的表头与数据行都走 coverage_map.split_coverage_row。"""
        original = coverage_map.split_coverage_row
        calls = []

        def spy(line, *args, **kwargs):
            calls.append(line)
            return original(line, *args, **kwargs)

        coverage_map.split_coverage_row = spy
        try:
            rows = estimate_minutes.parse_coverage_map(
                self._coverage_map(INCIDENT_ROW_TPL.format(norm=r"\|a×b\|")))
        finally:
            coverage_map.split_coverage_row = original

        self.assertEqual(len(rows), 1)
        self.assertGreaterEqual(len(calls), 2, "表头与数据行都必须复用同一入口")
        self.assertTrue(any("原文节点" in c for c in calls), "表头必须复用同一入口")


if __name__ == "__main__":
    unittest.main(verbosity=2)
