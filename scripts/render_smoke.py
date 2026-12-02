#!/usr/bin/env python3
# -*- coding: utf-8 -*-
TOOL_VERSION = "1.3"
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
  # v1.3 human-review.json 官方写入通道（只读写冒烟产物，不重跑渲染）:
  python render_smoke.py --self-dir <self> --human-review-template [--force]
  python render_smoke.py --self-dir <self> --record-human-review
                         --reviewer "<真人姓名>" --judgment "<png>=pass|fail" ...
                         [--evidence "<png>=依据"] [--note "说明"]
退出码: 0=冒烟完成（已生成 PNG 与清单）, 1=存在 problem（缺依赖/渲染失败/
         未选择任何已知 PDF）；--record-human-review 另用 2 表示「fail 判定已
         作为不通过证据落盘（断点不会放行）」，1 表示校验失败、未写文件。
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
import tempfile
import time
import zlib

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS)
PLUGIN_ROOT = os.path.dirname(SCRIPTS)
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
# human-review.json 官方写入通道（P6）：骨架生成 + 硬校验落盘。
# 契约与 workflow/nodes/human_review_nodes.py 的 _validate_review 完全对齐
# （schema qchain-smoke-human-review/1）。零信任门禁本体不得改动——这里只把
# 同一口径**提前**到写入侧（先自检再落盘），避免真人/宿主手搓 JSON 漏字段、
# 漏图、fail 无依据，导致断点反复 REJECT。
# ---------------------------------------------------------------------------
HUMAN_REVIEW_SCHEMA = "qchain-smoke-human-review/1"
HUMAN_REVIEW_NAME = "human-review.json"
MANIFEST_NAME = "smoke-manifest.json"
JUDGMENTS = ("pass", "fail")
REVIEW_METHOD = "逐张目视（present 后人工过目）"
REVIEW_DESCRIPTION = "真人目视复核记录（Agent/验收者不得代填或编造）"
#: judgment=pass 且未给 --evidence/--note 时的缺省复核依据（fail 必须显式给）
PASS_EVIDENCE_DEFAULT = ("真人逐张目视：① 选项组无缺字形 ② 无整段空白 "
                         "③ 无宏泄漏 ④ 无乱码")
#: Agent/模型名指纹（ASCII 词元）：human-review.json 是真人过目证据，
#: Agent 严禁代填——reviewer 命中即拒绝并提示填真人姓名。
AGENT_NAME_TOKENS = frozenset({
    "agent", "agents", "subagent", "subagents", "ai", "bot", "bots",
    "gpt", "chatgpt", "claude", "gemini", "llm", "llms", "assistant",
    "deepseek", "qwen", "glm", "model", "robot", "copilot", "openai",
    "anthropic", "autogen", "cursor", "dsh",
})
#: 长指纹（>=4 字符）另做子串比对，覆盖 "myagent"/"claude3" 之类连写
AGENT_NAME_SUBSTRINGS = ("agent", "subagent", "chatgpt", "claude", "gemini",
                         "assistant", "deepseek", "openai", "anthropic",
                         "autogen", "copilot")
#: 中文 Agent 指纹（真人姓名不会命中）
AGENT_NAME_CN = ("助手", "机器人", "智能体", "模型", "脚本", "自动生成")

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
    log("官方通道（推荐，免手搓 JSON）：先生成骨架再落盘 ——")
    log("  ① python -X utf8 scripts/render_smoke.py --self-dir <self> "
        "--human-review-template")
    log("  ② python -X utf8 scripts/render_smoke.py --self-dir <self> "
        "--record-human-review --reviewer \"<真人姓名>\" "
        "--judgment \"<png>=pass\" ...")
    print("=" * 64)


# ---------------------------------------------------------------------------
# human-review.json 官方写入通道（P6）
# ---------------------------------------------------------------------------
def _smoke_dir(self_dir):
    """<self>/.pd/review/smoke（与 human_review_nodes.SMOKE_DIR_REL 一致）。"""
    return os.path.join(self_dir, SMOKE_DIR_REL)


def human_review_path(self_dir):
    """<self>/.pd/review/smoke/human-review.json。"""
    return os.path.join(_smoke_dir(self_dir), HUMAN_REVIEW_NAME)


