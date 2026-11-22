"""digest_tolerance.py — 产物摘要「允许的确定性变换」容差（唯一真源）。

为什么要单独一支模块：同一次运行里，产物摘要会因两类**确定性、语义中性**的
引擎动作而与子 Agent 落盘的原始摘要不同：

1. 选项打乱（``scripts/shuffle_options.py``）：把选择题选项随机重排，内容不变，
   但文件字节变了。台账 ``.pd/shuffle-map.json`` 的 ``transitions`` 记录
   ``before_sha -> after_sha``，可证明「当前产物 == 被审读候选 + 唯一打乱」。
2. T4 验收记录的主控盖章（``t4_review_batch_nodes._stamp_review_provenance``
   等）：只**追加**字段（本节内容摘要、复审规则版本、复用标记…），不改结论与
   issues。

此前三处各写一套判定：``scripts/check_agent_audit.py``（交付门禁）、
``scripts/review_projection.py``（审读投影）、``workflow/nodes/semantic_nodes.py``
（语义结论对账）都放行这两类变换，而 ``workflow/nodes/agent_evidence.py`` 的
``evidence_matches`` 只做字面 sha256 相等 → 「门禁 PASS 但 run_dispatch 判
attested_mismatch 并 HALT（无逃生阀）」。本模块把口径收敛成一份，三处与
``agent_evidence`` 共用。

本模块只依赖标准库，不反向依赖任何门禁脚本。
"""

import hashlib
import json
import os
from typing import Dict, List, Optional

#: 打乱血缘台账（与 scripts/check_semantic.py 的 SHUFFLE_MAP_REL 同值）。
SHUFFLE_MAP_REL = os.path.join(".pd", "shuffle-map.json")

#: T4 验收记录里由主控追加的盖章字段（只追加、不改结论）。
ACCEPTANCE_STAMPED_KEYS = (
    "scope_content_digest",     # 本节内容摘要（主控盖章）
    "chapter_digest",           # 章节级上下文摘要（主控盖章）
    "review_rule_version",      # 复审规则版本（主控盖章）
    "macro_semantic_digest",    # 宏/模板语义版本（主控盖章）
    "delivery_check_ref",       # 复用旧审读时重测的本轮交付指纹
    "content_review_reused",    # 复用标记（旧审读指纹≠本轮）
    "reuse_binding",            # scope 级复用证据
)

#: classroom-plan.md 的生成标记（gen_classroom_plan 落盘时写入）。
_GENERATED_MARKER_RE = r"<!--\s*generated-by:\s*gen_classroom_plan\s+v\d+\s+digest=([0-9a-fA-F]+)\s*-->"


def load_shuffle_edges(self_dir: str) -> Dict[str, List[str]]:
    """打乱血缘台账 → ``{before_sha: [after_sha, …]}``（缺失/畸形返回 {}）。"""
    if not self_dir:
        return {}
    path = os.path.join(self_dir, SHUFFLE_MAP_REL)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    raw = data.get("transitions")
    if not isinstance(raw, dict):
        return {}
    edges: Dict[str, List[str]] = {}
    for entries in raw.values():
        if not isinstance(entries, list):
            continue
        for pair in entries:
            if not isinstance(pair, list) or len(pair) != 2:
                continue
            before, after = str(pair[0] or ""), str(pair[1] or "")
            if before and after:
                edges.setdefault(before, []).append(after)
    return edges


def shuffle_bound(record_digest: str, current_digest: str,
                  edges: Dict[str, List[str]], limit: int = 32) -> bool:
    """血缘可达性：候选摘要经确定性打乱迁移链能否到达当前摘要。

    与 ``scripts/check_semantic.shuffle_bound`` 逐行同义（BFS，限深 32）：
    打乱是语义中性变换，血缘台账证明「当前切片 == 被审读候选 + 打乱」。
    """
    if not record_digest or not current_digest:
        return False
    if record_digest == current_digest:
        return True
    seen = {record_digest}
    frontier = [record_digest]
    for _ in range(limit):
        nxt = []
        for digest in frontier:
            for after in edges.get(digest, []):
                if after == current_digest:
                    return True
                if after not in seen:
                    seen.add(after)
                    nxt.append(after)
        if not nxt:
            return False
        frontier = nxt
    return False


def acceptance_stripped_match(ev_sha: str, abs_path: str) -> bool:
    """验收记录：剥掉主控盖章字段后，正文摘要是否等于证据记录里的摘要。

    只对「确实带盖章字段」的记录生效；没有盖章字段 → False（不做背书）。
    序列化口径（ensure_ascii=False, indent=2, utf-8）必须与子 Agent 落盘
    原文一致，否则剥完也对不上。
    """
    if not ev_sha or not abs_path or not os.path.isfile(abs_path):
        return False
    try:
        with open(abs_path, "r", encoding="utf-8-sig") as f:
            record = json.load(f)
        if not isinstance(record, dict):
            return False
        if not any(k in record for k in ACCEPTANCE_STAMPED_KEYS):
            return False
        cleaned = {k: v for k, v in record.items()
                   if k not in ACCEPTANCE_STAMPED_KEYS}
        raw = json.dumps(cleaned, ensure_ascii=False, indent=2).encode("utf-8")
        return hashlib.sha256(raw).hexdigest() == ev_sha
    except (OSError, ValueError, TypeError):
        return False


def generated_marker_match(abs_path: str) -> bool:
    """``classroom-plan.md``：文件内 generated-by 标记里的 digest 是否对得上正文。

    引擎（gen_classroom_plan）在正文后追加一行带 digest 的生成标记；把标记
    剥掉后重算 sha256，与标记里记录的 digest 相等 → 说明正文没被手改。
    """
    if not abs_path or not os.path.isfile(abs_path):
        return False
    import re
    try:
        with open(abs_path, "r", encoding="utf-8-sig") as f:
            content = f.read()
        match = re.search(_GENERATED_MARKER_RE, content)
        if not match:
            return False
        recorded = match.group(1).lower()
        body = content[:match.start()] + content[match.end():]
        actual = hashlib.sha256(
            body.replace("\r\n", "\n").encode("utf-8")).hexdigest().lower()
        return recorded == actual
    except OSError:
        return False


def digest_match(ev_sha: Optional[str], disk_sha: Optional[str], rel: str = "",
                 self_dir: str = "",
                 shuffle_edges: Optional[Dict[str, List[str]]] = None) -> bool:
    """证据摘要 vs 盘面摘要是否「允许地一致」。

    四条路径：字面相等 / 打乱血缘可达 / 验收记录剥离盖章 / classroom-plan
    生成标记自洽。``shuffle_edges`` 可外部预加载（批量对账时避免反复读台账）。
    """
    if not ev_sha or not disk_sha:
        return False
    if ev_sha == disk_sha:
        return True
    norm_rel = str(rel or "").replace("\\", "/")
    if self_dir:
        edges = (shuffle_edges if shuffle_edges is not None
                 else load_shuffle_edges(self_dir))
        if edges and shuffle_bound(ev_sha, disk_sha, edges):
            return True
        abs_path = os.path.join(self_dir, norm_rel) if norm_rel else ""
        if norm_rel.startswith(".pd/acceptance/") and norm_rel.endswith(".json"):
            if acceptance_stripped_match(ev_sha, abs_path):
                return True
        if norm_rel == "classroom-plan.md":
            if generated_marker_match(abs_path):
                return True
    return False
