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


class TestHumanReviewNode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.self_dir = self.tmp.name
        self.smoke_dir = os.path.join(self.self_dir, ".pd", "review", "smoke")
        os.makedirs(self.smoke_dir)
        _write_json(os.path.join(self.smoke_dir, "smoke-manifest.json"),
                    _manifest(PNG_NAMES))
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

    def test_manifest_png_missing_keeps_breakpoint(self):
        """清单列了 PNG 但盘上没有 → 断点必须重挂（否则「真人看过这页」无从核对）。"""
        _write_json(os.path.join(self.smoke_dir, "human-review.json"),
                    _full_review())
        os.remove(os.path.join(self.smoke_dir, PNG_NAMES[0]))
        patch = hrn.node_t4_human_review(_base_state(self.self_dir))
        self.assertEqual(len(self.captured), 1, "缺图不得放行")
        self.assertIn(PNG_NAMES[0], self.captured[0]["error_message"])
        self.assertFalse(patch.get("smoke_human_review_passed"))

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
