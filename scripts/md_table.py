#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
md_table.py — Markdown 表格行切分的**唯一纯函数入口**（A30：竖线转义单一真源）

背景（CA_11.2 实测）：coverage-map.md 之类的 Markdown 表格里，单元格内写
LaTeX 范数/绝对值 ``\|a×b\|``、``\|r'(t)\|`` 是作者最自然的写法；朴素的
``line.split("|")`` 会把它当成列分隔符，整行右移一格，于是「carrier_qid 列
读到相邻的 delivery_role 值 'core'」「ensure_table_row 认错行后重复插行」
这类事故在各门禁上反复出现。故本模块提供唯一入口 :func:`split_row`：

  - ``\|``（竖线前是奇数个反斜杠）→ 单元格内字面量，规范化成 ``‖``(U+2016)；
  - ``\\|``（竖线前是偶数个反斜杠）→ 反斜杠保留为内容，竖线仍是列分隔符；
  - 已经写成 ``‖`` 的历史产物原样保留（向后兼容 patch_artifact 的规范化）；
  - 首列边界竖线与可选的尾随竖线不产生空单元格；
  - 不以 ``|`` 开头的行（非表格行）返回 ``[]``。

本模块**零依赖**（只用内建），可被 scripts/ 与 workflow/ 两侧安全导入：
workflow 侧按本仓库既有范式惰性导入，不产生模块级硬依赖。

历史沿革：实现先在教案生成器里落地（task-1），本模块把它原样搬出
（task-6/A30），教案生成器的 _split_row 与 split_coverage_row 别名改为
委托本模块，语义逐字不变；教案组件删除后，唯一使用方是
scripts/coverage_map.py（3.5.0）。
"""

__all__ = ["PIPE_LITERAL", "split_row"]

#: 单元格内转义竖线的规范化写法：双竖线 U+2016（‖）。
PIPE_LITERAL = "\u2016"


def split_row(line):
    r"""按**未转义**竖线切分 Markdown 表格行，返回单元格列表（已 strip）。

    规则（表头与数据行共用，唯一解析入口）：
      - ``\|``（竖线前是奇数个反斜杠）→ 单元格内字面量，规范化成 ``‖``(U+2016)；
      - ``\\|``（竖线前是偶数个反斜杠）→ 反斜杠保留为内容，竖线仍是列分隔符；
      - 已经写成 ``‖`` 的历史产物原样保留（向后兼容 patch_artifact 的规范化）；
      - 首列边界竖线与可选的尾随竖线不产生空单元格。
    """
    s = (line or "").strip()
    if not s.startswith("|"):
        return []
    cells = []
    buf = []
    n = len(s)
    i = 1  # 跳过首列边界竖线
    while i < n:
        ch = s[i]
        if ch == "\\":
            j = i
            while j < n and s[j] == "\\":
                j += 1
            run = s[i:j]
            if j < n and s[j] == "|" and len(run) % 2 == 1:
                # 落单的反斜杠转义了这根竖线：竖线进单元格，反斜杠被吃掉
                buf.append(run[:-1])
                buf.append(PIPE_LITERAL)
                i = j + 1
                continue
            buf.append(run)
            i = j
            continue
        if ch == "|":
            cells.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        cells.append(tail)
    return cells
