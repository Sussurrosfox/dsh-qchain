#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_human_review_nodes.py — WP-11：t4 人工复核断点节点回归测试。

覆盖 workflow/nodes/human_review_nodes.py（node_t4_human_review）：

    HR-01  human-review.json 齐备（3 图 judgment=pass + evidence + schema
           qchain-smoke-human-review/1 + smoke_status=pass）→ 放行 patch
           （stage T4_HUMAN_REVIEWED / PROCEED / 幂等旗标）
    HR-02  缺失 → interrupt 挂起：payload 含 error_message、3 张 PNG 相对
           路径、四类检查单（缺字形/整段空白/宏泄漏/乱码）、human_review
           模板、machine-check 指针与宿主动作建议
    HR-03  部分判定 → HALT 精确指名缺哪张；judgment=fail / evidence 缺失 /
           schema 不符 / 必填字段缺失 逐项指名
    HR-04  smoke-manifest.json 缺失 → 提示先跑 render_smoke.py
    HR-05  resume 后重读盘复校验：宿主断点期间补写 → 同次调用放行；
           仍不齐 → 自环重挂（T4_HUMAN_REVIEW_PENDING）
    HR-06  幂等：smoke_human_review_passed 置位 → 直接放行不重挂；
           HTML-only 交付 → 断点跳过
    HR-07  台账 .pd/human-reviews/<ts>.json：interrupt/pass 事件逐次落盘

运行: python -X utf8 scripts\test_human_review_nodes.py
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

from workflow.nodes import human_review_nodes as hrn  # noqa: E402


PNG_NAMES = ("student-p1.png", "teacher-p1.png", "teacher-opts-p2.png")


def _write_json(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)


def _manifest(names):
    return {
        "schema_version": 2, "tool": "render_smoke.py", "tool_version": "1.2",
        "items": [
            {"pdf": "student.pdf" if n.startswith("student") else "teacher.pdf",
             "png": ".pd/review/smoke/" + n, "page": 1,
             "kind": "first_page", "pattern": None}
            for n in names
        ],
    }


def _full_review():
    """现场版蓝本结构的齐备 human-review.json。"""
    return {
        "schema": "qchain-smoke-human-review/1",
        "description": "真人目视复核记录（Agent/验收者不得代填或编造）",
        "reviewer": "老师",
        "reviewer_role": "材料所有人/真人",
        "reviewed_at": "2026-11-19T15:56:10+08:00",
        "review_method": "逐张目视（present 后人工过目）",
        "smoke_status": "pass",
        "images": [
            {"file": n, "page": "第 1 页", "judgment": "pass",
             "evidence": "无缺字形/无整段空白/无宏泄漏/无乱码，"
                         "与 machine-check.json 一致"}
            for n in PNG_NAMES
        ],
        "conclusion": "3 张冒烟截图逐张目视复核全部通过，过目 DoD 满足。",
    }


def _base_state(self_dir, **kw):
    state = {"self_dir": self_dir, "project_root": self_dir, "history": []}
    state.update(kw)
    return state


