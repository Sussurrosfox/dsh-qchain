#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_render_smoke_human_cli.py — P6：human-review.json 官方写入通道回归测试。

覆盖 render_smoke.py v1.3 新增的两个 CLI 通道（缺陷背景：v1.2 只在日志里
打印「请把逐张判定写入 human-review.json」，Agent 只能手搓 JSON，漏字段/
漏图 → t4 人工复核断点反复 REJECT）：

    HRC-01  --human-review-template：schema/reviewer/reviewed_at/smoke_status/
            images[file,page,judgment,evidence]/conclusion 字段齐全，images
            按 manifest 全量列出且 judgment/evidence 留空；machine-check
            摘要入模板；缺 manifest 拒绝；已存在不覆盖（--force 才重建）
    HRC-02  --record-human-review 拒绝路径（一律非 0 且不写盘）：
            缺 --reviewer / reviewer 是 Agent 名（subagent-xxx/AI/gpt-4o/
            Claude-3/AI助手/myagent）/ 缺某张图判定 / judgment 值非法 /
            fail 无 --evidence / 判定指向不存在的图 / 缺 manifest；
            已存在的合法记录在拒绝时逐字节不变
    HRC-03  正常 record → 落盘 JSON 能被**真实门禁**
            workflow/nodes/human_review_nodes._validate_review 判为「无 problem」，
            并能让 node_t4_human_review 直接放行（PROCEED / T4_HUMAN_REVIEWED）
    HRC-04  fail 判定带 evidence → 仍落盘（不通过证据），退出码 2，
            smoke_status=fail，门禁 _validate_review 拒绝放行
    HRC-05  两个通道互斥；record 可覆盖上一版记录；--note 作为缺省 evidence

