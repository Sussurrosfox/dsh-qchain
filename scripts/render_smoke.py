#!/usr/bin/env python3
# -*- coding: utf-8 -*-
TOOL_VERSION = "1.2"
r"""render_smoke.py — 双模视觉冒烟：把最易出渲染事故的页面渲染成 PNG 供真人复核

背景（§19 事故复盘）：结构门禁全绿 ≠ 排版正确。曾出现 PDF 选项整段空白、
HTML 乱码而 17 项门禁全绿的事故。本脚本在构建后运行，把 student.pdf /
teacher.pdf 的"第 1 页 + 第一个含选项组（（ … ／ … ）模式）的页"用
pdftoppm 渲染成 PNG，落入审读包目录的 smoke/ 子目录，并打印真人复核清单。

定位约定：
  - 输入  <self>/student.pdf、<self>/teacher.pdf，由 --pdfs 选择
            （逗号分隔，缺省 "student,teacher"）。只有被选中且实际存在
            的 PDF 参与冒烟；**缺 PDF 不再记 problem**——是否可交付由
            调用方决定（deliver.py 的硬门槛自行核对产物存在性与 PNG 数）。
  - 选项页  PyMuPDF(fitz) 逐页文本搜索：第一页含选项组模式（全角左括号
            "（" + 全角 "／" 或半角 "/" 分隔符）的页视为填空选项页
            （找不到则只渲染第 1 页并记 problem）
  - 渲染  pdftoppm -r 150 -png -f N -l N（MiKTeX 自带；找不到 → problem）
  - 输出  <self>/.pd/review/smoke/（沿用 make_review_pack.py 的 .pd/review
          审读包目录约定）：student-p1.png、student-opts-p3.png 等，
          smoke-manifest.json（PNG 清单 / 页码 / 命中模式），以及
          machine-check.json（确定性像素指标，v1.2 起自动生成）
  - 报告  统一证据格式（schema_version 2）经 evidence.write_report 落盘，
          默认 <self>/.pd/reports/render_smoke.json（--json 可改）

性质：建议性（advisory）。渲染成功即 exit 0，即使发现可疑也不替人判断；
真人过目清单见终端输出。硬门槛判定在 deliver.py（复盘 §4.4.1：与门禁
全绿并列，缺一不交付）。

用法:
  python render_smoke.py --self-dir <self> [--format {text,json}] [--json PATH]
                         [--pdfs student,teacher]
退出码: 0=冒烟完成（已生成 PNG 与清单）, 1=存在 problem（缺依赖/渲染失败/
         未选择任何已知 PDF）。
"""
import argparse
import glob
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import zlib

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS)
import evidence  # noqa: E402
import png_probe  # noqa: E402  # 复用其 filter 还原器做无 Pillow 的退化解码

try:
    from PIL import Image  # noqa: E402  # Pillow 可用则像素访问走 PIL
except ImportError:  # 退化路径见 _stdlib_rgb_pixels（纯 stdlib 解码）
    Image = None

TOOL_NAME = "render_smoke.py"
LOG = "[render_smoke]"

#: 选项组模式：全角括号对内出现斜杠分隔（exam-zh 风格填空选项"（A／B／C）"）。
#: 实测 XeLaTeX 抽取文本中分隔符常为半角 "/"（如 "（H−1K/KH/HK）"），
#: 故全角 "／" 与半角 "/" 均视为命中；要求斜杠落在全角括号对内，
#: 避免数学文本中孤立的 "（" 或 "G/N" 造成整卷误命中。
OPTION_GROUP_RE = re.compile(r"（[^）]*[/／][^）]*）")
OPTION_PATTERN_LABEL = "（…／或/…）"

#: 审读包目录约定（与 make_review_pack.py 的 .pd/review 一致）
REVIEW_DIR_REL = os.path.join(".pd", "review")
SMOKE_DIR_REL = os.path.join(REVIEW_DIR_REL, "smoke")
DEFAULT_REPORT_REL = os.path.join(".pd", "reports", "render_smoke.json")

#: 已知 PDF 基名白名单与 --pdfs 缺省值（双模交付的固定文件名）
PDF_NAMES = ("student", "teacher")
DEFAULT_PDFS = "student,teacher"

