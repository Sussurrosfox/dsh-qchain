#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_repair_deterministic.py — RC-2：确定性修复节点（引擎执行，不派 Agent）。

DET-01  有合法 plan → 调 patch_artifact 落盘成功 → stage=T3_CHECKS_PENDING/
        PROCEED，engine_repair.worker=engine（审计承认的第二类执行者）
DET-02  plan 缺失 → 写出空模板并 HALT，error_message 指名模板路径
DET-03  plan 非法/CAS 不符 → HALT，且产物一个字节不动（绝不半改）
DET-04  路由：decide_route 对 deterministic issue 返回 REPAIR_DETERMINISTIC，
        edges.route_after_checks 把它导向 repair_deterministic 节点
DET-05  编译图里确实存在 repair_deterministic 节点与回边（legacy + fast）

用 fake ScriptRunner 与临时目录；不启动真实流水线、不派 Agent。
"""

import hashlib
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
PLUGIN_ROOT = os.path.abspath(os.path.join(HERE, ".."))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from workflow import edges as wf_edges  # noqa: E402
from workflow import issues as iss  # noqa: E402
from workflow.nodes import repair_nodes as rn  # noqa: E402

FIXTURE = "| SRC-129 | |N|≤n+1 与类大小>n+1 矛盾 |\n"


def sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


class FakeScriptRunner:
    """替身：把 patch_artifact.py 的调用转成真实子进程以外的最小实现。"""

    calls = []
    exit_code = 0
    output = "[patch_artifact] 应用 1 个操作"
    fail_error = ""

    def __init__(self, self_dir):
        self.self_dir = self_dir

    def run_script(self, script_name, args):
        FakeScriptRunner.calls.append((script_name, list(args)))
        return (FakeScriptRunner.exit_code, FakeScriptRunner.output,
                FakeScriptRunner.fail_error)


class RepairDeterministicTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="det-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.self_dir = os.path.join(self.tmp, "self")
        os.makedirs(self.self_dir, exist_ok=True)
        self.cov = os.path.join(self.self_dir, "coverage-map.md")
        with open(self.cov, "w", encoding="utf-8") as f:
            f.write(FIXTURE)
        FakeScriptRunner.calls = []
        FakeScriptRunner.exit_code = 0
        FakeScriptRunner.fail_error = ""
        self._orig = rn.ScriptRunner
        rn.ScriptRunner = FakeScriptRunner

    def tearDown(self):
        rn.ScriptRunner = self._orig

    def _state(self, **extra):
        st = {"self_dir": self.self_dir, "history": [],
              "repair_target": "coverage-map.md"}
        st.update(extra)
        return st

    def _write_plan(self, ops):
        rel = rn._plan_rel("coverage-map.md")
        abs_path = os.path.join(self.self_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "w", encoding="utf-8") as f:
            json.dump({"schema_version": 1, "reason": "test", "ops": ops}, f,
                      ensure_ascii=False)
        return rel

    # -- DET-01 ----------------------------------------------------------
    def test_plan_present_is_executed_by_engine(self):
        with open(self.cov, "rb") as f:
            before = sha_bytes(f.read())
        rel = self._write_plan([{
            "op": "replace_literal", "path": "coverage-map.md",
            "expect_before_sha256": before,
            "old": "|N|≤n+1", "new": "N 的元素数不超过 n+1", "expect_count": 1}])
        patch = rn.node_repair_deterministic(self._state())
        self.assertEqual(patch["stage"], "T3_CHECKS_PENDING")
        self.assertEqual(patch["routing_action"], "PROCEED")
        self.assertEqual(patch["engine_repair"]["worker"], "engine")
        self.assertEqual(patch["engine_repair"]["status"], "applied")
        # 实际调了 patch_artifact.py，且带 --json 台账
        self.assertEqual(len(FakeScriptRunner.calls), 1)
        script, args = FakeScriptRunner.calls[0]
        self.assertEqual(script, "patch_artifact.py")
        self.assertIn("--json", args)
        self.assertEqual(args[0], self.self_dir)
        # 计划文件仍在（不经手删）
        self.assertTrue(os.path.isfile(
            os.path.join(self.self_dir, *rel.split("/"))))

    # -- DET-02 ----------------------------------------------------------
    def test_missing_plan_writes_template_and_halts(self):
        patch = rn.node_repair_deterministic(self._state())
        self.assertEqual((patch["stage"], patch["routing_action"]),
                         ("HALTED", "HALT"))
        self.assertEqual(patch["engine_repair"]["status"], "plan_missing")
        rel = rn._plan_rel("coverage-map.md")
        self.assertIn(rel, patch["error_message"])
        abs_path = os.path.join(self.self_dir, *rel.split("/"))
        self.assertTrue(os.path.isfile(abs_path))
        with open(abs_path, encoding="utf-8") as f:
            tpl = json.load(f)
        self.assertEqual(tpl["schema_version"], 1)
        self.assertIn("ops", tpl)
        # 缺计划时不调执行器、不派 Agent
        self.assertEqual(FakeScriptRunner.calls, [])

    # -- DET-03 ----------------------------------------------------------
    def test_failed_plan_halts_and_leaves_artifacts_untouched(self):
        with open(self.cov, "rb") as f:
            before = sha_bytes(f.read())
        self._write_plan([{
            "op": "replace_literal", "path": "coverage-map.md",
            "expect_before_sha256": "0" * 64,
            "old": "|N|≤n+1", "new": "X", "expect_count": 1}])
        FakeScriptRunner.exit_code = 1
        FakeScriptRunner.fail_error = "[patch_artifact] [放弃] coverage-map.md: 摘要与 expect_before_sha256 不符"
        patch = rn.node_repair_deterministic(self._state())
        self.assertEqual((patch["stage"], patch["routing_action"]),
                         ("HALTED", "HALT"))
        self.assertEqual(patch["engine_repair"]["status"], "failed")
        self.assertIn("未被应用", patch["error_message"])
        with open(self.cov, "rb") as f:
            self.assertEqual(sha_bytes(f.read()), before)

    # -- DET-04 ----------------------------------------------------------
    def test_route_and_edge_send_deterministic_to_engine_node(self):
        # 真实确定性码：课堂计划缺失 → 确定性生成（不是派作者改文本）
        issue = iss.normalize_issue(
            {"severity": "error", "message": "classroom-plan.md 缺失",
             "category": "artifact"},
            gate="check_budget")
        self.assertEqual(issue["repair_kind"], "deterministic")
        d = iss.decide_route([issue])
        self.assertEqual(d["action"], "REPAIR_DETERMINISTIC")
        self.assertFalse(d["dispatch_agent"])
        state = {"routing_action": "REPAIR_DETERMINISTIC"}
        self.assertEqual(wf_edges.route_after_checks(state),
                         "repair_deterministic")
        # HALTED 收口到 END
        self.assertEqual(wf_edges.route_after_deterministic_repair(
            {"stage": "HALTED", "routing_action": "HALT"}), END_SENTINEL)

    # -- DET-05 ----------------------------------------------------------
    def test_graph_registers_node_in_both_versions(self):
        from workflow import graph as g
        for factory in (g.create_legacy_graph, g.create_fast_graph):
            compiled = factory()
            nodes = set(compiled.get_graph().nodes)
            self.assertIn("repair_deterministic", nodes, factory.__name__)


from langgraph.graph import END as END_SENTINEL  # noqa: E402

# ===========================================================================
# Wave-3（Agent E）追加：预算事务卫生闭环
#   REC-REROUTE-01     recovery.reroute_to 丢弃 pending dispatch 时退款
#                      （与 abandon_dispatch/retry_gate 同款接线）
#   REC-REROUTE-01b    无预留可退 → 纯路由 patch（noop，不携带预算键）
#   REPAIR-INLINE-VOID-01  误路由自纠后 repair_section 重建正式单 →
#                      从未落盘的内联 reserved 预留被退（misrouted），
#                      by_scope 回落（1 轮误路由修不再烧 2 份额度）
#   REPAIR-INLINE-VOID-02  内联单已落盘 .pd/agent-requests/ → 是正式单，
#                      预留是活的，不退
# ===========================================================================

from workflow import recovery  # noqa: E402
from workflow import repair_budget  # noqa: E402


def _entry(scope, dispatch_id, cause="content", status="reserved"):
    return repair_budget.attempt_log_entry(
        scope, 1, 1, dispatch_id, "fp-" + dispatch_id, "d-" + dispatch_id,
        "内容或结构检查未通过", cause=cause, status=status)


class RerouteRefundTest(unittest.TestCase):
    """遗留 A：reroute_to 的补丁丢弃 pending dispatch 时接一次退款。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="reroute-refund-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.self_dir = os.path.join(self.tmp, "self")
        os.makedirs(self.self_dir, exist_ok=True)

    def _halt_state(self):
        return {
            "self_dir": self.self_dir,
            "pending_dispatch": {"dispatch_id": "dsp-old-req",
                                 "artifacts": ["sec3.tex"]},
            "repair_attempt_log": [_entry("sec3", "dsp-old-req")],
            "repair_attempts_by_scope": {"sec3": 1},
            "repair_attempts_total": 1,
            "repair_attempts_by_cause": {"content": 1},
        }

    # -- REC-REROUTE-01 --------------------------------------------------
    def test_reroute_to_refunds_reserved_attempt(self):
        as_node, patch = recovery._patch_for(
            "reroute_to", self_dir=self.self_dir, target="t3_checks",
            dispatch_id=None, budgets={}, reason="人工重路由",
            halt_state=self._halt_state())
        # 路由契约不变：照旧去 t2_shuffle_options、ROUTED、单已清空
        self.assertEqual(as_node, "t2_shuffle_options")
        self.assertEqual(patch["stage"], "ROUTED")
        self.assertIsNone(patch["pending_dispatch"])
        self.assertEqual(patch["reroute_target"], "t3_checks")
        # 退款：reserved → void(dropped_by_recovery)，额度回落到 0
        log = patch["repair_attempt_log"]
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["dispatch_id"], "dsp-old-req")
        self.assertEqual(log[0]["status"], "void")
        self.assertTrue(log[0].get("voided"))
        self.assertEqual(log[0].get("void_reason"),
                         repair_budget.VOID_DROPPED_BY_RECOVERY)
        self.assertEqual(patch["repair_attempts_by_scope"], {})
        self.assertEqual(patch["repair_attempts_total"], 0)

    # -- REC-REROUTE-01b --------------------------------------------------
    def test_reroute_to_without_reservation_is_pure_routing(self):
        halt_state = {"self_dir": self.self_dir, "pending_dispatch": None}
        as_node, patch = recovery._patch_for(
            "reroute_to", self_dir=self.self_dir, target="t3_checks",
            dispatch_id=None, budgets={}, reason="人工重路由",
            halt_state=halt_state)
        self.assertEqual(as_node, "t2_shuffle_options")
        self.assertEqual(patch["stage"], "ROUTED")
        # noop：不带任何预算键（非返修单不受影响）
        self.assertNotIn("repair_attempt_log", patch)
        self.assertNotIn("repair_attempts_by_scope", patch)