运行: python -X utf8 -m pytest scripts/test_render_smoke_human_cli.py -q
"""

import contextlib
import io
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

import render_smoke as rs  # noqa: E402

try:  # 零信任门禁本体（只 import 借检，绝不改动）
    from workflow.nodes import human_review_nodes as hrn
except Exception:  # pragma: no cover - 环境缺 langgraph 时跳过交叉断言
    hrn = None

PNGS = ("student-p1.png", "teacher-opts-p2.png", "teacher-p1.png")
REVIEW_SCHEMA = "qchain-smoke-human-review/1"


# ---------------------------------------------------------------------------
# 夹具：self 工作区 + 冒烟产物（manifest / machine-check / 占位 PNG）
# ---------------------------------------------------------------------------
def _write_json(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)


def _manifest(names):
    items = []
    for i, name in enumerate(names):
        items.append({
            "pdf": "student.pdf" if name.startswith("student") else "teacher.pdf",
            "png": ".pd/review/smoke/" + name,
            "page": i + 1,
            "kind": "first_page" if "-p1" in name else "option_page",
            "pattern": None,
        })
    return {"schema_version": 2, "tool": "render_smoke.py",
            "tool_version": rs.TOOL_VERSION, "items": items}


def _run(argv):
    """跑 main(argv)，返回 (退出码, stdout 文本)。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = rs.main(argv)
    return code, buf.getvalue()


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.self_dir = self.tmp.name
        self.smoke_dir = os.path.join(self.self_dir, ".pd", "review", "smoke")
        os.makedirs(self.smoke_dir)
        _write_json(os.path.join(self.smoke_dir, "smoke-manifest.json"),
                    _manifest(PNGS))
        _write_json(os.path.join(self.smoke_dir, "machine-check.json"),
                    {"schema": "qchain-smoke-machine-check/1",
                     "overall": {"status": "pass", "pass": len(PNGS),
                                 "suspect": 0, "error": 0, "total": len(PNGS)}})
        for name in PNGS:  # 清单条目必须在盘（门禁会核对）
            with open(os.path.join(self.smoke_dir, name), "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n")

    # --- 便捷入口 -----------------------------------------------------------
    @property
    def review_path(self):
        return os.path.join(self.smoke_dir, "human-review.json")

    def template(self, *extra):
        return _run(["--self-dir", self.self_dir,
                     "--human-review-template"] + list(extra))

    def record(self, *extra):
        return _run(["--self-dir", self.self_dir,
                     "--record-human-review"] + list(extra))

    def record_all_pass(self, *extra, **kw):
        reviewer = kw.pop("reviewer", "张老师")
        names = kw.pop("judgments", PNGS)
        verdict = kw.pop("verdict", "pass")
        argv = ["--reviewer", reviewer]
        for name in names:
            argv += ["--judgment", "%s=%s" % (name, verdict)]
        argv += list(extra)
        return self.record(*argv)

    def read_review(self):
        self.assertTrue(os.path.isfile(self.review_path), self.review_path)
        with open(self.review_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def review_raw(self):
        with open(self.review_path, "rb") as f:
            return f.read()


# ---------------------------------------------------------------------------
# HRC-01 模板生成
# ---------------------------------------------------------------------------
class TestTemplate(_Base):
    def test_template_fields_complete(self):
        code, out = self.template()
        self.assertEqual(code, 0, out)
        doc = self.read_review()
        self.assertEqual(doc["schema"], REVIEW_SCHEMA)
        # 待真人填写的字段一律留空（骨架不得伪装成已完成判定）
        self.assertIsNone(doc["reviewer"])
        self.assertIsNone(doc["reviewed_at"])
        self.assertIsNone(doc["smoke_status"])
        self.assertIsNone(doc["conclusion"])
        self.assertEqual([it["file"] for it in doc["images"]], list(PNGS))
        for it in doc["images"]:
            self.assertIsNone(it["judgment"])
            self.assertIsNone(it["evidence"])
            self.assertIn("page", it)
        # 填写指引 + machine-check 摘要（真人对照用）
        self.assertTrue(doc["instructions"])
        self.assertIn("--record-human-review", "\n".join(doc["instructions"]))
        self.assertEqual(doc["machine_check"]["overall"]["status"], "pass")
        # 终端提示：填写指引与「真人署名」红线
        self.assertIn("--record-human-review", out)
        self.assertIn("真人署名", out)

    def test_template_refuses_to_overwrite_without_force(self):
        self.assertEqual(self.template()[0], 0)
        doc = self.read_review()
        doc["reviewer"] = "张老师"
        doc["smoke_status"] = "pass"
        _write_json(self.review_path, doc)
        before = self.review_raw()

        code, out = self.template()
        self.assertEqual(code, 1, out)
        self.assertIn("已存在", out)
        self.assertEqual(self.review_raw(), before, "真人记录不得被模板覆盖")

        code, out = self.template("--force")
        self.assertEqual(code, 0, out)
        self.assertIsNone(self.read_review()["reviewer"], "--force 重建骨架")

    def test_template_requires_manifest(self):
        os.remove(os.path.join(self.smoke_dir, "smoke-manifest.json"))
        code, out = self.template()
        self.assertEqual(code, 1, out)
        self.assertIn("smoke-manifest.json", out)
        self.assertFalse(os.path.exists(self.review_path), "拒绝时不得写文件")

    def test_template_and_record_are_exclusive(self):
        code, out = _run(["--self-dir", self.self_dir,
                          "--human-review-template", "--record-human-review"])
        self.assertEqual(code, 1, out)
        self.assertIn("二选一", out)
        self.assertFalse(os.path.exists(self.review_path))


# ---------------------------------------------------------------------------
# HRC-02 拒绝路径（一律非 0、且不写盘）
# ---------------------------------------------------------------------------
class TestRecordRejects(_Base):
    def assert_refused(self, code, out, needle, *needles):
        self.assertEqual(code, 1, out)
        self.assertIn(needle, out)
        for n in needles:
            self.assertIn(n, out)
        self.assertFalse(os.path.exists(self.review_path), "拒绝时不得写文件")

    def test_missing_reviewer(self):
        argv = []
        for name in PNGS:
            argv += ["--judgment", name + "=pass"]
        code, out = self.record(*argv)
        self.assert_refused(code, out, "reviewer")

    def test_missing_one_judgment(self):
        code, out = self.record_all_pass(judgments=PNGS[:2])
        self.assert_refused(code, out, PNGS[2], "缺")

    def test_fail_without_evidence(self):
        code, out = self.record("--reviewer", "张老师",
                                "--judgment", PNGS[0] + "=fail",
                                "--judgment", PNGS[1] + "=pass",
                                "--judgment", PNGS[2] + "=pass")
        self.assert_refused(code, out, "evidence", PNGS[0])

    def test_invalid_judgment_value(self):
        code, out = self.record("--reviewer", "张老师",
                                "--judgment", PNGS[0] + "=maybe",
                                "--judgment", PNGS[1] + "=pass",
                                "--judgment", PNGS[2] + "=pass")
        self.assert_refused(code, out, "非法")

    def test_agent_reviewer_rejected(self):
        code, out = self.record_all_pass(reviewer="subagent-xxx")
        self.assert_refused(code, out, "Agent", "真人")
        self.assertIn("subagent", out)

    def test_agent_name_fingerprints(self):
        for name in ("subagent-xxx", "AI", "gpt-4o", "Claude-3", "AI助手",
                     "myagent", "  "):
            with self.subTest(reviewer=name):
                self.assertTrue(rs.reviewer_problems(name),
                                "%r 是 Agent/空名，必须被拒" % name)

    def test_human_names_accepted(self):
        for name in ("张老师", "王老师", "Li Ming", "Ailing Zhang"):
            with self.subTest(reviewer=name):
                self.assertEqual(rs.reviewer_problems(name), [])

    def test_judgment_for_unknown_png_rejected(self):
        code, out = self.record("--reviewer", "张老师",
                                "--judgment", "ghost-p9.png=pass",
                                "--judgment", PNGS[0] + "=pass",
                                "--judgment", PNGS[1] + "=pass",
                                "--judgment", PNGS[2] + "=pass")
        self.assert_refused(code, out, "ghost-p9.png")

    def test_bad_judgment_format(self):
        code, out = self.record("--reviewer", "张老师",
                                "--judgment", PNGS[0],  # 缺 "="
                                "--judgment", PNGS[1] + "=pass",
                                "--judgment", PNGS[2] + "=pass")
        self.assert_refused(code, out, "缺")

    def test_missing_png_on_disk_rejected(self):
        os.remove(os.path.join(self.smoke_dir, PNGS[0]))
        code, out = self.record_all_pass()
        self.assert_refused(code, out, PNGS[0], "不在盘")

    def test_record_requires_manifest(self):
        os.remove(os.path.join(self.smoke_dir, "smoke-manifest.json"))
        code, out = self.record_all_pass()
        self.assert_refused(code, out, "smoke-manifest.json")

    def test_refusal_keeps_existing_record_intact(self):
        self.assertEqual(self.record_all_pass()[0], 0)
        before = self.review_raw()
        code, out = self.record("--reviewer", "subagent-xxx",
                                "--judgment", PNGS[0] + "=pass")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.review_raw(), before,
                         "拒绝路径不得改动盘上的真人记录")


