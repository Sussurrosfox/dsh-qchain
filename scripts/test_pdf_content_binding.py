# -*- coding: utf-8 -*-
"""PDF 验收绑定的内容身份口径（2026-11-21 设计级隐患修复）。

事故：交付后只改 sec4 一个字，重新 deliver 时六份验收记录全被判过期——
因为它们绑定的是 student.pdf 的**字节**摘要，而 PDF 字节里混着编译期因子
（切片作者行的 \\today、xdvipdfmx 的 /CreationDate 与 trailer /ID）。同一份
源换一天重编译，学生看到的字一个没变，字节却必然不同，于是「内容没事、
证据全废」，逼着整链重跑 T4。

与 A24（HTML 侧）同构的判据：内容身份（学生可见文本抽取摘要）一致 → 只记
warning，验收维持有效；内容身份也变了、或记录根本没登记内容身份 → 硬失败
（不许因为「没记」就默认放行）。
"""

import os
import re
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import evidence      # noqa: E402
import redeliver     # noqa: E402
import check_consistency as cc  # noqa: E402

HAVE_PDFTOTEXT = bool(shutil.which("pdftotext"))
PDF_CUR = "1" * 64      # 当前构建的 PDF 内容身份
PDF_BYTES_OLD = "d" * 64    # 记录里绑的旧字节摘要
PDF_BYTES_NEW = "e" * 64    # 当前磁盘上的字节摘要（重编译后必然不同）


def _v1_record(**over):
    rec = {
        "schema_version": 2,
        "scope": "sec1",
        "reviewed_qids": ["sec1-q1"],
        "content_digest": "c" * 64,
        "student_pdf_sha256": PDF_BYTES_OLD,
        "conclusion": "PASS",
        "reviewer_role": "reviewer",
        "stage1_record": "语义审读原文",
        "stage2_record": "教学审读原文",
        "issues": [],
    }
    rec.update(over)
    return rec


def _v2_record(**over):
    """合并终审投影（review_kind 判别式 + v2 全套必需字段）。"""
    rec = _v1_record(
        review_kind="combined_source_fidelity",
        output_format="pdf",
        source_comparison="逐单元来源对照见 .pd/acceptance/sec1-source-vs-output.md",
        content_review_refs={
            "review_artifact": ".pd/acceptance/sec1.md",
            "review_artifact_sha256": "a" * 64,
            "dispatch_id": "dsp-t4-review-sec1-sec1-test",
            "section_digest": "b" * 64,
            "artifact_digests": {"student.pdf": PDF_BYTES_OLD},
        },
        delivery_check_ref={
            "artifact_digests": {"student.pdf": PDF_BYTES_OLD},
            "output_format": "pdf",
            "source": "t4_review_batch_nodes/test 本轮磁盘实测",
        },
        derived_from={
            "projection_schema_version": 1,
            "scope": "sec1",
            "review_artifact": ".pd/acceptance/sec1.md",
            "review_artifact_sha256": "a" * 64,
            "dispatch_id": "dsp-t4-review-sec1-sec1-test",
        },
        # 内容身份登记在顶层（v2 的 content_review_refs.artifact_digests 存的是
        # 产物字节指纹，不承载内容身份）
        **{evidence.PDF_CONTENT_FIELD: PDF_CUR}
    )
    rec.update(over)
    return rec


class TestV1PdfBinding(unittest.TestCase):
    """v1 记录：字节漂移但内容身份一致 → 记账放行。"""

    def _run(self, rec, content=PDF_CUR):
        warns = []
        problems = evidence.validate_acceptance_json(
            rec, current_digest="c" * 64, student_pdf_sha=PDF_BYTES_NEW,
            student_pdf_content_sha=content, warnings=warns)
        return problems, warns

    def test_recompile_only_change_passes_with_warning(self):
        """核心场景：字节不同、内容一致 → 无 problem + 一条 warning。"""
        rec = _v1_record(**{evidence.PDF_CONTENT_FIELD: PDF_CUR})
        problems, warns = self._run(rec)
        self.assertEqual(problems, [])
        self.assertEqual(len(warns), 1)
        self.assertIn("学生可见内容一致", warns[0])
        self.assertIn("sec1", warns[0])

    def test_content_changed_still_fails(self):
        rec = _v1_record(**{evidence.PDF_CONTENT_FIELD: "2" * 64})
        problems, _ = self._run(rec)
        self.assertEqual(len(problems), 1)
        self.assertIn("已改变", problems[0])

    def test_no_recorded_content_identity_still_fails(self):
        """没登记内容身份 → 无法区分编译漂移与内容漂移 → 硬失败（fail-close）。"""
        problems, _ = self._run(_v1_record())
        self.assertEqual(len(problems), 1)
        self.assertIn("也未登记", problems[0])

    def test_no_current_content_sha_falls_back_to_bytes(self):
        """调用方给不出当前内容身份（无 pdftotext）→ 保持旧口径。"""
        rec = _v1_record(**{evidence.PDF_CONTENT_FIELD: PDF_CUR})
        problems, warns = self._run(rec, content=None)
        self.assertEqual(len(problems), 1)
        self.assertEqual(warns, [])

    def test_matching_bytes_no_warning(self):
        rec = _v1_record(student_pdf_sha256=PDF_BYTES_NEW,
                        **{evidence.PDF_CONTENT_FIELD: PDF_CUR})
        problems, warns = self._run(rec)
        self.assertEqual(problems, [])
        self.assertEqual(warns, [])


