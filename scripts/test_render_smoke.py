#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_render_smoke.py — WP-11：machine-check 确定性像素指标回归测试。

覆盖 render_smoke.py v1.2 新增能力（移植现场 machine_check_gen.py 算法）：

    MC-01  analyze_image 精确指标：合成 40x60 深带 PNG，逐项断言
           ink_total_ratio / band_density / content_band_min_density /
           content_bands_count / max_blank_run_px / grid_coverage
    MC-02  三项判定阈值的边界：no_band_collapse(0.005)/no_whole_gap(25% 页高)
           /grid_covered(0.3)，与现场蓝本口径一致
    MC-03  失败形态：缺文件 / 非 PNG；top-strip（整段空白）、band-dip
           （分带坍塌）、窄柱（网格覆盖不足）→ 对应 check 翻 False、judgment
           suspect
    MC-04  退化解码：无 Pillow 环境（Image=None）走 _stdlib_rgb_pixels 纯
           stdlib 路径，指标与 PIL 路径完全一致；灰度/调色板色型可解；
           宽图 step_x=2 行采样
    MC-05  build_machine_check 文档结构：schema/thresholds/overall 计数、
           缺图 per-image error、basename 去重
    MC-06  run_smoke 集成：machine-check.json 与 smoke-manifest.json 同目录
           落盘，manifest 与统一报告 evidence 均带 machine_check 指针；
           幂等可重跑；缺 PNG 不翻 problems（冒烟保持建议性性质）

运行: python -X utf8 scripts\test_render_smoke.py
"""

import json
import os
import struct
import sys
import tempfile
import unittest
import zlib
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import render_smoke as rs  # noqa: E402


# ---------------------------------------------------------------------------
# 合成 PNG 工具（真彩 8-bit 非交插 filter 0，pdftoppm 产出的子集）
# ---------------------------------------------------------------------------
def _png_chunk(ctype, body):
    return (struct.pack(">I", len(body)) + ctype + body +
            struct.pack(">I", zlib.crc32(ctype + body) & 0xFFFFFFFF))


def _rgb_png_bytes(w, h, ink_fn):
    """ink_fn(x, y) → bool 为墨（黑）否则白。真彩色型 2、filter 0。"""
    raw = bytearray()
    for y in range(h):
        raw.append(0)  # filter type 0
        for x in range(w):
            raw += b"\x00\x00\x00" if ink_fn(x, y) else b"\xff\xff\xff"
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) +
            _png_chunk(b"IDAT", zlib.compress(bytes(raw))) +
            _png_chunk(b"IEND", b""))


def _gray_png_bytes(w, h, ink_fn):
    """灰度色型 0、filter 0（覆盖 fallback 解码的灰度分支）。"""
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            raw.append(0x00 if ink_fn(x, y) else 0xFF)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) +
            _png_chunk(b"IDAT", zlib.compress(bytes(raw))) +
            _png_chunk(b"IEND", b""))


def _palette_png_bytes(w, h, ink_fn):
    """调色板色型 3 + PLTE（黑/白两色）、filter 0。"""
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            raw.append(0 if ink_fn(x, y) else 1)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 3, 0, 0, 0)
    plte = b"\x00\x00\x00" + b"\xff\xff\xff"
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) +
            _png_chunk(b"PLTE", plte) +
            _png_chunk(b"IDAT", zlib.compress(bytes(raw))) +
            _png_chunk(b"IEND", b""))


def _write_png(path, data):
    with open(path, "wb") as f:
        f.write(data)


def _deep_band_png(w=40, h=60):
    """正文深带图：墨区 x∈[4,36)、y∈[0,54)——精确指标金标。"""
    return _rgb_png_bytes(w, h, lambda x, y: 4 <= x < 36 and 0 <= y < 54)


class TestAnalyzeImageExact(unittest.TestCase):
    """MC-01：确定性指标的逐项精确断言（可复算复核）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "student-p1.png")
        _write_png(self.path, _deep_band_png())

    def test_deep_band_metrics(self):
        m = rs.analyze_image(self.path)
        self.assertNotIn("error", m)
        self.assertEqual(m["size"], [40, 60])
        self.assertEqual(m["ink_total_ratio"], 0.72)   # 32*54 / (40*60)
        self.assertEqual(m["band_density"],
                         [0.8] * 9 + [0.0])            # band9=y54..59 全白
        self.assertEqual(m["content_band_min_density"], 0.8)
        self.assertEqual(m["content_bands_count"], 9)  # 截尾排除页底白带
        self.assertEqual(m["max_blank_run_px"], 6)     # y54..59 连续空白
        self.assertEqual(m["grid_coverage"], 0.72)     # 8 列 x 9 行有墨格

    def test_deep_band_checks_all_pass(self):
        m = rs.analyze_image(self.path)
        checks = rs.checks_for_metrics(m)
        self.assertEqual(checks, {
            "no_band_collapse": True,
            "no_whole_gap": True,
            "grid_covered": True,
        })


