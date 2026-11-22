#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_dispatch_interrupt.py — 任务卡20：批次派发入口（C12.2）回归测试。

覆盖「同批独立 section 一次取全部、批次索引可核对、中断载荷直接可执行」：

    PARSEL-03  dispatch_protocol_block 输出可直接执行的批次调用参数
    BIDX-01    .pd/dispatch-batches/<batch_id>.json 落盘 / 读取 / 输入校验
    BIDX-02    T2_WRITE / T2_CHECK / T4 三个计划生产节点都写批次索引
    BIDX-03    索引 plan_digest 与计划文件字节 sha256 一致
    INTR-01    批次中断载荷（T2_WRITE / T2_CHECK / T4）带 dispatch_args={self_dir,batch_id}
    INTR-02    单请求派发载荷带 dispatch_args={request_ref} 且不含 batch_id
    INTR-03    真实 interrupt() 捕获：join 节点实际下发的载荷含 dispatch_args
    WP13-A/B/C no-change 分歧器：误路由单次自纠 / 真没修好维持原 HALT /
               已自纠过一次再 no-change → [MISROUTE] HALT（fix-plan-20261119）
    WP13-D..I  report_issues 随单携带（通道优先 + 磁盘报告兜底、截断 50）、
               repair_await 放行纠正单、repair_section 继承误路由标记
    WP13-J     WP-9 误路由退款端到端：自纠成功 → 旧误派单预留按 misrouted
               作废退款（fix-plan-20261119，reserve-commit-void 事务化记账）

