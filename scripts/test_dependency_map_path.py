#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_dependency_map_path.py — A33 依赖表路径与多行合并回归（unittest）

事故背景（CA.11.2 实战）：
    ``section_batch_nodes.DEPENDENCY_MAP_REL`` 硬写 ``.pd/dependency-map.md``，
    而 T1 dependency-planner 的产物白名单（contracts.py / mapping_nodes）与
    现网工程的真实文件都在 ``<self_dir>/dependency-map.md`` ⇒
    ``_parse_dependency_map`` 恒返回 ``{}``，拓扑排序**从未生效**且不报错。
    同一类错位还让 ``t4_review_batch_nodes._chapter_context_digest`` 把依赖图
    记成 ``":missing"``——依赖图变了，跨节验收缓存却不失效。

第二处（A33b）：同一节点在依赖表里合法地占多行（一行一条前置 / 一张知识卡，
现网 sec2 就占 6 行）。旧实现 ``deps[node] = found`` 让最后一行覆盖前文，
把真实的 ``sec2 ← sec1`` 抹掉，路径修对了拓扑序也照样退化。

覆盖：
    A33-1 根目录 dependency-map.md 能被读到（主路径）
    A33-2 老位置 .pd/dependency-map.md 仍能读到（兜底，不破坏既有工程）
    A33-3 两处都有时根目录优先
    A33-4 多行登记同一节点 → 前置并集累积，不被后行覆盖
    A33-5 顺序：依赖表把 sec2 排在 sec1 之前时，派发序被纠正为 sec1 → sec2
    A33-6 T4 章节上下文摘要：依赖图内容变化必须改变摘要（旧实现恒 ":missing"）
    A33-7 T4 摘要对同内容稳定（不引入随机性）