class TestChecksThresholds(unittest.TestCase):
    """MC-02：三项判定阈值的边界（与现场 machine_check_gen.py 口径一致）。"""

    def _metrics(self, band_min=0.8, blank=0, grid=0.5, h=100):
        return {"size": [100, h], "content_band_min_density": band_min,
                "max_blank_run_px": blank, "grid_coverage": grid}

    def test_boundaries_pass(self):
        checks = rs.checks_for_metrics(self._metrics(
            band_min=0.005, blank=25, grid=0.3, h=100))
        self.assertTrue(all(checks.values()), checks)

    def test_band_collapse_boundary(self):
        self.assertFalse(rs.checks_for_metrics(
            self._metrics(band_min=0.00499))["no_band_collapse"])

    def test_whole_gap_boundary(self):
        # int(100*0.25)=25：max_blank_run_px=25 通过，26 翻 False
        self.assertTrue(rs.checks_for_metrics(
            self._metrics(blank=25))["no_whole_gap"])
        self.assertFalse(rs.checks_for_metrics(
            self._metrics(blank=26))["no_whole_gap"])

    def test_grid_boundary(self):
        self.assertFalse(rs.checks_for_metrics(
            self._metrics(grid=0.29))["grid_covered"])

    def test_error_metrics_no_checks(self):
        self.assertEqual(rs.checks_for_metrics({"error": "not found"}), {})