运行: python -m pytest -q -p no:cacheprovider scripts/test_dispatch_interrupt.py
"""

import hashlib
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
PLUGIN_ROOT = os.path.abspath(os.path.join(HERE, ".."))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from workflow import repair_budget as rb  # noqa: E402
from workflow.adapters import worker_registry  # noqa: E402
from workflow.nodes import agent_evidence  # noqa: E402
from workflow.nodes import agent_nodes  # noqa: E402
from workflow.nodes import repair_nodes as rn  # noqa: E402
from workflow.nodes import section_batch_nodes as sbn  # noqa: E402
from workflow.nodes import semantic_nodes as sn  # noqa: E402
from workflow.nodes import t4_review_batch_nodes as t4nodes  # noqa: E402
from workflow.nodes.semantic_nodes import CHECK_PLAN_REL  # noqa: E402

import test_section_batch as tsb  # noqa: E402
import test_semantic_nodes as tsn  # noqa: E402
import test_t4_review_batch as tt4  # noqa: E402


def sha_file(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def index_path(d, batch_id):
    return os.path.join(d, ".pd", "dispatch-batches", f"{batch_id}.json")


# ---------------------------------------------------------------------------
# PARSEL-03 / INTR-02：派发协议块
# ---------------------------------------------------------------------------

class TestDispatchProtocolBlock(unittest.TestCase):

    def test_keeps_three_legacy_keys(self):
        blk = agent_evidence.dispatch_protocol_block()
        self.assertEqual(
            set(blk), {"dispatch_protocol", "required_tool", "forbidden"})
        self.assertEqual(blk["dispatch_protocol"], "host-subagent-v1")
        self.assertEqual(blk["required_tool"], "qchain_dispatch")

    def test_batch_block_carries_dispatch_args(self):
        blk = agent_evidence.dispatch_protocol_block(
            batch_id="bat-t2-check-abcd1234", self_dir="/tmp/proj/self")
        self.assertEqual(blk["dispatch_protocol"], "host-subagent-v1")
        self.assertEqual(blk["dispatch_args"],
                         {"self_dir": "/tmp/proj/self",
                          "batch_id": "bat-t2-check-abcd1234"})
        self.assertEqual(blk["dispatch_batch_mode"], "single-call-per-batch")
        text = blk["dispatch_instructions"]
        self.assertIn("batch_id", text)
        self.assertIn("一次", text)          # 明确「一次取全部」
        self.assertIn("request_ref", text)   # 明确「不要逐单调用」
        self.assertNotIn("request_ref", blk["dispatch_args"])

    def test_single_request_block_carries_request_ref(self):
        blk = agent_evidence.dispatch_protocol_block(
            request_ref=".pd/agent-requests/dsp-x.json", self_dir="/tmp/proj/self")
        self.assertEqual(blk["dispatch_args"],
                         {"self_dir": "/tmp/proj/self",
                          "request_ref": ".pd/agent-requests/dsp-x.json"})
        self.assertEqual(blk["dispatch_batch_mode"], "single-request")
        self.assertNotIn("batch_id", blk["dispatch_args"])


# ---------------------------------------------------------------------------
# BIDX-01：批次索引读写
# ---------------------------------------------------------------------------

class TestBatchIndex(unittest.TestCase):

    def test_write_and_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            rel = agent_evidence.write_batch_index(
                d,
                batch_id="bat-t2-abcd1234",
                run_id="run-1",
                stage="T2",
                request_ids=["dsp-a", "dsp-b"],
                plan_rel=".pd/dispatch-plan.json",
                plan_digest="a" * 64,
                sections=["sec1", "sec2"],
                required_scope_count=2,
                dispatch_contract_version=2,
            )
            rel_norm = rel.replace("\\", "/")
            self.assertEqual(rel_norm, ".pd/dispatch-batches/bat-t2-abcd1234.json")
            self.assertTrue(os.path.isfile(index_path(d, "bat-t2-abcd1234")))
            idx = agent_evidence.load_batch_index(d, "bat-t2-abcd1234")
            self.assertIsNotNone(idx)
            self.assertEqual(idx["schema_version"], 1)
            self.assertEqual(idx["batch_id"], "bat-t2-abcd1234")
            self.assertEqual(idx["run_id"], "run-1")
            self.assertEqual(idx["stage"], "T2")
            self.assertEqual(idx["request_ids"], ["dsp-a", "dsp-b"])
            self.assertEqual(idx["request_refs"],
                             [".pd/agent-requests/dsp-a.json",
                              ".pd/agent-requests/dsp-b.json"])
            self.assertEqual(idx["plan_rel"], ".pd/dispatch-plan.json")
            self.assertEqual(idx["plan_digest"], "a" * 64)
            self.assertEqual(idx["dispatch_contract_version"], 2)

    def test_load_missing_returns_none(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(agent_evidence.load_batch_index(d, "bat-nope"))

    def test_rejects_bad_input(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                agent_evidence.write_batch_index(
                    d, batch_id="", run_id="r", stage="T2",
                    request_ids=["dsp-a"], plan_rel=".pd/dispatch-plan.json")
            with self.assertRaises(ValueError):
                agent_evidence.write_batch_index(
                    d, batch_id="bat-dup", run_id="r", stage="T2",
                    request_ids=["dsp-a", "dsp-a"],
                    plan_rel=".pd/dispatch-plan.json")
            with self.assertRaises(ValueError):
                agent_evidence.write_batch_index(
                    d, batch_id="bat-empty", run_id="r", stage="T2",
                    request_ids=[], plan_rel=".pd/dispatch-plan.json")


# ---------------------------------------------------------------------------
# BIDX-02 / BIDX-03：三个计划生产节点都写索引
# ---------------------------------------------------------------------------

class TestPlanProducersWriteIndex(unittest.TestCase):

    def test_t2_write_plan_writes_index(self):
        with tempfile.TemporaryDirectory() as d:
            self.addCleanup(tsb.register_capable_worker(4))
            tsb.write_config(d, agent_dispatch="fast")
            state = tsb.make_state(d, sections=("sec0", "sec1", "sec2"))
            patch = tsb.run_plan(state)
            self.assertEqual(patch["stage"], "T2_SECTIONS_PENDING")
            batch_id = patch["batch_id"]
            idx = agent_evidence.load_batch_index(d, batch_id)
            self.assertIsNotNone(idx, "T2_WRITE 计划必须写批次索引")
            self.assertEqual(idx["stage"], "T2")
            self.assertEqual(idx["run_id"], "test-run")
            self.assertEqual(
                idx["request_ids"],
                [r["dispatch_id"] for r in patch["dispatch_plan"]["requests_full"]])
            self.assertEqual(idx["request_refs"],
                             [f".pd/agent-requests/{did}.json"
                              for did in idx["request_ids"]])
            # 契约升级（2026-11-20）：索引不再指向共享可变的 .pd/dispatch-plan.json，
            # 而是指向按批次命名的计划快照；原路径记在 plan_source_rel 里可溯源。
            snap_rel = ".pd/dispatch-batches/%s.plan.json" % batch_id
            self.assertEqual(idx["plan_rel"], snap_rel)
            self.assertEqual(idx["plan_source_rel"], ".pd/dispatch-plan.json")
            snap_abs = os.path.join(d, *snap_rel.split("/"))
            self.assertTrue(os.path.isfile(snap_abs), "批次计划快照应落盘")
            self.assertEqual(idx["plan_digest"], sha_file(snap_abs))
            # 快照内容必须与写索引时刻的共享计划逐字节一致
            self.assertEqual(sha_file(snap_abs),
                             sha_file(os.path.join(d, ".pd", "dispatch-plan.json")))

    def test_t2_check_plan_writes_index(self):
        with tempfile.TemporaryDirectory() as d:
            tsn.write_sec(d, "sec1")
            tsn.write_sec(d, "sec2")
            state = tsn.make_check_state(d, sections=("sec1", "sec2"))
            patch, _ = tsn.run_plan_check(state)
            self.assertEqual(patch["stage"], "T2_CHECK_PENDING")
            batch_id = patch["batch_id"]
            idx = agent_evidence.load_batch_index(d, batch_id)
            self.assertIsNotNone(idx, "T2_CHECK 语义计划必须写批次索引")
            self.assertEqual(idx["stage"], "T2_CHECK")
            # 语义检查计划同样走「按批次快照」：
            snap_rel = ".pd/dispatch-batches/%s.plan.json" % batch_id
            self.assertEqual(idx["plan_rel"], snap_rel)
            self.assertEqual(idx["plan_source_rel"], CHECK_PLAN_REL)
            snap_abs = os.path.join(d, *snap_rel.split("/"))
            self.assertTrue(os.path.isfile(snap_abs), "批次计划快照应落盘")
            self.assertEqual(idx["plan_digest"], sha_file(snap_abs))
            self.assertEqual(sha_file(snap_abs), sha_file(tsn.check_plan_file(d)))

    def test_plan_snapshot_survives_shared_plan_rewrite(self):
        """批次索引一旦写下，其计划快照不受后续批次重写共享计划的影响。

        事故背景：plan_rel 指向共享 .pd/dispatch-plan.json 时，下一个批次
        一改这个文件，旧索引 plan_digest 必然失配 → 工具侧 STALE 拒绝派发。
        """
        with tempfile.TemporaryDirectory() as d:
            self.addCleanup(tsb.register_capable_worker(4))
            tsb.write_config(d, agent_dispatch="fast")
            state = tsb.make_state(d, sections=("sec0", "sec1"))
            patch = tsb.run_plan(state)
            batch_id = patch["batch_id"]
            idx = agent_evidence.load_batch_index(d, batch_id)
            snap_abs = os.path.join(d, *idx["plan_rel"].split("/"))
            digest_before = sha_file(snap_abs)
            # 模拟「后来的批次重写了共享计划」
            plan_abs = os.path.join(d, ".pd", "dispatch-plan.json")
            with open(plan_abs, "w", encoding="utf-8") as fh:
                fh.write('{"batch_id": "bat-later", "requests": []}\n')
            self.assertNotEqual(sha_file(plan_abs), digest_before)
            # 快照与索引摘要都不受影响
            self.assertEqual(sha_file(snap_abs), digest_before)
            self.assertEqual(sha_file(snap_abs), idx["plan_digest"])
            self.assertEqual(agent_evidence.load_batch_index(d, batch_id)["plan_digest"],
                             digest_before)

    def test_t4_plan_writes_index(self):
        with tempfile.TemporaryDirectory() as d:
            sbn._reset_pool()
            self.addCleanup(sbn._reset_pool)
            self.addCleanup(tt4.register_capable_worker(8))
            self_dir = tt4.make_self(d, ("sec0", "sec1", "sec2"))
            state = tt4.base_state(self_dir, ("sec0", "sec1", "sec2"))
            with mock.patch.object(t4nodes, "ScriptRunner",
                                   tt4.fake_runner("PASS")):
                patch = t4nodes.node_t4_plan_review(state)
            self.assertEqual(patch["stage"], "T4_REVIEW_PENDING")
            batch_id = patch["batch_id"]
            idx = agent_evidence.load_batch_index(self_dir, batch_id)
            self.assertIsNotNone(idx, "T4 计划必须写批次索引")
            self.assertEqual(idx["stage"], "T4")
            self.assertEqual(
                idx["request_ids"],
                [r["dispatch_id"] for r in patch["dispatch_plan"]["requests_full"]])
            self.assertEqual(
                idx["plan_digest"],
                sha_file(os.path.join(self_dir, ".pd", "dispatch-plan.json")))


# ---------------------------------------------------------------------------
# INTR-01：三种批次中断载荷都带 dispatch_args
# ---------------------------------------------------------------------------

class TestBatchInterruptPayloads(unittest.TestCase):

    def _t2_write_batch(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = tmp.name
        self.addCleanup(tsb.register_capable_worker(4))
        tsb.write_config(d, agent_dispatch="fast")
        state = tsb.make_state(d, sections=("sec0", "sec1", "sec2"))
        patch = tsb.run_plan(state)
        state.update(patch)
        return d, state, state["batch_id"], state["dispatch_plan"]["requests_full"]

    def test_t2_write_payload(self):
        d, state, batch_id, requests = self._t2_write_batch()
        plan = state["dispatch_plan"]
        payload = sbn._batch_interrupt_payload(state, plan, requests, batch_id)
        self.assertEqual(payload["dispatch_args"],
                         {"self_dir": d, "batch_id": batch_id})
        self.assertEqual(payload["batch_id"], batch_id)
        self.assertEqual(payload["dispatch_batch_mode"], "single-call-per-batch")

    def test_t2_check_payload(self):
        with tempfile.TemporaryDirectory() as d:
            tsn.write_sec(d, "sec1")
            tsn.write_sec(d, "sec2")
            state = tsn.make_check_state(d, sections=("sec1", "sec2"))
            patch, _ = tsn.run_plan_check(state)
            state.update(patch)
            batch_id = patch["batch_id"]
            plan = state["dispatch_plan"]
            requests = plan["requests_full"]
            payload = sn._check_interrupt_payload(state, plan, requests, batch_id)
            self.assertEqual(payload["dispatch_args"],
                             {"self_dir": d, "batch_id": batch_id})

    def test_t4_payload(self):
        with tempfile.TemporaryDirectory() as d:
            sbn._reset_pool()
            self.addCleanup(sbn._reset_pool)
            self.addCleanup(tt4.register_capable_worker(8))
            self_dir = tt4.make_self(d, ("sec0", "sec1", "sec2"))
            state = tt4.base_state(self_dir, ("sec0", "sec1", "sec2"))
            with mock.patch.object(t4nodes, "ScriptRunner",
                                   tt4.fake_runner("PASS")):
                patch = t4nodes.node_t4_plan_review(state)
            state.update(patch)
            batch_id = patch["batch_id"]
            plan = state["dispatch_plan"]
            requests = plan["requests_full"]
            payload = t4nodes._t4_batch_interrupt_payload(
                state, plan, requests, batch_id)
            self.assertEqual(payload["dispatch_args"],
                             {"self_dir": self_dir, "batch_id": batch_id})


# ---------------------------------------------------------------------------
# INTR-02：单请求载荷
# ---------------------------------------------------------------------------

class TestSingleRequestPayload(unittest.TestCase):

    def test_single_payload_uses_request_ref(self):
        with tempfile.TemporaryDirectory() as d:
            tsb.write_config(d)
            state = tsb.make_state(d, sections=("sec1",))
            req = agent_nodes.build_request(
                state, stage="T2_REPAIR_SEC1", role="author",
                prompt_file="subagent_prompt.md", artifacts=["sec1.tex"],
                instruction="返修 sec1", command="true", scope="sec1")
            payload = agent_nodes._interrupt_payload(req)
            self.assertEqual(payload["type"], "AGENT_DISPATCH")
            self.assertEqual(payload["dispatch_batch_mode"], "single-request")
            self.assertEqual(
                payload["dispatch_args"],
                {"request_ref": f".pd/agent-requests/{req['dispatch_id']}.json"})
            self.assertNotIn("batch_id", payload["dispatch_args"])


# ---------------------------------------------------------------------------
# INTR-03：真实 interrupt() 捕获（穿过 join 节点真实下发路径）
# ---------------------------------------------------------------------------

class TestRealInterruptCarriesDispatchArgs(unittest.TestCase):

    def setUp(self):
        self.addCleanup(sbn._reset_pool)
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.addCleanup(self.tmp.cleanup)
        tsb.write_config(self.d, agent_dispatch="fast")
        self.state = tsb.make_state(self.d, sections=("sec1", "sec2", "sec3"))
        self.state.update(tsb.run_plan(self.state))
        self.batch_id = self.state["batch_id"]
        sbn._reset_pool()  # manual 模式：无活池
        self.captured = []
        original = sbn.interrupt
        sbn.interrupt = lambda payload: self.captured.append(payload) or {}
        self.addCleanup(lambda: setattr(sbn, "interrupt", original))

    def test_join_interrupt_payload_has_dispatch_args(self):
        patch = sbn.node_t2_join_sections(self.state)
        self.assertEqual(len(self.captured), 1)
        payload = self.captured[0]
        self.assertEqual(payload["batch_id"], self.batch_id)
        self.assertEqual(payload["dispatch_args"],
                         {"self_dir": self.d, "batch_id": self.batch_id})
        self.assertEqual(patch["manual_interrupted_batch"], self.batch_id)


# ---------------------------------------------------------------------------
# WP-13（no-change 自纠路由，fix-plan-20261119）：误路由 vs 真没修好 分歧器
# ---------------------------------------------------------------------------

class TestWP13NoChangeMisroute(unittest.TestCase):
    """run_dispatch 的 no-change 分支：先判误路由，再判真没修好。

    真实事故背景：渲染门禁失败实际指向 sec6，但路由误派 sec0；sec0 返修
    代理正确地「无可修改」→ 直接 HALT 烧掉一轮派发。现在失败门禁 issue
    摘要随返修单携带（context.report_issues），no-change 时可区分两种情形。
    """

    def setUp(self):
        worker_registry.clear()
        self.addCleanup(worker_registry.clear)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.d = self._tmp.name
        self.state = self._make_state()

    def _make_state(self, **extra):
        base = {
            "self_dir": self.d, "project_root": self.d, "run_id": "test-wp13",
            "expected_sections": ["sec0", "sec6"],
            "history": [], "dispatch_results": {},
            "repair_attempts_by_scope": {}, "repair_attempts_total": 0,
            "repair_attempts_by_cause": {},
            "repair_last_fingerprint_by_scope": {},
            "repair_last_digest_by_scope": {},
            "repair_attempt_log": [],
        }
        base.update(extra)
        return base

    def _write(self, rel, content):
        path = os.path.join(self.d, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

    def _repair_request(self, target, context):
        tex = f"{target}.tex"
        self._write(tex, f"% candidate content of {target}\n")
        return agent_nodes.build_request(
            self.state, stage="REPAIR", role=f"{target} 返修专员",
            prompt_file="subagent_prompt.md", artifacts=[tex],
            instruction=f"【定点返修】请修改 {tex}。",
            command=f"python scripts/pdstate.py self/ submit {target}",
            context=context, scope=target)

    def _register_no_change_worker(self):
        worker_registry.set(
            lambda sys_prompt, user_content: json.dumps({"files": {}}),
            name="wp13-no-change-worker")

    def test_w13_a_misroute_auto_corrects_to_reported_target(self):
        """(a) no-change + 目标未被报告引用 + 有备选 → 单次自动改派纠正单。"""
        self._register_no_change_worker()
        self._write("sec6.tex", "% sec6 candidate\n")
        req = self._repair_request("sec0", {
            "repair_reason": "渲染质量门禁未通过（HTML 乱码）：详见 .pd/reports/check_render.json。",
            "target_section": "sec0",
            "report_issues": [
                {"code": "RENDER_MATH_BROKEN",
                 "message": "数学段损坏 in sec6.tex", "scope": "sec6"},
            ],
        })
        res = agent_nodes.run_dispatch(
            self.state, req, success_stage="T2_SECTIONS_STAGED",
            success_history="Repair: done")
        # 完全镜像 node_repair_section 的返回 patch 形状
        self.assertEqual(res["stage"], "REPAIR_LOOP")
        self.assertEqual(res["routing_action"], "REPAIR_SECTION")
        self.assertEqual(res["repair_target"], "sec6")
        self.assertEqual(res["active_section"], "sec6")
        new_req = res["pending_dispatch"]
        self.assertEqual(new_req["artifacts"], ["sec6.tex"])
        self.assertEqual(new_req["scope"], "sec6")
        self.assertEqual(new_req["context"]["target_section"], "sec6")
        self.assertEqual(new_req["context"]["auto_corrected_from"], req["dispatch_id"])
        self.assertEqual(new_req["context"]["misrouted"], ["sec0"])
        self.assertEqual(new_req["context"]["report_issues"],
                         req["context"]["report_issues"])
        # 预算（WP-9 事务化后新契约）：纠偏单走正常预留（计数照加）；
        # 被纠错的旧单若有预留条目会在同一次 patch 里按 misrouted 作废退款
        # ——本测试 state 的 log 起始为空、旧单无台账条目，void 为纯 noop。
        self.assertEqual(res["repair_attempts_total"], 1)
        self.assertEqual(res["repair_attempts_by_scope"], {"sec6": 1})
        log = res["repair_attempt_log"]
        self.assertEqual(log[-1]["scope"], "sec6")
        self.assertEqual(log[-1]["dispatch_id"], new_req["dispatch_id"])
        self.assertEqual(log[-1]["status"], rb.ATTEMPT_RESERVED,
                         "纠偏单自身按正常预留入账（status=reserved）")
        # 原派发单结果：no_change + 误路由标记
        entry = res["dispatch_results"][req["dispatch_id"]]
        self.assertEqual(entry["status"], "no_change")
        self.assertEqual(entry["misroute_corrected_to"], new_req["dispatch_id"])
        self.assertEqual(entry["misrouted_targets"], ["sec0"])
        self.assertTrue(any("误路由自纠" in h for h in res["history"]))

    def test_w13_b_true_no_change_keeps_original_halt(self):
        """(b) 目标被报告引用 → 真没修好，维持原 HALT 语义不变。"""
        self._register_no_change_worker()
        req = self._repair_request("sec0", {
            "repair_reason": "渲染质量门禁未通过：详见 .pd/reports/check_render.json。",
            "target_section": "sec0",
            "report_issues": [
                {"code": "RENDER_MATH_BROKEN",
                 "message": "数学段损坏 in sec0.tex", "scope": "sec0"},
            ],
        })
        res = agent_nodes.run_dispatch(
            self.state, req, success_stage="T2_SECTIONS_STAGED",
            success_history="Repair: done")
        self.assertEqual(res["stage"], "HALTED")
        self.assertEqual(res["routing_action"], "HALT")
        self.assertEqual(
            res["error_message"],
            f"派发 {req['dispatch_id']} 的产物未发生变化: sec0.tex")
        self.assertNotIn("[MISROUTE]", res["error_message"])
        entry = res["dispatch_results"][req["dispatch_id"]]
        self.assertEqual(entry["status"], "no_change")
        self.assertNotIn("misrouted_targets", entry)

    def test_w13_c_second_misroute_halts_with_candidates(self):
        """(c) 已带 auto_corrected_from 的单再次 no-change → [MISROUTE] HALT。"""
        self._register_no_change_worker()
        req = self._repair_request("sec0", {
            "repair_reason": "渲染质量门禁未通过：详见 .pd/reports/check_render.json。",
            "target_section": "sec0",
            "report_issues": [
                {"code": "RENDER_MATH_BROKEN",
                 "message": "数学段损坏 in sec6.tex", "scope": "sec6"},
            ],
            "auto_corrected_from": "dsp-repair-sec0-0000000000",
        })
        res = agent_nodes.run_dispatch(
            self.state, req, success_stage="T2_SECTIONS_STAGED",
            success_history="Repair: done")
        self.assertEqual(res["stage"], "HALTED")
        self.assertTrue(res["error_message"].startswith("[MISROUTE] 派发 "))
        self.assertIn("sec6", res["error_message"])       # 建议改派目标
        self.assertIn("预算", res["error_message"])        # 预算已扣说明
        self.assertIn("auto_corrected_from=dsp-repair-sec0-0000000000",
                      res["error_message"])
        entry = res["dispatch_results"][req["dispatch_id"]]
        self.assertEqual(entry["misrouted_targets"], ["sec0"])

    def test_w13_d_no_candidate_halts(self):
        """无备选目标（报告目标均在 misrouted 名单内）→ [MISROUTE] HALT。"""
        self._register_no_change_worker()
        req = self._repair_request("sec0", {
            "repair_reason": "渲染质量门禁未通过：详见 .pd/reports/check_render.json。",
            "target_section": "sec0",
            "report_issues": [
                {"code": "RENDER_MATH_BROKEN",
                 "message": "数学段损坏 in sec6.tex", "scope": "sec6"},
            ],
            "misrouted": ["sec6"],
        })
        res = agent_nodes.run_dispatch(
            self.state, req, success_stage="T2_SECTIONS_STAGED",
            success_history="Repair: done")
        self.assertEqual(res["stage"], "HALTED")
        self.assertTrue(res["error_message"].startswith("[MISROUTE] 派发 "))
        self.assertIn("无下一个可改派目标", res["error_message"])
        entry = res["dispatch_results"][req["dispatch_id"]]
        self.assertEqual(entry["misrouted_targets"], ["sec6", "sec0"])

    def test_w13_e_repair_section_embeds_report_issues_from_gate_channel(self):
        """(d) node_repair_section 把失败门禁 issue 摘要随单携带。"""
        self.state = self._make_state(
            stage="REPAIR_LOOP", routing_action="REPAIR_SECTION",
            repair_target="sec0",
            repair_reason="对话层结构或泄露检查未通过: REJECT",
            dialogue_gate={
                "gate_name": "check_dialogue", "status": "REJECT",
                "passed": False, "issues": [],
                "raw_report": {"issues": [{
                    "code": "DIALOGUE_STRUCTURE", "severity": "error",
                    "message": "对话悬置原则违规：sec6.tex 的问答未闭合",
                    "scope": "sec6"}]},
            })
        patch = rn.node_repair_section(self.state)
        self.assertEqual(patch["stage"], "REPAIR_LOOP")
        issues = patch["pending_dispatch"]["context"]["report_issues"]
        self.assertTrue(issues)
        self.assertEqual(issues[0]["code"], "DIALOGUE_STRUCTURE")
        self.assertEqual(issues[0]["scope"], "sec6")
        self.assertIn("sec6.tex", issues[0]["message"])

    def test_w13_f_report_issues_capped_at_50(self):
        """门禁报告条目超限时截断到 50 条。"""
        raw_issues = [
            {"code": f"DIALOGUE_STRUCTURE_{i}", "severity": "error",
             "message": f"对话悬置原则违规 #{i}: sec6.tex", "scope": "sec6"}
            for i in range(60)
        ]
        self.state = self._make_state(
            stage="REPAIR_LOOP", routing_action="REPAIR_SECTION",
            repair_target="sec0",
            repair_reason="对话层结构或泄露检查未通过: REJECT",
            dialogue_gate={
                "gate_name": "check_dialogue", "status": "REJECT",
                "passed": False, "issues": [],
                "raw_report": {"issues": raw_issues},
            })
        patch = rn.node_repair_section(self.state)
        issues = patch["pending_dispatch"]["context"]["report_issues"]
        self.assertEqual(len(issues), 50)

    def test_w13_g_report_issues_disk_fallback(self):
        """state 通道缺失时，读 .pd/reports/<report>.json 兜底。"""
        self._write(".pd/reports/check_dialogue.json", json.dumps({
            "status": "REJECT",
            "issues": [{"code": "DIALOGUE_OPTOUT_MISSING", "severity": "error",
                        "message": "sec6.tex 缺少 OPT-OUT 声明"}],
        }))
        self.state = self._make_state(
            stage="REPAIR_LOOP", routing_action="REPAIR_SECTION",
            repair_target="sec0",
            repair_reason="对话层结构或泄露检查未通过: REJECT")
        patch = rn.node_repair_section(self.state)
        issues = patch["pending_dispatch"]["context"]["report_issues"]
        self.assertTrue(issues)
        self.assertEqual(issues[0]["code"], "DIALOGUE_OPTOUT_MISSING")

    def test_w13_h_repair_await_passes_reroute_patch_through(self):
        """repair_await 原样放行纠正 patch，不得用旧 target 改写。"""
        self._register_no_change_worker()
        self._write("sec6.tex", "% sec6 candidate\n")
        req = self._repair_request("sec0", {
            "repair_reason": "渲染质量门禁未通过：详见 .pd/reports/check_render.json。",
            "target_section": "sec0",
            "report_issues": [
                {"code": "RENDER_MATH_BROKEN",
                 "message": "数学段损坏 in sec6.tex", "scope": "sec6"},
            ],
        })
        state = self._make_state(stage="REPAIR_LOOP", pending_dispatch=req,
                                 repair_target="sec0", active_section="sec0")
        res = rn.node_repair_await(state)
        self.assertEqual(res["stage"], "REPAIR_LOOP")
        self.assertEqual(res["repair_target"], "sec6")
        self.assertEqual(res["active_section"], "sec6")
        self.assertEqual(res["pending_dispatch"]["context"]["target_section"],
                         "sec6")

    def test_w13_i_repair_section_inherits_misroute_marker(self):
        """曾自纠改派过的目标再建新单 → 继承单次自纠标记（回环封口）。"""
        self.state = self._make_state(
            stage="REPAIR_LOOP", routing_action="REPAIR_SECTION",
            repair_target="sec0",
            repair_reason="渲染质量门禁未通过: REJECT",
            dispatch_results={"dsp-old-nochange": {
                "status": "no_change",
                "misrouted_targets": ["sec0"],
                "misroute_corrected_to": "dsp-repair-sec6-1111111111",
            }})
        patch = rn.node_repair_section(self.state)
        ctx = patch["pending_dispatch"]["context"]
        self.assertEqual(ctx["auto_corrected_from"], "dsp-old-nochange")
        self.assertEqual(ctx["misrouted"], ["sec0"])
        self.assertTrue(any("继承单次自纠标记" in h for h in patch["history"]))

    def test_w13_j_misroute_correction_refunds_old_reservation(self):
        """(j) WP-9 误路由退款端到端：自纠成功 → 旧误派单预留按 misrouted 作废退款。

        真实事故背景：渲染定位器误路由到 sec0，sec0 被派返修却根本没有问题
        可修，预算被白扣（创建即扣费、不可退）。新契约：旧单预留退回限额，
        纠偏单自身走正常预留——by_scope 只剩纠偏目标的占用。
        """
        self._register_no_change_worker()
        self._write("sec6.tex", "% sec6 candidate\n")
        req = self._repair_request("sec0", {
            "repair_reason": "渲染质量门禁未通过（HTML 乱码）：详见 .pd/reports/check_render.json。",
            "target_section": "sec0",
            "report_issues": [
                {"code": "RENDER_MATH_BROKEN",
                 "message": "数学段损坏 in sec6.tex", "scope": "sec6"},
            ],
        })
        # 旧单的预留台账在先（真实流程由 repair_section 落账）：
        old_entry = rb.attempt_log_entry(
            "sec0", 1, 1, req["dispatch_id"], "fp-old", "dg-old",
            "渲染质量门禁未通过")
        state = self._make_state(
            repair_attempts_by_scope={"sec0": 1},
            repair_attempts_total=1,
            repair_attempt_log=[old_entry])
        res = agent_nodes.run_dispatch(
            state, req, success_stage="T2_SECTIONS_STAGED",
            success_history="Repair: done")
        new_req = res["pending_dispatch"]
        log = res["repair_attempt_log"]
        # 旧单已作废退款：条目保留（不物理删除）+ voided 标记 + 原因
        self.assertEqual(log[0]["dispatch_id"], req["dispatch_id"])
        self.assertEqual(log[0]["status"], rb.ATTEMPT_VOIDED)
        self.assertTrue(log[0]["voided"])
        self.assertEqual(log[0]["void_reason"], rb.VOID_MISROUTED)
        # 纠偏单正常预留
        self.assertEqual(log[1]["scope"], "sec6")
        self.assertEqual(log[1]["dispatch_id"], new_req["dispatch_id"])
        self.assertEqual(log[1]["status"], rb.ATTEMPT_RESERVED)
        # 限额口径只剩纠偏单的占用：旧单退款不留在 by_scope/total 里
        self.assertEqual(res["repair_attempts_by_scope"], {"sec6": 1})
        self.assertEqual(res["repair_attempts_total"], 1)
        self.assertTrue(any("作废退款" in h for h in res["history"]),
                        "退款必须留 history 审计线")

    def test_w13_k_misroute_budget_halt_refunds_old_reservation(self):
        """(k) WP-9 收尾·B 低危遗留：纠偏单遇预算熔断 → 旧误派预留先退再 HALT。

        事故形态：sec0 误派 + sec6 纠偏目标 per-scope 预算已满 → 旧实现
        「改派未成不退款」，旧单白占额度且 HALT 文案误导。新契约：HALT 分支
        同步按 misrouted 作废退款旧单（此刻仍是 reserved——commit 在
        repair_await 成功路径才发生），recover retry_gate 重跑门禁后重规划
        即用腾出的额度。
        """
        self._register_no_change_worker()
        self._write("sec6.tex", "% sec6 candidate\n")
        req = self._repair_request("sec0", {
            "repair_reason": "渲染质量门禁未通过（HTML 乱码）：详见 .pd/reports/check_render.json。",
            "target_section": "sec0",
            "report_issues": [
                {"code": "RENDER_MATH_BROKEN",
                 "message": "数学段损坏 in sec6.tex", "scope": "sec6"},
            ],
        })
        # sec6 已有一次 committed（预算打满 per_scope=1），旧 sec0 单 reserved：
        sec6_entry = rb.attempt_log_entry(
            "sec6", 1, 2, "dsp-prior-sec6", "fp-sec6", "dg-sec6",
            "渲染质量门禁未通过")
        sec6_entry["status"] = rb.ATTEMPT_COMMITTED
        old_entry = rb.attempt_log_entry(
            "sec0", 1, 2, req["dispatch_id"], "fp-old", "dg-old",
            "渲染质量门禁未通过")
        state = self._make_state(
            repair_attempts_by_scope={"sec0": 1, "sec6": 1},
            repair_attempts_total=2,
            repair_attempt_log=[sec6_entry, old_entry],
            execution_config={"repair_max_per_scope": 1})
        res = agent_nodes.run_dispatch(
            state, req, success_stage="T2_SECTIONS_STAGED",
            success_history="Repair: done")
        # 纠偏单因 sec6 预算 1/1 熔断 → HALT（不是 REPAIR_LOOP）
        self.assertEqual(res["stage"], "HALTED")
        self.assertIn("[MISROUTE]", res["error_message"])
        self.assertIn("misrouted", res["error_message"])
        self.assertIn("retry_gate", res["error_message"])
        # 旧误派单已退款：reserved → voided，计数回落
        log = res["repair_attempt_log"]
        old = [e for e in log if e["dispatch_id"] == req["dispatch_id"]][0]
        self.assertEqual(old["status"], rb.ATTEMPT_VOIDED)
        self.assertEqual(old["void_reason"], rb.VOID_MISROUTED)
        self.assertEqual(res["repair_attempts_by_scope"], {"sec6": 1})
        self.assertEqual(res["repair_attempts_total"], 1)
        # 审计线 + 熔断载荷留给 recover 通道处理
        self.assertTrue(any("作废退款" in h for h in res["history"]))
        self.assertIn("repair_halt", res)


if __name__ == "__main__":
    unittest.main()
