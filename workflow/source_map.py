"""source_map.py — source-map.md 的唯一解析真源（检测宽松、解析严格）。

为什么要有这个模块：source-map.md 的行契约（`source_id -> output_scope ->
action -> status -> reason`）此前被三处各写一套：

1. workflow/nodes/mapping_nodes.py `_validate_source_map`（F2 结构校验，
   面向 REPLAN 给出人类可读错误）；
2. scripts/check_fidelity.py `parse_source_map`（F3 忠实性门禁，面向
   覆盖/顺序/novelty 计算，错误用 FIDELITY_MAP_* 代码）；
3. workflow/nodes/fast_mapping_nodes.py `_parse_source_rows`（快速通道
   只看有没有行）。

三套口径一旦分叉，同一份文件能过一道、卡另一道，或者两边同时被同样的
写法骗过去：

- 只判「行内是否含 ASCII 箭头」→ 提示词自带的写法说明行
  （「行格式：source_id -> output_scope -> action -> status -> reason」）
  被当成坏行，F2 反复 REJECT，REPLAN 空耗至 HALT（1.4.1 生产事故）；
- 只判「行首正好是 `SRC-`」→ `**SRC-009** -> …`、`（1）SRC-008 -> …`、
  `src-001 -> …`、`SRC_007 -> …`、带 BOM 的首行被**静默跳过**：坏 action
  不校验、来源单元悄悄脱离映射，而两道门禁同时看不见。

故本模块的做法是「检测宽松、解析严格」：

- 检测：先剥装饰（BOM / 缩进 / 列表符 / 引用符 / 有序编号 / 强调符），
  再做大小写与 `SRC-`/`SRC_`/`SRC ` 归一，最后要求「来源编号 + 行内箭头」；
- 解析：真正的字段切分仍用严格的 ROW_RE（装饰写法照旧报格式错，带行号，
  不会被当成合法行）。

对外只暴露 scan_source_map()：返回 (rows, issues)，issues 是结构化字典，
由调用方各自渲染成自己的错误口径，避免本模块反向依赖任何门禁模块。
"""

import os
import re
from typing import Dict, List, Optional, Tuple

#: action / status 词表（F2 与 F3 共用；faithful 模式下 EXTEND 自动
#: 判 PENDING_APPROVAL，见 mapping_nodes 说明）。
ACTIONS = ("PRESERVE", "EXPLAIN", "BRIDGE", "EXTEND")
STATUSES = ("PRESERVED", "EXPLAINED", "BRIDGED",
            "EXCLUDED_BY_USER", "PENDING_APPROVAL")

#: 严格行格式：五个字段缺一不可。
ROW_RE = re.compile(
    r"^\s*(SRC-\d+)\s*->\s*(\S+)\s*->\s*(\w+)\s*->\s*(\w+)\s*->\s*(.+?)\s*$")

#: 行首装饰：BOM、空白（含全角空格）、列表符、引用符、有序编号、强调符。
DECOR_RE = re.compile(r"^(?:[\ufeff\s]|[-*+>]|\(?\d+[.)]|（\d+）|[*_]{1,2})+")

#: 映射行候选（在剥装饰、大小写归一之后判定）：来源编号 + 行内 ASCII 箭头。
CANDIDATE_RE = re.compile(r"^SRC[-_ ]?\d+.*->", re.IGNORECASE)

#: issue 代码（调用方自行映射成 FIDELITY_MAP_* 或中文句子）。
ISSUE_MISSING = "MISSING"
ISSUE_ROW_FORMAT = "ROW_FORMAT"
ISSUE_BAD_ACTION = "BAD_ACTION"
ISSUE_BAD_STATUS = "BAD_STATUS"
ISSUE_NO_ROWS = "NO_ROWS"


def is_mapping_row(line: str) -> bool:
    """这一行是不是「按契约应当被校验」的映射行。

    说明行（写法说明、结论、叙述句）一律返回 False；行首带装饰但确实是
    映射尝试的行返回 True，交给 ROW_RE 严格解析（装饰写法会被判格式错）。
    """
    stripped = (line or "").strip()
    if not stripped or stripped.startswith(("#", "<!--", "|")):
        return False
    return bool(CANDIDATE_RE.match(DECOR_RE.sub("", stripped)))


def parse_row(line: str) -> Optional[Dict[str, str]]:
    """严格解析一行映射；不合契约返回 None。"""
    match = ROW_RE.match((line or ""))
    if not match:
        return None
    source_id, scope, action, status, reason = match.groups()
    return {"source_id": source_id, "scope": scope, "action": action,
            "status": status, "reason": reason}


def scan_source_map(path: str) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """扫描一份 source-map.md。

    返回 (rows, issues)：
    - rows：合法行，按文件顺序，含 ``lineno`` 与原始大小写的 action/status；
    - issues：结构化问题 ``{code, line, detail, ...}``，最多覆盖
      缺失文件 / 行格式 / 非法 action / 非法 status / 没有任何映射行。

    读取一律 utf-8-sig：Windows 编辑器与子 Agent 常写 BOM，BOM 会让首行
    候选门失配（历史缺陷）。
    """
    rows: List[Dict[str, str]] = []
    issues: List[Dict[str, str]] = []
    if not os.path.isfile(path):
        issues.append({"code": ISSUE_MISSING, "line": 0,
                       "detail": "source-map.md 缺失（F2 映射契约要求逐行来源映射）"})
        return rows, issues
    with open(path, "r", encoding="utf-8-sig") as handle:
        for lineno, line in enumerate(handle, 1):
            if not is_mapping_row(line):
                continue  # 说明性文字行（不以来源编号起头，或无箭头分隔）
            row = parse_row(line)
            if row is None:
                issues.append({"code": ISSUE_ROW_FORMAT, "line": lineno,
                               "detail": "映射行格式应为 "
                                         "SRC-xxx -> output_scope -> action -> status -> reason"})
                continue
            row["lineno"] = lineno
            rows.append(row)
            if row["action"].upper() not in ACTIONS:
                issues.append({"code": ISSUE_BAD_ACTION, "line": lineno,
                               "action": row["action"],
                               "detail": "action=%s 非法（应为 %s）"
                                         % (row["action"], "/".join(ACTIONS))})
            if row["status"].upper() not in STATUSES:
                issues.append({"code": ISSUE_BAD_STATUS, "line": lineno,
                               "status": row["status"],
                               "detail": "status=%s 非法（应为 %s）"
                                         % (row["status"], "/".join(STATUSES))})
    if not rows:
        issues.append({"code": ISSUE_NO_ROWS, "line": 0,
                       "detail": "source-map.md 没有任何 SRC-xxx 映射行（F2 契约）："
                                 "每行须以 SRC-编号 起头、用 ASCII 箭头 -> 分隔 "
                                 "scope/action/status/reason；写成 markdown 表格或"
                                 "纯列表项都不算映射行"})
    return rows, issues