# ---------------------------------------------------------------------------
# HRC-03 正常 record → 真实门禁判 pass，并能放行断点
# ---------------------------------------------------------------------------
class TestRecordSuccess(_Base):
    def test_record_all_pass_gate_validates(self):
        code, out = self.record_all_pass()
        self.assertEqual(code, 0, out)
        doc = self.read_review()
        self.assertEqual(doc["schema"], REVIEW_SCHEMA)
        self.assertEqual(doc["reviewer"], "张老师")
        self.assertTrue(doc["reviewed_at"])
        self.assertEqual(doc["smoke_status"], "pass")
        self.assertEqual([it["file"] for it in doc["images"]], list(PNGS))
        for it in doc["images"]:
            self.assertEqual(it["judgment"], "pass")
            self.assertTrue(str(it["evidence"]).strip(), "pass 也要 evidence")
        self.assertNotIn("instructions", doc, "落盘记录不应残留骨架指引")
        self.assertIn("human-review.json 已落盘", out)
        # 与零信任门禁真实校验器交叉核对
        if hrn is not None:
            self.assertEqual(
                hrn._validate_review(doc, list(PNGS), self.smoke_dir), [])
            problems, expected, _ = hrn._collect_review_state(
                self.self_dir, self.smoke_dir)
            self.assertEqual(problems, [])
            self.assertEqual(expected, list(PNGS))

    @unittest.skipUnless(hrn is not None, "缺 workflow.nodes.human_review_nodes")
    def test_record_unblocks_t4_breakpoint(self):
        self.assertEqual(self.record_all_pass()[0], 0)
        captured = []
        orig = hrn.interrupt
        hrn.interrupt = lambda payload: captured.append(payload) or {}
        self.addCleanup(setattr, hrn, "interrupt", orig)
        patch = hrn.node_t4_human_review(
            {"self_dir": self.self_dir, "project_root": self.self_dir,
             "history": []})
        self.assertEqual(captured, [], "判定齐备不得再挂断点")
        self.assertTrue(patch.get("smoke_human_review_passed"))
        self.assertEqual(patch.get("stage"), "T4_HUMAN_REVIEWED")
        self.assertEqual(patch.get("routing_action"), "PROCEED")

    def test_explicit_evidence_and_note_preserved(self):
        code, out = self.record(
            "--reviewer", "王老师", "--note", "整体排版正常，选项组完整",
            "--judgment", PNGS[0] + "=pass",
            "--judgment", PNGS[1] + "=pass",
            "--judgment", PNGS[2] + "=pass",
            "--evidence", PNGS[1] + "=选项页（H−1K/KH/HK）四选项均有字")
        self.assertEqual(code, 0, out)
        doc = self.read_review()
        by_file = {it["file"]: it for it in doc["images"]}
        self.assertEqual(by_file[PNGS[1]]["evidence"],
                         "选项页（H−1K/KH/HK）四选项均有字")
        self.assertEqual(by_file[PNGS[0]]["evidence"],
                         "整体排版正常，选项组完整", "--note 作为缺省 evidence")
        self.assertIn("整体排版正常", doc["conclusion"])
        self.assertIn("全部通过", doc["conclusion"])

    def test_record_overwrites_previous_record(self):
        self.assertEqual(self.record_all_pass()[0], 0)
        code, out = self.record_all_pass(reviewer="王老师")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read_review()["reviewer"], "王老师")

    def test_template_then_record_flow(self):
        """官方两步流程：骨架 → 真人逐张填 → record 落盘。"""
        self.assertEqual(self.template()[0], 0)
        code, out = self.record_all_pass()
        self.assertEqual(code, 0, out)
        doc = self.read_review()
        self.assertEqual(doc["smoke_status"], "pass")
        if hrn is not None:
            self.assertEqual(
                hrn._validate_review(doc, list(PNGS), self.smoke_dir), [])


# ---------------------------------------------------------------------------
# HRC-04 fail 判定：作为不通过证据落盘，但门禁不放行
# ---------------------------------------------------------------------------
class TestFailJudgment(_Base):
    def test_fail_with_evidence_is_recorded_but_blocks(self):
        code, out = self.record(
            "--reviewer", "张老师",
            "--judgment", PNGS[0] + "=fail",
            "--judgment", PNGS[1] + "=pass",
            "--judgment", PNGS[2] + "=pass",
            "--evidence", PNGS[0] + "=第 1 页选项组整段空白（检查单①）")
        self.assertEqual(code, 2, out)
        doc = self.read_review()
        self.assertEqual(doc["smoke_status"], "fail")
        by_file = {it["file"]: it for it in doc["images"]}
        self.assertEqual(by_file[PNGS[0]]["judgment"], "fail")
        self.assertIn("整段空白", by_file[PNGS[0]]["evidence"])
        self.assertIn("不通过", out)
        if hrn is not None:
            problems = hrn._validate_review(doc, list(PNGS), self.smoke_dir)
            self.assertTrue(problems, "fail 记录必须被门禁拒绝")
            self.assertTrue(any(PNGS[0] in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main(verbosity=2)