def _read_json_file(path):
    """读 JSON → (doc 或 None, 错误说明 或 "")。纯读，不建目录。"""
    if not os.path.isfile(path):
        return None, "文件不存在"
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), ""
    except (OSError, ValueError) as e:
        return None, "不可读: %s" % e


def load_smoke_manifest(smoke_dir):
    """读 smoke-manifest.json → (manifest dict 或 None, 错误说明 或 "")。"""
    path = os.path.join(smoke_dir, MANIFEST_NAME)
    if not os.path.isfile(path):
        return None, ("smoke-manifest.json 不存在（%s）：请先运行 "
                      "scripts/render_smoke.py 生成冒烟截图与清单" % path)
    doc, err = _read_json_file(path)
    if doc is None:
        return None, "smoke-manifest.json %s（%s）" % (err, path)
    if not isinstance(doc, dict):
        return None, "smoke-manifest.json 不是 JSON 对象（%s）" % path
    return doc, ""


def expected_png_names(manifest):
    """smoke-manifest.items 中的 PNG 基名（去重保序）。与门禁同口径。"""
    names = []
    items = (manifest.get("items") or []) if isinstance(manifest, dict) else []
    for it in items:
        name = os.path.basename(
            str((it or {}).get("png") or "").replace("\\", "/"))
        if name and name not in names:
            names.append(name)
    return names


def _manifest_pages(manifest):
    """PNG 基名 → 页码（骨架填写参考；同图多条目取首个）。"""
    pages = {}
    items = (manifest.get("items") or []) if isinstance(manifest, dict) else []
    for it in items:
        name = os.path.basename(
            str((it or {}).get("png") or "").replace("\\", "/"))
        if name and name not in pages:
            pages[name] = (it or {}).get("page")
    return pages


def _pngs_on_disk(smoke_dir):
    """冒烟目录下的 PNG 文件名（清单外补证的存在性依据）。"""
    try:
        return sorted(n for n in os.listdir(smoke_dir)
                      if n.lower().endswith(".png"))
    except OSError:
        return []


def _machine_check_ref(smoke_dir):
    """machine-check.json 摘要（模板里供真人对照；缺失返回 None）。"""
    path = os.path.join(smoke_dir, MACHINE_CHECK_NAME)
    if not os.path.isfile(path):
        return None
    doc, err = _read_json_file(path)
    if doc is None:
        return {"path": MACHINE_CHECK_NAME, "readable": False, "error": err}
    overall = doc.get("overall") if isinstance(doc, dict) else None
    return {"path": MACHINE_CHECK_NAME, "readable": True,
            "overall": overall if isinstance(overall, dict) else None}


def build_human_review_template(manifest, smoke_dir=None):
    """按 smoke-manifest 生成 human-review.json 骨架 dict（judgment 留空）。

    骨架字段与门禁期望结构一致：schema/reviewer/reviewed_at/smoke_status/
    images[file,page,judgment,evidence]/conclusion。真人只需逐张填
    judgment 与 evidence，再用 --record-human-review 落盘。
    """
    expected = expected_png_names(manifest)
    pages = _manifest_pages(manifest)
    doc = {
        "schema": HUMAN_REVIEW_SCHEMA,
        "description": REVIEW_DESCRIPTION,
        "reviewer": None,
        "reviewer_role": "材料所有人/真人",
        "reviewed_at": None,
        "review_method": REVIEW_METHOD,
        "smoke_status": None,
        "images": [{"file": name, "page": pages.get(name), "judgment": None,
                    "evidence": None} for name in expected],
        "conclusion": None,
        "note": None,
        "instructions": [
            "本文件是**骨架**：reviewer / reviewed_at / smoke_status 与每张"
            " judgment / evidence 均待真人填写（留空即被门禁拒绝）。",
            "逐张目视四类检查单：① 缺字形（选项括号内整段空白）"
            "② 整段空白（>约 25% 页高无墨）③ 宏泄漏（\\fillin 等字面）"
            "④ 乱码（方块/问号/错位）。",
            "填好后用 --record-human-review 落盘（原子写 + 门禁同口径自检）：",
            "python -X utf8 scripts/render_smoke.py --self-dir <self> "
            "--record-human-review --reviewer \"<真人姓名>\" "
            "--judgment \"<png>=pass|fail\" [--judgment ...] "
            "[--evidence \"<png>=依据说明\"] [--note \"整体说明\"]",
            "reviewer 必须是真人署名：Agent/模型名（agent/subagent/AI/gpt/"
            "claude/助手 等）会被拒绝——Agent 严禁代填 human-review.json。",
        ],
    }
    if smoke_dir:
        mc = _machine_check_ref(smoke_dir)
        if mc:
            doc["machine_check"] = mc
    return doc