运行: python -m pytest scripts/test_dependency_map_path.py -q
"""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
PLUGIN_ROOT = os.path.abspath(os.path.join(HERE, ".."))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from workflow.nodes import section_batch_nodes as sbn  # noqa: E402
from workflow.nodes import t4_review_batch_nodes as t4nodes  # noqa: E402


HEADER = """| 节点 | 前置节点 | 说明 | 是否必需 |
|---|---|---|---|
"""


def _dep_table(*rows):
    """拼一张依赖表：每行 ``(节点, 前置节点)``。"""
    body = "".join("| %s | %s | 说明 | 是 |\n" % (n, p) for n, p in rows)
    return HEADER + body


class _TmpProject(object):
    """临时 self 工程（含 .pd/ 与可选的 tex 装配文件）。"""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="qchain-depmap-")

    def write(self, rel, text):
        path = os.path.join(self.dir, rel)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        return path

    def exists(self, rel):
        return os.path.isfile(os.path.join(self.dir, rel))


class A33DependencyMapPath(unittest.TestCase):
    """A33-1..5：依赖表位置解析 + 多行并集 + 拓扑序。"""

    def setUp(self):
        self.p = _TmpProject()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.p.dir, True))

    # -- A33-1 ------------------------------------------------------------
    def test_root_dependency_map_is_read(self):
        self.p.write("dependency-map.md", _dep_table(("sec2", "sec1")))
        self.assertEqual(sbn.dependency_map_rel(self.p.dir), "dependency-map.md")
        self.assertEqual(sbn._parse_dependency_map(self.p.dir),
                         {"sec2": ["sec1"]})

    # -- A33-2 ------------------------------------------------------------
    def test_legacy_pd_location_still_read(self):
        self.p.write(os.path.join(".pd", "dependency-map.md"),
                     _dep_table(("sec2", "sec1")))
        self.assertEqual(sbn.dependency_map_rel(self.p.dir),
                         os.path.join(".pd", "dependency-map.md"))
        self.assertEqual(sbn._parse_dependency_map(self.p.dir),
                         {"sec2": ["sec1"]})

    # -- A33-3 ------------------------------------------------------------
    def test_root_wins_over_legacy(self):
        self.p.write(os.path.join(".pd", "dependency-map.md"),
                     _dep_table(("sec3", "sec9")))
        self.p.write("dependency-map.md", _dep_table(("sec2", "sec1")))
        self.assertEqual(sbn.dependency_map_rel(self.p.dir), "dependency-map.md")
        self.assertEqual(sbn._parse_dependency_map(self.p.dir),
                         {"sec2": ["sec1"]})

    # -- A33-4 ------------------------------------------------------------
    def test_repeated_node_rows_union_instead_of_overwrite(self):
        """事故原样：sec2 先登记 sec1，后面几行只登记知识卡（PK-0x）。"""
        self.p.write("dependency-map.md", _dep_table(
            ("sec1", "PK-01"),
            ("sec2", "sec1"),
            ("sec2", "PK-04"),
            ("sec2", "PK-06"),
        ))
        deps = sbn._parse_dependency_map(self.p.dir)
        # sec1 的知识卡前置不是节，被过滤；sec2 的 sec1 依赖必须活下来
        self.assertEqual(deps.get("sec1"), [])
        self.assertEqual(deps.get("sec2"), ["sec1"])

    # -- A33-5 ------------------------------------------------------------
    def test_topological_order_uses_root_map(self):
        self.p.write("dependency-map.md", _dep_table(("sec2", "sec1")))
        # 传入顺序故意把 sec2 放前面（模拟 expected_sections 之外的情形）
        order = sbn._order_pending_sections(
            self.p.dir, ["sec2", "sec1"], ["sec1", "sec2"])
        self.assertEqual(order, ["sec1", "sec2"])
        # 无依赖表时严格回退传入基准顺序，绝不重排
        os.remove(os.path.join(self.p.dir, "dependency-map.md"))
        self.assertEqual(
            sbn._order_pending_sections(self.p.dir, ["sec2", "sec1"],
                                        ["sec2", "sec1"]),
            ["sec2", "sec1"])


class A33ChapterDigest(unittest.TestCase):
    """A33-6..7：T4 章节上下文摘要必须真的吃到依赖图。"""

    def setUp(self):
        self.p = _TmpProject()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.p.dir, True))
        self.p.write("main.tex", "\\input{sec1.tex}\n\\input{sec2.tex}\n")
        self.p.write("sec1.tex", "见 \\ref{sec2}\n")
        self.p.write("sec2.tex", "见 sec1 的结论\n")

    def _digest(self):
        return t4nodes._chapter_context_digest(self.p.dir, ["sec1", "sec2"])

    # -- A33-6 ------------------------------------------------------------
    def test_dependency_graph_change_changes_digest(self):
        self.p.write("dependency-map.md", _dep_table(("sec2", "sec1")))
        before = self._digest()
        # 依赖图变化（sec2 不再依赖 sec1）→ 摘要必须变，否则过期验收会被复用
        self.p.write("dependency-map.md", _dep_table(("sec2", "sec1"),
                                                     ("sec1", "sec2")))
        self.assertNotEqual(before, self._digest())
        # 依赖图删除也要变（缺失 ≠ 有内容）
        os.remove(os.path.join(self.p.dir, "dependency-map.md"))
        self.assertNotEqual(before, self._digest())

    # -- A33-7 ------------------------------------------------------------
    def test_digest_is_stable_for_same_content(self):
        self.p.write("dependency-map.md", _dep_table(("sec2", "sec1")))
        self.assertEqual(self._digest(), self._digest())
        # 老位置同样参与摘要（兜底路径不是死代码）：只有 .pd/ 版本时内容变化
        # 也必须让摘要变。注：摘要里带相对路径标签，故根目录与 .pd/ 的摘要
        # 本就不相等——这里断言的是「兜底路径有内容敏感性」。
        legacy = _TmpProject()
        self.addCleanup(lambda: __import__("shutil").rmtree(legacy.dir, True))
        legacy.write("main.tex", "\\input{sec1.tex}\n\\input{sec2.tex}\n")
        legacy.write("sec1.tex", "见 \\ref{sec2}\n")
        legacy.write("sec2.tex", "见 sec1 的结论\n")
        legacy.write(os.path.join(".pd", "dependency-map.md"),
                     _dep_table(("sec2", "sec1")))
        before = t4nodes._chapter_context_digest(legacy.dir, ["sec1", "sec2"])
        legacy.write(os.path.join(".pd", "dependency-map.md"),
                     _dep_table(("sec2", "sec1"), ("sec1", "sec2")))
        self.assertNotEqual(
            before, t4nodes._chapter_context_digest(legacy.dir, ["sec1", "sec2"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
