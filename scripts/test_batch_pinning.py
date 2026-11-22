#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_batch_pinning.py — WP-10 派发批次「内容钉死」回归测试

事故背景：resume 在未派发派发边界上每次都重建批次计划——batch_id 换新
（bat-t4-452cd385 → bat-t4-6b1062c6）、计划文件重写（created_at 等纯时间
戳变化 → sha256 变 → 工具侧 STALE_OR_AMBIGUOUS_BATCH），旧请求文件永远
pending 滞留盘上误导排障。修复 = 规划节点重建前先按「内容签名」探既有
未派发批次，一致 → 复用 batch_id 与盘上派发单；不一致 → 照旧重建。

覆盖：
    PIN-01  内容一致再次进入 → 复用同一 batch_id、请求文件不换名不重写
    PIN-02  输入摘要真变（instruction 变 → input_digest 变）→ 拒绝钉死
    PIN-03  复用时请求 status 按证据台账刷新（ok+worker→completed 痕迹；
            无证据的陈旧 completed → 回退 pending，不得冒充完成）
    PIN-04  无完成证据但盘面 before 变化 → 拒绝钉死；有 ok 证据的请求豁免
    PIN-05  全部请求已有 ok 证据 → 不再是「未派发批次」候选
    PIN-06  事故复盘：同内容双批次 → 命中新批，旧批请求标 superseded、
            索引登记 superseded_by（孤儿 pending 不再误导排障）
    PIN-07  跨 run 不钉死；索引缺 run_id（旧契约）保持候选资格
    PIN-08  其他 stage 的批次不参与候选
    PIN-09  内容签名口径：忽略 status/attempt/纯时间戳；scope 重复→None
    PIN-10  候选请求文件缺失/坏 JSON → 整候选作废，绝不拼半批钉死

集成（node_t4_plan_combined_review 全链路，真实计划门禁 + 索引落盘）：
    PIN-N1  同一工程连续两次规划 → 第二次复用同一 batch_id 与同一批
            dispatch_id；请求文件不重写；计划重写后索引 plan_digest 与
            盘上计划一致（工具侧摘要校验恒通过 → 不再 STALE_OR_AMBIGUOUS）
    PIN-N2  切片源文件变化 → 第二次规划重建新批次（钉死被正确拒绝）
    PIN-N3  部分请求已有 ok 证据 → 复用时其 status=completed+完成痕迹，
            其余保持 pending 且文件不动

防线：
    PIN-G1  钉死复用后索引 plan_digest == 盘上计划 sha256；计划再被改动
            → 摘要必失配（工具侧 STALE_OR_AMBIGUOUS_BATCH 的对应不变式，
            mjs 侧由 scripts/test_dispatch_batch_selection.mjs PARSEL-02e
            继续覆盖；本工程未改任何 mjs/js）。

全部用例只写临时目录（tempfile.TemporaryDirectory），不触碰真实 self/。

运行: python -X utf8 scripts\test_batch_pinning.py
      python -m unittest discover scripts -p "test_batch_pinning.py" -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.abspath(os.path.join(HERE, ".."))
for candidate in (HERE, PLUGIN_ROOT):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

from workflow.nodes import agent_evidence  # noqa: E402
from workflow.nodes import agent_nodes  # noqa: E402
from workflow.nodes import fast_review_nodes as frn  # noqa: E402
from workflow.nodes import section_batch_nodes as sbn  # noqa: E402

STAGE = "T4"
PLAN_REL = ".pd/dispatch-plan.json"


# ---------------------------------------------------------------------------
# 单元级治具
# ---------------------------------------------------------------------------

def make_state(d, run_id="run-pin"):
    return {
        "self_dir": d,
        "project_root": d,
        "run_id": run_id,
        "expected_sections": ["sec1", "sec2"],
        "section_statuses": {},
        "user_spec": {},
        "history": [],
    }


def make_req(state, batch_id, scope="sec1", instruction=None, stage=None):
    return agent_nodes.build_request(
        state,
        stage=stage or "T4_REVIEW_%s" % scope.upper(),
        role="验收专员 %s" % scope,
        prompt_file="acceptance_prompt.md",
        artifacts=[".pd/acceptance/%s.json" % scope],
        instruction=instruction or "验收 %s" % scope,
        command="python scripts/check_fidelity.py self/ --scope %s" % scope,
        scope=scope,
        batch_id=batch_id,
    )


