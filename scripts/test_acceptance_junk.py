#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_acceptance_junk.py — WP-5 占位废件判定与瞬态重试通道回归测试。

事故背景：T4 独立教学验收的子 Agent 曾把验收记录写成 5 字节 "{...}"、
16 字节 "   <content>\n   "、10 字节 "{...md...}" 的字面占位垃圾；派发台账
照样 status=ok，fan-in 解析失败后 node_t4_verify_acceptance 把它当一轮
重新派发，白烧 acceptance_rounds 熔断轮次。废件是子 Agent 瞬态失败，应走
"瞬态重试"（.pd/acceptance-junk-retries.json 连败台账，per-scope 上限
JUNK_RETRY_CAP=3）而非验收轮次；正常 REVISE / NEEDS_EVIDENCE / 格式坏
语义一律不变。

覆盖（夹具风格参照 scripts/test_acceptance_rounds.py）：
  1. evidence.classify_junk_record / looks_like_placeholder 各形态单测
     （与"格式坏"的边界：≥阈值的内容不判废件）；
  2. evidence.scan_acceptance_junk 对 .pd/acceptance/ 各 scope 记录与
     chapter.json 原文的扫描（缺失 ≠ 废件 ≠ 干净）；
  3. workflow.nodes.delivery_nodes.node_t4_verify_acceptance 分类：
     - 废件 → 瞬态重试派发，acceptance_rounds 不增，台账 +1；
     - 连续 3 废件 → HALT 文案含"占位废件连续超限"，rounds 仍不增；
     - 正常 REVISE → acceptance_rounds 照旧 +1（REPAIR_SECTION）；
     - 正常 NEEDS_EVIDENCE / 记录缺失 / 格式坏 → 照旧烧轮次；
     - 真实记录出现 → 连败清零；台账损坏 → 容错重置；
     - 最小合法 PASS 记录不受影响（T4_ACCEPTED / PROCEED）。

