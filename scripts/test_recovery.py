#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_recovery.py — RC-3：HALT 的官方恢复原语。

REC-01  拒绝无真人批准（approved_by 空）
REC-02  拒绝未知动作 / 闭集外的 reroute 目标（不动任何状态）
REC-03  dry-run 只报告不写，checkpoint 不变、无备份
REC-04  retry_gate 真恢复：checkpoint 前移、备份落盘、台账落 .pd/recoveries/
REC-05  abandon_dispatch 清掉 pending_dispatch 并回到门禁决策点
REC-06  relax_budget 只在抬高时生效（不降低已冻结上限）
REC-07  非 HALTED 状态拒绝恢复（避免动运行中的图）
REC-08  build_halt_payload 给出的 how 命令可被 pdstate recover 认识
REC-10  relax_budget 同步 intent_contract 通道（WP-1，2026-11-19 事故回归）：
        digest 重算 / frozen_at 不动 / 磁盘镜像重写 / resolve_resume 放行；
        旧检查点无契约通道或旧契约无执行块时跳过同步、不抛错；
        旧坏 patch 留下的 checkpoint-契约漂移可用同一条命令解卡
REC-11  abandon_dispatch 经 _pending_dispatch_id 归一 dict 形挂起单（WP-2）；
        retry_gate 台账补记被丢弃的 dispatch_id（内存 + 磁盘皆可审计）
REC-12  交付后勘误重开（问题 6）：stage=T4_DELIVERED 时 retry_gate 被放行、
        promoted 归零、stage 拨回 T3_CHECKS_PENDING、台账记
        reopened_from_terminal；同一终态下其它动作仍被拒（不开自由改道）