class _SmokeFixtureMixin(object):
    """冒烟夹具：tmp self_dir + 清单 + 占位 PNG + 假 interrupt + 台账读取。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.self_dir = self.tmp.name
        self.smoke_dir = os.path.join(self.self_dir, ".pd", "review", "smoke")
        os.makedirs(self.smoke_dir)
        _write_json(os.path.join(self.smoke_dir, "smoke-manifest.json"),
                    _manifest(PNG_NAMES))
        # 旧形状的 machine-check（只有 overall，无每图记录）——刻意保留：它能证明
        # 「指标说不清就不许放行」，也保证既有 HR 用例仍走真人兜底路径。
        _write_json(os.path.join(self.smoke_dir, "machine-check.json"),
                    {"schema": "qchain-smoke-machine-check/1",
                     "overall": {"status": "pass", "total": 3}})
        # 清单条目必须在盘（2026-11-22 起节点校验存在性）：夹具补齐占位 PNG。
        for name in PNG_NAMES:
            with open(os.path.join(self.smoke_dir, name), "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n")
        self.captured = []
        self._orig_interrupt = hrn.interrupt
        hrn.interrupt = self._fake_interrupt
        self.addCleanup(self._restore_interrupt)

    def _fake_interrupt(self, payload):
        self.captured.append(payload)
        return {}

    def _restore_interrupt(self):
        hrn.interrupt = self._orig_interrupt

    def _ledger(self):
        log_dir = os.path.join(self.self_dir, ".pd", "human-reviews")
        docs = []
        if os.path.isdir(log_dir):
            for fn in sorted(os.listdir(log_dir)):
                with open(os.path.join(log_dir, fn), "r", encoding="utf-8") as f:
                    docs.append(json.load(f))
        return docs

    # -- 视觉能力 / 机器复核证据夹具 ---------------------------------------
    def _write_host_capability(self, capable=True, model="deepseek-v4.1-flash"):
        """宿主能力记录（index.js recordHostCapabilities 落盘形状）。"""
        modalities = ["text", "image"] if capable else ["text"]
        entry = {"provider": "opencode-go", "model": model, "name": model,
                 "input_modalities": modalities, "vision": capable}
        _write_json(os.path.join(self.self_dir, ".pd",
                                 "host-capabilities.json"), {
            "schema_version": "qchain-host-capabilities/1",
            "generated_by": "dsh-qchain/index.js",
            "session": dict(entry, route_source="session"),
            "reviewer": dict(entry, route_source="session-inherited"),
        })

    def _write_config(self, text):
        with open(os.path.join(self.self_dir, "config.yaml"), "w",
                  encoding="utf-8") as f:
            f.write(text)

    def _write_machine_check(self, status="pass", judgments=None):
        """完整 machine-check.json（清单内每张 PNG 都有像素复核记录）。"""
        judgments = judgments or {}
        images = {}
        for name in PNG_NAMES:
            images[name] = {
                "size": [2481, 1754],
                "checks": {"no_band_collapse": True, "no_whole_gap": True,
                           "grid_covered": True},
                "judgment": judgments.get(name, "pass"),
            }
        pass_n = sum(1 for n in PNG_NAMES if images[n]["judgment"] == "pass")
        _write_json(os.path.join(self.smoke_dir, "machine-check.json"), {
            "schema": "qchain-smoke-machine-check/1",
            "description": "确定性像素分析（测试夹具）",
            "ink_threshold_rgb": 200, "bands": 10, "grid": 10,
            "images": images,
            "overall": {"status": status, "pass": pass_n,
                        "suspect": len(PNG_NAMES) - pass_n, "error": 0,
                        "total": len(PNG_NAMES)},
        })


class TestHumanReviewNode(_SmokeFixtureMixin, unittest.TestCase):
    def test_manifest_png_missing_keeps_breakpoint(self):
        """清单列了 PNG 但盘上没有 → 断点必须重挂（否则「真人看过这页」无从核对）。"""
        _write_json(os.path.join(self.smoke_dir, "human-review.json"),
                    _full_review())
        os.remove(os.path.join(self.smoke_dir, PNG_NAMES[0]))
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertEqual(len(self.captured), 1, "缺图不得放行")
        self.assertIn(PNG_NAMES[0], self.captured[0]["error_message"])
        self.assertFalse(patch.get("smoke_human_review_passed"))

    # -- HR-01 齐备 → 放行 ------------------------------------------------
    def test_complete_review_passes(self):
        _write_json(os.path.join(self.smoke_dir, "human-review.json"),
                    _full_review())
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertEqual(self.captured, [])
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEWED")
        self.assertEqual(patch["routing_action"], "PROCEED")
        self.assertTrue(patch["smoke_human_review_passed"])
        self.assertEqual(patch["human_review_path"],
                         ".pd/review/smoke/human-review.json")
        self.assertEqual(patch["human_review"]["reviewer"], "老师")
        self.assertEqual(patch["human_review"]["smoke_status"], "pass")
        judged = {i["file"]: i["judgment"]
                  for i in patch["human_review"]["images"]}
        self.assertEqual(judged, {n: "pass" for n in PNG_NAMES})
        events = [d["event"] for d in self._ledger()]
        self.assertIn("pass", events)

    # -- HR-02 缺失 → 结构化 HALT 载荷 ------------------------------------
    def test_missing_review_halts_with_payload(self):
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertEqual(len(self.captured), 1)
        payload = self.captured[0]
        self.assertEqual(payload["type"], "T4_HUMAN_REVIEW")
        self.assertIn("human-review.json", payload["error_message"])
        self.assertEqual(payload["smoke_dir"], ".pd/review/smoke")
        self.assertEqual(payload["expected_pngs"],
                         [".pd/review/smoke/" + n for n in PNG_NAMES])
        # 四类检查单
        self.assertEqual(len(payload["checklist"]), 4)
        checklist_text = "".join(payload["checklist"])
        for word in ("缺字形", "整段空白", "宏泄漏", "乱码"):
            self.assertIn(word, checklist_text)
        # 宿主动作建议
        self.assertGreaterEqual(len(payload["host_actions"]), 4)
        self.assertTrue(any("present" in a for a in payload["host_actions"]))
        self.assertTrue(any("ask_user_question" in a
                            for a in payload["host_actions"]))
        self.assertTrue(any("human-review.json" in a
                            for a in payload["host_actions"]))
        self.assertTrue(any("resume" in a for a in payload["host_actions"]))
        # 模板 + machine-check 指针 + 代填红线
        tmpl = payload["human_review_template"]
        self.assertEqual(tmpl["schema"], "qchain-smoke-human-review/1")
        self.assertEqual([i["file"] for i in tmpl["images"]],
                         list(PNG_NAMES))
        self.assertTrue(payload["machine_check"]["present"])
        self.assertEqual(payload["machine_check"]["path"],
                         ".pd/review/smoke/machine-check.json")
        self.assertIn("严禁代填", payload["instructions"])
        # resume 后仍不齐 → 自环重挂 pending
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEW_PENDING")
        self.assertEqual(patch["routing_action"], "PROCEED")
        self.assertFalse(patch["smoke_human_review_passed"])
        self.assertIn("human-review.json", patch["error_message"])
        self.assertEqual(patch["human_review_halt"], payload)
        # 台账 interrupt 事件
        events = [d["event"] for d in self._ledger()]
        self.assertIn("interrupt", events)

    # -- HR-03 各种不齐逐项指名 --------------------------------------------
    def test_partial_judgment_names_missing_image(self):
        review = _full_review()
        review["images"] = [it for it in review["images"]
                            if it["file"] != "teacher-opts-p2.png"]
        _write_json(os.path.join(self.smoke_dir, "human-review.json"), review)
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEW_PENDING")
        self.assertIn("teacher-opts-p2.png", patch["error_message"])
        self.assertIn("缺 teacher-opts-p2.png 的判定记录",
                      patch["error_message"])
        self.assertEqual(len(self.captured), 1)

    def test_failed_judgment_named(self):
        review = _full_review()
        review["images"][1]["judgment"] = "fail"
        _write_json(os.path.join(self.smoke_dir, "human-review.json"), review)
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEW_PENDING")
        self.assertIn("teacher-p1.png", patch["error_message"])
        self.assertIn("'fail'", patch["error_message"])

    def test_missing_evidence_named(self):
        review = _full_review()
        review["images"][0]["evidence"] = ""
        _write_json(os.path.join(self.smoke_dir, "human-review.json"), review)
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertIn("student-p1.png 缺 evidence", patch["error_message"])

    def test_wrong_schema_and_missing_fields(self):
        review = _full_review()
        review["schema"] = "wrong/1"
        del review["reviewer"]
        del review["reviewed_at"]
        review["smoke_status"] = "suspect"
        _write_json(os.path.join(self.smoke_dir, "human-review.json"), review)
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        for fragment in ("schema 不符", "缺字段 reviewer", "缺字段 reviewed_at",
                         "smoke_status"):
            self.assertIn(fragment, patch["error_message"])

    def test_corrupt_review_json(self):
        path = os.path.join(self.smoke_dir, "human-review.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{这不是合法 JSON")
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEW_PENDING")
        self.assertIn("human-review.json 不可读", patch["error_message"])
        self.assertIn("corrupt", patch["error_message"])

    # -- HR-04 manifest 缺失 → 指回 render_smoke ---------------------------
    def test_missing_manifest_points_to_render_smoke(self):
        os.remove(os.path.join(self.smoke_dir, "smoke-manifest.json"))
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEW_PENDING")
        self.assertIn("smoke-manifest.json 不可读", patch["error_message"])
        self.assertIn("render_smoke.py", patch["error_message"])
        payload = self.captured[0]
        self.assertEqual(payload["expected_pngs"], [])

    def test_empty_manifest_items(self):
        _write_json(os.path.join(self.smoke_dir, "smoke-manifest.json"),
                    _manifest([]))
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertIn("无 PNG 条目", patch["error_message"])
        self.assertIn("render_smoke.py", patch["error_message"])

    # -- HR-05 resume 复校验 -----------------------------------------------
    def test_resume_after_host_fixes_review_passes(self):
        def fix_and_return(payload):
            self.captured.append(payload)
            _write_json(os.path.join(self.smoke_dir, "human-review.json"),
                        _full_review())
            return {}
        hrn.interrupt = fix_and_return
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEWED")
        self.assertTrue(patch["smoke_human_review_passed"])
        events = [d["event"] for d in self._ledger()]
        self.assertEqual(events, ["interrupt", "pass"])

    def test_resume_still_broken_loops_back(self):
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEW_PENDING")
        self.assertFalse(patch["smoke_human_review_passed"])
        self.assertEqual(len(self.captured), 1)

    # -- HR-06 幂等 / HTML-only --------------------------------------------
    def test_idempotent_flag_short_circuits(self):
        state = _base_state(self.self_dir, smoke_human_review_passed=True)
        patch = hrn.node_t4_human_review(state)
        self.assertEqual(self.captured, [])
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEWED")
        self.assertTrue(patch["smoke_human_review_passed"])
        self.assertIn("幂等放行", patch["history"][-1])

    def test_html_only_skips_breakpoint(self):
        state = _base_state(self.self_dir, output_format="html")
        patch = hrn.node_t4_human_review(state)
        self.assertEqual(self.captured, [])
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEWED")
        self.assertTrue(patch["smoke_human_review_skipped"])
        self.assertNotIn("smoke_human_review_passed", patch)

    # -- HR-07 台账 ----------------------------------------------------------
    def test_ledger_written_per_event(self):
        # 先断点（interrupt）后补盘放行（pass）：两份台账、同 schema
        hrn.node_t4_human_review(_base_state(self.self_dir))
        _write_json(os.path.join(self.smoke_dir, "human-review.json"),
                    _full_review())
        hrn.node_t4_human_review(_base_state(self.self_dir))
        docs = self._ledger()
        self.assertGreaterEqual(len(docs), 2)
        self.assertEqual([d["event"] for d in docs][-2:],
                         ["interrupt", "pass"])
        for d in docs:
            self.assertEqual(d["schema"], "qchain-smoke-human-review-log/1")
            self.assertEqual(d["self_dir"], self.self_dir)
        interrupt_doc = [d for d in docs if d["event"] == "interrupt"][0]
        self.assertEqual(interrupt_doc["expected_pngs"], list(PNG_NAMES))
        self.assertIn("human-review.json", interrupt_doc["error_message"])

    # -- HR-08 清单外补证不再静默忽略（2026-11-21） -------------------------
    def test_extra_entry_failed_judgment_blocks(self):
        """清单外条目写 fail：旧实现静默忽略，现必须阻断。"""
        os.makedirs(self.smoke_dir, exist_ok=True)
        open(os.path.join(self.smoke_dir, "student-p2.png"), "wb").close()
        review = _full_review()
        review["images"].append({
            "file": "student-p2.png", "page": "第 2 页", "judgment": "fail",
            "evidence": "右栏选项组被裁切",
        })
        _write_json(os.path.join(self.smoke_dir, "human-review.json"), review)
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertFalse(patch.get("smoke_human_review_passed"))
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEW_PENDING")
        self.assertIn("student-p2.png", self.captured[-1]["error_message"])
        self.assertIn("清单外条目", self.captured[-1]["error_message"])

    def test_extra_entry_missing_file_blocks(self):
        """清单外条目对应的图不在盘上 → 阻断（补证不能只写一句）。"""
        review = _full_review()
        review["images"].append({
            "file": "student-p9.png", "page": "第 9 页", "judgment": "pass",
            "evidence": "看了没问题",
        })
        _write_json(os.path.join(self.smoke_dir, "human-review.json"), review)
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertFalse(patch.get("smoke_human_review_passed"))
        self.assertIn("不存在", self.captured[-1]["error_message"])

    def test_extra_entry_pass_recorded_in_ledger(self):
        """清单外补证（pass + 图存在）→ 放行，且台账/摘要里能看到。"""
        open(os.path.join(self.smoke_dir, "student-sec2-3.png"), "wb").close()
        review = _full_review()
        review["images"].append({
            "file": ".pd/review/smoke/student-sec2-3.png", "page": "第 3 页",
            "judgment": "pass", "evidence": "节标题与题组完整，无裁切",
        })
        _write_json(os.path.join(self.smoke_dir, "human-review.json"), review)
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertTrue(patch["smoke_human_review_passed"])
        self.assertIn("清单外补证 1 张", patch["history"][-1])
        pass_doc = [d for d in self._ledger() if d["event"] == "pass"][-1]
        self.assertEqual(pass_doc["extra_pngs"], ["student-sec2-3.png"])
        self.assertEqual(pass_doc["judgments"]["student-sec2-3.png"], "pass")


# ---------------------------------------------------------------------------
# 2026-12-02 视觉能力优先（用户投诉：deepseek 有视觉能力却总问人看图）
#   RC-*  resolve_reviewer_capability 四条解析分支 + 优先级
#   MR-*  node_t4_human_review 机器/视觉复核放行 + 三态行为回归
# ---------------------------------------------------------------------------

from workflow.review_capability import (  # noqa: E402
    HOST_CAPABILITIES_REL,
    resolve_reviewer_capability,
)

try:
    import yaml as _yaml  # noqa: F401

    _HAS_YAML = True
except Exception:  # noqa: BLE001 - 无 PyYAML 时嵌套 config 不可解析
    _HAS_YAML = False


class TestReviewerCapabilityResolver(unittest.TestCase):
    """RC-*：能力解析器单测（DoD a：host 记录 / config / 启发式 / 未知全覆盖）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.self_dir = self.tmp.name

    def _host_doc(self, doc):
        _write_json(os.path.join(self.self_dir, ".pd",
                                 "host-capabilities.json"), doc)

    def _entry(self, modalities=("text", "image"), vision=None, model=None,
               route_source="session-inherited"):
        entry = {"provider": "opencode-go", "route_source": route_source}
        if model:
            entry["model"] = model
            entry["name"] = model
        if modalities is not None:
            entry["input_modalities"] = list(modalities)
        if vision is not None:
            entry["vision"] = vision
        return entry

    def test_rc01_host_reviewer_image_modality_is_capable(self):
        """RC-01 宿主记录 reviewer 含 image 模态 → True（source=host-catalog）。"""
        self._host_doc({
            "schema_version": "qchain-host-capabilities/1",
            "reviewer": self._entry(model="deepseek-v4.1-flash"),
            "session": self._entry(model="deepseek-v4.1-flash"),
        })
        cap = resolve_reviewer_capability(self.self_dir)
        self.assertIs(cap["capable"], True)
        self.assertEqual(cap["source"], "host-catalog")
        self.assertEqual(cap["provider"], "opencode-go")
        self.assertEqual(cap["model"], "deepseek-v4.1-flash")
        self.assertEqual(cap["input_modalities"], ["text", "image"])
        self.assertEqual(cap["record_rel"], HOST_CAPABILITIES_REL)
        # reviewer.route_source=="session-inherited" ⇒ 只是继承推断，非声明
        self.assertFalse(cap["declared"])
        self.assertTrue(any("session-inherited" in n for n in cap["notes"]))

    def test_rc02_host_reviewer_text_only_is_not_capable(self):
        """RC-02 有模态列表但纯文本 → False（不是 None）。"""
        self._host_doc({"schema_version": "qchain-host-capabilities/1",
                        "reviewer": self._entry(modalities=("text",))})
        cap = resolve_reviewer_capability(self.self_dir)
        self.assertIs(cap["capable"], False)
        self.assertEqual(cap["source"], "host-catalog")

    def test_rc03_host_vision_flag_only(self):
        """RC-03 只有 vision 布尔（无模态列表）→ 按布尔判。"""
        self._host_doc({"schema_version": "qchain-host-capabilities/1",
                        "reviewer": self._entry(modalities=None, vision=True)})
        self.assertIs(resolve_reviewer_capability(self.self_dir)["capable"], True)
        self._host_doc({"schema_version": "qchain-host-capabilities/1",
                        "reviewer": self._entry(modalities=None, vision=False)})
        self.assertIs(resolve_reviewer_capability(self.self_dir)["capable"], False)

    def test_rc04_config_declaration_beats_host_record(self):
        """RC-04 config 显式声明优先于宿主记录（人对本路由的声明最高）。"""
        self._host_doc({"schema_version": "qchain-host-capabilities/1",
                        "reviewer": self._entry(modalities=("text",))})
        cap = resolve_reviewer_capability(
            self.self_dir, cfg={"model_map": {"T4": {"vision": True}}})
        self.assertIs(cap["capable"], True)
        self.assertEqual(cap["source"], "config-declared")
        self.assertTrue(cap["declared"])
        # 反向也成立：config 说纯文本 → False，即使宿主记录说能读图
        self._host_doc({"schema_version": "qchain-host-capabilities/1",
                        "reviewer": self._entry(modalities=("text", "image"))})
        cap = resolve_reviewer_capability(
            self.self_dir, cfg={"model_map": {"T4": {"vision": False}}})
        self.assertIs(cap["capable"], False)
        self.assertEqual(cap["source"], "config-declared")

    def test_rc05_config_flat_and_modalities_forms(self):
        """RC-05 扁平 agent_dispatch.vision 与 input_modalities 两种写法都认。"""
        raw = {"config": {"agent_dispatch": {"vision": True}}}
        self.assertIs(resolve_reviewer_capability(self.self_dir, cfg=raw)["capable"],
                      True)
        raw = {"config": {"agent_dispatch": {"model_map": {
            "T4": {"input_modalities": ["text"]}}}}}
        cap = resolve_reviewer_capability(self.self_dir, cfg=raw)
        self.assertIs(cap["capable"], False)
        self.assertEqual(cap["source"], "config-declared")
        raw = {"config": {"agent_dispatch": {"model_map": {
            "T4": {"input_modalities": "text,image"}}}}}
        self.assertIs(resolve_reviewer_capability(self.self_dir, cfg=raw)["capable"],
                      True)
        # image_input 旧键名同样认
        cap = resolve_reviewer_capability(
            self.self_dir, cfg={"model_map": {"T4": {"image_input": True}}})
        self.assertIs(cap["capable"], True)

    def test_rc06_heuristic_only_for_known_text_only_family(self):
        """RC-06 启发式只判「确定纯文本」家族，其余不猜。"""
        self._host_doc({"schema_version": "qchain-host-capabilities/1",
                        "reviewer": self._entry(modalities=None, vision=None,
                                                model="deepseek-v3")})
        cap = resolve_reviewer_capability(self.self_dir)
        self.assertIs(cap["capable"], False)
        self.assertEqual(cap["source"], "model-heuristic")
        # 有视觉变体的家族与未知型号一律不猜（判 False 会把有视觉的模型按纯文本处理）
        for model in ("deepseek-v4.1-flash", "glm-4v", "qwen2.5-vl-72b", "mystery"):
            self._host_doc({"schema_version": "qchain-host-capabilities/1",
                            "reviewer": self._entry(modalities=None,
                                                    vision=None, model=model)})
            cap = resolve_reviewer_capability(self.self_dir)
            self.assertIsNone(cap["capable"], "%s 不该被判成纯文本" % model)
            self.assertEqual(cap["source"], "unknown")

    def test_rc07_unknown_when_no_evidence(self):
        """RC-07 无 config、无宿主记录 → None + notes（默认先试机器复核）。"""
        cap = resolve_reviewer_capability(self.self_dir)
        self.assertIsNone(cap["capable"])
        self.assertEqual(cap["source"], "unknown")
        self.assertFalse(cap["declared"])
        self.assertTrue(cap["notes"])
        self.assertTrue(any("先试机器/视觉复核" in n for n in cap["notes"]))

    def test_rc08_state_pin_only_when_true(self):
        """RC-08 state 正向钉住：只在 True 时采信（缺键/False ≠ 纯文本）。"""
        cap = resolve_reviewer_capability(
            self.self_dir, state={"reviewer_vision_capable": True})
        self.assertIs(cap["capable"], True)
        self.assertEqual(cap["source"], "state-pinned")
        cap = resolve_reviewer_capability(
            self.self_dir, state={"reviewer_vision_capable": False})
        self.assertIsNone(cap["capable"])  # 退回证据链，而不是「确认无视觉」

    def test_rc09_corrupt_record_is_fail_soft(self):
        """RC-09 坏记录/坏 cfg 不抛异常，退化为未知。"""
        os.makedirs(os.path.join(self.self_dir, ".pd"), exist_ok=True)
        with open(os.path.join(self.self_dir, ".pd",
                              "host-capabilities.json"), "w",
                  encoding="utf-8") as f:
            f.write("{ 这不是 JSON")
        cap = resolve_reviewer_capability(self.self_dir, cfg="not-a-dict")
        self.assertIsNone(cap["capable"])
        self.assertEqual(cap["source"], "unknown")

    def test_rc10_session_entry_fallback(self):
        """RC-10 reviewer 条目无能力信息 → 按 session 条目推断并写明。"""
        self._host_doc({
            "schema_version": "qchain-host-capabilities/1",
            "reviewer": {"provider": "opencode-go", "route_source": "session-inherited"},
            "session": self._entry(modalities=("text", "image"),
                                   route_source="session"),
        })
        cap = resolve_reviewer_capability(self.self_dir)
        self.assertIs(cap["capable"], True)
        self.assertTrue(any("session" in n for n in cap["notes"]))


