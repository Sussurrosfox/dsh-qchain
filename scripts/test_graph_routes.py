#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_graph_routes.py — 卡 05：真实编译图的路由完备性与零派发复用路径。

ROUTE-01  全部 scope 复用（零请求）→ 真实编译图跑到 t4_join_review，
          不出现 unknown target、不触发额外 agent 派发（t4_dispatch_review 零调用）。
ROUTE-02  每个条件边路由函数的全部返回值都在对应 path_map 内、path_map 目标
          都是真实节点、所有节点自 START 可达。

只使用 fake 节点 / 真实节点 + 假 ScriptRunner、MemorySaver；不启动真实流水线、
不派发真实 Agent、不读令牌。旧的纯边函数测试（test_t4_review_batch.py
test_t12_route_after_plan_zero_dispatch）保持不变。

Wave-3 Lead 布线追加（2026-11-19）：
ROUTE-WP7 / ROUTE-WP11 两类：装配→引擎登记对话 hook→shuffle、验收通过→真人
冒烟复核断点→交付的新拓扑契约，以及新 stage 字面量/state 键声明完备性。
"""

import ast
import inspect
import os
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
PLUGIN_ROOT = os.path.abspath(os.path.join(HERE, ".."))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from langgraph.checkpoint.memory import MemorySaver  # noqa: E402
from langgraph.graph import END, START  # noqa: E402

import test_t4_review_batch as tb  # noqa: E402
from workflow import graph as wf_graph  # noqa: E402
from workflow.nodes import t4_review_batch_nodes as t4nodes  # noqa: E402


def _compile(**node_overrides):
    """按需把 workflow.graph 模块名下的 node_* 换成 fake，再编译真实图。"""
    patches = [mock.patch.object(wf_graph, name, fake)
               for name, fake in node_overrides.items()]
    for p in patches:
        p.start()
    try:
        return wf_graph.create_shrink_courseware_graph(checkpointer=MemorySaver())
    finally:
        for p in patches:
            p.stop()


def _branch_specs(compiled):
    """(源节点, 路由函数名, BranchSpec) 列表——来自真实编译产物。"""
    out = []
    for src, branches in compiled.builder.branches.items():
        for name, spec in branches.items():
            out.append((src, name, spec))
    return out


def _literal_returns(func):
    """AST 枚举路由函数全部 return 值；任何非字面量/END 的返回都视为无法枚举。"""
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    values, unresolved = set(), []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Return):
            continue
        v = node.value
        if isinstance(v, ast.Constant) and isinstance(v.value, str):
            values.add(v.value)
        elif isinstance(v, ast.Name) and v.id == "END":
            values.add(END)
        else:
            unresolved.append(ast.dump(v) if v is not None else "None")
    return values, unresolved


class ROUTE02_RouteTargetsReachable(unittest.TestCase):
    """ROUTE-02：边函数返回值 ⊆ path_map ⊆ 真实节点，且全图可达。"""

    @classmethod
    def setUpClass(cls):
        cls.compiled = wf_graph.create_shrink_courseware_graph(
            checkpointer=MemorySaver())
        cls.specs = _branch_specs(cls.compiled)

    def test_there_are_conditional_edges_to_check(self):
        self.assertGreaterEqual(len(self.specs), 10)

    def test_every_route_return_value_is_in_path_map(self):
        problems = []
        for src, name, spec in self.specs:
            func = spec.path.func
            returns, unresolved = _literal_returns(func)
            if unresolved:
                problems.append(f"{src}:{name} 存在无法枚举的返回表达式 {unresolved}")
            missing = returns - set(spec.ends)
            if missing:
                problems.append(
                    f"{src}:{name} 返回 {sorted(missing)} 但 path_map 只有 "
                    f"{sorted(spec.ends)}（运行时将抛 unknown target）")
        self.assertEqual(problems, [], "\n".join(problems))

    def test_every_path_map_target_is_a_real_node(self):
        nodes = set(self.compiled.builder.nodes) | {END}
        bad = [(src, k, v) for src, _n, spec in self.specs
               for k, v in spec.ends.items() if v not in nodes]
        self.assertEqual(bad, [])

    def test_t4_plan_review_path_map_has_join(self):
        """t4_plan_review 的 path_map 必含零派发直收目标 t4_join_review。"""
        (spec,) = [s for src, _n, s in self.specs if src == "t4_plan_review"]
        self.assertIn("t4_join_review", spec.ends)
        self.assertIn("t4_dispatch_review", spec.ends)
        self.assertIn(END, spec.ends)

    def test_every_node_reachable_from_start(self):
        b = self.compiled.builder
        succ = {}
        for a, c in b.edges:
            succ.setdefault(a, set()).add(c)
        for src, _n, spec in self.specs:
            succ.setdefault(src, set()).update(spec.ends.values())
        seen, todo = set(), [START]
        while todo:
            cur = todo.pop()
            if cur in seen:
                continue
            seen.add(cur)
            todo.extend(succ.get(cur, ()))
        unreachable = set(b.nodes) - seen
        self.assertEqual(unreachable, set(), f"不可达节点: {sorted(unreachable)}")


class _Counter:
    """记录 fake 节点调用次数与名称。"""

    def __init__(self):
        self.calls = []

    def node(self, name, patch):
        def _fake(state):
            self.calls.append(name)
            return dict(patch)
        _fake.__name__ = f"fake_{name}"
        return _fake


class ROUTE01_ZeroDispatchReuseOnRealGraph(unittest.TestCase):
    """ROUTE-01：零请求复用路径走真实编译图，直达 join。

    Wave-3 布线注（2026-11-19）：legacy 图验收 PROCEED 现在先经真人复核断点
    （t4_human_review）再到交付——本类三处夹具同步补假断点节点（真实断点
    行为由 ROUTE_WP11_HumanReviewBreakpointIntegration 专测）。
    """

    def _run(self, graph, state, thread="zero-dispatch"):
        cfg = {"configurable": {"thread_id": thread}}
        graph.update_state(cfg, state, as_node="t4_make_review_pack")
        return cfg, graph.invoke(None, cfg)

    def test_fake_nodes_zero_dispatch_reaches_join_without_extra_agent(self):
        cnt = _Counter()
        graph = _compile(
            node_t4_plan_review=cnt.node("t4_plan_review", {
                "stage": "T4_REVIEW_RUNNING", "dispatch_mode": "reused"}),
            node_t4_dispatch_review=cnt.node("t4_dispatch_review", {
                "stage": "T4_REVIEW_RUNNING"}),
            node_t4_join_review=cnt.node("t4_join_review", {
                "stage": "T4_ACCEPTANCE_PENDING", "routing_action": "PROCEED"}),
            node_t4_verify_acceptance=cnt.node("t4_verify_acceptance", {
                "stage": "T4_ACCEPTED", "routing_action": "PROCEED"}),
            node_t4_human_review=cnt.node("t4_human_review", {
                "stage": "T4_HUMAN_REVIEWED", "routing_action": "PROCEED"}),
            node_t4_promote_and_deliver=cnt.node("t4_promote_and_deliver", {
                "stage": "DELIVERED"}),
        )
        _cfg, result = self._run(graph, {"stage": "T4_REVIEW_PACKED",
                                         "history": []})
        self.assertEqual(
            cnt.calls,
            ["t4_plan_review", "t4_join_review", "t4_verify_acceptance",
             "t4_human_review", "t4_promote_and_deliver"])
        self.assertNotIn("t4_dispatch_review", cnt.calls)  # 额外派发次数 = 0
        self.assertEqual(result["stage"], "DELIVERED")

    def test_real_plan_and_join_nodes_reuse_all_scopes_zero_requests(self):
        """真实 t4_plan_review / t4_join_review + 假 ScriptRunner：全 scope 已复用。"""
        cnt = _Counter()
        with tempfile.TemporaryDirectory() as d:
            tb.sbn._reset_pool()
            unreg = tb.register_capable_worker(8)
            try:
                sections = ("sec1", "sec2")
                self_dir = tb.make_self(d, sections)
                state = tb.base_state(self_dir, sections)
                chapter_digest = t4nodes._chapter_context_digest(
                    self_dir, list(sections))
                for sec in sections:
                    tb.write_scope_record(
                        self_dir, sec,
                        scope_digest=t4nodes._scope_content_digest(self_dir, sec),
                        chapter_digest=chapter_digest,
                        rule_version=t4nodes.REVIEW_RULE_VERSION,
                        # 任务16（C7）：复审规则 1.1 起，合法的「上一轮已 PASS」记录
                        # 必须带宏/模板语义绑定，否则一律按过期内容审读重派。
                        macro_digest=t4nodes._current_macro_digest(self_dir))

                def real_plan(s):
                    cnt.calls.append("t4_plan_review")
                    with mock.patch.object(
                            t4nodes, "ScriptRunner", tb.fake_runner("PASS")):
                        return t4nodes.node_t4_plan_review(s)

                def real_join(s):
                    cnt.calls.append("t4_join_review")
                    with mock.patch.object(t4nodes, "_live_pool",
                                           lambda *a, **k: None), \
                            mock.patch.object(
                                t4nodes, "interrupt",
                                lambda p: self.fail("零派发轮不得 interrupt")):
                        return t4nodes.node_t4_join_review(s)

                graph = _compile(
                    node_t4_plan_review=real_plan,
                    node_t4_dispatch_review=cnt.node(
                        "t4_dispatch_review", {"stage": "HALTED"}),
                    node_t4_join_review=real_join,
                    node_t4_verify_acceptance=cnt.node(
                        "t4_verify_acceptance", {"stage": "T4_ACCEPTED"}),
                    node_t4_human_review=cnt.node(
                        "t4_human_review", {
                            "stage": "T4_HUMAN_REVIEWED",
                            "routing_action": "PROCEED"}),
                    node_t4_promote_and_deliver=cnt.node(
                        "t4_promote_and_deliver", {"stage": "DELIVERED"}),
                )
                _cfg, result = self._run(graph, state, thread="real-reuse")
            finally:
                unreg()
                tb.sbn._reset_pool()
        self.assertNotIn("t4_dispatch_review", cnt.calls)
        self.assertEqual(
            cnt.calls[:2], ["t4_plan_review", "t4_join_review"])
        self.assertEqual(result["dispatch_metrics"]["submitted"], 0)
        self.assertEqual(result["dispatch_metrics"]["reused"], 2)
        self.assertEqual(result["stage"], "DELIVERED")

    def test_pending_dispatch_route_still_goes_through_dispatch_node(self):
        """回归保护：有请求（T4_REVIEW_PENDING）时仍必须经 dispatch 节点。"""
        cnt = _Counter()
        graph = _compile(
            node_t4_plan_review=cnt.node("t4_plan_review", {
                "stage": "T4_REVIEW_PENDING"}),
            node_t4_dispatch_review=cnt.node("t4_dispatch_review", {
                "stage": "T4_REVIEW_RUNNING"}),
            node_t4_join_review=cnt.node("t4_join_review", {
                "stage": "T4_ACCEPTANCE_PENDING"}),
            node_t4_verify_acceptance=cnt.node("t4_verify_acceptance", {
                "stage": "T4_ACCEPTED", "routing_action": "PROCEED"}),
            node_t4_human_review=cnt.node("t4_human_review", {
                "stage": "T4_HUMAN_REVIEWED", "routing_action": "PROCEED"}),
            node_t4_promote_and_deliver=cnt.node("t4_promote_and_deliver", {
                "stage": "DELIVERED"}),
        )
        self._run(graph, {"stage": "T4_REVIEW_PACKED", "history": []},
                  thread="pending")
        self.assertEqual(
            cnt.calls,
            ["t4_plan_review", "t4_dispatch_review", "t4_join_review",
             "t4_verify_acceptance", "t4_human_review",
             "t4_promote_and_deliver"])


# ---------------------------------------------------------------------------
# Wave-3 Lead 布线契约（WP-7 / WP-11，2026-11-19）
# ---------------------------------------------------------------------------

def _succ(compiled):
    b = compiled.builder
    succ = {}
    for a, c in b.edges:
        succ.setdefault(a, set()).add(c)
    for src, branches in b.branches.items():
        for _name, spec in branches.items():
            succ.setdefault(src, set()).update(spec.ends.values())
    return succ


def _branch_ends(compiled, src):
    (spec,) = [s for _n, s in compiled.builder.branches[src].items()]
    return spec.ends


class ROUTE_WP7_AssembleToRegisterHooks(unittest.TestCase):
    """两图 t2_assemble_main 的 PROCEED 出边都先进 t2_register_hooks。"""

    def setUp(self):
        self.legacy = wf_graph.create_legacy_graph()
        self.fast = wf_graph.create_fast_graph()

    def test_legacy_assemble_proceeds_to_register_hooks(self):
        ends = _branch_ends(self.legacy, "t2_assemble_main")
        self.assertEqual(
            ends.get("t2_shuffle_options"), "t2_register_hooks",
            "legacy：装配 PROCEED 字面量必须重映射到 hook 登记节点")

    def test_legacy_register_hooks_wired(self):
        s = _succ(self.legacy)
        self.assertIn("t2_register_hooks", s["t2_assemble_main"])
        self.assertIn("t2_shuffle_options", s["t2_register_hooks"])
        self.assertIn("__end__", s["t2_register_hooks"],
                      "登记节点 HALTED → END（route_after_assemble 复用）")

    def test_fast_assemble_proceeds_to_register_hooks(self):
        ends = _branch_ends(self.fast, "t2_assemble_main")
        self.assertEqual(ends.get("t2_shuffle_options"), "t2_register_hooks",
                         "fast：装配 PROCEED 字面量必须重映射到 hook 登记节点")

    def test_fast_register_hooks_wired(self):
        s = _succ(self.fast)
        self.assertIn("t2_register_hooks", s["t2_assemble_main"])
        self.assertIn("t2_shuffle_options", s["t2_register_hooks"])
        self.assertIn("__end__", s["t2_register_hooks"])


class ROUTE_WP11_AcceptanceToHumanReview(unittest.TestCase):
    """两图验收 PROCEED 都先经真人复核断点再到交付。"""

    def setUp(self):
        self.legacy = wf_graph.create_legacy_graph()
        self.fast = wf_graph.create_fast_graph()

    def test_legacy_acceptance_proceed_maps_to_human_review(self):
        ends = _branch_ends(self.legacy, "t4_verify_acceptance")
        self.assertEqual(
            ends.get("t4_promote_and_deliver"), "t4_human_review",
            "legacy：router 字面量不动，目标重映射到真人复核断点")

    def test_legacy_human_review_selfloop_and_deliver(self):
        ends = _branch_ends(self.legacy, "t4_human_review")
        self.assertEqual(ends.get("t4_promote_and_deliver"), "t4_promote_and_deliver")
        self.assertEqual(ends.get("t4_human_review"), "t4_human_review",
                         "缺真人记录 → 自环重挂（Phase-0 同款断点）")
        self.assertIn("__end__", ends.values())

    def test_fast_acceptance_proceed_maps_to_human_review(self):
        ends = _branch_ends(self.fast, "t4_verify_acceptance")
        self.assertEqual(ends.get("t4_promote_and_deliver"), "t4_human_review")

    def test_fast_human_review_selfloop_and_deliver(self):
        ends = _branch_ends(self.fast, "t4_human_review")
        self.assertEqual(ends.get("t4_promote_and_deliver"), "t4_promote_and_deliver")
        self.assertEqual(ends.get("t4_human_review"), "t4_human_review")
        self.assertIn("__end__", ends.values())

    def test_router_function_semantics(self):
        from workflow import edges as wf_edges
        route = wf_edges.route_after_human_review
        self.assertEqual(route({"stage": "HALTED"}), END)
        self.assertEqual(route({"stage": "T4_HUMAN_REVIEW_PENDING"}),
                         "t4_human_review")
        self.assertEqual(route({"stage": "T4_HUMAN_REVIEWED"}),
                         "t4_promote_and_deliver")


class ROUTE_WP11_StateDeclarations(unittest.TestCase):
    """新 stage 字面量与 state 键必须已声明（未声明键会被 update_state 静默丢弃）。"""

    def test_stage_literals_registered(self):
        import typing
        from workflow import state as wf_state
        hints = typing.get_type_hints(wf_state.ShrinkCoursewareState)
        stage = hints["stage"]
        args = getattr(stage, "__args__", ())
        self.assertIn("T4_HUMAN_REVIEW_PENDING", args)
        self.assertIn("T4_HUMAN_REVIEWED", args)

    def test_new_state_keys_declared(self):
        import typing
        from workflow import state as wf_state
        hints = typing.get_type_hints(wf_state.ShrinkCoursewareState)
        for key in ("smoke_human_review_passed", "smoke_human_review_skipped",
                    "human_review", "human_review_path", "human_review_halt",
                    "dialogue_hooks", "reviewer_vision_capable",
                    # 2026-12-02 视觉能力优先：机器复核放行与可修复断点
                    "smoke_machine_review_passed", "smoke_machine_check_path",
                    "machine_review", "machine_review_halt",
                    "reviewer_vision_source", "reviewer_vision_provider",
                    "reviewer_vision_model"):
            self.assertIn(key, hints, "state 键未声明：%s" % key)


class ROUTE_WP11_HumanReviewBreakpointIntegration(unittest.TestCase):
    """真节点断点行为钉在图上：无记录 → interrupt 挂起；有记录 → 放行。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = self.tmp.name
        import json
        self.json = json

    def _write_smoke_assets(self, with_review):
        smoke = os.path.join(self.d, ".pd", "review", "smoke")
        os.makedirs(smoke, exist_ok=True)
        self.json.dump(
            {"status": "pass",
             "items": [{"png": "student-p1.png"},
                       {"png": "teacher-p1.png"},
                       {"png": "teacher-opts-p2.png"}]},
            open(os.path.join(smoke, "smoke-manifest.json"), "w",
                 encoding="utf-8"))
        # 清单条目必须在盘（nodes 侧 2026-11-22 起校验存在性）：夹具补齐占位 PNG。
        for name in ("student-p1.png", "teacher-p1.png", "teacher-opts-p2.png"):
            with open(os.path.join(smoke, name), "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n")
        if with_review:
            self.json.dump(
                {"schema": "qchain-smoke-human-review/1",
                 "reviewer": "老师", "reviewed_at": "2026-11-19T20:00:00+0800",
                 "smoke_status": "pass",
                 "images": [{"file": "student-p1.png", "judgment": "pass",
                             "evidence": "四类检查逐张过目无异常"},
                            {"file": "teacher-p1.png", "judgment": "pass",
                             "evidence": "四类检查逐张过目无异常"},
                            {"file": "teacher-opts-p2.png", "judgment": "pass",
                             "evidence": "选项组完整无缺字"}]},
                open(os.path.join(smoke, "human-review.json"), "w",
                     encoding="utf-8"))

    def _run_node(self):
        # 缺记录路径会 interrupt（LangGraph 需 runnable 上下文）——单测用
        # 同款假 interrupt（与 test_human_review_nodes.py HR-02 范式一致）。
        from workflow.nodes import human_review_nodes as hrn
        interrupted = []
        orig = hrn.interrupt
        hrn.interrupt = lambda payload: interrupted.append(payload)
        try:
            state = {"self_dir": self.d, "output_format": "both",
                     "history": [], "stage": "T4_ACCEPTED",
                     "smoke_human_review_passed": False,
                     "smoke_human_review_skipped": False}
            result = hrn.node_t4_human_review(state)
        finally:
            hrn.interrupt = orig
        result["_interrupted"] = interrupted
        return result

    def test_missing_review_pends_with_halt_payload(self):
        self._write_smoke_assets(with_review=False)
        result = self._run_node()
        self.assertTrue(result["_interrupted"],
                        "缺真人记录必须先 interrupt 挂起（断点语义）")
        self.assertEqual(result.get("stage"), "T4_HUMAN_REVIEW_PENDING")
        self.assertEqual(result.get("routing_action"), "PROCEED")
        self.assertIn("human_review_halt", result)
        self.assertTrue(result.get("error_message"))

    def test_valid_review_passes(self):
        self._write_smoke_assets(with_review=True)
        result = self._run_node()
        self.assertEqual(result.get("stage"), "T4_HUMAN_REVIEWED")
        self.assertTrue(result.get("smoke_human_review_passed"))
        self.assertEqual(result.get("routing_action"), "PROCEED")

    def test_html_only_skips_breakpoint(self):
        from workflow.nodes import human_review_nodes as hrn
        self._write_smoke_assets(with_review=False)
        state = {"self_dir": self.d, "output_format": "html",
                 "history": [], "stage": "T4_ACCEPTED",
                 "smoke_human_review_passed": False,
                 "smoke_human_review_skipped": False}
        result = hrn.node_t4_human_review(state)
        self.assertEqual(result.get("stage"), "T4_HUMAN_REVIEWED")
        self.assertTrue(result.get("smoke_human_review_skipped"))

    def test_passed_flag_is_idempotent_shortcut(self):
        from workflow.nodes import human_review_nodes as hrn
        self._write_smoke_assets(with_review=False)
        state = {"self_dir": self.d, "output_format": "both",
                 "history": [], "stage": "T4_ACCEPTED",
                 "smoke_human_review_passed": True,
                 "smoke_human_review_skipped": False}
        result = hrn.node_t4_human_review(state)
        self.assertEqual(result.get("stage"), "T4_HUMAN_REVIEWED")
        self.assertTrue(result.get("smoke_human_review_passed"))


if __name__ == "__main__":
    unittest.main()