用真实 SqliteSaver + 临时 sqlite；不启动完整流水线、不派 Agent。
"""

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

from workflow import contracts  # noqa: E402
from workflow import execution_policy as ep  # noqa: E402
from workflow import recovery as rec  # noqa: E402
from workflow.checkpoints import SqliteSaver  # noqa: E402
from workflow.graph import create_legacy_graph  # noqa: E402

THREAD = "recover-test"


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rec-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.self_dir = os.path.join(self.tmp, "proj", "self")
        os.makedirs(os.path.join(self.self_dir, ".langgraph"), exist_ok=True)
        self.db = os.path.join(self.self_dir, ".langgraph",
                               "courseware_checkpoints.sqlite")
        self.saver = SqliteSaver(self.db)
        self.app = create_legacy_graph(checkpointer=self.saver)
        self.cfg = {"configurable": {"thread_id": THREAD}}
        self._seed({})

    def _seed(self, extra):
        st = {"stage": "HALTED", "routing_action": "HALT",
              "error_message": "测试停机",
              "pending_dispatch": ".pd/agent-requests/dsp-x.json",
              "execution_config": {"repair_max_per_scope": 2,
                                   "repair_max_total": 6}}
        st.update(extra)
        self.app.update_state(self.cfg, st, as_node="repair_await")

    def _state(self):
        return dict(self.app.get_state(self.cfg).values)

    def _recover(self, **kw):
        kw.setdefault("approved_by", "用户")
        return rec.recover(self.self_dir, db_path=self.db, thread_id=THREAD, **kw)

    # -- REC-01 ----------------------------------------------------------
    def test_requires_human_approver(self):
        with self.assertRaises(rec.RecoveryError) as ctx:
            self._recover(action="retry_gate", approved_by="  ")
        self.assertIn("真人批准", str(ctx.exception))

    # -- REC-02 ----------------------------------------------------------
    def test_unknown_action_and_target_are_refused(self):
        with self.assertRaises(rec.RecoveryError):
            self._recover(action="rm_rf")
        with self.assertRaises(rec.RecoveryError) as ctx:
            self._recover(action="reroute_to", target="t9_nonexistent")
        self.assertIn("闭集", str(ctx.exception))
        # 状态与备份目录都没被动
        self.assertEqual(self._state()["stage"], "HALTED")
        self.assertFalse(os.path.isdir(
            os.path.join(self.self_dir, ".pd", "recoveries")))

    # -- REC-03 ----------------------------------------------------------
    def test_dry_run_reports_without_writing(self):
        before = self.app.get_state(self.cfg).config["configurable"]["checkpoint_id"]
        led = self._recover(action="retry_gate", dry_run=True)
        self.assertTrue(led["dry_run"])
        self.assertFalse(led["applied"])
        self.assertEqual(led["as_node"], "repair_await")
        after = self.app.get_state(self.cfg).config["configurable"]["checkpoint_id"]
        self.assertEqual(before, after)
        self.assertEqual(self._state()["stage"], "HALTED")
        self.assertFalse([p for p in os.listdir(
            os.path.dirname(self.db)) if ".bak-recover-" in p])

    # -- REC-04 ----------------------------------------------------------
    def test_retry_gate_recovers_and_ledgers(self):
        before = self.app.get_state(self.cfg).config["configurable"]["checkpoint_id"]
        led = self._recover(action="retry_gate", reason="补了图片资产，重跑门禁")
        self.assertTrue(led["applied"])
        self.assertNotEqual(led["after_checkpoint_id"], before)
        self.assertTrue(os.path.isfile(led["backup"]))
        st = self._state()
        self.assertEqual(st.get("routing_action"), "PROCEED")
        self.assertIsNone(st.get("error_message"))
        self.assertIsNone(st.get("pending_dispatch"))
        self.assertEqual(st.get("stage"), "T3_CHECKS_PENDING")
        # 台账可审计
        path = led["ledger"]
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding="utf-8") as f:
            on_disk = json.load(f)
        self.assertEqual(on_disk["approved_by"], "用户")
        self.assertEqual(on_disk["action"], "retry_gate")
        self.assertEqual(on_disk["before_checkpoint_id"], before)

    # -- REC-05 ----------------------------------------------------------
    def test_abandon_dispatch_clears_pending(self):
        led = self._recover(action="abandon_dispatch",
                            dispatch_id="dsp-x",
                            reason="误派单：契约问题被当成内容问题")
        self.assertTrue(led["applied"])
        st = self._state()
        self.assertIsNone(st.get("pending_dispatch"))
        self.assertEqual(st.get("stage"), "T3_CHECKS_PENDING")

    def test_abandon_dispatch_refuses_other_dispatch(self):
        with self.assertRaises(rec.RecoveryError):
            self._recover(action="abandon_dispatch", dispatch_id="dsp-OTHER")

    # -- REC-05b：pending_dispatch 在生产里是**字典**而非路径串 ----------
    # 回归动机：state 里挂起单形如 {dispatch_id, stage, role, artifacts, ...}。
    # 旧实现 str() 整个字典再做 basename 比对，永远不等 → 合法撤销被判
    # "不一致（拒绝撤销别的单）"，撤单入口事实上不可用（实测卡在 T1 误派单）。
    def test_abandon_dispatch_accepts_dict_pending(self):
        self._seed({"pending_dispatch": {
            "dispatch_id": "dsp-real", "stage": "T1_SOURCE_AUDIT",
            "role": "来源审计专员（source-auditor）",
            "artifacts": ["source-map.md"], "batch_id": "bat-x"}})
        led = self._recover(action="abandon_dispatch", dispatch_id="dsp-real",
                            reason="契约缺口已由门禁修复，重派只会重复同一形态")
        self.assertTrue(led["applied"])
        st = self._state()
        self.assertIsNone(st.get("pending_dispatch"))
        self.assertEqual(st.get("stage"), "T3_CHECKS_PENDING")

    def test_abandon_dispatch_refuses_dict_of_other_dispatch(self):
        self._seed({"pending_dispatch": {"dispatch_id": "dsp-real",
                                         "stage": "T1_SOURCE_AUDIT"}})
        with self.assertRaises(rec.RecoveryError) as ctx:
            self._recover(action="abandon_dispatch", dispatch_id="dsp-OTHER")
        self.assertIn("拒绝撤销别的单", str(ctx.exception))

    # -- REC-05c：悬空返修单期间撤单（A29，2026-11-27 事故）---------------
    # 事故现场：repair_section 落盘后 stage=REPAIR_LOOP（返修单还没执行），
    # 判明这张单是门禁假阳性产物后，recover 一律要求 stage==HALTED → 唯一出路
    # 是「先 resume 让子 Agent 白跑一次，撞 no-change 熔断，再 retry_gate」，
    # CA_11.2 里连撞两次，每次白烧 5-10 分钟。REPAIR_LOOP 现开放丢弃类动作。
    def test_abandon_dispatch_allowed_while_pending_repair(self):
        self._seed({"stage": "REPAIR_LOOP", "routing_action": "PROCEED",
                    "error_message": None,
                    "repair_target": "sec2",
                    "pending_dispatch": {"dispatch_id": "dsp-pend",
                                         "stage": "REPAIR",
                                         "artifacts": ["sec2.tex"],
                                         "scope": "sec2"}})
        led = self._recover(action="abandon_dispatch", dispatch_id="dsp-pend",
                            reason="provenance 假阳性：手工编辑登记过期，非内容问题")
        self.assertTrue(led["applied"])
        self.assertTrue(led["reopened_from_pending"])
        self.assertFalse(led["reopened_from_terminal"])
        self.assertEqual(led["dropped_dispatch_id"], "dsp-pend")
        # 台账记续跑点（audit：撤单前后图停在哪），此处由 seed 的 as_node 决定
        self.assertTrue(led["before_next"])
        st = self._state()
        self.assertIsNone(st.get("pending_dispatch"))
        self.assertEqual(st.get("stage"), "T3_CHECKS_PENDING")

    def test_pending_repair_still_refuses_non_discard_actions(self):
        self._seed({"stage": "REPAIR_LOOP", "routing_action": "PROCEED",
                    "error_message": None,
                    "pending_dispatch": {"dispatch_id": "dsp-pend"}})
        # relax_budget / retry_gate 在 REPAIR_LOOP 没有语义（预算耗尽必然先
        # HALT，retry_gate 会静默吞掉挂起单）→ 必须仍然拒绝。
        for bad in ({"action": "retry_gate"}, {"action": "relax_budget",
                                              "budgets": {"per_scope": 9}}):
            with self.assertRaises(rec.RecoveryError) as ctx:
                self._recover(**bad)
            self.assertIn("不是 HALTED", str(ctx.exception))
        self.assertEqual(self._state()["stage"], "REPAIR_LOOP")

    def test_abandon_dispatch_reports_before_next(self):
        led = self._recover(action="abandon_dispatch", dispatch_id="dsp-x",
                            reason="审计字段")
        self.assertIsInstance(led["before_next"], list)
        self.assertEqual(led["dropped_dispatch_id"], "dsp-x")

    # -- REC-06 ----------------------------------------------------------
    def test_relax_budget_only_raises_limits(self):
        led = self._recover(action="relax_budget", budgets={"per_scope": 8,
                                                            "total": 20},
                            reason="返修额度被非内容问题吃光")
        cfg = self._state()["execution_config"]
        self.assertEqual(cfg["repair_max_per_scope"], 8)
        self.assertEqual(cfg["repair_max_total"], 20)
        self.assertTrue(led["applied"])
        # 再给更小的值 → 不降低
        self._seed({})
        self._recover(action="relax_budget", budgets={"per_scope": 1,
                                                      "total": 1})
        cfg = self._state()["execution_config"]
        self.assertEqual(cfg["repair_max_per_scope"], 2)
        self.assertEqual(cfg["repair_max_total"], 6)

    def test_relax_budget_requires_positive_limits(self):
        with self.assertRaises(rec.RecoveryError):
            self._recover(action="relax_budget", budgets={"per_scope": 0,
                                                          "total": 0})

    # -- REC-07 ----------------------------------------------------------
    def test_refuses_when_not_halted(self):
        self._seed({"stage": "T3_BUILDING", "routing_action": "PROCEED"})
        with self.assertRaises(rec.RecoveryError) as ctx:
            self._recover(action="retry_gate")
        self.assertIn("不是 HALTED", str(ctx.exception))

    # -- REC-08 ----------------------------------------------------------
    def test_halt_payload_documents_the_supported_command(self):
        payload = rec.build_halt_payload(
            cause="no_change", reason="产物未变化", gate="repair",
            target="sec2", dispatch_id="dsp-a1b2",
            budget={"per_scope": {"sec2": 2}})
        self.assertIn("pdstate.py", payload["how"])
        self.assertIn("recover", payload["how"])
        self.assertIn("--approved-by", payload["how"])
        kinds = {a["action"] for a in payload["actions"]}
        self.assertTrue(kinds <= set(rec.HALT_ACTIONS))
        self.assertIn("abandon_dispatch", kinds)
        self.assertIn("retry_gate", kinds)
        self.assertIn("relax_budget", kinds)

    # -- REC-09 ----------------------------------------------------------
    def test_reroute_to_actually_routes_to_target(self):
        """正向效果断言：有效目标必须真的改道（历史 bug：改道指令被静默吞掉）。

        recovery 写入 stage=ROUTED + reroute_target 后，图必须从 as_node
        出边续跑进目标节点——ledger["next"] 是 get_state 的真实 oracle，
        曾一直如实记录 ["t3_checks"] 而没人看。
        """
        led = self._recover(action="reroute_to", target="t4_make_review_pack",
                             reason="跳过 T3 重跑，直接重做验收包")
        self.assertTrue(led["applied"])
        self.assertEqual(led["next"], ["t4_make_review_pack"])
        st = self._state()
        self.assertEqual(st.get("stage"), "ROUTED")
        self.assertEqual(st.get("reroute_target"), "t4_make_review_pack")

        # 另一目标：repair_deterministic 也要走对
        self._seed({})
        led2 = self._recover(action="reroute_to", target="repair_deterministic",
                             reason="改走确定性修复")
        self.assertEqual(led2["next"], ["repair_deterministic"])

        # 子串防误撤回归：dsp-1 不得认领 dsp-12.json
        self._seed({})
        with self.assertRaises(rec.RecoveryError):
            self._recover(action="abandon_dispatch", dispatch_id="dsp-1",
                          reason="必须是精确 id 匹配")

    # -- REC-10（WP-1，2026-11-19 事故回归）-------------------------------
    # 事故：relax 3/12 恢复成功（checkpoint 变 3/12），下一次 resume 却被
    # [EXECUTION_CONTRACT_CONFLICT] 拒——_patch_for 只 patch execution_config，
    # 没同步 intent_contract 通道；resume 侧 resolve_resume 逐键比对两边的
    # execution_config，漂移必炸。
    def _freeze_contract_state(self):
        """复刻 Phase 0 冻结现场：state 顶层执行块 + 契约通道 + 磁盘镜像。"""
        frozen = ep.build_frozen_metadata(
            profile="legacy",
            execution_config={"repair_max_per_scope": 2,
                               "repair_max_total": 6},
            content_policy="faithful")
        contract = contracts.build_intent_contract(
            user_spec={"main_title": "恢复测试", "content_policy": "faithful",
                       "source_files": "a.tex"},
            execution=frozen)
        contracts._atomic_write_json(
            os.path.join(self.self_dir, contracts.CONTRACT_REL), contract)
        self._seed({
            "execution_schema_version": frozen["execution_schema_version"],
            "execution_profile": frozen["execution_profile"],
            "graph_version": frozen["graph_version"],
            "policy_digest": frozen["policy_digest"],
            "execution_config": dict(frozen["execution_config"]),
            "intent_contract": contract,
        })
        return frozen, contract

    def test_relax_budget_syncs_intent_contract(self):
        frozen, contract0 = self._freeze_contract_state()
        led = self._recover(action="relax_budget",
                            budgets={"per_scope": 3, "total": 12},
                            reason="返修额度被非内容问题吃光（老师批准）")
        self.assertTrue(led["applied"])
        st = self._state()
        # checkpoint 顶层与契约通道一致（都是 3/12）
        self.assertEqual(st["execution_config"]["repair_max_per_scope"], 3)
        self.assertEqual(st["execution_config"]["repair_max_total"], 12)
        new_contract = st["intent_contract"]
        self.assertEqual(
            new_contract["execution_config"]["repair_max_per_scope"], 3)
        self.assertEqual(
            new_contract["execution_config"]["repair_max_total"], 12)
        # digest 按冻结口径重算（排除 digest/frozen_at）；frozen_at 原样保留
        self.assertEqual(
            new_contract["digest"],
            contracts.canonical_digest(
                {k: v for k, v in new_contract.items()
                 if k not in ("digest", "frozen_at")}))
        self.assertEqual(new_contract["frozen_at"], contract0["frozen_at"])
        # resume 侧比对（修复的直接验收）：放行，且生效值是 3/12
        policy = ep.resolve_resume(st, st.get("intent_contract"))
        self.assertEqual(policy["graph_version"], frozen["graph_version"])
        self.assertEqual(
            policy["frozen"]["execution_config"]["repair_max_per_scope"], 3)
        self.assertEqual(
            policy["frozen"]["execution_config"]["repair_max_total"], 12)
        # 磁盘镜像同步重写（与冻结时同一序列化格式）
        self.assertEqual(led["contract_mirror"],
                         os.path.join(self.self_dir, contracts.CONTRACT_REL))
        with open(led["contract_mirror"], encoding="utf-8") as f:
            mirror = json.load(f)
        self.assertEqual(mirror, new_contract)
        # 台账补记新旧上限（内存 + 磁盘皆可审计）
        self.assertEqual(led["relax_budget"],
                         {"per_scope": [2, 3], "total": [6, 12]})
        with open(led["ledger"], encoding="utf-8") as f:
            on_disk = json.load(f)
        self.assertEqual(on_disk["relax_budget"]["per_scope"], [2, 3])

    def test_relax_budget_repairs_drift_left_by_old_broken_patch(self):
        """事故现场救援：旧坏 patch 已把 checkpoint 抬到 3/12、契约还停在
        2/6（resume 必拒）——重跑同一条 relax 命令必须把契约同步到生效值，
        把卡死的 run 救回来。"""
        frozen, contract0 = self._freeze_contract_state()
        self.app.update_state(self.cfg, {"execution_config": {
            **frozen["execution_config"],
            "repair_max_per_scope": 3, "repair_max_total": 12}},
            as_node="repair_await")
        # 事故现场可复现：resume 比对确实会拒
        with self.assertRaises(ep.ExecutionPolicyError) as ctx:
            ep.resolve_resume(self._state(), self._state().get("intent_contract"))
        self.assertIn("EXECUTION_CONTRACT_CONFLICT", str(ctx.exception))
        # 同一命令重跑 → 契约同步到生效值，解卡
        led = self._recover(action="relax_budget",
                            budgets={"per_scope": 3, "total": 12},
                            reason="重复同一次已批准的 relax，修复契约漂移")
        self.assertTrue(led["applied"])
        st = self._state()
        self.assertEqual(
            st["intent_contract"]["execution_config"]["repair_max_per_scope"], 3)
        policy = ep.resolve_resume(st, st.get("intent_contract"))
        self.assertEqual(
            policy["frozen"]["execution_config"]["repair_max_total"], 12)

    def test_relax_budget_without_contract_channel_stays_compatible(self):
        """向后兼容：旧检查点没有 intent_contract 通道——跳过契约同步，不抛错。"""
        led = self._recover(action="relax_budget",
                            budgets={"per_scope": 3, "total": 12})
        self.assertTrue(led["applied"])
        st = self._state()
        self.assertEqual(st["execution_config"]["repair_max_per_scope"], 3)
        self.assertIsNone(st.get("intent_contract"))
        self.assertNotIn("intent_contract", led["patch"])

    def test_relax_budget_skips_legacy_contract_without_execution_block(self):
        """向后兼容：C1 之前的旧契约形状（没有执行块）——不凭空补键、不抛错。"""
        legacy = contracts.build_intent_contract(
            user_spec={"main_title": "旧工程", "content_policy": "faithful",
                       "source_files": "a.tex"})
        self.assertNotIn("execution_config", legacy)
        self._seed({"intent_contract": legacy})
        led = self._recover(action="relax_budget",
                            budgets={"per_scope": 3, "total": 12})
        self.assertTrue(led["applied"])
        st = self._state()
        # 契约原样保留（digest 未变），没有补出执行块
        self.assertEqual(st["intent_contract"]["digest"], legacy["digest"])
        self.assertNotIn("execution_config", st["intent_contract"])

    # -- REC-11（WP-2）：真实事故夹具（dsp-repair-sec2-6946f715d1 现场）------
    REAL_PENDING = {
        "dispatch_id": "dsp-repair-sec2-6946f715d1",
        "stage": "REPAIR",
        "role": "返修专员（repairer）",
        "prompt_file": ".pd/agent-requests/dsp-repair-sec2-6946f715d1.json",
        "artifacts": ["sec2.tex"],
        "batch_id": "bat-sec2",
    }

    def test_abandon_dispatch_matches_real_dict_fixture(self):
        self._seed({"pending_dispatch": dict(self.REAL_PENDING)})
        led = self._recover(action="abandon_dispatch",
                            dispatch_id="dsp-repair-sec2-6946f715d1",
                            reason="sec2 返修误派：契约缺口不是内容问题")
        self.assertTrue(led["applied"])
        self.assertIsNone(self._state().get("pending_dispatch"))
        self.assertEqual(self._state().get("stage"), "T3_CHECKS_PENDING")

    def test_abandon_dispatch_refuses_unknown_id_on_real_fixture(self):
        self._seed({"pending_dispatch": dict(self.REAL_PENDING)})
        with self.assertRaises(rec.RecoveryError) as ctx:
            self._recover(action="abandon_dispatch",
                          dispatch_id="dsp-repair-sec2-DEAD")
        self.assertIn("拒绝撤销别的单", str(ctx.exception))
        # 状态没被动
        self.assertEqual(
            self._state()["pending_dispatch"]["dispatch_id"],
            "dsp-repair-sec2-6946f715d1")

    def test_retry_gate_ledger_records_dropped_dispatch_id(self):
        self._seed({"pending_dispatch": dict(self.REAL_PENDING)})
        led = self._recover(action="retry_gate", reason="外部缓存已清，重跑门禁")
        self.assertTrue(led["applied"])
        # 内存台账与磁盘台账都可审计
        self.assertEqual(led["dropped_dispatch_id"],
                         "dsp-repair-sec2-6946f715d1")
        with open(led["ledger"], encoding="utf-8") as f:
            on_disk = json.load(f)
        self.assertEqual(on_disk["dropped_dispatch_id"],
                         "dsp-repair-sec2-6946f715d1")
        self.assertIsNone(self._state().get("pending_dispatch"))

    # -- REC-12 ----------------------------------------------------------
    def test_delivered_stage_allows_retry_gate_reopen(self):
        """交付后勘误：终态 retry_gate 放行，promoted 归零，台账留痕。"""
        self._seed({"stage": "T4_DELIVERED", "routing_action": "PROCEED",
                    "error_message": None, "pending_dispatch": None,
                    "promoted": True, "history": ["T4: 学案已发布"]})
        led = self._recover(action="retry_gate",
                            reason="交付后勘误：sec4 节序号重复，重跑门禁重新取证")
        self.assertTrue(led["applied"])
        self.assertTrue(led["reopened_from_terminal"])
        self.assertEqual(led["before_stage"], "T4_DELIVERED")
        st = self._state()
        self.assertEqual(st.get("stage"), "T3_CHECKS_PENDING")
        self.assertFalse(st.get("promoted"))
        self.assertIsNone(st.get("error_message"))
        self.assertTrue(any("交付后勘误重开" in h for h in st.get("history") or []))

    def test_delivered_stage_still_refuses_other_actions(self):
        """只有 retry_gate 能重开终态——不给自由改道开后门。"""
        self._seed({"stage": "T4_DELIVERED", "routing_action": "PROCEED",
                    "error_message": None, "pending_dispatch": None,
                    "promoted": True})
        with self.assertRaises(rec.RecoveryError) as ctx:
            self._recover(action="reroute_to", target="t2_submit_and_check_sections")
        self.assertIn("不是 HALTED", str(ctx.exception))
        self.assertEqual(self._state().get("stage"), "T4_DELIVERED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