运行：python -X utf8 scripts\test_acceptance_junk.py
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPTS_DIR = os.path.join(ROOT, "scripts")
for _p in (ROOT, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import evidence  # noqa: E402
from workflow.nodes import delivery_nodes as dn  # noqa: E402

# 事故实录中的字面废件形态
INCIDENT_JSON_FORMS = ["{...}", "{...md...}", "   <content>\n   "]
INCIDENT_MD_FORM = "{...md...}"


# ---------------------------------------------------------------------------
# 夹具（风格参照 scripts/test_acceptance_rounds.py）
# ---------------------------------------------------------------------------

def make_self(tmp):
    """最小 self 工作区：sec1.tex + main.tex + student.pdf + .pd/acceptance/。"""
    self_dir = os.path.join(tmp, "self")
    os.makedirs(os.path.join(self_dir, ".pd", "acceptance"))
    with open(os.path.join(self_dir, "sec1.tex"), "w", encoding="utf-8") as f:
        f.write("% qid: sec1-01\n\\section{极限的意义}\n$1+1=2$\n")
    with open(os.path.join(self_dir, "main.tex"), "w", encoding="utf-8") as f:
        f.write("\\input{sec1.tex}\n")
    with open(os.path.join(self_dir, "student.pdf"), "wb") as f:
        f.write(b"%PDF-fake")
    return self_dir


def make_state(self_dir, **kw):
    st = {
        "self_dir": self_dir,
        "project_root": self_dir,
        "run_id": "run-junk",
        "user_spec": {},
        "expected_sections": ["sec1"],
        "output_format": "pdf",
        "history": [],
        "acceptance_rounds": 0,
    }
    st.update(kw)
    return st


def write_raw(self_dir, rel, text):
    path = os.path.join(self_dir, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def write_json(self_dir, rel, obj):
    write_raw(self_dir, rel, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def real_scope_record(self_dir, sec="sec1", conclusion="PASS"):
    """真实（非废件）的 v1 验收记录：键齐全、过程记录为真句、绑定当前摘要。"""
    return {
        "schema_version": evidence.SCHEMA_VERSION,
        "scope": sec,
        "reviewed_qids": [sec + "-01"],
        "content_digest": evidence.content_digest(
            evidence.collect_inputs(self_dir)),
        "student_pdf_sha256": evidence.sha256_file(
            os.path.join(self_dir, "student.pdf")),
        "conclusion": conclusion,
        "reviewer_role": "acceptance-reviewer（测试夹具）",
        "stage1_record": "学生视角通读记录：定义卡前置自足，例 1 逐步可读。",
        "stage2_record": "教学法与前置自足性复核：结论框与前置卡配平。",
        "issues": [],
    }


def chapter_record(self_dir, conclusion="NEEDS_EVIDENCE", issues=None):
    """fan-in 机器汇总形态的 chapter.json（键齐全、stage 为真实句子）。"""
    rec = real_scope_record(self_dir, sec="chapter", conclusion=conclusion)
    rec["scope"] = "chapter"
    rec["reviewer_role"] = "T4 并行验收 fan-in 汇总（测试夹具）"
    if issues is not None:
        rec["issues"] = issues
    return rec


def revise_issue():
    return {
        "id": "ISS-1", "qid": "sec1-01", "part": "题目",
        "code": "PEDAGOGY", "evidence": "例 1 跳步，学生视角不可复现",
        "status": "open", "resolution": "", "verified_digest": "",
    }


def ledger_path(self_dir):
    return dn._junk_ledger_path(self_dir)


def read_ledger(self_dir):
    with open(ledger_path(self_dir), "r", encoding="utf-8-sig") as f:
        return json.load(f)


def hist_text(result):
    return " ".join(str(h) for h in result.get("history", []))


def gate_issues(result):
    return result.get("acceptance_gate", {}).get("issues", [])


def junk_codes(result):
    return [str(i.get("category")) for i in gate_issues(result)
            if str(i.get("category")) == "PARSE_JUNK"]


# ---------------------------------------------------------------------------
# 1) 废件判定单测（evidence.classify_junk_record / looks_like_placeholder）
# ---------------------------------------------------------------------------

class TestJunkClassifier(unittest.TestCase):

    def test_literal_incident_forms(self):
        """事故实录形态："{...}" / "{...md...}" / "   <content>\n   "。"""
        for raw in INCIDENT_JSON_FORMS + [INCIDENT_MD_FORM]:
            got = evidence.classify_junk_record(raw, kind="json")
            self.assertIsNotNone(got, raw)
            self.assertEqual(got["code"], "literal_placeholder", raw)
            self.assertIn("code", got)
            self.assertIn("detail", got)

    def test_whitespace_only(self):
        """纯空白 / 空文件 / None 记录 → whitespace_only（json 与 md 同判）。"""
        for raw in ("", "   \n\t  ", None):
            for kind in ("json", "md"):
                got = evidence.classify_junk_record(raw, kind=kind)
                self.assertIsNotNone(got, (raw, kind))
                self.assertEqual(got["code"], "whitespace_only")

    def test_template_concatenation(self):
        """占位 token 拼接的模板串（非单字面形态）→ template_placeholder。"""
        for raw in ("<content></content>", "TODO占位待补", "TODO%s占位"):
            got = evidence.classify_junk_record(raw, kind="json")
            self.assertIsNotNone(got, raw)
            self.assertEqual(got["code"], "template_placeholder", raw)

    def test_tiny_missing_keys(self):
        """解析成功但 < 200 字节且缺必备键 → tiny_missing_keys。"""
        for raw in ('{"ok": true}', '{"conclusion": "PASS"}',
                    '{"schema_version": 2, "scope": "sec1"}'):
            got = evidence.classify_junk_record(raw, kind="json")
            self.assertIsNotNone(got, raw)
            self.assertEqual(got["code"], "tiny_missing_keys", raw)

    def test_tiny_unparsable_vs_format_bad(self):
        """与"格式坏"的边界：小而不可解析 → 废件；≥阈值不可解析 → 不是废件。"""
        got = evidence.classify_junk_record("{ bad json", kind="json")
        self.assertIsNotNone(got)
        self.assertEqual(got["code"], "tiny_unparsable")
        # ≥ 200 字节的真实内容写坏格式：走原 PARSE_ERROR 通道，不判废件
        big_broken = "{ " + '"a": ' * 60 + "x"
        self.assertGreaterEqual(len(big_broken.encode("utf-8")),
                                evidence.JUNK_SUSPECT_BYTES)
        self.assertIsNone(evidence.classify_junk_record(big_broken, kind="json"))
        # ≥ 200 字节、缺必备键：交给 validate_acceptance_json，不判废件
        big_dict = '{"filler": "' + "z" * 250 + '"}'
        self.assertIsNone(evidence.classify_junk_record(big_dict, kind="json"))

    def test_not_object(self):
        """json 根节点不是对象（数组/字符串/数字）→ not_object。"""
        for raw in ("[]", '[1, 2, 3]', '"placeholder"', "123", "true"):
            got = evidence.classify_junk_record(raw, kind="json")
            self.assertIsNotNone(got, raw)
            self.assertEqual(got["code"], "not_object", raw)

    def test_md_forms_and_boundary(self):
        """md：字面形态判废；tiny 无结构判废；tiny 有结构 / 大文件不判。"""
        got = evidence.classify_junk_record(INCIDENT_MD_FORM, kind="md")
        self.assertEqual(got["code"], "literal_placeholder")
        got = evidence.classify_junk_record(
            "sec1 对比说明，无任何结构标记", kind="md")
        self.assertEqual(got["code"], "tiny_no_structure")
        # tiny 但结构真实（标题 + 表格）→ 不是废件
        structured = "# sec1 源码对比\n| 项 | 值 |\n| --- | --- |\n| a | b |\n"
        self.assertLess(len(structured.encode("utf-8")),
                        evidence.JUNK_SUSPECT_BYTES)
        self.assertIsNone(evidence.classify_junk_record(structured, kind="md"))
        # ≥ 阈值：即使无结构也不判废（保守边界）
        big_plain = "sec1 对比说明，" + "正文叙述。" * 40
        self.assertIsNone(evidence.classify_junk_record(big_plain, kind="md"))

    def test_placeholder_values(self):
        """v1 键齐全但 stage1/stage2 为占位值 → placeholder_values。"""
        rec = real_scope_record(self_dir=".", conclusion="REVISE")
        rec["stage1_record"] = "..."
        rec["stage2_record"] = "TODO"
        got = evidence.classify_junk_record(rec)
        self.assertIsNotNone(got)
        self.assertEqual(got["code"], "placeholder_values")
        # 真实句子 → 不是废件
        self.assertIsNone(evidence.classify_junk_record(
            real_scope_record(self_dir=".", conclusion="REVISE")))
        # v2（review_kind 判别式）无 stage 字段：不做 stage 占位检查
        v2 = {
            "schema_version": 2, "review_kind": "combined",
            "scope": "chapter", "reviewed_qids": [],
            "content_digest": "d" * 64, "output_format": "pdf",
            "conclusion": "PASS", "reviewer_role": "r",
            "issues": [], "source_comparison": "s",
            "content_review_refs": {}, "delivery_check_ref": {},
            "derived_from": {"content_digest": "d" * 64},
        }
        self.assertIsNone(evidence.classify_junk_record(v2))

    def test_legal_record_text_not_junk(self):
        """合法 PASS 记录原文不判废（"合法记录不受影响"分类器层面）。"""
        tmp = tempfile.mkdtemp(prefix="qchain-junk-cls-")
        try:
            self_dir = make_self(tmp)
            raw = json.dumps(chapter_record(self_dir, conclusion="PASS"),
                             ensure_ascii=False, indent=2)
            self.assertIsNone(evidence.classify_junk_record(raw, kind="json"))
            self.assertIsNone(
                evidence.classify_junk_record(real_scope_record(self_dir),
                                              kind="json"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_looks_like_placeholder(self):
        self.assertTrue(evidence.looks_like_placeholder("   <content>\n   "))
        self.assertTrue(evidence.looks_like_placeholder(""))
        self.assertTrue(evidence.looks_like_placeholder(None))
        self.assertTrue(evidence.looks_like_placeholder("{...}"))
        self.assertFalse(evidence.looks_like_placeholder(
            "# sec1 源码对比\n真实记录内容\n"))
        self.assertFalse(evidence.looks_like_placeholder(12345))

    def test_kind_validation(self):
        with self.assertRaises(ValueError):
            evidence.classify_junk_record("x", kind="yaml")


# ---------------------------------------------------------------------------
# 2) 扫描入口（evidence.scan_acceptance_junk）
# ---------------------------------------------------------------------------

class TestScanAcceptanceJunk(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qchain-junk-scan-")
        self.self_dir = make_self(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scan_junk_vs_clean_vs_missing(self):
        write_raw(self.self_dir, ".pd/acceptance/sec1.json", "{...}")
        write_json(self.self_dir, ".pd/acceptance/sec2.json",
                   real_scope_record(self.self_dir, sec="sec2"))
        write_raw(self.self_dir, ".pd/acceptance/sec1-source-vs-output.md",
                  INCIDENT_MD_FORM)
        junk_map, clean = evidence.scan_acceptance_junk(
            self.self_dir, ["sec1", "sec2", "sec3"],
            chapter_source=json.dumps(chapter_record(self.self_dir)))
        # sec1：json + md 双废件
        self.assertIn("sec1", junk_map)
        self.assertEqual(len(junk_map["sec1"]), 2)
        kinds = {e["kind"] for e in junk_map["sec1"]}
        self.assertEqual(kinds, {"json", "md"})
        codes = {e["code"] for e in junk_map["sec1"]}
        self.assertEqual(codes, {"literal_placeholder"})
        # sec2：真实记录 → clean；sec3：缺失 → 两边都不进
        self.assertNotIn("sec2", junk_map)
        self.assertIn("sec2", clean)
        self.assertNotIn("sec3", junk_map)
        self.assertNotIn("sec3", clean)
        # chapter 原文合法 → clean
        self.assertIn("chapter", clean)

    def test_scan_chapter_junk(self):
        junk_map, clean = evidence.scan_acceptance_junk(
            self.self_dir, ["sec1"], chapter_source="{...}")
        self.assertIn("chapter", junk_map)
        self.assertEqual(junk_map["chapter"][0]["code"], "literal_placeholder")
        self.assertNotIn("chapter", clean)

    def test_scan_chapter_missing_skipped(self):
        junk_map, clean = evidence.scan_acceptance_junk(
            self.self_dir, ["sec1"], chapter_source=None)
        self.assertEqual(junk_map, {})
        self.assertEqual(clean, set())


# ---------------------------------------------------------------------------
# 3) delivery_nodes.node_t4_verify_acceptance 分类
# ---------------------------------------------------------------------------

class TestVerifyAcceptanceJunk(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qchain-junk-node-")
        self.self_dir = make_self(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_junk_sec1(self, json_form="{...}", md_form=None):
        """复现事故：子 Agent 交出占位废件 + fan-in 机器汇总 NEEDS_EVIDENCE。"""
        write_raw(self.self_dir, ".pd/acceptance/sec1.json", json_form)
        if md_form is not None:
            write_raw(self.self_dir, ".pd/acceptance/sec1-source-vs-output.md",
                      md_form)
        write_json(self.self_dir, ".pd/acceptance/chapter.json",
                   chapter_record(self.self_dir, conclusion="NEEDS_EVIDENCE"))

    def test_junk_does_not_burn_rounds(self):
        """废件 → 瞬态重试：rounds 不增、台账 +1、gate 记 PARSE_JUNK。"""
        self._write_junk_sec1(json_form="{...}", md_form="   <content>\n   ")
        result = dn.node_t4_verify_acceptance(make_state(self.self_dir))
        self.assertEqual(result["routing_action"], "REDISPATCH_ACCEPTANCE")
        self.assertEqual(result["stage"], "T4_ACCEPTANCE_PENDING")
        self.assertEqual(result["acceptance_rounds"], 0)   # 不烧轮次
        self.assertEqual(read_ledger(self.self_dir), {"sec1": 1})  # 台账 +1
        self.assertEqual(len(junk_codes(result)), 2)  # json + md 双废件入账
        self.assertIn("占位废件", hist_text(result))
        self.assertIn("不烧验收轮次", hist_text(result))

    def test_three_consecutive_junk_halts(self):
        """连续 3 废件 → HALT 文案含"占位废件连续超限"，rounds 始终为 0。"""
        self._write_junk_sec1()
        state = make_state(self.self_dir)
        for i in range(3):
            result = dn.node_t4_verify_acceptance(state)
            # 废件轮次里 acceptance_rounds 一律不被烧
            self.assertEqual(result["acceptance_rounds"], 0, f"round {i+1}")
            state["acceptance_rounds"] = result["acceptance_rounds"]
            state["history"] = result["history"]
            if i < 2:
                self.assertEqual(result["routing_action"],
                                 "REDISPATCH_ACCEPTANCE", f"round {i+1}")
            else:
                self.assertEqual(result["routing_action"], "HALT", "第 3 件废件")
                self.assertEqual(result["stage"], "HALTED")
                self.assertIn("占位废件连续超限",
                              str(result.get("error_message", "")))
                self.assertIn("占位废件连续超限", hist_text(result))
        self.assertEqual(read_ledger(self.self_dir), {"sec1": 3})

    def test_normal_revise_still_burns_rounds(self):
        """正常 REVISE → acceptance_rounds 照旧 +1，走 REPAIR_SECTION。"""
        write_json(self.self_dir, ".pd/acceptance/chapter.json",
                   chapter_record(self.self_dir, conclusion="REVISE",
                                  issues=[revise_issue()]))
        result = dn.node_t4_verify_acceptance(make_state(self.self_dir))
        self.assertEqual(result["routing_action"], "REPAIR_SECTION")
        self.assertEqual(result["stage"], "REPAIR_LOOP")
        self.assertEqual(result["repair_target"], "sec1")
        self.assertEqual(result["acceptance_rounds"], 1)   # 照旧烧轮次
        self.assertFalse(os.path.exists(ledger_path(self.self_dir)))

    def test_normal_needs_evidence_still_burns_rounds(self):
        """正常 NEEDS_EVIDENCE（记录缺失，非废件）→ 照旧烧轮次。"""
        write_json(self.self_dir, ".pd/acceptance/chapter.json",
                   chapter_record(self.self_dir, conclusion="NEEDS_EVIDENCE"))
        result = dn.node_t4_verify_acceptance(make_state(self.self_dir))
        self.assertEqual(result["routing_action"], "REDISPATCH_ACCEPTANCE")
        self.assertEqual(result["acceptance_rounds"], 1)
        self.assertEqual(junk_codes(result), [])
        self.assertFalse(os.path.exists(ledger_path(self.self_dir)))

    def test_chapter_json_itself_junk(self):
        """chapter.json 本身是废件：解析失败先判废件，rounds 不烧。"""
        write_raw(self.self_dir, ".pd/acceptance/chapter.json", "{...}")
        result = dn.node_t4_verify_acceptance(make_state(self.self_dir))
        self.assertEqual(result["routing_action"], "REDISPATCH_ACCEPTANCE")
        self.assertEqual(result["acceptance_rounds"], 0)
        self.assertEqual(read_ledger(self.self_dir), {"chapter": 1})
        self.assertEqual(len(junk_codes(result)), 1)
        self.assertIn("占位废件", hist_text(result))

    def test_format_bad_chapter_still_burns_rounds(self):
        """与"格式坏"的区分：≥阈值不可解析 → PARSE_ERROR 照旧烧轮次。"""
        big_broken = "{ " + '"a": ' * 60 + "x"
        write_raw(self.self_dir, ".pd/acceptance/chapter.json", big_broken)
        result = dn.node_t4_verify_acceptance(make_state(self.self_dir))
        self.assertEqual(result["routing_action"], "REDISPATCH_ACCEPTANCE")
        self.assertEqual(result["acceptance_rounds"], 1)   # 格式坏烧轮次
        self.assertEqual(junk_codes(result), [])
        self.assertFalse(os.path.exists(ledger_path(self.self_dir)))
        self.assertIn("PARSE_ERROR", hist_text(result))

    def test_legal_pass_record_unaffected(self):
        """最小合法 PASS 记录：T4_ACCEPTED / PROCEED，无台账介入。"""
        write_json(self.self_dir, ".pd/acceptance/chapter.json",
                   chapter_record(self.self_dir, conclusion="PASS"))
        result = dn.node_t4_verify_acceptance(make_state(self.self_dir))
        self.assertEqual(result["routing_action"], "PROCEED")
        self.assertEqual(result["stage"], "T4_ACCEPTED")
        self.assertEqual(result["acceptance_rounds"], 0)
        self.assertEqual(result["acceptance_gate"]["status"], "PASS")
        self.assertTrue(result["acceptance_gate"]["passed"])
        self.assertEqual(junk_codes(result), [])
        self.assertFalse(os.path.exists(ledger_path(self.self_dir)))

    def test_real_record_resets_junk_streak(self):
        """真实记录出现 → 该 scope 连败清零（"连续"语义），轮次照旧烧。"""
        write_json(self.self_dir, ".pd/acceptance/sec1.json",
                   real_scope_record(self.self_dir, conclusion="NEEDS_EVIDENCE"))
        write_json(self.self_dir, ".pd/acceptance/chapter.json",
                   chapter_record(self.self_dir, conclusion="NEEDS_EVIDENCE"))
        write_json(self.self_dir, ".pd/acceptance-junk-retries.json",
                   {"sec1": 2})
        result = dn.node_t4_verify_acceptance(make_state(self.self_dir))
        # 无废件 → 正常 NEEDS_EVIDENCE 语义：烧轮次
        self.assertEqual(result["routing_action"], "REDISPATCH_ACCEPTANCE")
        self.assertEqual(result["acceptance_rounds"], 1)
        # sec1 已真实产出：连败清零（台账文件移除）
        self.assertFalse(os.path.exists(ledger_path(self.self_dir)))
        self.assertIn("连败清零", hist_text(result))

    def test_corrupt_ledger_tolerated(self):
        """台账损坏（非 JSON）→ 按空台账重计，瞬态重试照常派发。"""
        write_raw(self.self_dir, ".pd/acceptance-junk-retries.json",
                  "{not json at all")
        self._write_junk_sec1()
        result = dn.node_t4_verify_acceptance(make_state(self.self_dir))
        self.assertEqual(result["routing_action"], "REDISPATCH_ACCEPTANCE")
        self.assertEqual(result["acceptance_rounds"], 0)
        self.assertEqual(read_ledger(self.self_dir), {"sec1": 1})

    def test_mixed_junk_and_clean_scopes(self):
        """混合盘面：废件 scope 计账，干净 scope 连败清零，互不串扰。"""
        write_raw(self.self_dir, ".pd/acceptance/sec1.json", "{...}")
        write_json(self.self_dir, ".pd/acceptance/sec2.json",
                   real_scope_record(self.self_dir, sec="sec2"))
        write_json(self.self_dir, ".pd/acceptance/chapter.json",
                   chapter_record(self.self_dir, conclusion="NEEDS_EVIDENCE"))
        write_json(self.self_dir, ".pd/acceptance-junk-retries.json",
                   {"sec2": 2})
        state = make_state(self.self_dir, expected_sections=["sec1", "sec2"])
        result = dn.node_t4_verify_acceptance(state)
        self.assertEqual(result["routing_action"], "REDISPATCH_ACCEPTANCE")
        self.assertEqual(result["acceptance_rounds"], 0)
        ledger = read_ledger(self.self_dir)
        self.assertEqual(ledger.get("sec1"), 1)   # 废件 scope 计账
        self.assertNotIn("sec2", ledger)          # 干净 scope 连败清零
        self.assertIn("sec1", hist_text(result))
        self.assertIn("连败清零", hist_text(result))

    def test_junk_ledger_helpers(self):
        """台账读写辅助：损坏键值容忍、原子落盘、清零移除。"""
        # 非法结构 / 非整数 / bool → 过滤为空
        write_json(self.self_dir, ".pd/acceptance-junk-retries.json",
                   {"sec1": "x", "sec2": True, "": 3, "sec3": 0, "sec4": 2})
        self.assertEqual(dn._load_junk_ledger(self.self_dir), {"sec4": 2})
        # 保存 + 重读
        self.assertTrue(dn._save_junk_ledger(self.self_dir, {"sec9": 5}))
        self.assertEqual(read_ledger(self.self_dir), {"sec9": 5})
        # 清零（台账空 → 文件移除）
        dn._reset_junk_streaks(self.self_dir, ["sec9"], [])
        self.assertFalse(os.path.exists(ledger_path(self.self_dir)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