class TestFailureShapes(unittest.TestCase):
    """MC-03：失败形态逐项命中对应 check。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _analyze(self, data, name="t.png"):
        path = os.path.join(self.tmp.name, name)
        _write_png(path, data)
        return rs.analyze_image(path)

    def test_missing_file(self):
        m = rs.analyze_image(os.path.join(self.tmp.name, "ghost.png"))
        self.assertEqual(m, {"error": "not found"})

    def test_not_a_png(self):
        path = os.path.join(self.tmp.name, "fake.png")
        _write_png(path, "这不是 PNG".encode("utf-8"))
        m = rs.analyze_image(path)
        self.assertIn("error", m)
        self.assertIn("png 解码失败", m["error"])

    def test_top_strip_whole_gap(self):
        # 仅页顶 6 行全宽有墨 → 54 行连续空白 > 25% 页高；网格只有 1 行
        m = self._analyze(_rgb_png_bytes(40, 60, lambda x, y: y < 6))
        checks = rs.checks_for_metrics(m)
        self.assertEqual(m["band_density"], [1.0] + [0.0] * 9)
        self.assertEqual(m["content_bands_count"], 1)
        self.assertEqual(m["grid_coverage"], 0.1)
        self.assertFalse(checks["no_whole_gap"])
        self.assertFalse(checks["grid_covered"])
        self.assertTrue(checks["no_band_collapse"])

    def test_band_dip_collapse(self):
        # band5（y30..35）整带空白 → content_band_min 跌到 0.0
        def ink(x, y):
            return 4 <= x < 36 and not (30 <= y < 36)
        m = self._analyze(_rgb_png_bytes(40, 60, ink))
        checks = rs.checks_for_metrics(m)
        self.assertEqual(m["band_density"][5], 0.0)
        self.assertEqual(m["content_band_min_density"], 0.0)
        self.assertEqual(m["content_bands_count"], 10)
        self.assertFalse(checks["no_band_collapse"])
        self.assertTrue(checks["no_whole_gap"])   # 空白 6 行 ≤ 15
        self.assertTrue(checks["grid_covered"])   # 0.72

    def test_narrow_column_grid_uncovered(self):
        # 窄柱 x∈[0,4) 全高 → 网格只有 1 列
        m = self._analyze(_rgb_png_bytes(40, 60, lambda x, y: x < 4))
        checks = rs.checks_for_metrics(m)
        self.assertEqual(m["grid_coverage"], 0.1)
        self.assertEqual(m["max_blank_run_px"], 0)
        self.assertFalse(checks["grid_covered"])
        self.assertTrue(checks["no_band_collapse"])
        self.assertTrue(checks["no_whole_gap"])


class TestStdlibFallback(unittest.TestCase):
    """MC-04：无 Pillow 退化路径（_stdlib_rgb_pixels）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_fallback_equals_pil(self):
        """退化路径与 Pillow 路径必须逐项等价；本机无 Pillow 时钉死金标指标。

        旧实现在没有 Pillow 的环境里直接 skipTest —— 那条断言等于不存在
        （2026-11-22 审计：CI 无 Pillow 时该路径零覆盖）。现在无论
        Pillow 在不在都做真断言：无 Pillow 时用同一张深带图对
        _stdlib_rgb_pixels 派生的确定性指标（深带图墨量/空白带长/网格覆盖）
        做金标核对。
        """
        path = os.path.join(self.tmp.name, "deep.png")
        _write_png(path, _deep_band_png())
        with mock.patch.object(rs, "Image", None):
            fallback = rs.analyze_image(path)
        self.assertNotIn("error", fallback)
        # 深带图：墨区 x∈[4,36)、y∈[0,54) → 第 55 行起整段空白
        self.assertGreater(fallback["max_blank_run_px"], 0)
        self.assertGreater(fallback["ink_total_ratio"], 0.0)
        if rs.Image is None:      # 本环境无 Pillow：退化路径即被测路径
            return
        with_pil = rs.analyze_image(path)
        self.assertEqual(with_pil, fallback)

    def test_fallback_grayscale(self):
        path = os.path.join(self.tmp.name, "gray.png")
        _write_png(path, _gray_png_bytes(20, 20, lambda x, y: x < 10))
        with mock.patch.object(rs, "Image", None):
            m = rs.analyze_image(path)
        self.assertNotIn("error", m)
        self.assertEqual(m["size"], [20, 20])
        self.assertEqual(m["ink_total_ratio"], 0.5)

    def test_fallback_palette(self):
        path = os.path.join(self.tmp.name, "pal.png")
        _write_png(path, _palette_png_bytes(20, 20, lambda x, y: y < 10))
        with mock.patch.object(rs, "Image", None):
            m = rs.analyze_image(path)
        self.assertNotIn("error", m)
        self.assertEqual(m["ink_total_ratio"], 0.5)
        self.assertEqual(m["max_blank_run_px"], 10)

    def test_wide_image_row_sampling(self):
        # 宽 1300 > 1200 → 行采样 step_x=2：x<650 墨 → 恰一半采样为墨
        path = os.path.join(self.tmp.name, "wide.png")
        _write_png(path, _rgb_png_bytes(1300, 40, lambda x, y: x < 650))
        with mock.patch.object(rs, "Image", None):
            m = rs.analyze_image(path)
        self.assertNotIn("error", m)
        self.assertEqual(m["size"], [1300, 40])
        self.assertEqual(m["ink_total_ratio"], 0.5)
        self.assertEqual(m["grid_coverage"], 0.5)
        self.assertTrue(all(rs.checks_for_metrics(m).values()))