class StaleInlineReservationTest(unittest.TestCase):
    """遗留 B：repair_section 重建正式单时回收同 scope 陈旧内联预留。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="inline-void-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.self_dir = os.path.join(self.tmp, "self")
        os.makedirs(self.self_dir, exist_ok=True)
        with open(os.path.join(self.self_dir, "sec3.tex"), "w",
                  encoding="utf-8") as f:
            f.write("\\section*{第三节}\n示例内容，待返修。\n")

    def _state(self):
        return {
            "self_dir": self.self_dir,
            "history": [],
            "expected_sections": ["sec3"],
            "repair_target": "sec3",
            "repair_reason": "内容或结构检查未通过",
            "repair_issues": [
                {"severity": "error", "code": "PED-01", "scope": "sec3",
                 "qid": "sec3-q1", "evidence": "链条断裂"}],
            "dispatch_results": {
                "dsp-mis-old": {
                    "status": "no_change",
                    "misroute_corrected_to": "dsp-inline-1",
                    "misrouted_targets": ["sec3"],
                }},
            "repair_attempt_log": [_entry("sec3", "dsp-inline-1")],
            "repair_attempts_by_scope": {"sec3": 1},
            "repair_attempts_total": 1,
            "repair_attempts_by_cause": {"content": 1},
        }

    # -- REPAIR-INLINE-VOID-01 --------------------------------------------
    def test_rebuild_voids_stale_inline_reservation(self):
        patch = rn.node_repair_section(self._state())
        # 正式返修单已落盘
        req = patch["pending_dispatch"]
        req_path = os.path.join(self.self_dir, ".pd", "agent-requests",
                                req["dispatch_id"] + ".json")
        self.assertTrue(os.path.isfile(req_path))
        # 陈旧内联预留被退（misrouted），新正式单 reserved
        log = patch["repair_attempt_log"]
        self.assertEqual(len(log), 2)
        by_id = {e["dispatch_id"]: e for e in log}
        self.assertEqual(by_id["dsp-inline-1"]["status"], "void")
        self.assertTrue(by_id["dsp-inline-1"].get("voided"))
        self.assertEqual(by_id["dsp-inline-1"].get("void_reason"),
                         repair_budget.VOID_MISROUTED)
        self.assertEqual(by_id[req["dispatch_id"]]["status"], "reserved")
        # 额度回落：内联预留退 1、新正式单计 1 → by_scope=1（而非 2）
        self.assertEqual(patch["repair_attempts_by_scope"], {"sec3": 1})
        self.assertEqual(patch["repair_attempts_total"], 1)
        # history 留痕
        self.assertTrue(any(
            "退掉 sec3 已自纠未派发的内联预留 dsp-inline-1" in h
            for h in patch["history"]))
        # 误路由继承仍在：新单带 auto_corrected_from
        self.assertEqual(req["context"].get("auto_corrected_from"),
                         "dsp-mis-old")

    # -- REPAIR-INLINE-VOID-02 --------------------------------------------
    def test_written_inline_request_is_not_voided(self):
        # 已落盘 .pd/agent-requests/ 的单是正式单（预留是活的），不退
        req_dir = os.path.join(self.self_dir, ".pd", "agent-requests")
        os.makedirs(req_dir, exist_ok=True)
        with open(os.path.join(req_dir, "dsp-inline-1.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"dispatch_id": "dsp-inline-1",
                       "artifacts": ["sec3.tex"]}, f)
        patch = rn.node_repair_section(self._state())
        log = patch["repair_attempt_log"]
        by_id = {e["dispatch_id"]: e for e in log}
        self.assertEqual(by_id["dsp-inline-1"]["status"], "reserved")
        self.assertFalse(by_id["dsp-inline-1"].get("voided"))
        # 两条 reserved 都计入 → by_scope=2
        self.assertEqual(patch["repair_attempts_by_scope"], {"sec3": 2})
        self.assertEqual(patch["repair_attempts_total"], 2)
        self.assertFalse(any("内联预留" in h for h in patch["history"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