# ---------------------------------------------------------------------------
# machine-check（v1.2，WP-11）：确定性像素指标（无模型参与，可复算复核）。
# 算法与判定阈值移植自现场 D:\teaching\...\self\.pd\review\machine_check_gen.py
#（只读蓝本），保持口径一致：INK_THRESHOLD=200（RGB 任一通道 <200 为墨）、
# BANDS=10 纵向分带、GRID=10 网格覆盖（宽>1200 时行采样 step_x=2）。
# ---------------------------------------------------------------------------
MACHINE_CHECK_SCHEMA = "qchain-smoke-machine-check/1"
MACHINE_CHECK_NAME = "machine-check.json"
INK_THRESHOLD = 200          # RGB 任一通道 < 200 视为墨（蓝本口径）
BANDS = 10                   # 纵向分带数
GRID = 10                    # 网格覆盖划分数（10x10 = 100 格）
BAND_DENSITY_FLOOR = 0.01    # content band 截尾阈值（排除页底 margin）
CHECK_BAND_MIN = 0.005        # no_band_collapse：content_band_min_density >=
CHECK_WHOLE_GAP_RATIO = 0.25  # no_whole_gap：max_blank_run_px <= 页高 25%
CHECK_GRID_COVERED = 0.3     # grid_covered：grid_coverage >=

try:
    import fitz  # PyMuPDF
except ImportError:  # pragma: no cover - 环境应具备，防御性降级
    fitz = None


def log(msg):
    print("%s %s" % (LOG, msg))


# ---------------------------------------------------------------------------
# 纯函数：页文本搜索（可单测，不依赖真实 PDF）
# ---------------------------------------------------------------------------
def page_has_option_group(text):
    """单页文本是否含选项组模式（全角括号对内出现全/半角斜杠）。"""
    if not text:
        return False
    return OPTION_GROUP_RE.search(text) is not None


def find_option_page(page_texts):
    """返回第一个含选项组模式的页码（1 基）；未命中返回 None。纯函数。"""
    for i, text in enumerate(page_texts, 1):
        if page_has_option_group(text):
            return i
    return None


def parse_pdfs_arg(value):
    """解析 --pdfs 逗号分隔参数 → 去重有序的已知 PDF 基名列表。纯函数。

    value 为 None 时取缺省 "student,teacher"；未知基名（拼写错误）被
    忽略——调用方误输入不构成"缺 PDF"，只缩小冒烟范围。
    """
    if value is None:
        value = DEFAULT_PDFS
    names = []
    for raw in str(value).split(","):
        n = raw.strip()
        if not n or n not in PDF_NAMES:
            continue
        if n not in names:
            names.append(n)
    return names


def extract_page_texts(pdf_path):
    """用 PyMuPDF 抽取逐页文本；fitz 不可用或文件打不开时抛 RuntimeError。"""
    if fitz is None:
        raise RuntimeError(
            "PyMuPDF(fitz) 导入失败：请安装 pymupdf（pip install pymupdf）后重试")
    try:
        doc = fitz.open(pdf_path)
    except Exception as e:
        raise RuntimeError("fitz 无法打开 %s: %s" % (pdf_path, e))
    try:
        return [page.get_text() for page in doc]
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# 渲染（pdftoppm 子进程）
# ---------------------------------------------------------------------------
def render_page(pdftoppm, pdf_path, page, out_prefix):
    """渲染单页为 PNG。返回 (最终 PNG 路径 或 None, 错误信息)。"""
    cmd = [pdftoppm, "-r", "150", "-png",
           "-f", str(page), "-l", str(page), pdf_path, out_prefix]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
    except OSError as e:
        return None, "pdftoppm 启动失败: %s" % e
    if r.returncode != 0:
        return None, "pdftoppm 退出码 %d: %s" % (
            r.returncode, (r.stderr or r.stdout or "").strip()[:200])
    # pdftoppm 输出命名为 <prefix>-<页码>.png（位数随总页数补齐）
    produced = sorted(glob.glob(out_prefix + "-*.png"))
    final = out_prefix + ".png"
    if not produced:
        if os.path.isfile(final):
            produced = [final]
        else:
            return None, "pdftoppm 未产生输出文件（前缀 %s）" % out_prefix
    if produced[0] != final:
        os.replace(produced[0], final)
    return final, ""