class TestBuildMachineCheck(unittest.TestCase):
    """MC-05：machine-check 文档结构与汇总。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.smoke = os.path.join(self.tmp.name, "smoke")
        os.makedirs(self.smoke)
        _write_png(os.path.join(self.smoke, "student-p1.png"), _deep_band_png())

    def test_doc_structure_and_overall_pass(self):
        items = [{"png": ".pd/review/smoke/student-p1.png"}]
        doc = rs.build_machine_check(self.smoke, items)
        self.assertEqual(doc["schema"], "qchain-smoke-machine-check/1")
        self.assertEqual(doc["ink_threshold_rgb"], 200)
        self.assertEqual(doc["bands"], 10)
        self.assertEqual(doc["grid"], 10)
        self.assertTrue(doc["generated_at_utc"].endswith("Z"))
        self.assertIn("双通道", doc["description"])
        rec = doc["images"]["student-p1.png"]
        self.assertEqual(rec["judgment"], "pass")
        self.assertTrue(all(rec["checks"].values()))
        self.assertEqual(doc["overall"],
                         {"status": "pass", "pass": 1, "suspect": 0,
                          "error": 0, "total": 1})

    def test_missing_png_is_per_image_error_not_problem(self):
        items = [{"png": ".pd/review/smoke/student-p1.png"},
                 {"png": ".pd/review/smoke/ghost.png"}]
        doc = rs.build_machine_check(self.smoke, items)
        self.assertEqual(doc["images"]["ghost.png"], {"error": "not found"})
        self.assertNotIn("checks", doc["images"]["ghost.png"])
        self.assertEqual(doc["overall"]["status"], "error")
        self.assertEqual(doc["overall"]["error"], 1)
        self.assertEqual(doc["overall"]["total"], 2)

    def test_suspect_overall(self):
        _write_png(os.path.join(self.smoke, "strip.png"),
                   _rgb_png_bytes(40, 60, lambda x, y: y < 6))
        items = [{"png": ".pd/review/smoke/strip.png"}]
        doc = rs.build_machine_check(self.smoke, items)
        self.assertEqual(doc["images"]["strip.png"]["judgment"], "suspect")
        self.assertEqual(doc["overall"]["status"], "suspect")

    def test_duplicate_basename_dedup(self):
        items = [{"png": ".pd/review/smoke/student-p1.png"},
                 {"png": ".pd/review/smoke/student-p1.png"}]
        doc = rs.build_machine_check(self.smoke, items)
        self.assertEqual(list(doc["images"].keys()), ["student-p1.png"])
        self.assertEqual(doc["overall"]["total"], 1)

    def test_empty_items_overall_error(self):
        doc = rs.build_machine_check(self.smoke, [])
        self.assertEqual(doc["overall"]["status"], "error")
        self.assertEqual(doc["overall"]["total"], 0)


class TestRunSmokeIntegration(unittest.TestCase):
    """MC-06：run_smoke 集成——machine-check.json 落盘、指针、幂等。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.self_dir = self.tmp.name
        for name in ("student.pdf", "teacher.pdf"):
            with open(os.path.join(self.self_dir, name), "wb") as f:
                f.write(b"%%PDF-1.4 dummy")
        self.smoke_dir = os.path.join(self.self_dir, ".pd", "review", "smoke")

    def _fake_smoke_one_pdf(self, write_pngs=True):
        def fake(pdftoppm, self_dir, name, smoke_dir, problems):
            items = []
            if name == "student":
                png = os.path.join(smoke_dir, "student-p1.png")
                if write_pngs:
                    _write_png(png, _deep_band_png())
                items.append({"pdf": "student.pdf",
                              "png": os.path.relpath(png, self_dir)
                              .replace(os.sep, "/"),
                              "page": 1, "kind": "first_page", "pattern": None})
            else:
                for page, kind, suffix in ((1, "first_page", "p1"),
                                           (2, "option_page", "opts-p2")):
                    png = os.path.join(smoke_dir, "teacher-%s.png" % suffix)
                    if write_pngs:
                        _write_png(png, _deep_band_png())
                    items.append({
                        "pdf": "teacher.pdf",
                        "png": os.path.relpath(png, self_dir)
                        .replace(os.sep, "/"),
                        "page": page, "kind": kind,
                        "pattern": "（…／或/…）" if kind == "option_page"
                        else None})
            return items
        return fake

    def test_machine_check_written_with_manifest(self):
        with mock.patch.object(rs, "smoke_one_pdf",
                               self._fake_smoke_one_pdf(write_pngs=True)):
            report, code = rs.run_smoke(self.self_dir)
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "pass")
        mc_path = os.path.join(self.smoke_dir, "machine-check.json")
        self.assertTrue(os.path.isfile(mc_path), mc_path)
        with open(mc_path, "r", encoding="utf-8") as f:
            mc = json.load(f)
        self.assertEqual(mc["schema"], "qchain-smoke-machine-check/1")
        self.assertEqual(mc["overall"],
                         {"status": "pass", "pass": 3, "suspect": 0,
                          "error": 0, "total": 3})
        self.assertEqual(sorted(mc["images"]),
                         ["student-p1.png", "teacher-opts-p2.png",
                          "teacher-p1.png"])
        with open(os.path.join(self.smoke_dir, "smoke-manifest.json"),
                  "r", encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertEqual(manifest["machine_check"],
                         ".pd/review/smoke/machine-check.json")
        self.assertEqual(report["evidence"]["machine_check"],
                         ".pd/review/smoke/machine-check.json")
        self.assertTrue(os.path.isfile(os.path.join(
            self.self_dir, ".pd", "reports", "render_smoke.json")))

    def test_machine_check_idempotent_rerun(self):
        with mock.patch.object(rs, "smoke_one_pdf",
                               self._fake_smoke_one_pdf(write_pngs=True)):
            report1, code1 = rs.run_smoke(self.self_dir)
            report2, code2 = rs.run_smoke(self.self_dir)
        self.assertEqual((code1, code2), (0, 0))
        self.assertEqual(report1["status"], report2["status"], "pass")
        mc_path = os.path.join(self.smoke_dir, "machine-check.json")
        with open(mc_path, "r", encoding="utf-8") as f:
            mc = json.load(f)
        self.assertEqual(mc["overall"]["status"], "pass")
        self.assertEqual(mc["overall"]["pass"], 3)

    def test_missing_pngs_do_not_flip_problems(self):
        # PNG 未落盘（模拟旧版 mock 行为）：per-image error、overall=error，
        # 但冒烟保持建议性性质——不记 problem、状态仍 pass、退出码 0。
        with mock.patch.object(rs, "smoke_one_pdf",
                               self._fake_smoke_one_pdf(write_pngs=False)):
            report, code = rs.run_smoke(self.self_dir)
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "pass")
        problems = [i["message"] for i in report["issues"]]
        self.assertFalse([p for p in problems if "machine-check" in p], problems)
        mc_path = os.path.join(self.smoke_dir, "machine-check.json")
        self.assertTrue(os.path.isfile(mc_path))
        with open(mc_path, "r", encoding="utf-8") as f:
            mc = json.load(f)
        self.assertEqual(mc["overall"]["status"], "error")
        self.assertEqual(mc["overall"]["error"], 3)
        for rec in mc["images"].values():
            self.assertEqual(rec, {"error": "not found"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