class TestVisionAwareMachineReview(_SmokeFixtureMixin, unittest.TestCase):
    """MR-*：有视觉能力 → 机器/视觉复核放行，不再挂人机断点（DoD b）。"""

    def _state(self, **kw):
        return _base_state(self.self_dir, **kw)

    def test_mr01_capable_and_passing_machine_check_proceeds(self):
        """MR-01 能读图 + 机器证据齐备（无 human-review.json）→ PROCEED，不打断。"""
        self._write_host_capability(True)
        self._write_machine_check()
        patch = hrn.node_t4_human_review(self._state())
        self.assertEqual(self.captured, [],
                         "有视觉能力且机器证据齐备时不得再挂人机断点")
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEWED")
        self.assertEqual(patch["routing_action"], "PROCEED")
        self.assertTrue(patch["smoke_machine_review_passed"])
        self.assertTrue(patch["reviewer_vision_capable"])
        self.assertEqual(patch["reviewer_vision_source"], "host-catalog")
        self.assertEqual(patch["reviewer_vision_model"], "deepseek-v4.1-flash")
        self.assertEqual(patch["smoke_machine_check_path"],
                         ".pd/review/smoke/machine-check.json")
        self.assertFalse(patch.get("smoke_human_review_passed"))
        self.assertNotIn("human_review_path", patch)  # 没有真人记录，不得谎称
        self.assertIn("host-catalog", patch["history"][-1])
        self.assertIn("不再要求真人", patch["history"][-1])
        logs = [d for d in self._ledger() if d["event"] == "machine-pass"]
        self.assertEqual(len(logs), 1, "机器复核放行必须落台账")
        self.assertEqual(logs[0]["expected_pngs"], list(PNG_NAMES))
        self.assertEqual(logs[0]["capability"]["source"], "host-catalog")

    def test_mr02_unknown_capability_machine_first(self):
        """MR-02 能力未知 + 机器证据齐备 → 也放行（先试机器复核），但不谎报能力。"""
        self._write_machine_check()
        patch = hrn.node_t4_human_review(self._state())
        self.assertEqual(self.captured, [])
        self.assertTrue(patch["smoke_machine_review_passed"])
        self.assertNotIn("reviewer_vision_capable", patch)
        self.assertEqual(patch["reviewer_vision_source"], "unknown")

    def test_mr03_text_only_route_keeps_human_breakpoint_shape(self):
        """MR-03 capable=False → 仍走真人断点，payload 形状与旧版一致。"""
        self._write_host_capability(False)  # 宿主记录：纯文本路由
        self._write_machine_check()         # 机器证据齐备也不得替代真人
        patch = hrn.node_t4_human_review(self._state())
        self.assertEqual(len(self.captured), 1, "纯文本路由必须挂人机断点")
        payload = self.captured[0]
        self.assertEqual(payload["type"], "T4_HUMAN_REVIEW")
        for key in ("description", "error_message", "smoke_dir", "expected_pngs",
                    "checklist", "human_review_path", "human_review_template",
                    "machine_check", "host_actions", "instructions"):
            self.assertIn(key, payload, "HALT 载荷缺键：%s" % key)
        self.assertEqual(payload["smoke_dir"], ".pd/review/smoke")
        self.assertEqual(payload["expected_pngs"],
                         [".pd/review/smoke/" + n for n in PNG_NAMES])
        self.assertEqual(len(payload["checklist"]), 4)
        self.assertEqual(payload["human_review_template"]["images"][0]["file"],
                         PNG_NAMES[0])
        self.assertFalse(patch.get("smoke_human_review_passed"))
        self.assertFalse(patch.get("smoke_machine_review_passed"))
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEW_PENDING")
        # 有真人记录时同一路由照旧放行（旧路径逐字节不变）
        self.captured[:] = []
        _write_json(os.path.join(self.smoke_dir, "human-review.json"),
                    _full_review())
        patch = hrn.node_t4_human_review(self._state())
        self.assertEqual(self.captured, [])
        self.assertTrue(patch["smoke_human_review_passed"])
        self.assertFalse(patch.get("smoke_machine_review_passed"))

    def test_mr04_failing_machine_check_asks_repair_not_human(self):
        """MR-04 能读图但 machine-check 判 suspect → 可修复断点，不盲问真人。"""
        self._write_host_capability(True)
        self._write_machine_check(status="suspect",
                                  judgments={PNG_NAMES[1]: "suspect"})
        patch = hrn.node_t4_human_review(self._state())
        self.assertEqual(len(self.captured), 1)
        payload = self.captured[0]
        self.assertEqual(payload["type"], "T4_MACHINE_REVIEW_REPAIR")
        self.assertIn("suspect", payload["error_message"])
        self.assertIn(PNG_NAMES[1], payload["error_message"])
        self.assertTrue(any("render_smoke.py" in a for a in payload["host_actions"]))
        self.assertTrue(any("read_image" in a for a in payload["host_actions"]))
        # human-review.json 只在「读图真不可用」的最后手段里出现
        self.assertIn("does not declare image input",
                      payload["human_review_fallback"]["when"])
        self.assertEqual(payload["reviewer_capability"]["source"], "host-catalog")
        self.assertFalse(patch.get("smoke_machine_review_passed"))
        self.assertFalse(patch.get("smoke_human_review_passed"))
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEW_PENDING")
        self.assertEqual(patch["machine_review_halt"]["type"],
                         "T4_MACHINE_REVIEW_REPAIR")
        logs = [d for d in self._ledger() if d["event"] == "machine-repair"]
        self.assertEqual(len(logs), 1)

    def test_mr05_missing_machine_check_never_false_passes(self):
        """MR-05 机器证据缺失/旧形状（无每图记录）→ 不放行，走修复断点。"""
        self._write_host_capability(True)
        os.remove(os.path.join(self.smoke_dir, "machine-check.json"))
        patch = hrn.node_t4_human_review(self._state())
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(self.captured[0]["type"], "T4_MACHINE_REVIEW_REPAIR")
        self.assertIn("machine-check.json", self.captured[0]["error_message"])
        self.assertFalse(patch.get("smoke_machine_review_passed"))
        # 旧形状（只有 overall、没有每图记录）同样不得放行
        self.captured[:] = []
        _write_json(os.path.join(self.smoke_dir, "machine-check.json"),
                    {"schema": "qchain-smoke-machine-check/1",
                     "overall": {"status": "pass", "total": 3}})
        patch = hrn.node_t4_human_review(self._state())
        self.assertEqual(len(self.captured), 1, "缺每图复核记录不得放行")
        self.assertIn("像素复核记录", self.captured[0]["error_message"])
        self.assertFalse(patch.get("smoke_machine_review_passed"))

    def test_mr06_missing_png_blocks_machine_pass(self):
        """MR-06 清单内的 PNG 不在盘 → 机器证据不成立（证据对不上产物）。"""
        self._write_host_capability(True)
        self._write_machine_check()
        os.remove(os.path.join(self.smoke_dir, PNG_NAMES[0]))
        patch = hrn.node_t4_human_review(self._state())
        self.assertEqual(len(self.captured), 1)
        self.assertIn(PNG_NAMES[0], self.captured[0]["error_message"])
        self.assertFalse(patch.get("smoke_machine_review_passed"))

    def test_mr07_human_veto_beats_machine_metrics(self):
        """MR-07 真人已记录 fail → 机器指标再绿也不得盖过去。"""
        self._write_host_capability(True)
        self._write_machine_check()
        review = _full_review()
        review["images"][0]["judgment"] = "fail"
        _write_json(os.path.join(self.smoke_dir, "human-review.json"), review)
        patch = hrn.node_t4_human_review(self._state())
        self.assertEqual(len(self.captured), 1)
        self.assertIn(PNG_NAMES[0], self.captured[0]["error_message"])
        self.assertIn("真人", self.captured[0]["error_message"])
        self.assertFalse(patch.get("smoke_machine_review_passed"))

    def test_mr08_resume_after_rerender_passes(self):
        """MR-08 修复断点 resume 后证据补齐 → 同次调用放行（不重复挂起）。"""
        self._write_host_capability(True)
        os.remove(os.path.join(self.smoke_dir, "machine-check.json"))
        orig = hrn.interrupt

        def _repair(payload):
            self.captured.append(payload)
            self._write_machine_check()   # 宿主断点期间重渲染
            return {}

        hrn.interrupt = _repair
        try:
            patch = hrn.node_t4_human_review(self._state())
        finally:
            hrn.interrupt = orig
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEWED")
        self.assertTrue(patch["smoke_machine_review_passed"])
        self.assertEqual(self.captured[0]["type"], "T4_MACHINE_REVIEW_REPAIR")

    def test_mr09_machine_pass_is_idempotent(self):
        """MR-09 smoke_machine_review_passed 置位 → 直接放行（旧检查点兼容）。"""
        os.remove(os.path.join(self.smoke_dir, "machine-check.json"))
        patch = hrn.node_t4_human_review(
            self._state(smoke_machine_review_passed=True))
        self.assertEqual(self.captured, [])
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEWED")
        self.assertTrue(patch["smoke_machine_review_passed"])

    def test_mr10_html_only_still_skips_even_when_capable(self):
        """MR-10 HTML-only 交付：能力 True 也照旧跳过断点（无 PDF 冒烟图）。"""
        self._write_host_capability(True)
        self._write_machine_check()
        patch = hrn.node_t4_human_review(self._state(output_format="html"))
        self.assertEqual(self.captured, [])
        self.assertTrue(patch["smoke_human_review_skipped"])
        self.assertEqual(patch["stage"], "T4_HUMAN_REVIEWED")
        self.assertNotIn("smoke_machine_review_passed", patch)

    @unittest.skipUnless(_HAS_YAML, "无 PyYAML 时嵌套 config.yaml 不可解析")
    def test_mr11_config_declared_vision_drives_node(self):
        """MR-11 config.yaml 显式 vision=true → 节点按能读图处理（无需宿主记录）。"""
        self._write_config(
            "agent_dispatch:\n"
            "  model_map:\n"
            "    T4:\n"
            "      provider: opencode-go\n"
            "      model: deepseek-v4.1-flash\n"
            "      vision: true\n")
        self._write_machine_check()
        patch = hrn.node_t4_human_review(self._state())
        self.assertEqual(self.captured, [])
        self.assertTrue(patch["smoke_machine_review_passed"])
        self.assertEqual(patch["reviewer_vision_source"], "config-declared")

    @unittest.skipUnless(_HAS_YAML, "无 PyYAML 时嵌套 config.yaml 不可解析")
    def test_mr12_config_declared_text_only_forces_human(self):
        """MR-12 config.yaml 显式 vision=false → 即使宿主记录说能读图也走真人路径。"""
        self._write_host_capability(True)
        self._write_config(
            "agent_dispatch:\n"
            "  model_map:\n"
            "    T4:\n"
            "      provider: glm-5.3\n"
            "      model: glm-5.3\n"
            "      vision: false\n")
        self._write_machine_check()
        patch = hrn.node_t4_human_review(self._state())
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(self.captured[0]["type"], "T4_HUMAN_REVIEW")
        self.assertFalse(patch.get("smoke_machine_review_passed"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