def smoke_one_pdf(pdftoppm, self_dir, name, smoke_dir, problems):
    """对 student/teacher 单份 PDF 执行冒烟。返回 manifest items 列表。"""
    pdf_path = os.path.join(self_dir, name + ".pdf")
    items = []
    try:
        texts = extract_page_texts(pdf_path)
    except RuntimeError as e:
        problems.append(str(e))
        return items
    if not texts:
        problems.append("%s.pdf 无任何页面" % name)
        return items

    opts_page = find_option_page(texts)
    if opts_page is None:
        problems.append("%s.pdf 未找到选项组模式页（%s+%s），只渲染第 1 页"
                        % (name, "／", "/"))

    targets = [("p1", 1, None)]
    if opts_page is not None and opts_page != 1:
        targets.append(("opts-p%d" % opts_page, opts_page,
                        OPTION_PATTERN_LABEL))
    elif opts_page == 1:
        targets[0] = ("p1", 1, OPTION_PATTERN_LABEL)

    for kind, page, pattern in targets:
        prefix = os.path.join(smoke_dir, "%s-%s" % (name, kind))
        png, err = render_page(pdftoppm, pdf_path, page, prefix)
        if png is None:
            problems.append("%s.pdf 第 %d 页渲染失败: %s" % (name, page, err))
            continue
        items.append({
            "pdf": name + ".pdf",
            "png": os.path.relpath(png, self_dir).replace(os.sep, "/"),
            "page": page,
            "kind": "first_page" if kind == "p1" else "option_page",
            "pattern": pattern,
        })
    return items


# ---------------------------------------------------------------------------
# machine-check：确定性像素指标（v1.2，WP-11）
# ---------------------------------------------------------------------------
def _stdlib_rgb_pixels(path):
    r"""无 Pillow 环境的退化 PNG 解码 → (w, h, pixel_fn)，pixel_fn(x,y)→RGB。

    复用 png_probe 的 filter 还原件（_paeth/_unfilter/_channels），只补
    chunk 遍历与 PLTE 调色板。支持 8 位深、非隔行、色型 0/2/3/4/6——
    pdftoppm 产出固定为 8-bit RGB（色型 2），测试合成的最小 PNG 亦在此
    集合内，足够覆盖冒烟图来源。
    """
    with open(path, "rb") as f:
        data = f.read()
    if not data.startswith(png_probe.PNG_SIGNATURE):
        raise png_probe.PngProbeError("不是 PNG 文件（签名不匹配）")
    pos = len(png_probe.PNG_SIGNATURE)
    ihdr = None
    palette = None
    idat = bytearray()
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        pos += 8
        body = data[pos:pos + length]
        if len(body) != length:
            raise png_probe.PngProbeError(
                "PNG 数据被截断（chunk %r）" % ctype.decode("latin-1"))
        pos += length + 4  # 跳过 CRC
        if ctype == b"IHDR":
            ihdr = body
        elif ctype == b"PLTE":
            palette = [tuple(body[i:i + 3]) for i in range(0, len(body), 3)]
        elif ctype == b"IDAT":
            idat.extend(body)
        elif ctype == b"IEND":
            break
    if ihdr is None or len(ihdr) < 13:
        raise png_probe.PngProbeError("PNG 缺少 IHDR 或 IHDR 长度非法")
    if not idat:
        raise png_probe.PngProbeError("PNG 缺少 IDAT")
    w, h, bit_depth, color_type, comp, filt, interlace = struct.unpack(
        ">IIBBBBB", ihdr[:13])
    if w <= 0 or h <= 0:
        raise png_probe.PngProbeError("PNG 尺寸非法: %dx%d" % (w, h))
    if interlace != 0:
        raise png_probe.PngProbeError(
            "不支持隔行扫描 PNG（pdftoppm 不产出此类文件）")
    if comp != 0 or filt != 0:
        raise png_probe.PngProbeError("不支持的 PNG 压缩/过滤方法")
    nch = png_probe._channels(color_type)
    if nch is None:
        raise png_probe.PngProbeError("不支持的 PNG 颜色类型 %d" % color_type)
    if bit_depth != 8:
        raise png_probe.PngProbeError("仅支持 8 位深 PNG（当前 %d）" % bit_depth)
    if color_type == 3 and not palette:
        raise png_probe.PngProbeError("调色板 PNG 缺少 PLTE")
    raw = zlib.decompress(bytes(idat))
    rows = png_probe._unfilter(raw, w, h, nch, w * nch)
    if color_type in (0, 4):
        def pixel(x, y, _rows=rows, _nch=nch):
            v = _rows[y][x * _nch]
            return (v, v, v)
    elif color_type in (2, 6):
        def pixel(x, y, _rows=rows, _nch=nch):
            row = _rows[y]
            b = x * _nch
            return (row[b], row[b + 1], row[b + 2])
    else:  # color_type == 3：调色板索引
        def pixel(x, y, _rows=rows, _palette=palette):
            return _palette[_rows[y][x]]
    return w, h, pixel