def write_json_atomic(path, doc):
    """原子写 JSON（同目录 tmp + os.replace，UTF-8，indent=2）。返回路径。"""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".%s-" % HUMAN_REVIEW_NAME,
                               suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:  # pragma: no cover - tmp 已被移走/删除
            pass
        raise
    return path


def reviewer_problems(reviewer):
    """真人署名校验 → problems 列表（空 = 合格）。纯函数。

    红线：human-review.json 是「真人目视」证据，Agent 严禁代填。ASCII 指纹
    按词元比对（"subagent-xxx"/"gpt-4o"/"Claude-3" 均命中），长指纹
    （>=4 字符）另做子串比对以覆盖 "myagent" 之类连写；中文指纹按子串比对。
    """
    name = str(reviewer or "").strip()
    if not name:
        return ["缺 --reviewer：human-review.json 的 reviewer 必须是真人署名"
                "（写清姓名/称呼，如 \"张老师\"）"]
    lowered = name.lower()
    hits = [cn for cn in AGENT_NAME_CN if cn in lowered]
    tokens = re.findall(r"[a-z0-9]+", lowered)
    for tok in tokens:
        if tok in AGENT_NAME_TOKENS:
            hits.append(tok)
    for sub in AGENT_NAME_SUBSTRINGS:
        if sub not in hits and any(sub in tok for tok in tokens):
            hits.append(sub)
    if hits:
        return ["reviewer=%r 命中 Agent/模型名指纹（%s）：human-review.json 是"
                "真人目视证据，Agent 严禁代填——请填真人姓名/称呼"
                % (name, "/".join(sorted(set(hits))))]
    return []


def parse_named_values(pairs, flag, problems):
    """解析重复的 "<file>=<value>" → dict。解析错误追加到 problems。"""
    out = {}
    for raw in pairs or []:
        text = str(raw or "")
        if "=" not in text:
            problems.append("%s %r 缺 \"=\"（格式：<png>=<值>）" % (flag, text))
            continue
        key, value = text.split("=", 1)
        name = os.path.basename(key.strip().replace("\\", "/"))
        value = value.strip()
        if not name:
            problems.append("%s %r 缺文件名" % (flag, text))
            continue
        if not value:
            problems.append("%s %r 缺取值" % (flag, text))
            continue
        out[name] = value
    return out


def validate_human_review(doc, expected, smoke_dir=""):
    """按门禁同一契约自检 human-review.json → problems。纯函数。

    复刻 workflow/nodes/human_review_nodes._validate_review 的口径（门禁本体
    不得改动，这里只提前同口径）：schema / reviewer / reviewed_at /
    smoke_status=pass / 清单每图 judgment=pass 且 evidence 非空 / 清单外条目
    同样校验且必须在盘。
    """
    if not isinstance(doc, dict):
        return ["human-review.json 不是 JSON 对象"]
    problems = []
    if doc.get("schema") != HUMAN_REVIEW_SCHEMA:
        problems.append("schema 不符：期望 %s，实际 %r"
                        % (HUMAN_REVIEW_SCHEMA, doc.get("schema")))
    for field in ("reviewer", "reviewed_at"):
        if not str(doc.get(field) or "").strip():
            problems.append("缺字段 %s" % field)
    if doc.get("smoke_status") != "pass":
        problems.append("smoke_status=%r（期望 pass）" % doc.get("smoke_status"))
    images = doc.get("images")
    if not isinstance(images, list):
        problems.append("缺 images 数组")
        return problems
    judged = {}
    for it in images:
        if isinstance(it, dict) and it.get("file"):
            judged[os.path.basename(str(it["file"]).replace("\\", "/"))] = it
    for name in expected:
        it = judged.get(name)
        if it is None:
            problems.append("缺 %s 的判定记录" % name)
            continue
        if it.get("judgment") != "pass":
            problems.append("%s 判定为 %r（未通过真人目视）"
                            % (name, it.get("judgment")))
        if not str(it.get("evidence") or "").strip():
            problems.append("%s 缺 evidence（复核依据说明）" % name)
    for name, it in judged.items():
        if name in expected:
            continue
        if it.get("judgment") != "pass":
            problems.append("清单外条目 %s 判定为 %r（不得放行）"
                            % (name, it.get("judgment")))
        if not str(it.get("evidence") or "").strip():
            problems.append("清单外条目 %s 缺 evidence" % name)
        if smoke_dir and not os.path.exists(os.path.join(smoke_dir, name)):
            problems.append("清单外条目 %s 在冒烟目录中不存在（%s）"
                            % (name, smoke_dir))
    return problems


