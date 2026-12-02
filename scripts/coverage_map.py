#!/usr/bin/env python3
# -*- coding: utf-8 -*-
TOOL_VERSION = "1.0"
r"""
coverage_map.py — coverage-map.md 规划表格的**唯一解析入口**

历史沿革：本函数原先住在教案生成器（已随课堂教案组件一并删除——用户反馈
实际授课按需选用内容、不遵循固定时间表，故不再产出时间表）。
但 coverage-map 表格仍是预算门禁（``check_budget.py``）与分钟估算
（``estimate_minutes.py``）的输入，故把解析逻辑原样搬到本模块：

  - :func:`parse_coverage_map` —— 行字典契约与历史实现**逐字段一致**；
  - :data:`split_coverage_row` —— 单元格切分公开别名（委托 :mod:`md_table`）。

导出契约（任何调用方都依赖，改动即为不兼容）::

    {"node_id", "section", "objective", "problem",
     "delivery_role",   # 下降沿默认 "core"
     "practice_mode",   # 默认 "guided"
     "carrier_qid",     # 缺省回落 node_id（空单元格同样回落）
     "planned_minutes", # int，取单元格首个 \\d+，无则 5
     "teach_method", "pitfall",
     "carrier_explicit"}
"""
import os
import re
import sys

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from md_table import PIPE_LITERAL  # noqa: E402,F401  （保留旧导入面）
from md_table import split_row as _md_split_row  # noqa: E402

__all__ = ["PIPE_LITERAL", "parse_coverage_map", "split_coverage_row", "_split_row"]


def _split_row(line):
    r"""按**未转义**竖线切分 Markdown 表格行（A30：单一真源委托）。

    规则与 ``md_table.split_row`` 完全一致（``\|`` → 单元格内 ``‖``(U+2016)、
    ``\\|`` 仍是列分隔符、已是 ``‖`` 的产物原样保留、首尾边界竖线不产生空单元格）。
    """
    return _md_split_row(line)


#: 单元格切分的公开别名（历史调用方按此名导入）。
split_coverage_row = _split_row


def parse_coverage_map(coverage_path):
    """解析 coverage-map.md 的 Markdown 表格，提取教学规划节点。"""
    if not os.path.isfile(coverage_path):
        return []

    with open(coverage_path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    header_idx = -1
    col_names = []
    rows = []

    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("|") and ("原文节点" in s or "delivery_role" in s or "planned_minutes" in s or "est_minutes" in s):
            header_idx = i
            raw_cols = _split_row(s)
            col_names = raw_cols
            break

    if header_idx == -1 or not col_names:
        return []

    # 规范化列名映射
    col_map = {}
    for idx, c in enumerate(col_names):
        norm = c.lower().replace(" ", "").replace("_", "").replace("-", "")
        if "原文节点" in c or "node" in norm:
            col_map["node_id"] = idx
        elif "学案位置" in c or "section" in norm:
            col_map["section"] = idx
        elif "学习目标" in c or "objective" in norm or "goal" in norm:
            col_map["objective"] = idx
        elif "对应问题" in c or "材料" in c or "problem" in norm:
            col_map["problem"] = idx
        elif "deliveryrole" in norm or "role" in norm or "角色" in c:
            col_map["delivery_role"] = idx
        elif "practicemode" in norm or "mode" in norm or "模式" in c:
            col_map["practice_mode"] = idx
        elif "carrierqid" in norm or "carrier" in norm:
            col_map["carrier_qid"] = idx
        elif "estminutes" in norm or "plannedminutes" in norm or "minutes" in norm or "预计分钟" in c or "预算" in c or "用时" in c:
            col_map["planned_minutes"] = idx
        elif "推荐讲法" in c or "讲法" in c or "method" in norm:
            col_map["teach_method"] = idx
        elif "易错点" in c or "易错" in c or "pitfall" in norm:
            col_map["pitfall"] = idx

    for line in lines[header_idx + 1:]:
        s = line.strip()
        if not s.startswith("|"):
            if rows:  # 表格结束
                break
            continue
        cells = _split_row(s)
        if not cells or all(c.replace("-", "").replace(":", "") == "" for c in cells):
            continue  # 分割线
        if len(cells) < len(col_names):
            cells.extend([""] * (len(col_names) - len(cells)))

        def get_val(key, default=""):
            idx = col_map.get(key)
            if idx is not None and idx < len(cells):
                return cells[idx]
            return default

        node_id = get_val("node_id")
        if not node_id or node_id.startswith("#"):
            continue

        raw_min = get_val("planned_minutes", "5")
        m_num = re.search(r"\d+", raw_min)
        minutes = int(m_num.group(0)) if m_num else 5

        row_data = {
            "node_id": node_id,
            "section": get_val("section"),
            "objective": get_val("objective"),
            "problem": get_val("problem"),
            "delivery_role": get_val("delivery_role", "core").lower(),
            "practice_mode": get_val("practice_mode", "guided"),
            "carrier_qid": get_val("carrier_qid", node_id),
            "planned_minutes": minutes,
            "teach_method": get_val("teach_method"),
            "pitfall": get_val("pitfall"),
        }
        # 卡 11：显式载体标记。carrier 列存在但单元格留空 → False（数据不足，
        # 由 check_budget 报 BUDGET_CARRIER_MISSING 并定位，绝不伪装成一道题）；
        # 整表没有 carrier 列 → True（沿用旧回落 node_id，不新增阻断）。
        carrier_cell = get_val("carrier_qid") if col_map.get("carrier_qid") is not None else None
        row_data["carrier_explicit"] = (True if carrier_cell is None
                                        else bool(str(carrier_cell).strip()))
        if not str(row_data["carrier_qid"] or "").strip():
            row_data["carrier_qid"] = node_id
        rows.append(row_data)

    return rows