def _load_pixels(path):
    """返回 (w, h, pixel_fn)；pixel_fn(x, y) → (r, g, b)。

    Pillow 可用走 PIL；否则退化纯 stdlib 解码（_stdlib_rgb_pixels）。
    依赖缺失不构成不产出 machine-check 的理由。
    """
    if Image is not None:
        img = Image.open(path).convert("RGB")
        w, h = img.size
        px = img.load()
        return w, h, lambda x, y: px[x, y]
    return _stdlib_rgb_pixels(path)


def analyze_image(path):
    r"""单张 PNG 的确定性像素指标（移植现场 machine_check_gen.py 算法）。

    返回 metrics dict；文件缺失 → {"error": "not found"}；解码失败 →
    {"error": ...}。绝不抛出：单图指标失败只降级为 per-image error，
    不反转冒烟的建议性性质（硬门槛在 deliver.py，最终裁定在真人复核）。

    指标口径（与现场蓝本一致，可复算复核）：
      - is_ink：RGB 任一通道 < INK_THRESHOLD(200)
      - 行采样 step_x=2（仅宽 > 1200 时）
      - band_density：BANDS=10 纵向分带墨量密度（round 5 位）
      - content_band_min_density：只统计 0..最后一条密度 >= 0.01 的带
        （排除页底 margin）；无内容带时为 0.0
      - max_blank_run_px：最长连续「墨量 < 正文宽 0.5%」的行数
        （正文宽 = 左右裁白边后的列墨范围）
      - grid_coverage：GRID x GRID 网格有墨格占比（round 4 位）
    """
    if not os.path.isfile(path):
        return {"error": "not found"}
    try:
        w, h, pixel = _load_pixels(path)
    except Exception as e:  # PngProbeError / OSError / zlib / struct / PIL
        return {"error": "png 解码失败: %s" % e}
    step_x = 2 if w > 1200 else 1
    xs = range(0, w, step_x)
    n_xs = len(xs)
    rows_ink = []
    grid_ink = set()
    band_ink = [0] * BANDS
    band_samples = [0] * BANDS
    ink_total = 0
    sample_total = 0
    for y in range(h):
        row_ink = 0
        gy = min(GRID - 1, y * GRID // h)
        band = min(BANDS - 1, y * BANDS // h)
        for x in xs:
            r, g, b = pixel(x, y)
            if r < INK_THRESHOLD or g < INK_THRESHOLD or b < INK_THRESHOLD:
                row_ink += 1
                grid_ink.add((min(GRID - 1, x * GRID // w), gy))
        rows_ink.append(row_ink)
        band_ink[band] += row_ink
        band_samples[band] += n_xs
        ink_total += row_ink
        sample_total += n_xs
    # 列墨量（全宽、行采样 2）→ 左右裁白边 → 正文宽 → 空白行阈值
    col_ink = [0] * w
    for y in range(0, h, 2):
        for x in range(w):
            r, g, b = pixel(x, y)
            if r < INK_THRESHOLD or g < INK_THRESHOLD or b < INK_THRESHOLD:
                col_ink[x] += 1
    left = right = -1
    for x in range(w):
        if col_ink[x] > 0:
            if left < 0:
                left = x
            right = x
    body_w = max(1, right - left + 1)
    # rows_ink 按 step_x 采样累计，阈值必须按**采样后**列数取 1%：
    # 原式 body_w*0.005 在 step_x=2 时等价 1%，step_x=1（窄页）时只有 0.5%，
    # 同一条"空白带"判据在两种页宽下口径不一致（2026-11-22 审计）。
    sampled_w = max(1, len(range(0, w, step_x)))
    blank_floor = max(1, int(sampled_w * 0.01))
    max_blank_run = 0
    run = 0
    for v in rows_ink:
        if v < blank_floor:
            run += 1
            if run > max_blank_run:
                max_blank_run = run
        else:
            run = 0
    band_density = []
    for i in range(BANDS):
        band_density.append(round(band_ink[i] / band_samples[i], 5)
                             if band_samples[i] else 0.0)
    grid_cov = round(len(grid_ink) / (GRID * GRID), 4)
    last = None
    for i, d in enumerate(band_density):
        if d >= BAND_DENSITY_FLOOR:
            last = i
    if last is None:
        interior_min = 0.0
        content_count = 0
    else:
        content_bands = band_density[:last + 1]
        interior_min = min(content_bands)
        content_count = len(content_bands)
    return {
        "size": [w, h],
        "ink_total_ratio": (round(ink_total / sample_total, 5)
                            if sample_total else 0.0),
        "band_density": band_density,
        "content_band_min_density": round(interior_min, 5),
        "content_bands_count": content_count,
        "max_blank_run_px": int(max_blank_run),
        "grid_coverage": grid_cov,
    }


def checks_for_metrics(metrics):
    r"""三项机械判定（阈值与现场 machine_check_gen.py 一致）。纯函数。

    no_band_collapse：content_band_min_density >= 0.005
    no_whole_gap    ：max_blank_run_px <= 页高 25%
    grid_covered    ：grid_coverage >= 0.3
    """
    if "error" in metrics:
        return {}
    h = (metrics.get("size") or [0, 0])[1]
    return {
        "no_band_collapse": bool(
            metrics.get("content_band_min_density", 0.0) >= CHECK_BAND_MIN),
        "no_whole_gap": bool(
            metrics.get("max_blank_run_px", 0) <= int(h * CHECK_WHOLE_GAP_RATIO)),
        "grid_covered": bool(
            metrics.get("grid_coverage", 0.0) >= CHECK_GRID_COVERED),
    }


def build_machine_check(smoke_dir, items):
    r"""按 smoke-manifest items 逐图计算指标 → machine-check 文档 dict。

    结构（schema qchain-smoke-machine-check/1，对齐现场版本）：per-image
    metrics + checks + judgment，overall 汇总 pass/suspect/error 计数与
    status。幂等：重跑覆盖重算，指标确定性可复核。
    """
    images = {}
    for it in items:
        name = os.path.basename(str(it.get("png") or ""))
        if not name or name in images:
            continue
        rec = dict(analyze_image(os.path.join(smoke_dir, name)))
        if "error" not in rec:
            checks = checks_for_metrics(rec)
            rec["checks"] = checks
            rec["judgment"] = "pass" if all(checks.values()) else "suspect"
        images[name] = rec
    pass_n = sum(1 for r in images.values() if r.get("judgment") == "pass")
    suspect_n = sum(1 for r in images.values() if r.get("judgment") == "suspect")
    error_n = sum(1 for r in images.values() if "error" in r)
    if error_n or not images:
        status = "error"
    elif suspect_n:
        status = "suspect"
    else:
        status = "pass"
    return {
        "schema": MACHINE_CHECK_SCHEMA,
        "description": (
            "确定性像素分析（无模型参与，可复算复核）：每张冒烟 PNG 的"
            "分带墨量密度 / 最长空白行 / 网格覆盖。判定阈值：no_band_collapse"
            "（content_band_min_density>=%.3f）、no_whole_gap"
            "（max_blank_run_px<=%d%%页高）、grid_covered（grid_coverage>=%.1f）。"
            "与 human-review.json（真人目视判定）构成双通道证据：机器指标供"
            "复核参考，无图像输入的验收员据此替代目视。"
            % (CHECK_BAND_MIN, int(CHECK_WHOLE_GAP_RATIO * 100),
               CHECK_GRID_COVERED)),
        "ink_threshold_rgb": INK_THRESHOLD,
        "bands": BANDS,
        "grid": GRID,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "images": images,
        "overall": {
            "status": status,
            "pass": pass_n,
            "suspect": suspect_n,
            "error": error_n,
            "total": len(images),
        },
    }


def print_checklist(items, smoke_dir):
    """打印真人复核清单（终端文本）。"""
    print("=" * 64)
    log("===== 真人复核清单（视觉冒烟，建议性） =====")
    log("请人工过目以下截图（目录: %s）:" % smoke_dir)
    for it in items:
        log("  - %s  (%s 第 %d 页, %s)"
            % (it["png"], it["pdf"], it["page"],
               "选项页" if it["kind"] == "option_page" else "首页"))
    log("复核要点:")
    log("  ① 选项组是否全部有字（无整段空白的选项括号）")
    log("  ② 有无乱码/双重转义（如 \\\\fillin、\\\\textbackslash 字面泄漏）")
    log("  ③ 图片是否在位（无缺失图占位/排版坍塌）")
    log("说明：冒烟为建议性检查——渲染成功即 PASS，可疑与否由真人判断。")
    if os.path.isfile(os.path.join(smoke_dir, MACHINE_CHECK_NAME)):
        log("machine-check.json 已生成于同目录（确定性像素指标，供复核参考）。")
    log("复核完成后请把逐张判定写入同目录 human-review.json"
        "（schema qchain-smoke-human-review/1）——流水线 t4 人工复核断点"
        "据此放行，验收模型无图像输入时以该双通道证据替代目视。")
    print("=" * 64)


def run_smoke(self_dir, pdfs=None, report_path=None):
    r"""执行一次双模视觉冒烟。返回 (report dict, exit_code)。可复用入口。

    self_dir     题链 self 工作区目录（不存在 → problem，退出码 1）。
    pdfs         --pdfs 取值：逗号分隔字符串或基名序列；None = 缺省
                  "student,teacher"。只有被选中且实际存在的 PDF 才参与
                  冒烟；缺 PDF 不记 problem（由调用方决定如何处理）。
    report_path  统一证据报告写入路径（None = <self_dir>/.pd/reports/
                  render_smoke.json）。
    """
    self_dir = os.path.abspath(self_dir)
    requested = parse_pdfs_arg(pdfs)
    problems = []
    if not requested:
        problems.append("未选择任何已知 PDF（--pdfs 仅支持 %s）"
                        % "/".join(PDF_NAMES))
    if not os.path.isdir(self_dir):
        problems.append("self 工作区不存在: %s" % self_dir)

    # 1. 依赖定位（缺依赖仍是 problem：无法渲染却报告 pass 会误导调用方）
    if fitz is None:
        problems.append("PyMuPDF(fitz) 导入失败：请安装 pymupdf "
                        "（pip install pymupdf）后重试")
    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        problems.append("未找到 pdftoppm（MiKTeX 应自带 poppler 工具）；"
                        "无法进行 PNG 渲染")

    # 2. 输入定位：被选中且存在的 PDF 才参与冒烟（缺 PDF 不记 problem）
    pdfs_present = {}
    for name in requested:
        path = os.path.join(self_dir, name + ".pdf")
        if os.path.isfile(path):
            pdfs_present[name] = path

    smoke_dir = os.path.join(self_dir, SMOKE_DIR_REL)
    items = []
    if os.path.isdir(self_dir) and pdfs_present and not problems:
        os.makedirs(smoke_dir, exist_ok=True)
        log("冒烟开始: self=%s, pdftoppm=%s, pdfs=%s"
            % (self_dir, pdftoppm, ",".join(pdfs_present)))
        for name in pdfs_present:
            items.extend(smoke_one_pdf(pdftoppm, self_dir, name,
                                       smoke_dir, problems))

    # 3. smoke-manifest.json + machine-check.json（渲染成功才写；目录约定
    #    沿用 make_review_pack。machine-check 为确定性像素指标，v1.2 起生成）
    manifest_path = None
    machine_check_rel = None
    if items:
        mc_doc = build_machine_check(smoke_dir, items)
        machine_check_path = os.path.join(smoke_dir, MACHINE_CHECK_NAME)
        try:
            evidence.write_report(machine_check_path, mc_doc)
        except OSError as e:
            problems.append("machine-check.json 落盘失败: %s" % e)
        else:
            machine_check_rel = (os.path.relpath(machine_check_path, self_dir)
                                 .replace(os.sep, "/"))
            log("machine-check 已生成: %s（overall=%s）"
                % (machine_check_rel, mc_doc["overall"]["status"]))
        manifest = {
            "schema_version": evidence.SCHEMA_VERSION,
            "tool": TOOL_NAME,
            "tool_version": TOOL_VERSION,
            "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "self_dir": self_dir,
            "dpi": 150,
            "pattern": OPTION_PATTERN_LABEL,
            "pdfs": sorted(pdfs_present),
            "png_count": len(items),
            "items": items,
            "machine_check": machine_check_rel,
            "advisory": True,
        }
        manifest_path = os.path.join(smoke_dir, "smoke-manifest.json")
        evidence.write_report(manifest_path, manifest)

    # 4. 统一证据报告（write_report 落盘）
    if report_path is None:
        report_path = os.path.join(self_dir, DEFAULT_REPORT_REL)
    rdir = os.path.dirname(os.path.abspath(report_path))
    if rdir:
        os.makedirs(rdir, exist_ok=True)
    try:
        digest = evidence.content_digest(evidence.collect_inputs(self_dir))
    except Exception:
        digest = None
    report = {
        "schema_version": evidence.SCHEMA_VERSION,
        "tool": TOOL_NAME,
        "tool_version": TOOL_VERSION,
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "scope": {"workdir": self_dir, "kind": "visual-smoke"},
        "input_digest": digest,
        "status": "pass" if not problems else "fail",
        "issues": [{"severity": "error", "message": p} for p in problems],
        "evidence": {
            "smoke_dir": os.path.relpath(smoke_dir, self_dir).replace(os.sep, "/"),
            "manifest": (os.path.relpath(manifest_path, self_dir).replace(os.sep, "/")
                         if manifest_path else None),
            "machine_check": machine_check_rel,
            "png_count": len(items),
            "requested_pdfs": requested,
            "pdfs": sorted(pdfs_present),
            "items": items,
            "advisory": True,
        },
    }
    evidence.write_report(report_path, report)
    return report, (0 if not problems else 1)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="双模视觉冒烟：关键页面渲染为 PNG 供真人复核")
    ap.add_argument("--self-dir", default=".",
                    help="题链 self 工作区目录（默认当前目录）")
    ap.add_argument("--format", choices=["text", "json"], default="text",
                    help="终端输出格式（默认 text；json 输出机器可读摘要）")
    ap.add_argument("--json", metavar="PATH", default=None,
                    help="结构化报告写入路径（默认 <self-dir>/.pd/reports/"
                         "render_smoke.json）")
    ap.add_argument("--pdfs", metavar="NAMES", default=DEFAULT_PDFS,
                    help="参与冒烟的 PDF 基名（逗号分隔，缺省 "
                         "%s）；只有被选中且存在的 PDF 才参与，缺 PDF "
                         "不记 problem" % DEFAULT_PDFS)
    args = ap.parse_args(argv)

    self_dir = os.path.abspath(args.self_dir)
    if not os.path.isdir(self_dir):
        print("%s self 工作区不存在: %s" % (LOG, self_dir))
        return 1

    report, code = run_smoke(self_dir, pdfs=args.pdfs, report_path=args.json)
    problems = [i["message"] for i in report["issues"]]
    items = report["evidence"]["items"]
    smoke_dir = os.path.join(self_dir, SMOKE_DIR_REL)
    report_path = args.json or os.path.join(self_dir, DEFAULT_REPORT_REL)

    # 5. 终端输出
    if args.format == "json":
        print(json.dumps({"status": report["status"], "problems": problems,
                          "items": items,
                          "manifest": report["evidence"]["manifest"],
                          "machine_check": report["evidence"].get("machine_check")},
                         ensure_ascii=False, indent=2))
    else:
        if items:
            print_checklist(items, smoke_dir)
        for p in problems:
            log("[problem] " + p)
        log("结构化报告已写入 %s" % report_path)
        log("冒烟%s（生成 PNG %d 张，problem %d 项）"
            % ("完成" if not problems else "存在问题", len(items), len(problems)))

    return code


if __name__ == "__main__":
    sys.exit(main())