def cross_check_with_gate(doc, expected, smoke_dir=""):
    """用零信任门禁的真实 _validate_review 复检 → problems（借检不改门禁）。

    缺 langgraph 等导入依赖时返回 []（降级为 validate_human_review 的同口径
    自检）；门禁签名异常时返回一条 problem 而非静默放行。
    """
    try:
        if PLUGIN_ROOT not in sys.path:
            sys.path.insert(0, PLUGIN_ROOT)
        from workflow.nodes.human_review_nodes import _validate_review
    except Exception:  # pragma: no cover - 环境缺 langgraph 的退化路径
        return []
    try:
        return list(_validate_review(doc, expected, smoke_dir))
    except Exception as e:  # pragma: no cover - 门禁签名变化时的防御
        return ["门禁自检异常（%s）：%s" % (type(e).__name__, e)]


def _dedupe(items):
    """去重保序。"""
    seen, out = set(), []
    for it in items:
        if it in seen:
            continue
        seen.add(it)
        out.append(it)
    return out


def _report_problems(problems):
    for p in _dedupe(problems):
        log("[problem] " + p)


def cmd_human_review_template(self_dir, force=False):
    """--human-review-template：按 manifest 写骨架。返回退出码（0 成功）。"""
    self_dir = os.path.abspath(self_dir)
    smoke_dir = _smoke_dir(self_dir)
    manifest, err = load_smoke_manifest(smoke_dir)
    if manifest is None:
        log("[problem] " + err)
        return 1
    expected = expected_png_names(manifest)
    if not expected:
        log("[problem] smoke-manifest.json 无 PNG 条目（冒烟清单为空）："
            "请先重跑 scripts/render_smoke.py")
        return 1
    path = human_review_path(self_dir)
    rel = os.path.relpath(path, self_dir).replace(os.sep, "/")
    if os.path.isfile(path) and not force:
        log("[problem] %s 已存在，拒绝覆盖（--force 才允许重建骨架；"
            "已有判定请改用 --record-human-review 落盘）" % rel)
        return 1
    doc = build_human_review_template(manifest, smoke_dir)
    try:
        write_json_atomic(path, doc)
    except OSError as e:
        log("[problem] human-review.json 骨架落盘失败: %s" % e)
        return 1
    log("human-review.json 骨架已写出: %s" % rel)
    log("已按 smoke-manifest.json 全量列出 %d 张图（judgment/evidence 留空）: %s"
        % (len(expected), "、".join(expected)))
    missing = [n for n in expected
               if not os.path.isfile(os.path.join(smoke_dir, n))]
    if missing:
        log("[warn] 以下 PNG 不在盘，门禁将拒绝放行（请重跑 render_smoke.py）: %s"
            % "、".join(missing))
    log("请逐张填写 judgment=pass/fail 与 evidence 后加 --record-human-review "
        "落盘，reviewer 必须是真人署名（Agent/模型名会被拒绝）")
    log("  python -X utf8 scripts/render_smoke.py --self-dir <self> "
        "--record-human-review --reviewer \"<真人姓名>\" "
        "--judgment \"<png>=pass|fail\" [--evidence \"<png>=依据\"] "
        "[--note \"说明\"]")
    return 0