def store_batch(state, batch_id, scopes=("sec1", "sec2"), run_id="run-pin",
                created_at=None, stage=STAGE):
    """落盘一个完整批次：请求文件 + 批次索引。返回 (请求列表, 请求目录)。"""
    reqs = [make_req(state, batch_id, scope=scope) for scope in scopes]
    for req in reqs:
        agent_nodes.write_request_file(state["self_dir"], req)
    agent_evidence.write_batch_index(
        state["self_dir"], batch_id=batch_id, run_id=run_id, stage=stage,
        request_ids=[req["dispatch_id"] for req in reqs], plan_rel=PLAN_REL,
        plan_digest="0" * 64, sections=list(scopes),
        required_scope_count=len(scopes), dispatch_contract_version=1)
    if created_at is not None:
        path = agent_evidence.batch_index_path(state["self_dir"], batch_id)
        with open(path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        payload["created_at"] = created_at
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    return reqs, [req["dispatch_id"] for req in reqs]


def probe_for(state, scopes=("sec1", "sec2"), instruction=None):
    """模拟规划节点的探针：以给定 batch_id 纯构建（不写盘）。"""
    return lambda bid: [make_req(state, bid, scope=scope, instruction=instruction)
                        for scope in scopes]


def seed_ok_evidence(self_dir, req, worker="subagent:test-agent", status="ok"):
    rels = [a for a in (req.get("artifacts") or []) if isinstance(a, str)]
    return agent_evidence.write_evidence(
        self_dir, dispatch_id=req["dispatch_id"],
        batch_id=req.get("batch_id"), worker=worker,
        artifacts_written=list(rels),
        output_digests={rel: "0" * 64 for rel in rels}, status=status)


def read_json(path):
    with open(path, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def request_files(self_dir):
    directory = os.path.join(self_dir, ".pd", "agent-requests")
    return sorted(name for name in os.listdir(directory)
                  if name.endswith(".json") and not name.startswith("."))


def request_bytes(self_dir, dispatch_id):
    with open(os.path.join(self_dir, ".pd", "agent-requests",
                           "%s.json" % dispatch_id),
              "rb") as fh:
        return fh.read()


# ---------------------------------------------------------------------------
# PIN-01 ~ PIN-10：agent_evidence 钉死原语单元回归
# ---------------------------------------------------------------------------

class PinUnit(unittest.TestCase):
    """钉死原语：候选扫描 / 内容对账 / 证据刷新 / 取代登记 / 拒钉条件。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.d = self._tmp.name

    # -- PIN-01 -------------------------------------------------------------

    def test_pin01_identical_reentry_reuses_batch_and_files(self):
        """内容一致的再次进入 → 复用同一 batch_id，请求文件不换名不重写。"""
        state = make_state(self.d)
        reqs, _ = store_batch(state, "bat-t4-452cd385")
        before = {req["dispatch_id"]: request_bytes(self.d, req["dispatch_id"])
                  for req in reqs}
        pin = agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin",
            probe_build=probe_for(state))
        self.assertIsNotNone(pin)
        self.assertEqual(pin["batch_id"], "bat-t4-452cd385")
        # 请求文件不换名：dispatch_id 原样沿用
        self.assertEqual([req["dispatch_id"] for req in pin["requests"]],
                         [req["dispatch_id"] for req in reqs])
        # 请求文件一个都没多、一个都没少
        self.assertEqual(request_files(self.d),
                         sorted("%s.json" % req["dispatch_id"]
                                for req in reqs))
        # 内容未变 → 无 status 刷新 → 文件字节级不动
        self.assertEqual(pin["refreshed"], [])
        for req in reqs:
            self.assertEqual(
                request_bytes(self.d, req["dispatch_id"]),
                before[req["dispatch_id"]])

    # -- PIN-02 -------------------------------------------------------------

    def test_pin02_input_digest_change_refuses_pin(self):
        """输入摘要真变（instruction 变 → input_digest 变）→ 拒绝钉死。"""
        state = make_state(self.d)
        store_batch(state, "bat-t4-452cd385")
        pin = agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin",
            probe_build=probe_for(state, instruction="验收 sec1（改）"))
        self.assertIsNone(pin)

    # -- PIN-03 -------------------------------------------------------------

    def test_pin03_status_refreshed_from_evidence_ledger(self):
        """复用时 status 按证据台账刷新：ok→completed；无证据→回 pending。"""
        state = make_state(self.d)
        reqs, _ = store_batch(state, "bat-t4-452cd385")
        # 请求 1：有真实完成证据（文件仍是 pending → 应刷新为 completed）
        seed_ok_evidence(self.d, reqs[0])
        # 请求 2：手工伪造 completed、无证据 → 必须回退 pending
        forged = dict(reqs[1])
        forged["status"] = "completed"
        self.assertTrue(agent_evidence._rewrite_request_file(self.d, forged))
        pin = agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin",
            probe_build=probe_for(state))
        self.assertIsNotNone(pin)
        by_id = {req["dispatch_id"]: req for req in pin["requests"]}
        first, second = by_id[reqs[0]["dispatch_id"]], by_id[reqs[1]["dispatch_id"]]
        self.assertEqual(first["status"], "completed")
        self.assertEqual(first["status_evidence"]["worker"],
                         "subagent:test-agent")
        self.assertEqual(second["status"], "pending")
        self.assertNotIn("status_evidence", second)
        self.assertEqual(sorted(pin["refreshed"]),
                         sorted(req["dispatch_id"] for req in reqs))
        # 盘上文件同步刷新
        disk_first = read_json(os.path.join(
            self.d, ".pd", "agent-requests",
            "%s.json" % reqs[0]["dispatch_id"]))
        self.assertEqual(disk_first["status"], "completed")
        self.assertEqual(disk_first["status_evidence"]["worker"],
                         "subagent:test-agent")
        disk_second = read_json(os.path.join(
            self.d, ".pd", "agent-requests",
            "%s.json" % reqs[1]["dispatch_id"]))
        self.assertEqual(disk_second["status"], "pending")

    # -- PIN-04 -------------------------------------------------------------

    def test_pin04_disk_before_change_blocks_pin_without_evidence(self):
        """无完成证据但盘面产物出现（before 变化）→ 拒钉（重建绑定新盘面）。"""
        state = make_state(self.d)
        reqs, _ = store_batch(state, "bat-t4-452cd385")
        art = os.path.join(self.d, ".pd", "acceptance", "sec1.json")
        os.makedirs(os.path.dirname(art), exist_ok=True)
        with open(art, "w", encoding="utf-8") as fh:
            fh.write("% 产物真出现了\n")
        pin = agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin",
            probe_build=probe_for(state))
        self.assertIsNone(pin)

    def test_pin04b_evidence_backed_request_exempts_before_check(self):
        """有 ok 证据的请求豁免 before 比对（产物本就应已写盘）。"""
        state = make_state(self.d)
        reqs, _ = store_batch(state, "bat-t4-452cd385")
        art = os.path.join(self.d, ".pd", "acceptance", "sec1.json")
        os.makedirs(os.path.dirname(art), exist_ok=True)
        with open(art, "w", encoding="utf-8") as fh:
            fh.write("% 产物真出现了\n")
        seed_ok_evidence(self.d, reqs[0])
        pin = agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin",
            probe_build=probe_for(state))
        self.assertIsNotNone(pin)
        self.assertEqual(pin["batch_id"], "bat-t4-452cd385")

    # -- PIN-05 -------------------------------------------------------------

    def test_pin05_fully_completed_batch_is_not_a_candidate(self):
        """全部请求已有 ok 证据 → 不属于「未派发批次」，不钉死。"""
        state = make_state(self.d)
        reqs, _ = store_batch(state, "bat-t4-452cd385")
        for req in reqs:
            seed_ok_evidence(self.d, req)
        pin = agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin",
            probe_build=probe_for(state))
        self.assertIsNone(pin)

    # -- PIN-06 -------------------------------------------------------------

    def test_pin06_incident_duplicate_batches_supersede(self):
        """事故复盘：同内容双批次 → 命中新批；旧批请求/索引登记取代关系。"""
        state = make_state(self.d)
        old_reqs, _ = store_batch(state, "bat-t4-452cd385", created_at="2026-01-01T00:00:00")
        new_reqs, _ = store_batch(state, "bat-t4-6b1062c6", created_at="2026-01-02T00:00:00")
        pin = agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin",
            probe_build=probe_for(state))
        self.assertIsNotNone(pin)
        # 命中最新批（同完成数取 created_at 新者），旧批标记取代
        self.assertEqual(pin["batch_id"], "bat-t4-6b1062c6")
        self.assertEqual(pin["superseded"], ["bat-t4-452cd385"])
        self.assertEqual([req["dispatch_id"] for req in pin["requests"]],
                         [req["dispatch_id"] for req in new_reqs])
        # 旧批请求文件：孤儿 pending → superseded + 指向胜出批次
        for req in old_reqs:
            disk = read_json(os.path.join(
                self.d, ".pd", "agent-requests", "%s.json" % req["dispatch_id"]))
            self.assertEqual(disk["status"], "superseded")
            self.assertEqual(disk["superseded_by"], "bat-t4-6b1062c6")
        old_index = agent_evidence.load_batch_index(self.d, "bat-t4-452cd385")
        self.assertEqual(old_index["superseded_by"], "bat-t4-6b1062c6")
        # 被取代的批次不再参与后续钉死
        again = agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin", probe_build=probe_for(state))
        self.assertEqual(again["batch_id"], "bat-t4-6b1062c6")
        self.assertEqual(again["superseded"], [])

    # -- PIN-07 -------------------------------------------------------------

    def test_pin07_cross_run_not_pinned(self):
        """索引 run_id 与当前 run 不一致 → 候选跳过（跨 run 不钉死）。"""
        state = make_state(self.d)
        store_batch(state, "bat-t4-452cd385", run_id="run-other")
        pin = agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin",
            probe_build=probe_for(state))
        self.assertIsNone(pin)

    def test_pin07b_legacy_index_without_run_id_still_pinnable(self):
        """旧索引无 run_id（空值不比较）→ 仍可钉死（向后兼容）。"""
        state = make_state(self.d)
        store_batch(state, "bat-t4-452cd385", run_id="")
        pin = agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin",
            probe_build=probe_for(state))
        self.assertIsNotNone(pin)
        self.assertEqual(pin["batch_id"], "bat-t4-452cd385")

    # -- PIN-08 -------------------------------------------------------------

    def test_pin08_other_stage_batches_excluded(self):
        """其他 stage 的批次不参与本 stage 的钉死候选。"""
        state = make_state(self.d)
        store_batch(state, "bat-t2-aaaaaaaa", stage="T2")
        pin = agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin",
            probe_build=probe_for(state))
        self.assertIsNone(pin)

    # -- PIN-09 -------------------------------------------------------------

    def test_pin09_signature_semantics(self):
        """签名忽略 status/attempt/时间戳；scope 重复→None；顺序无关。"""
        state = make_state(self.d)
        a = [make_req(state, "bat-x"), make_req(state, "bat-x", scope="sec2")]
        base = agent_evidence.batch_content_signature(a)
        self.assertIsNotNone(base)
        # status / attempt 变化不参与签名（钉死刷新正是靠这一点）
        tampered = []
        for req in a:
            copy = dict(req)
            copy["status"] = "completed"
            copy["attempt"] = 7
            copy["created_at"] = "2026-99-99T00:00:00"
            tampered.append(copy)
        self.assertEqual(agent_evidence.batch_content_signature(tampered), base)
        # 顺序无关
        self.assertEqual(
            agent_evidence.batch_content_signature(list(reversed(a))), base)
        # 实质内容变 → 签名变
        changed = [make_req(state, "bat-x", instruction="验收 sec1（改）"),
                   make_req(state, "bat-x", scope="sec2")]
        self.assertNotEqual(
            agent_evidence.batch_content_signature(changed), base)
        # scope 重复 → None（调用方按不钉死处理）
        self.assertIsNone(agent_evidence.batch_content_signature(
            [make_req(state, "bat-x"), make_req(state, "bat-x")]))
        # 空集合 → None
        self.assertIsNone(agent_evidence.batch_content_signature([]))

    # -- PIN-10 -------------------------------------------------------------

    def test_pin10_broken_candidate_files_invalidate_candidate(self):
        """候选请求文件缺失/坏 JSON → 整候选作废，绝不拼半批钉死。"""
        state = make_state(self.d)
        reqs, _ = store_batch(state, "bat-t4-452cd385")
        os.remove(os.path.join(self.d, ".pd", "agent-requests",
                                "%s.json" % reqs[1]["dispatch_id"]))
        self.assertIsNone(agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin", probe_build=probe_for(state)))
        # 坏 JSON 同理
        state2 = make_state(self.d)
        reqs2, _ = store_batch(state2, "bat-t4-99999999")
        path = os.path.join(self.d, ".pd", "agent-requests",
                            "%s.json" % reqs2[0]["dispatch_id"])
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertIsNone(agent_evidence.pin_batch(
            self.d, stage=STAGE, run_id="run-pin", probe_build=probe_for(state2)))


# ---------------------------------------------------------------------------
# 集成治具（node_t4_plan_combined_review 全链路）
# ---------------------------------------------------------------------------

SEC_TEX = {
    "sec1": "\\section{集合与映射}\n% qid: sec1-01\n正文一\n",
    "sec2": "\\section{极限}\n% qid: sec2-01\n正文二\n",
    "sec3": "\\section{连续}\n% qid: sec3-01\n正文三\n",
    "sec4": "\\section{导数}\n% qid: sec4-01\n正文四\n",
}


def register_capable_worker(max_concurrency=8):
    from workflow.adapters import worker_registry

    def _fn(system_prompt, user_content):
        return ""

    worker_registry.set(_fn, name="test-capable-llm", capabilities={
        "sync": False, "async": True, "cancellable": True,
        "max_concurrency": max_concurrency,
    })
    return worker_registry.clear


def make_self(d, sections=("sec1", "sec2"), fmt="both"):
    """临时工程：切片候选 + 主装配 + 配置 + 本轮交付产物。"""
    self_dir = os.path.join(d, "self")
    os.makedirs(os.path.join(self_dir, ".pd", "acceptance"), exist_ok=True)
    for sec in sections:
        with open(os.path.join(self_dir, sec + ".tex"), "w",
                  encoding="utf-8") as fh:
            fh.write(SEC_TEX.get(sec, "\\section{%s}\n%% qid: %s-01\n正文\n"
                                  % (sec, sec)))
    with open(os.path.join(self_dir, "main.tex"), "w", encoding="utf-8") as fh:
        fh.write("\n".join("\\input{%s.tex}" % sec for sec in sections) + "\n")
    with open(os.path.join(self_dir, "config.yaml"), "w", encoding="utf-8") as fh:
        fh.write("agent_dispatch: safe\nagent_max_concurrency: 8\n"
                 "agent_batch_window: 2\n")
    if fmt in ("pdf", "both"):
        with open(os.path.join(self_dir, "student.pdf"), "wb") as fh:
            fh.write(b"%PDF-fake-student")
    if fmt in ("html", "both"):
        with open(os.path.join(self_dir, "student.html"), "w",
                  encoding="utf-8") as fh:
            fh.write("<html><body>cards</body></html>\n")
    with open(os.path.join(self_dir, ".pd", "run.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"required_acceptance_scopes": {"chapter": []}}, fh)
    return self_dir


def base_state(self_dir, sections, fmt="both", **extra):
    state = {
        "self_dir": self_dir,
        "project_root": os.path.dirname(self_dir),
        "run_id": "run-t4c",
        "user_spec": {},
        "expected_sections": list(sections),
        "section_statuses": {sec: "staged" for sec in sections},
        "output_format": fmt,
        "history": [],
    }
    state.update(extra)
    return state


def plan_digest_of(self_dir, batch_id):
    index = agent_evidence.load_batch_index(self_dir, batch_id)
    return (index or {}).get("plan_digest")


# ---------------------------------------------------------------------------
# PIN-N1/N2/N3 + PIN-G1：T4 合并终审规划节点全链路
# ---------------------------------------------------------------------------

class T4CNodePin(unittest.TestCase):
    """node_t4_plan_combined_review：resume 重入 → 钉死复用/拒绝钉死。"""

    def setUp(self):
        sbn._reset_pool()
        self._unregister = register_capable_worker(8)
        self.addCleanup(self._unregister)
        self.addCleanup(sbn._reset_pool)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.d = self._tmp.name

    def test_n01_replan_reuses_batch_and_requests(self):
        """连续两次规划（resume 重入）→ 同 batch_id、同 dispatch_id、文件不重写。"""
        sections = ("sec1", "sec2", "sec3", "sec4")
        self_dir = make_self(self.d, sections)
        first = frn.node_t4_plan_combined_review(base_state(self_dir, sections))
        self.assertEqual(first["stage"], "T4_COMBINED_REVIEW_PENDING")
        batch_id = first["batch_id"]
        dispatch_ids = [req["dispatch_id"]
                       for req in first["dispatch_plan"]["requests_full"]]
        self.assertEqual(len(dispatch_ids), 2)
        files_before = request_files(self_dir)
        bytes_before = {did: request_bytes(self_dir, did)
                        for did in dispatch_ids}

        second = frn.node_t4_plan_combined_review(base_state(self_dir, sections))
        self.assertEqual(second["stage"], "T4_COMBINED_REVIEW_PENDING")
        # 核心断言：钉死复用——batch_id 不换新、请求文件不换名不重写
        self.assertEqual(second["batch_id"], batch_id)
        self.assertEqual([req["dispatch_id"]
                          for req in second["dispatch_plan"]["requests_full"]],
                         dispatch_ids)
        self.assertEqual(request_files(self_dir), files_before)
        for did in dispatch_ids:
            self.assertEqual(request_bytes(self_dir, did), bytes_before[did])
        # 历史留痕：钉死复用可观测
        self.assertTrue(any("钉死复用" in line for line in second["history"]))
        # 计划门禁照常通过
        with open(os.path.join(
                self_dir,
                frn.COMBINED_REVIEW_REPORT_REL.replace("/", os.sep)),
                encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["status"], "PASS")
        # 索引 plan_digest 与重写后的计划文件一致（工具侧摘要校验恒通过）
        plan_path = os.path.join(
            self_dir, frn.COMBINED_REVIEW_PLAN_REL.replace("/", os.sep))
        self.assertEqual(plan_digest_of(self_dir, batch_id),
                         sbn.sha256_file(plan_path))
        # 索引留档内容签名（排障与审计）
        index = agent_evidence.load_batch_index(self_dir, batch_id)
        self.assertTrue(index.get("content_signature"))

    def test_n02_source_change_rebuilds_new_batch(self):
        """切片源文件变化 → scope_input_digests 变 → 拒钉重建新批次。"""
        sections = ("sec1", "sec2")
        self_dir = make_self(self.d, sections)
        first = frn.node_t4_plan_combined_review(base_state(self_dir, sections))
        batch_id = first["batch_id"]
        dispatch_ids = [req["dispatch_id"]
                        for req in first["dispatch_plan"]["requests_full"]]
        # 切片源真变了：sec1.tex 重写 → 逐节摘要变
        with open(os.path.join(self_dir, "sec1.tex"), "a",
                  encoding="utf-8") as fh:
            fh.write("% 源文件变化：新增一行\n")
        second = frn.node_t4_plan_combined_review(base_state(self_dir, sections))
        self.assertEqual(second["stage"], "T4_COMBINED_REVIEW_PENDING")
        self.assertNotEqual(second["batch_id"], batch_id)
        new_ids = [req["dispatch_id"]
                   for req in second["dispatch_plan"]["requests_full"]]
        self.assertNotEqual(new_ids, dispatch_ids)
        # 新批索引独立落盘
        self.assertIsNotNone(
            agent_evidence.load_batch_index(self_dir, second["batch_id"]))
        # 旧批请求文件保持 pending 原样（未被钉死路径动过）
        for did in dispatch_ids:
            disk = read_json(os.path.join(
                self_dir, ".pd", "agent-requests", "%s.json" % did))
            self.assertEqual(disk["status"], "pending")
            self.assertNotIn("superseded_by", disk)

    def test_n03_partial_evidence_refreshes_status(self):
        """部分请求已有 ok 证据 → 复用批次的该请求 status=completed 痕迹。"""
        sections = ("sec1", "sec2", "sec3", "sec4")
        self_dir = make_self(self.d, sections)
        first = frn.node_t4_plan_combined_review(base_state(self_dir, sections))
        batch_id = first["batch_id"]
        reqs = first["dispatch_plan"]["requests_full"]
        # 第一个请求已真实派发完成：证据台账 + 主产物落盘
        artifact = reqs[0]["artifacts"][0]
        art_path = os.path.join(self_dir, artifact.replace("/", os.sep))
        os.makedirs(os.path.dirname(art_path), exist_ok=True)
        with open(art_path, "w", encoding="utf-8") as fh:
            fh.write("{}\n")
        agent_evidence.write_evidence(
            self_dir, dispatch_id=reqs[0]["dispatch_id"], batch_id=batch_id,
            worker="subagent:combined-reviewer",
            artifacts_written=[artifact],
            output_digests={artifact: sbn.sha256_file(art_path)},
            status="ok")
        other_bytes = request_bytes(self_dir, reqs[1]["dispatch_id"])

        second = frn.node_t4_plan_combined_review(base_state(self_dir, sections))
        self.assertEqual(second["stage"], "T4_COMBINED_REVIEW_PENDING")
        self.assertEqual(second["batch_id"], batch_id)
        statuses = {req["dispatch_id"]: req
                    for req in second["dispatch_plan"]["requests_full"]}
        done_req = statuses[reqs[0]["dispatch_id"]]
        self.assertEqual(done_req["status"], "completed")
        self.assertEqual(done_req["status_evidence"]["worker"],
                         "subagent:combined-reviewer")
        # 其余请求保持 pending 且文件字节不动
        for other in reqs[1:]:
            self.assertEqual(statuses[other["dispatch_id"]]["status"],
                             "pending")
        self.assertEqual(request_bytes(self_dir, reqs[1]["dispatch_id"]),
                         other_bytes)
        # 盘上文件刷新为完成痕迹
        disk = read_json(os.path.join(
            self_dir, ".pd", "agent-requests",
            "%s.json" % reqs[0]["dispatch_id"]))
        self.assertEqual(disk["status"], "completed")
        self.assertEqual(disk["status_evidence"]["worker"],
                         "subagent:combined-reviewer")
        # 索引摘要仍与盘上计划一致（工具侧校验恒通过）
        plan_path = os.path.join(
            self_dir, frn.COMBINED_REVIEW_PLAN_REL.replace("/", os.sep))
        self.assertEqual(plan_digest_of(self_dir, batch_id),
                         sbn.sha256_file(plan_path))

    # -- PIN-G1 ---------------------------------------------------------------

    def test_g1_plan_digest_mismatch_is_detectable(self):
        """钉死复用后计划被改动 → 索引摘要必失配（工具防线保持有牙）。"""
        sections = ("sec1", "sec2")
        self_dir = make_self(self.d, sections)
        patch = frn.node_t4_plan_combined_review(base_state(self_dir, sections))
        batch_id = patch["batch_id"]
        plan_path = os.path.join(
            self_dir, frn.COMBINED_REVIEW_PLAN_REL.replace("/", os.sep))
        self.assertEqual(plan_digest_of(self_dir, batch_id),
                         sbn.sha256_file(plan_path))
        # 真实摘要不匹配（计划被改动）→ 索引 digest 与盘上 sha 不再相等，
        # 即工具侧 qdResolveBatch 判 STALE_OR_AMBIGUOUS_BATCH 的前提条件。
        with open(plan_path, "a", encoding="utf-8") as fh:
            fh.write("\n")
        self.assertNotEqual(plan_digest_of(self_dir, batch_id),
                            sbn.sha256_file(plan_path))
        # mjs 侧 PARSEL-02e（stale plan_digest → STALE_OR_AMBIGUOUS_BATCH）
        # 由 node --test scripts/test_dispatch_batch_selection.mjs 覆盖；
        # 本工程未改任何 mjs/js。设置 PINNING_RUN_MJS_TESTS=1 可就地复跑：
        if os.environ.get("PINNING_RUN_MJS_TESTS") == "1":
            node = shutil.which("node")
            if node:
                proc = subprocess.run(
                    [node, "--test",
                     os.path.join(HERE, "test_dispatch_batch_selection.mjs")],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=600)
                self.assertEqual(proc.returncode, 0,
                                 proc.stdout[-2000:] + proc.stderr[-2000:])


if __name__ == "__main__":
    unittest.main(verbosity=2)