class TestV2PdfBinding(unittest.TestCase):
    """v2（合并终审投影）同口径，内容身份可登记在 content_review_refs 里。"""

    def _run(self, rec):
        warns = []
        problems = evidence.validate_acceptance_json(
            rec, current_digest="c" * 64, student_pdf_sha=PDF_BYTES_NEW,
            student_pdf_content_sha=PDF_CUR, warnings=warns)
        return problems, warns

    def test_v2_content_review_refs_passes(self):
        problems, warns = self._run(_v2_record())
        self.assertEqual([p for p in problems if "pdf" in p.lower()], [])
        self.assertTrue(any("学生可见内容一致" in w for w in warns))

    def test_v2_content_changed_fails(self):
        rec = _v2_record(**{evidence.PDF_CONTENT_FIELD: "9" * 64})
        problems, _ = self._run(rec)
        hits = [p for p in problems if "pdf" in p.lower()]
        self.assertEqual(len(hits), 1)
        self.assertIn("已改变", hits[0])

    def test_v2_no_content_identity_fails(self):
        adj = _v2_record()
        adj.pop(evidence.PDF_CONTENT_FIELD)
        problems, _ = self._run(adj)
        hits = [p for p in problems if "pdf" in p.lower()]
        self.assertEqual(len(hits), 1)
        self.assertIn("也未登记", hits[0])


class TestRedeliverReSign(unittest.TestCase):
    """重签路径：内容锚没漂移时，字节漂移必须可自愈（否则每天都要重签）。"""

    def test_byte_drift_with_matching_content_is_resignable(self):
        rec = _v1_record(**{evidence.PDF_CONTENT_FIELD: PDF_CUR})
        changes, problems = redeliver.realign_acceptance(
            rec, "c" * 64, {"student": PDF_BYTES_NEW}, {"student": None},
            None, {"student": PDF_CUR})
        self.assertEqual(problems, [])
        self.assertIn("student_pdf_sha256", {c["field"] for c in changes})

    def test_byte_drift_without_recorded_identity_is_refused(self):
        """旧记录没内容身份 → 不猜（fail-close），提示补登内容身份后才可重签。"""
        rec = _v1_record()
        changes, problems = redeliver.realign_acceptance(
            rec, "c" * 64, {"student": PDF_BYTES_NEW}, {"student": None},
            None, {"student": PDF_CUR})
        self.assertEqual(changes, [])
        self.assertEqual(len(problems), 1)
        self.assertIn("student_pdf_sha256", problems[0])

    def test_byte_drift_with_changed_content_is_refused(self):
        rec = _v1_record(**{evidence.PDF_CONTENT_FIELD: "2" * 64})
        changes, problems = redeliver.realign_acceptance(
            rec, "c" * 64, {"student": PDF_BYTES_NEW}, {"student": None},
            None, {"student": PDF_CUR})
        self.assertEqual(changes, [])
        self.assertEqual(len(problems), 1)
        self.assertIn("内容锚已漂移", problems[0])
        self.assertIn("student_pdf_sha256", problems[0])

    def test_content_digest_drift_still_refused(self):
        """输入内容摘要变了 → 与本次修复无关的安全属性，仍拒绝。"""
        rec = _v1_record(**{evidence.PDF_CONTENT_FIELD: PDF_CUR})
        _, problems = redeliver.realign_acceptance(
            rec, "0" * 64, {"student": PDF_BYTES_NEW}, {"student": None},
            None, {"student": PDF_CUR})
        self.assertEqual(len(problems), 1)
        self.assertIn("content_digest", problems[0])