def cmd_record_human_review(self_dir, reviewer=None, judgment_pairs=None,
                            evidence_pairs=None, note=None):
    """--record-human-review：硬校验 + 原子落盘。返回退出码。

    退出码：0 = 全部 pass 已落盘（门禁可放行）；2 = 存在 fail 判定（已作为
    「不通过证据」落盘，断点不会放行）；1 = 校验失败，拒绝写入（盘上文件不动）。
    """
    self_dir = os.path.abspath(self_dir)
    smoke_dir = _smoke_dir(self_dir)
    problems = []
    manifest, err = load_smoke_manifest(smoke_dir)
    if manifest is None:
        log("[problem] " + err)
        return 1
    expected = expected_png_names(manifest)
    if not expected:
        log("[problem] smoke-manifest.json 无 PNG 条目：请先重跑 "
            "scripts/render_smoke.py")
        return 1
    pages = _manifest_pages(manifest)

    # 1. reviewer：非空 + 非 Agent 名
    problems.extend(reviewer_problems(reviewer))
    # 2. 逐图判定 / 依据解析
    raw_judgments = parse_named_values(judgment_pairs, "--judgment", problems)
    evidence_map = parse_named_values(evidence_pairs, "--evidence", problems)
    judgments = {}
    for name, value in raw_judgments.items():
        v = value.strip().lower()
        if v not in JUDGMENTS:
            problems.append("%s 的 judgment=%r 非法（只接受 %s）"
                            % (name, value, "/".join(JUDGMENTS)))
            continue
        judgments[name] = v
    # 3. 每张清单图都要有判定（漏一张就被门禁 REJECT，故写入前拦下）
    for name in expected:
        if name not in judgments:
            problems.append("缺 %s 的判定：每张清单图都要 "
                            "--judgment \"%s=pass|fail\"" % (name, name))
    # 4. 判定/依据只能针对真实产物（清单图或冒烟目录内的 PNG）
    allowed = set(expected) | set(_pngs_on_disk(smoke_dir))
    for name in sorted(set(judgments) | set(evidence_map)):
        if name not in allowed:
            problems.append("%s 既不在 smoke-manifest 清单中，也不在冒烟目录 "
                            "%s 里：判定只能针对真实渲染出的页面"
                            % (name, os.path.relpath(smoke_dir, self_dir)
                               .replace(os.sep, "/")))
    # 5. 文件存在性核对（清单与产物不一致时「真人看过这页」无从核对）
    for name in expected:
        if not os.path.isfile(os.path.join(smoke_dir, name)):
            problems.append("冒烟截图 %s 不在盘（%s）：清单与产物不一致，"
                            "请重跑 scripts/render_smoke.py 后再复核"
                            % (name, smoke_dir))
    # 6. fail 必须写明依据
    for name, verdict in judgments.items():
        if verdict == "fail" and not str(evidence_map.get(name) or "").strip():
            problems.append("%s 判定 fail 但缺 --evidence \"%s=<依据>\"："
                            "不通过结论必须写明看到的问题" % (name, name))

    if problems:
        _report_problems(problems)
        log("已拒绝写入：%s 未改动"
            % os.path.relpath(human_review_path(self_dir), self_dir)
            .replace(os.sep, "/"))
        return 1

    note_text = str(note or "").strip()
    ordered = list(expected) + sorted(n for n in judgments
                                      if n not in expected)
    images = []
    for name in ordered:
        if name not in judgments:
            continue
        text = str(evidence_map.get(name) or "").strip()
        if not text:
            text = note_text or PASS_EVIDENCE_DEFAULT
        images.append({"file": name, "page": pages.get(name),
                       "judgment": judgments[name], "evidence": text})
    all_pass = all(it["judgment"] == "pass" for it in images)
    conclusion = "%d 张冒烟截图逐张目视复核%s。" % (
        len(images),
        "全部通过，过目 DoD 满足" if all_pass else "存在不通过项，不得放行")
    if note_text:
        conclusion += "复核说明：" + note_text
    doc = {
        "schema": HUMAN_REVIEW_SCHEMA,
        "description": REVIEW_DESCRIPTION,
        "reviewer": str(reviewer or "").strip(),
        "reviewer_role": "材料所有人/真人",
        "reviewed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "review_method": REVIEW_METHOD,
        "smoke_status": "pass" if all_pass else "fail",
        "images": images,
        "conclusion": conclusion,
        "note": note_text or None,
        "recorded_by": {"tool": TOOL_NAME, "tool_version": TOOL_VERSION,
                        "manifest": MANIFEST_NAME},
    }

    # 7. 落盘前自检：本模块同口径 + 真实门禁 _validate_review 双重复核
    gate_problems = []
    if all_pass:
        gate_problems.extend(validate_human_review(doc, expected, smoke_dir))
        gate_problems.extend(cross_check_with_gate(doc, expected, smoke_dir))
    if gate_problems:
        _report_problems(gate_problems)
        log("已拒绝写入：human-review.json 未改动（自检未通过，"
            "写出也必被 t4 断点 REJECT）")
        return 1

    path = human_review_path(self_dir)
    try:
        write_json_atomic(path, doc)
    except OSError as e:
        log("[problem] human-review.json 落盘失败: %s" % e)
        return 1
    log("human-review.json 已落盘: %s"
        % os.path.relpath(path, self_dir).replace(os.sep, "/"))
    log("  reviewer=%r, reviewed_at=%s, smoke_status=%s, 图 %d 张"
        % (doc["reviewer"], doc["reviewed_at"], doc["smoke_status"],
           len(images)))
    if all_pass:
        log("自检通过（与 human_review_nodes._validate_review 同口径）："
            "t4 人工复核断点可放行")
        return 0
    log("[warn] 存在 fail 判定：该记录已作为**不通过证据**落盘，"
        "t4 人工复核断点不会放行；修复缺陷后重跑 render_smoke.py 并重新复核")
    return 2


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
    # --- human-review.json 官方写入通道（P6；不渲染 PDF，只读写冒烟产物）---
    ap.add_argument("--human-review-template", action="store_true",
                    help="按 smoke-manifest.json 在同目录写出 human-review.json "
                         "骨架（schema/全量 images 齐备，judgment/evidence 留空）；"
                         "已存在则拒绝，需 --force 才重建")
    ap.add_argument("--record-human-review", action="store_true",
                    help="硬校验后原子落盘 human-review.json（需 --reviewer 与逐图 "
                         "--judgment）；校验失败不写文件、非 0 退出")
    ap.add_argument("--judgment", metavar="FILE=pass|fail", action="append",
                    default=None,
                    help="单张冒烟 PNG 的真人判定，可重复（如 "
                         "student-p1.png=pass）")
    ap.add_argument("--evidence", metavar="FILE=TEXT", action="append",
                    default=None,
                    help="单张 PNG 的复核依据说明，可重复；judgment=fail 时必填")
    ap.add_argument("--reviewer", metavar="NAME", default=None,
                    help="真人署名（写入 reviewer；Agent/模型名会被拒绝）")
    ap.add_argument("--note", metavar="TEXT", default=None,
                    help="整体复核说明（写入 note/conclusion，并作为缺省 evidence）")
    ap.add_argument("--force", action="store_true",
                    help="允许 --human-review-template 覆盖已存在的 "
                         "human-review.json（默认拒绝，保护真人已填记录）")
    args = ap.parse_args(argv)

    self_dir = os.path.abspath(args.self_dir)
    if not os.path.isdir(self_dir):
        print("%s self 工作区不存在: %s" % (LOG, self_dir))
        return 1

    # human-review 通道：只读写冒烟产物，不重跑渲染（免 pdftoppm 依赖）。
    if args.human_review_template and args.record_human_review:
        print("%s --human-review-template 与 --record-human-review 只能二选一"
              % LOG)
        return 1
    if args.human_review_template:
        return cmd_human_review_template(self_dir, force=args.force)
    if args.record_human_review:
        return cmd_record_human_review(
            self_dir, reviewer=args.reviewer,
            judgment_pairs=args.judgment, evidence_pairs=args.evidence,
            note=args.note)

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