def _write_pdf(path, text, date="2026-11-20"):
    """手搓最小 PDF（poppler 容错解析）：用于真实 pdftotext 抽取验证。"""
    objs = [b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents 4 0 R"
            b"/Resources<</Font<</F1 5 0 R>>>>>>"]
    stream = b"BT /F1 14 Tf 20 120 Td (" + text.encode("ascii") + b") Tj ET"
    objs.append(b"<</Length %d>>stream\n" % len(stream) + stream + b"\nendstream")
    objs.append(b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>")
    out = bytearray(b"%PDF-1.4\n")
    for i, body in enumerate(objs, 1):
        out += b"%d 0 obj" % i + body + b"endobj\n"
    out += b"%%CreationDate: " + date.encode() + b"\n"
    out += b"trailer<</Root 1 0 R/Size %d>>\n%%%%EOF\n" % (len(objs) + 1)
    with open(path, "wb") as f:
        f.write(bytes(out))
    return path


class TestPdfContentDigest(unittest.TestCase):
    """pdf_content_digest：编译期日期变 → 内容身份不变；正文变 → 变。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pdfbind-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_creation_date_only_change_keeps_content_digest(self):
        """同一份正文、不同 /CreationDate：字节变、内容身份不变。"""
        a = _write_pdf(os.path.join(self.tmp, "a.pdf"), "Hello A", "2026-11-20")
        b = _write_pdf(os.path.join(self.tmp, "b.pdf"), "Hello A", "2026-11-21")
        self.assertNotEqual(evidence.sha256_file(a), evidence.sha256_file(b))
        self.assertEqual(evidence.pdf_content_digest(a),
                         evidence.pdf_content_digest(b))

    def test_text_change_changes_content_digest(self):
        a = _write_pdf(os.path.join(self.tmp, "a.pdf"), "Hello A")
        c = _write_pdf(os.path.join(self.tmp, "c.pdf"), "Hello B")
        self.assertNotEqual(evidence.pdf_content_digest(a),
                            evidence.pdf_content_digest(c))

    def test_digest_is_hex_sha256(self):
        a = _write_pdf(os.path.join(self.tmp, "a.pdf"), "Hello A")
        d = evidence.pdf_content_digest(a)
        self.assertTrue(re.fullmatch(r"[0-9a-f]{64}", d))

    def test_missing_file_returns_none(self):
        self.assertIsNone(
            evidence.pdf_content_digest(os.path.join(self.tmp, "nope.pdf")))

    def test_normalize_collapses_whitespace(self):
        self.assertEqual(evidence.normalize_pdf_text("甲  乙\n\n\n 丙  \r\n\r\n"),
                         "甲 乙\n\n\n 丙")


class TestVolatileTimeGate(unittest.TestCase):
    """XC-06：编译期时间宏告警（不阻断）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vtime-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        return path

    def test_today_warned_not_blocked(self):
        self._write("sec0.tex",
                    "\\section*{I 子空间}\n作者 · \\today\n\\begin{probchain}\n")
        problems, warnings, _files, _nums = cc.run(self.tmp)
        self.assertEqual(problems, [])
        hits = [w for w in warnings if "XC-06" in w]
        self.assertEqual(len(hits), 1)
        self.assertIn("sec0.tex:2", hits[0])
        self.assertIn("\\today", hits[0])

    def test_explicit_date_no_warning(self):
        self._write("sec0.tex",
                    "\\section*{I 子空间}\n作者 · 2026 年 11 月 21 日\n")
        _p, warnings, _f, _n = cc.run(self.tmp)
        self.assertEqual([w for w in warnings if "XC-06" in w], [])

    def test_comments_ignored(self):
        """注释里的 \\today 不算（注释不进产物）。"""
        self._write("sec0.tex",
                    "\\section*{I 子空间}\n% 日期由 \\today 渲染\n正文\n")
        _p, warnings, _f, _n = cc.run(self.tmp)
        self.assertEqual([w for w in warnings if "XC-06" in w], [])

    def test_code_mapping(self):
        self.assertEqual(cc._code_of("[XC-06] 某消息"), "XC_VOLATILE_TIME")


if __name__ == "__main__":
    unittest.main()
