#!/usr/bin/env python3
# -*- coding: utf-8 -*-
TOOL_VERSION = "1.0"
r"""tex2cards.py — 自学案 TeX 源 → HTML 卡片牌组 (cards.json) 解析器

qchain-html（题链 HTML）流水线的“填写规范”机器侧：把 sec*.tex 的每个组件解析为一张
卡片（card），一卡对应 HTML 的一页。本模块只做字面量解析（与 check_numbering.py
同一套注释/括号判定口径），不做数学求值；解析不了的写法记入 issues，绝不静默
丢弃内容。

卡片类型（kind）与页面对应关系见 references/html-interface.md：
  section    节标题链 HTML（\section* + 前置导语）
  dialogue   对话卡（sectiondialogue / exampledialogue，一条 \speaker 一行台词）
  question   题目卡（probchain 一级 \item；qid 为稳定身份）
  knowledge   微型知识点卡（microknowledge）
  conclusion 节末结论卡（knowledgebox）

选择题化填空 \fillin[答案]{宽度}[选项1/选项2/...] 解析为交互槽位（slot）：
学生版渲染为可点击选项按钮（点击即时红/绿判定），答案文本不进入可见文本。

用法（库）:
  from tex2cards import parse_project
  deck, issues = parse_project("self")

命令行自检:
  python tex2cards.py <project> [--json cards.json] [--pretty] [--no-persist]
  不带 --json 时刷新 <project>/cards.json 并同时打印到 stdout（A13：裸跑不再
  留下陈旧 cards.json 让 check_render H7 对账假阳性）；--no-persist 完全只读。
退出码: 0=解析完成（issues 可能含提示）, 1=解析失败（输入缺失/结构错误）。
"""
import argparse
import contextvars
import json
import os
import re
import sys
import time

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asset_bundle  # noqa: E402
import check_numbering  # noqa: E402

#: 当前正在解析的项目目录；includegraphics 据此用 asset_bundle.image_asset
#: 生成与复制端一致的“内容哈希”图片 URL（无上下文时回退旧的 basename 映射）。
_CURRENT_PROJECT = contextvars.ContextVar("qchain_current_project",
                                          default=None)

DECK_SCHEMA = "qchain-html-deck/1"

# 对话环境：渲染为对话卡（一条 \speaker 一行台词）
DIALOG_ENVS = ("sectiondialogue", "exampledialogue")
# 知识卡环境
KNOWLEDGE_ENVS = ("microknowledge", "knowledgebox", "hintbox")
# 教师专属环境：内容仅教师版默认可见（卡片字段名映射）
TEACHER_ENVS = {"solution": "solution_html",
                "teacherNote": "teacher_note_html"}
# 列表环境
LIST_ENVS = ("enumerate", "itemize", "description", "choices", "tasks")
BLOCK_ENVS = set(LIST_ENVS) | set(DIALOG_ENVS) | set(KNOWLEDGE_ENVS) | set(TEACHER_ENVS.keys()) | {"probchain"}
_BLOCK_ENVS_RE = "|".join(re.escape(e) for e in sorted(BLOCK_ENVS))

RE_INPUT = re.compile(r"\\input\s*\{([^{}]+)\}")
RE_QID_META = re.compile(r"^\s*%\s*qid:\s*([^\s%|]+)\s*(?:\|(.*))?$")
RE_DIALOGUE_LINE = re.compile(r"^\s*%\s*dialogue:\s*qid=([^\s%]+)")
RE_MAIN_TITLE = re.compile(r"(?m)^\s*main_title\s*:\s*(.+?)\s*$")
RE_TOKEN = re.compile(
    r"\\begin\s*\{(" + _BLOCK_ENVS_RE + r")\}"       # 1=begin 环境
    r"|\\end\s*\{(" + _BLOCK_ENVS_RE + r")\}"        # 2=end 环境
    r"|(\\item\b)"                                    # 3=列表项/题目
    r"|\\section\s*\*\s*\{((?:[^{}]|\{[^{}]*\})*)\}"  # 4=节标题（容许一层嵌套花括号，如 $\mathfrak{S}_n$）
    r"|\\qtype\s*\{([^{}]*)\}"                       # 5=题型
    r"|\\practicemode\s*\{([^{}]*)\}"                # 6=练习模式
    r"|(\\speaker)(?=\s*\{)"                        # 7=对话台词（参数另行扫描）
    r"|\\input\s*\{([^{}]*)\}"                       # 8=引用（备用）
    # 9=切片内二级小标题（\subsection*{...} / \subsection{...}）。
    # 背景：切片契约只允许 \section*，但忠实还原源 md 的多级节结构时写作侧
    # 会用 \subsection*；旧实现把它当未知行内宏 → 学生 HTML 里出现
    # "\subsection*{...}" 源码文本（check_html 报未转换的行内宏）。
    # 处理：登记为“小标题”，挂到下一张卡片顶部渲染为 <h3 class="qc-subhead">，
    # PDF 侧仍由 LaTeX 原生渲染 \subsection*，两版结构一致。
    r"|\\subsection\s*\*?\s*\{((?:[^{}]|\{[^{}]*\})*)\}"
)
RE_CTRL = re.compile(r"\\([a-zA-Z]+)\*?")


# ---------------------------------------------------------------------------
# 基础扫描工具（与 check_numbering.py / compare_versions.py 同口径）
# ---------------------------------------------------------------------------
# m4：本文件曾逐字复制 check_numbering.strip_comment（H3/H4 修复已证实
# 注释口径漂移的代价——mask_comments 与原文裸扫会互相矛盾）。两处转义
# 规则必须一字不差，故这里直接复用同一实现，不再维护副本。
strip_comment = check_numbering.strip_comment


def mask_comments(lines):
    """逐行把注释部分替换为等长空格（保持偏移与行号），供 token 定位。"""
    out = []
    for line in lines:
        s = strip_comment(line)
        if len(s) < len(line):
            out.append(s + " " * (len(line) - len(s)))
        else:
            out.append(s)
    return out


def scan_brace(text, k):
    r"""从 text[k]=='{' 起扫描配对 }；返回 (新位置, 内容, 是否闭合)。"""
    i, buf, brace, closed = k + 1, [], 0, False
    n = len(text)
    while i < n:
        c = text[i]
        if c == "{":
            brace += 1
        elif c == "}":
            if brace == 0:
                closed = True
                i += 1
                break
            brace -= 1
        buf.append(c)
        i += 1
    return i, "".join(buf), closed


# A17：方括号扫描与 check_numbering.py 同源（一份实现，两个消费者）。
# 本模块原先自带一份只做 {} 分组、不做 [] 嵌套的 scan_bracket，导致
# \fillin[\det([\bm a_2,\bm a_1])]{2cm}[...] 这类答案在 tex2cards 侧被截断、
# 在 compare_versions 侧却被正确提取——三处口径不一致。改为直接复用。
scan_bracket = check_numbering.scan_bracket


def norm_opt(s):
    """选项/答案归一化：去空白、$、{} 与反斜杠（与 check_numbering 同口径）。"""
    return check_numbering.norm_opt(s)


def html_escape(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;")
             .replace(">", "&gt;").replace('"', "&quot;"))


# ---------------------------------------------------------------------------
# 块级结构预处理：center / tabular 等“非卡片环境” → HTML
#
# 背景（修复缺陷：HTML 卡片出现 “center tabularc|cc … \hline” 之类压平乱码）：
#   卡片状态机只认识 BLOCK_ENVS 内的环境；\begin{center} 与 \begin{tabular}
#   不在其中，会被当作普通行内文本流交给 inline_to_html —— 环境名与列格式
#   参数被当成正文文本吐出来，表格对齐信息全部丢失。
# 处理：解析前机械转换 —
#   center  → 透明容器（只删壳，内容照旧）
#   tabular → <table class="qc-table">，单元格仍走 inline_to_html
#             （因此单元格内的 $...$ 依旧由 KaTeX 渲染）
# 转换结果以 \qrawhtml{...} 占位符回填，并补齐等量空行以维持行号可追溯。
# ---------------------------------------------------------------------------
RE_CENTER_TOKENS = re.compile(r"\\(?:begin|end)\s*\{center\}")
RE_TABULAR_BEGIN = re.compile(r"\\begin\s*\{tabular\}")
RE_TABULAR_END = re.compile(r"\\end\s*\{tabular\}")


def _table_col_count(spec):
    r"""{c|cc} → 3；无法识别列格式时按 1 列保守处理。"""
    return max(1, sum(1 for ch in spec if ch in "lcrX"))


def _table_cells(row):
    r"""按顶层 & 切分单元格（花括号内与转义 & 不切）。"""
    cells, cur, depth, i, n = [], [], 0, 0, len(row)
    while i < n:
        c = row[i]
        if c == "\\":
            cur.append(row[i:i + 2])
            i += 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth = max(0, depth - 1)
        elif c == "&" and depth == 0:
            cells.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    cells.append("".join(cur))
    return [c.strip() for c in cells]


def _tabular_to_html(spec, body):
    r"""把 tabular 的环境体转成一行 <table> HTML（不含换行）。"""
    ncol = _table_col_count(spec)
    ctx = InlineCtx("table")
    rows = []
    first = True
    for raw in re.split(r"\\\\", body):
        row = raw.strip()
        rule = False
        while row:
            if row.startswith("\\hline"):
                rule = True
                row = row[len("\\hline"):].strip()
                continue
            if row.endswith("\\hline"):
                rule = True
                row = row[:-len("\\hline")].strip()
                continue
            break
        if not row:
            if rule and rows:
                rows.append('<tr class="qc-tr-rule"><td colspan="%d"></td></tr>'
                            % ncol)
            continue
        cells = _table_cells(row)
        cls = ' class="qc-tr-head"' if first else ""
        first = False
        tds = "".join("<td>%s</td>" % inline_to_html(c, ctx) for c in cells)
        rows.append("<tr%s>%s</tr>" % (cls, tds))
    if not rows:  # 兜底：解析失败时按源码文本呈现，内容不丢失
        return html_escape(body.strip())
    return ('<div class="qc-table-wrap"><table class="qc-table">%s</table></div>'
            % "".join(rows))


def rawhtml_wrap(html):
    r"""把已转换完成的 HTML 片段包成 \qrawhtml{...} 占位符。

    用于“已渲染内容回灌文本缓冲区”的场景（如子列表 <ol> 要挂到父层
    题解缓冲区），避免缓冲区整体再做一次 inline_to_html 时被二次转义。
    花括号转义为实体，解开时还原，保证占位符配对扫描安全。
    """
    return "\\qrawhtml{%s}" % html.replace("&#123;", "{").replace(
        "&#125;", "}").replace("{", "&#123;").replace("}", "&#125;")


def _unwrap_rawhtml(s):
    r"""递归解开 \qrawhtml{...} 占位符，返回纯 HTML。"""
    if "\\qrawhtml" not in s:
        return s.replace("&#123;", "{").replace("&#125;", "}")
    out, i, n = [], 0, len(s)
    while i < n:
        j = s.find("\\qrawhtml", i)
        if j < 0:
            out.append(s[i:])
            break
        out.append(s[i:j])
        k = j + len("\\qrawhtml")
        while k < n and s[k] in " \t\n":
            k += 1
        if k < n and s[k] == "{":
            k2, payload, ok = scan_brace(s, k)
            if ok:
                out.append(_unwrap_rawhtml(payload))
                i = k2
                continue
        out.append(s[j])
        i = j + 1
    return "".join(out)



def normalize_block_structures(lines):
    r"""把 center / tabular 环境转成等价 HTML（返回等长行列表）。

    行数严格保持不变：被折叠的多行以空行补齐，source 行号因此仍可追溯。
    """
    text = "\n".join(lines)
    if "\\begin{tabular}" not in text and "\\begin{center}" not in text:
        return lines
    parts, i = [], 0
    while True:
        m = RE_TABULAR_BEGIN.search(text, i)
        if not m:
            parts.append(text[i:])
            break
        parts.append(text[i:m.start()])
        k = m.end()
        while k < len(text) and text[k] in " \t\n":
            k += 1
        spec = ""
        if k < len(text) and text[k] == "{":
            k2, spec, ok = scan_brace(text, k)
            if ok:
                k = k2
        me = RE_TABULAR_END.search(text, k)
        if not me:  # 未闭合：原样保留，交由后续流程报错
            parts.append(text[m.start():])
            break
        payload = _tabular_to_html(spec, text[k:me.start()])
        span_nl = text.count("\n", m.start(), me.end())
        parts.append("%s%s" % (rawhtml_wrap(payload), "\n" * span_nl))
        i = me.end()
    text = "".join(parts)
    text = RE_CENTER_TOKENS.sub("", text)
    return text.split("\n")


# ---------------------------------------------------------------------------
# 行内 TeX → HTML 转换（数学段原样保留，由前端 KaTeX 渲染）
# ---------------------------------------------------------------------------
SIMPLE_MACROS = {
    "ldots": "…", "dots": "…", "cdots": "⋯", "vdots": "⋮",
    "quad": " ", "qquad": "  ", ",": " ", ";": " ", ":": " ",
    " ": " ", "par": " ", "noindent": " ", "small": "", "normalsize": "",
    "large": "", "Large": "", "huge": "", "Huge": "", "centering": "",
    "raggedcolumns": "", "newpage": "", "bigskip": "", "medskip": "",
    "hfill": " ", "vfill": " ", "strut": "",
}
# 文本样式宏 → HTML 标签
STYLE_MACROS = {
    "textbf": "strong", "textit": "em", "emph": "em", "underline": "u",
    "textsl": "em", "texttt": "code", "textsc": "span",
}
MATHISH_MACROS = ("mathbf", "mathrm", "mathbb", "mathcal", "mathfrak",
                  "mathsf", "mathtt", "boldsymbol", "operatorname", "bm")


def _find_math_end(text, i):
    r"""text[i]=='$'；返回匹配的结束 '$' 位置（无匹配返回 -1）。

    \$ 为转义美元符，不算定界；$$ 为显示公式定界。

    缺陷复盘：\fillin 的答案/选项参数里本身可能自带 $...$（真实切片写法
    `\mathrm{Span}(\bm v)=\fillin[$W_{\bm v}$]{2.0cm}[$W_{\bm v}$/$\{\bm 0\}$]$`），
    旧实现把答案参数里的 $ 当成数学段结束符，整段被截断成
    `…=\fillin[` + 残余源码。故遇到 \fillin 时先按其三段参数（[答案]{宽度}[选项]）
    整体跳过，参数内的 $ 不参与定界判定。
    """
    n = len(text)
    display = text[i:i + 2] == "$$"
    j = i + (2 if display else 1)
    while j < n:
        c = text[j]
        if c == "\\":
            m = RE_CTRL.match(text, j)
            if m and m.group(1) == "fillin":
                k = _skip_fillin_args(text, m.end())
                if k > m.end():
                    j = k
                    continue
            j += 2
            continue
        if display and text[j:j + 2] == "$$":
            return j
        if not display and c == "$":
            return j
        j += 1
    return -1


def _skip_fillin_args(text, k):
    r"""从 \fillin 之后跳过 [答案]{宽度}[选项] 三段参数，返回新的扫描位置。

    参数缺失/不闭合时按“未跳过”处理（返回原位置），交给后续逻辑照旧报错，
    不吞掉正文。
    """
    n = len(text)
    start = k
    for kind in ("bracket", "brace", "bracket"):
        while k < n and text[k] in " \t\n":
            k += 1
        if k >= n:
            return start
        if kind == "bracket" and text[k] != "[":
            break
        if kind == "brace" and text[k] != "{":
            break
        if kind == "bracket":
            k2, _, ok = scan_bracket(text, k)
        else:
            k2, _, ok = scan_brace(text, k)
        if not ok:
            return start
        k = k2
    return k


# ---------------------------------------------------------------------------
# 数学段增强：展示宏展开 + 中英混排安全化 + 数学段内嵌 \fillin 拆分
#
# 背景（修复缺陷：HTML 卡片出现大段未渲染源码，观感等同“乱码”）：
#   1) 切片可用导言区自定义的纯展示宏（如 \quotgrp{A}{B}）来规避 \fillin
#      选项切分符；这些宏只存在于 LaTeX 导言区，KaTeX 不认识 → 整个数学段
#      渲染报错，页面上留下未渲染的源码。
#   2) 数学段里可能混入汉字（如 $\sim_l \subseteq \sim_r 且不相等$）。KaTeX
#      不允许数学模式出现裸汉字 → 同样整段失败。
#   3) 形如 $Hr = \fillin[...]{2.6cm}[...]$ 的“数学段内嵌填空”会被整段当作
#      一个公式，\fillin 未定义 → 公式与交互槽位一起丢失。
# ---------------------------------------------------------------------------
# 纯展示宏 → 展开为普通 TeX（宏名 → 参数个数）
PRESENTATION_MACROS = {
    "quotgrp": 2, "quotring": 2,
}
# 汉字/全角标点连续段（用于包 \text{}）
CJK_RUN_RE = re.compile(
    "[\u2e80-\u2fff\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf"
    "\u4e00-\u9fff\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef]+")
# 已处于文本模式的宏：其花括号内容不再二次包装
TEXT_SAFE_MACROS = ("text", "textrm", "textbf", "textit", "textsf",
                    "texttt", "mbox", "hbox")


def expand_presentation_macros(s):
    r"""把 \quotgrp{A}{B} 之类的纯展示宏展开成 {A}/{B} 等普通 TeX。"""
    if "\\" not in s:
        return s
    out, i, n = [], 0, len(s)
    while i < n:
        if s[i] != "\\":
            out.append(s[i])
            i += 1
            continue
        m = RE_CTRL.match(s, i)
        if m and m.group(1) in PRESENTATION_MACROS:
            name = m.group(1)
            k, args, ok = m.end(), [], True
            for _ in range(PRESENTATION_MACROS[name]):
                while k < n and s[k] in " \t\n":
                    k += 1
                if k < n and s[k] == "{":
                    k, a, closed = scan_brace(s, k)
                    if not closed:
                        ok = False
                        break
                    args.append(a)
                else:
                    ok = False
                    break
            if ok:
                out.append("/".join("{%s}" % a for a in args))
                i = k
                continue
        out.append(s[i])
        i += 1
    return "".join(out)


def cjk_safe_math(s):
    r"""数学段内裸汉字包成 \text{...}（KaTeX 文本模式可渲染汉字）。"""
    if not CJK_RUN_RE.search(s):
        return s
    out, i, n = [], 0, len(s)
    while i < n:
        if s[i] == "\\":
            m = RE_CTRL.match(s, i)
            if m and m.group(1) in TEXT_SAFE_MACROS:
                out.append(s[i:m.end()])
                k = m.end()
                while k < n and s[k] in " \t\n":
                    out.append(s[k])
                    k += 1
                if k < n and s[k] == "{":
                    k2, body, ok = scan_brace(s, k)
                    if ok:
                        # 已在文本模式内，内容原样保留（不再包装）
                        out.append("{" + body + "}")
                        i = k2
                        continue
                i = k
                continue
            out.append(s[i:i + 2] if m is None else s[i:m.end()])
            i = i + 2 if m is None else m.end()
            continue
        mc = CJK_RUN_RE.match(s, i)
        if mc:
            out.append("\\text{" + mc.group(0) + "}")
            i = mc.end()
            continue
        out.append(s[i])
        i += 1
    return "".join(out)


def math_prepare(raw):
    r"""数学段正文预处理（与定界符 $ 无关）：先展开展示宏，再兜住裸汉字。"""
    return cjk_safe_math(expand_presentation_macros(raw))


def math_span_html(body, display=False):
    r"""把数学正文包成 qc-math span（正文经 math_prepare 预处理）。"""
    dl = "$$" if display else "$"
    cls = "qc-math qc-math-display" if display else "qc-math"
    return '<span class="%s">%s</span>' % (
        cls, html_escape(dl + math_prepare(body) + dl))


class InlineCtx:
    """行内转换上下文：登记槽位/图片/提示。"""

    def __init__(self, slot_prefix, slot_offset=0):
        self.slot_prefix = slot_prefix
        self.slot_offset = slot_offset
        self.slot_count = 0
        self.slots = []
        self.images = set()
        self.issues = []
        self.teacher_only = False  # 当前段落是否含 \dlgteacher


def inline_to_html(text, ctx):
    r"""把行内 TeX 转为 HTML。

    - $...$ / $$...$$ 原样保留（外层包 qc-math，前端 KaTeX 渲染；
      加载失败时退化为源码文本，不影响翻页与交互）；
    - \fillin[答案]{宽度}[选项...] → 交互槽位按钮组（登记到 ctx.slots）；
    - \ansspace{高度} → 答题留白占位；
    - \includegraphics{路径} → <img>（图片资产由渲染层复制到 assets/）；
    - 已知文本宏转 HTML 标签；未知宏原样保留并记 issues（内容不丢失）。
    """
    out = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "$":
            j = _find_math_end(text, i)
            if j < 0:
                out.append(html_escape(text[i:]))
                ctx.issues.append("未闭合的数学定界符 $（按源码文本呈现）")
                break
            display = text[i:i + 2] == "$$"
            dlen = 2 if display else 1
            body = text[i + dlen:j]
            if "\\fillin" in body:
                # 数学段内嵌填空：必须拆成 数学段 + 交互槽位 + 数学段
                out.append(split_math_fillin(body, ctx, display))
            else:
                out.append(math_span_html(body, display))
            i = j + dlen
            continue
        if c == "\\":
            # LaTeX 定界数学：\[ ... \] 与 \( ... \)
            #
            # 缺陷复盘（RENDER 事故）：早期只在 $...$ 分支里拆分内嵌 \fillin，
            # \[...\] 与 \(...\) 两支直接把整段交给 math_span_html，于是
            #   \[ \bm u = \fillin[(-2,7,0)]{2.4cm}[...] \]
            # 这类“展示公式里嵌填空”的写法会把 \fillin 一起塞进 qc-math：
            # KaTeX 报 Undefined control sequence: \fillin，公式与槽位同时
            # 丢失（HTML 侧槽位 60 vs 源级 77、选项按钮 180 vs 231）。
            # 四支定界符现在同口径：先按顶层 \fillin 切分，再逐段经
            # math_prepare（展示宏展开 + 汉字兜底）。
            if text[i:i + 2] == "\\[":
                j = text.find("\\]", i + 2)
                if j >= 0:
                    body = text[i + 2:j]
                    if "\\fillin" in body:
                        out.append(split_math_fillin(body, ctx, True))
                    else:
                        out.append(math_span_html(body, True))
                    i = j + 2
                    continue
            if text[i:i + 2] == "\\(":
                j = text.find("\\)", i + 2)
                if j >= 0:
                    body = text[i + 2:j]
                    if "\\fillin" in body:
                        out.append(split_math_fillin(body, ctx, False))
                    else:
                        out.append(math_span_html(body, False))
                    i = j + 2
                    continue
            m = RE_CTRL.match(text, i)
            if not m:
                two = text[i:i + 2]
                if two == r"\\":
                    out.append("<br>")
                    i += 2
                    continue
                if two in (r"\{", r"\}", r"\%", r"\$", r"\&", r"\#", r"\_"):
                    out.append(html_escape(two[1]))
                    i += 2
                    continue
                if two in (r"\,", r"\;", r"\!", r"\ "):
                    out.append(" ")
                    i += 2
                    continue
                if two in (r"\(", r"\)", r"\[", r"\]"):
                    # 未闭合的 LaTeX 数学定界：按空格呈现（内容不丢失）
                    out.append(" ")
                    i += 2
                    continue
                out.append(html_escape(text[i]))
                i += 1
                continue
            name = m.group(1)
            i = m.end()
            if name in SIMPLE_MACROS:
                out.append(SIMPLE_MACROS[name])
                continue
            if name == "selfcheck":
                out.append('<div class="qc-selfcheck" style="margin-top:0.4em;padding:4px 8px;border:1px solid #aaa;border-radius:3px;font-size:0.85em;color:#444;">'
                           '<strong>【自学完成度自评】</strong> '
                           '<label style="margin-left:8px;"><input type="checkbox" disabled> 独立完成</label> '
                           '<label style="margin-left:8px;"><input type="checkbox" disabled> 借助提示完成</label> '
                           '<label style="margin-left:8px;"><input type="checkbox" disabled> 遇到卡点</label></div>')
                continue
            if name == "hintref":
                k = i
                while k < n and text[k] in " \t\n":
                    k += 1
                if k < n and text[k] == "{":
                    k, href, ok = scan_brace(text, k)
                    if ok:
                        out.append('<span class="qc-hintref" style="color:#0284c7;font-size:0.85em;">（受阻卡点？参考节末提示 %s）</span>'
                                   % html_escape(href.strip()))
                        i = k
                        continue
                ctx.issues.append(r"\hintref 缺少提示编号参数")
                continue
            if name == "fillin":
                i, slot_html = _convert_fillin(text, i, ctx)
                out.append(slot_html)
                continue
            if name in ("ansspace", "anspace", "anssspace", "ansace"):
                # 答题留白：模板与切片四种拼写（双 s / 单 s / 三 s / ansace）
                # 都接受（A31：header.tex 已把后三种 \providecommand 到权威宏）。
                # header.tex 定义双 s \ansspace，另以 \providecommand 提供
                # 单 s \anspace 别名（LaTeX 侧两写法等价）；HTML 侧历史上
                # 只认双 s，单 s 写法会落入未知宏兜底、以源码文本呈现。
                k = i
                while k < n and text[k] in " \t\n":
                    k += 1
                if k < n and text[k] == "{":
                    k, height, ok = scan_brace(text, k)
                    if ok:
                        out.append('<span class="qc-ansspace" data-h="%s"></span>'
                                   % html_escape(height.strip()))
                        i = k
                        continue
                ctx.issues.append("\\ansspace 缺少高度参数")
                continue
            if name == "qrawhtml":
                # 块级预处理（表格等）产出的已转换 HTML 片段，原样输出。
                # 允许嵌套（列表嵌套时内层占位符会随外层一起被包裹），
                # 故递归解开，避免二次转义（&amp;lt;span…&gt; 之类乱码）。
                k = i
                while k < n and text[k] in " \t\n":
                    k += 1
                if k < n and text[k] == "{":
                    k, payload, ok = scan_brace(text, k)
                    if ok:
                        out.append(_unwrap_rawhtml(payload))
                        i = k
                        continue
                ctx.issues.append("\\qrawhtml 缺少花括号参数")
                continue
            if name == "mbox":
                # \mbox{} 常用于“撑高行/占位”，内容透明输出
                k = i
                while k < n and text[k] in " \t\n":
                    k += 1
                if k < n and text[k] == "{":
                    k, inner, ok = scan_brace(text, k)
                    if ok:
                        out.append(inline_to_html(inner, ctx))
                        i = k
                        continue
                continue
            if name == "includegraphics":
                k = i
                while k < n and text[k] in " \t\n":
                    k += 1
                if k < n and text[k] == "[":
                    k, _opt, ok = scan_bracket(text, k)
                    if not ok:
                        ctx.issues.append("\\includegraphics 选项未闭合")
                        i = k
                        continue
                    while k < n and text[k] in " \t\n":
                        k += 1
                if k < n and text[k] == "{":
                    k, path, ok = scan_brace(text, k)
                    if ok:
                        ctx.images.add(path.strip())
                        base = os.path.basename(path.strip())
                        proj = _CURRENT_PROJECT.get()
                        if proj:
                            url = asset_bundle.image_asset(
                                proj, path.strip())["url"]
                        else:
                            url = "assets/" + base
                        out.append('<img class="qc-img" src="%s" '
                                   'alt="%s" loading="lazy">'
                                   % (html_escape(url), html_escape(base)))
                        i = k
                        continue
                ctx.issues.append("\\includegraphics 缺少路径参数")
                continue
            if name in STYLE_MACROS:
                k = i
                while k < n and text[k] in " \t\n":
                    k += 1
                if k < n and text[k] == "{":
                    k, inner, ok = scan_brace(text, k)
                    if ok:
                        tag = STYLE_MACROS[name]
                        out.append("<%s>%s</%s>"
                                   % (tag, inline_to_html(inner, ctx), tag))
                        i = k
                        continue
                ctx.issues.append("\\%s 缺少花括号参数" % name)
                continue
            if name in MATHISH_MACROS:
                k = i
                while k < n and text[k] in " \t\n":
                    k += 1
                if k < n and text[k] == "{":
                    k, inner, ok = scan_brace(text, k)
                    if ok:
                        out.append(math_span_html("\\%s{%s}" % (name, inner), False))
                        i = k
                        continue
                ctx.issues.append("\\%s 缺少花括号参数" % name)
                continue
            if name == "dlgteacher":
                k = i
                while k < n and text[k] in " \t\n":
                    k += 1
                if k < n and text[k] == "{":
                    k, inner, ok = scan_brace(text, k)
                    if ok:
                        ctx.teacher_only = True
                        out.append('<span class="qc-dlgteacher">%s</span>'
                                   % inline_to_html(inner, ctx))
                        i = k
                        continue
                ctx.issues.append("\\dlgteacher 缺少花括号参数")
                continue
            if name == "hintline":
                out.append('<span class="qc-hintline" data-hint="1"></span>')
                continue
            if name in ("qtype", "practicemode", "speaker", "section",
                        "begin", "end", "item"):
                # 块级宏不应出现在行内流；忽略本体（参数由块级解析处理）
                continue
            if name in ("newcommand", "renewcommand", "providecommand", "DeclareMathOperator"):
                for _ in range(3):
                    while i < n and text[i] in " \t\n":
                        i += 1
                    if i < n and text[i] == "[":
                        i, _, _ = scan_bracket(text, i)
                    elif i < n and text[i] == "{":
                        i, _, _ = scan_brace(text, i)
                    else:
                        break
                continue
            if name in ("label", "ref", "pageref"):
                while i < n and text[i] in " \t\n":
                    i += 1
                if i < n and text[i] == "{":
                    i, _, _ = scan_brace(text, i)
                continue
            if name == "footnote":
                # \footnote{...} → 括注脚注（卡片无页脚概念，降级为行内注释）
                k = i
                while k < n and text[k] in " \t\n":
                    k += 1
                if k < n and text[k] == "{":
                    k, inner, ok = scan_brace(text, k)
                    if ok:
                        out.append('<span class="qc-footnote">（注：%s）</span>'
                                   % inline_to_html(inner.strip(), ctx))
                        i = k
                        continue
                ctx.issues.append("\\footnote 缺少花括号参数")
                continue
            # 未知宏：保留源码文本，保证内容不丢失
            out.append(html_escape("\\" + name))
            ctx.issues.append("未转换的行内宏 \\%s（按源码文本呈现）" % name)
            continue
        if c == "{":
            i += 1
            continue  # 文本分组：透明
        if c == "}":
            i += 1
            continue
        if c == "&":
            out.append("&amp;")
            i += 1
            continue
        if c == "<":
            out.append("&lt;")
            i += 1
            continue
        if c == ">":
            out.append("&gt;")
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def lead_to_html(text, ctx):
    r"""导语原文 → HTML：与题干同走 inline_to_html 管线。

    历史缺陷：卡片 lead_html 由 pending_lead/between_buf 原文拼接后直接
    插入 HTML（render_html.py 原样输出），导致 $...$ 数学、\[...\] 展示
    公式、\includegraphics 图片、\textbf/\textit/\footnote 等宏在学生版
    卡片上以源码文本呈现，图片也不进 assets/ 资产清单。
    \qrawhtml 占位符会被 inline_to_html 递归解开，已渲染 HTML 不会
    二次转义；槽位不应出现在导语（导语是引导文字），故 ctx.slots 不回灌。
    """
    return inline_to_html(text.strip(), ctx)


#: 数学段内嵌 \fillin 被切成多段时，切点必须“自动闭合 + 重开”未配平的
#: 定界符（\left/\right 与 \big( 族）。否则形如
#:   \[\bm u=\sum_{k}\Big(\ \fillin[...]{2.4cm}[...]\ \Big)\bm v_k\]
#: 会被切成 "\bm u=\sum\Big( " 与 " \ \Big)\bm v_k" 两段，各自 KaTeX
#: 报 Expected ')'，学生版公式整块变源码。
DELIM_OPENERS = {
    "\\{", "\\lbrace", "\\langle", "\\lfloor", "\\lceil",
    "\\lvert", "\\lVert", "\\lbrack", "\\lgroup", "(", "[", "|", "\\|",
}
#: 带尺寸前缀的定界符：\bigl( → 闭合用 \bigr)，\big( → 闭合用 \big)
SIZED_OPEN_PREFIX = {"bigl": "bigr", "Bigl": "Bigr",
                     "biggl": "biggr", "Biggl": "Biggr",
                     "big": "big", "Big": "Big",
                     "bigg": "bigg", "Bigg": "Bigg"}
SIZED_CLOSE_PREFIX = {"bigr": "bigl", "Bigr": "Bigl",
                      "biggr": "biggl", "Biggr": "Biggl"}

RE_MATH_DELIM = re.compile(
    r"\\(left|right|middle)\s*(\\[a-zA-Z]+|\\[^a-zA-Z]|[^\sa-zA-Z])"
    r"|\\(bigl|Bigl|biggl|Biggl|bigr|Bigr|biggr|Biggr"
    r"|big|Big|bigg|Bigg)\s*(\\[a-zA-Z]+|\\[^a-zA-Z]|[^\sa-zA-Z])")


def _push_delim(stack, m):
    r"""登记一个数学定界符：开者入栈（记“重开串/闭合串”），闭者出栈。

    闭合串一律用**空定界符**（\right. / \bigr. 这类），既让左侧分段独立
    通过 KaTeX，又不额外画出多余的括号——左右两段拼起来仍是
    「( … 槽位 … )」的正常观感。
    """
    if m.group(1):                      # \left / \right / \middle
        kind, char = m.group(1), m.group(2)
        if kind == "middle":
            return
        if kind == "left":
            stack.append(("\\left" + char, "\\right."))
        elif stack:
            stack.pop()
        return
    prefix, char = m.group(3), m.group(4)
    if prefix in SIZED_CLOSE_PREFIX:
        if stack:
            stack.pop()
        return
    if prefix in SIZED_OPEN_PREFIX and (char in DELIM_OPENERS
                                       or prefix.endswith("l")):
        close_prefix = SIZED_OPEN_PREFIX[prefix]
        stack.append(("\\%s%s" % (prefix, char),
                      "\\%s." % close_prefix))
        return
    if stack:                           # 未登记形态的闭合符：容错出栈
        stack.pop()


def split_math_fillin(body, ctx, display=False):
    r"""拆分“数学段内嵌 \fillin”：数学正文 → 槽位 HTML → 数学正文…

    典型写法 $Hr = \fillin[{...}]{2.6cm}[...]$：\fillin 不是数学命令，
    整段交给 KaTeX 会报未定义命令并使公式与槽位同时丢失，故按顶层
    \fillin 位置切分（花括号深度 0 处才算顶层）。

    切点处若仍有未配平的定界符（\left( ... 尚未见到 \right)），左侧段
    自动补闭合符、右侧段自动重开——两段都能独立通过 KaTeX 严格校验。
    """
    out = []
    seg_start = 0
    prefix = ""            # 切点后需要重开的定界符串
    stack = []             # [(重开串, 闭合串)]
    i, n, depth = 0, len(body), 0

    def flush(end):
        seg = prefix + body[seg_start:end]
        if not seg.strip():
            return
        if stack:
            seg = seg + "".join(close for _, close in reversed(stack))
        out.append(math_span_html(seg, display))

    while i < n:
        c = body[i]
        if c == "\\":
            m = RE_CTRL.match(body, i)
            if m and m.group(1) == "fillin" and depth == 0:
                flush(i)
                i, slot_html = _convert_fillin(body, m.end(), ctx)
                out.append(slot_html)
                seg_start = i
                prefix = "".join(reopen for reopen, _ in stack)
                continue
            dm = RE_MATH_DELIM.match(body, i)
            if dm:
                _push_delim(stack, dm)
                i = dm.end()
                continue
            i = m.end() if m else i + 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth = max(0, depth - 1)
        i += 1
    flush(n)
    return "".join(out)


def _option_html(opt, ctx):
    r"""\fillin 选项呈现：以数学语境书写的选项走 KaTeX，纯文本走行内转换。"""
    s = opt.strip()
    if not s:
        return ""
    if "$" not in s and "\\" in s:
        return math_span_html(s)
    return inline_to_html(s, ctx)


def _convert_fillin(text, i, ctx):
    r"""解析 \fillin[答案]{宽度}[选项...] 并生成交互槽位 HTML。

    学生版可见形态：下划线空位 + 选项按钮组（点击即时红/绿）。
    正确性以 data-correct 标记（学生版可见文本不含答案文本）。
    """
    n = len(text)
    k = i
    while k < n and text[k] in " \t\n":
        k += 1
    answer = None
    if k < n and text[k] == "[":
        k, answer, ok = scan_bracket(text, k)
        if not ok:
            ctx.issues.append("\\fillin 答案参数未闭合")
            return k, '<span class="qc-slot qc-slot-broken" data-broken="1"></span>'
        while k < n and text[k] in " \t\n":
            k += 1
    width = ""
    if k < n and text[k] == "{":
        k, width, ok = scan_brace(text, k)
        if not ok:
            ctx.issues.append("\\fillin 宽度参数未闭合")
            return k, '<span class="qc-slot qc-slot-broken" data-broken="1"></span>'
        while k < n and text[k] in " \t\n":
            k += 1
    options = None
    if k < n and text[k] == "[":
        k, options, ok = scan_bracket(text, k)
        if not ok:
            ctx.issues.append("\\fillin 选项参数未闭合")
    ctx.slot_count += 1
    slot_id = "%s-s%d" % (ctx.slot_prefix, ctx.slot_offset + ctx.slot_count)
    opts = []
    if options is not None:
        opts = [o.strip() for o in check_numbering.split_options(options, "/")]
    slot = {"id": slot_id, "answer": (answer or "").strip(),
            "width": width.strip(), "options": opts}
    ctx.slots.append(slot)
    parts = ['<span class="qc-slot" data-slot="%s">' % html_escape(slot_id)]
    parts.append('<span class="qc-blank" style="min-width:%s"></span>'
                 % html_escape(width.strip() or "3em"))
    if opts:
        parts.append('<span class="qc-options" role="group" '
                     'aria-label="选择题选项">')
        ans_norm = norm_opt(answer)
        for o in opts:
            correct = "true" if (ans_norm and norm_opt(o) == ans_norm) else "false"
            parts.append(
                '<button type="button" class="qc-option" data-correct="%s">%s'
                '</button>' % (correct, _option_html(o, ctx)))
        parts.append("</span>")
    parts.append("</span>")
    return k, "".join(parts)


# ---------------------------------------------------------------------------
# 块级解析：sec*.tex → 卡片列表
# ---------------------------------------------------------------------------
class SecParser:
    """单个切片文件的卡片解析器（栈式状态机）。"""

    def __init__(self, sec_name, lines, seq_base=0):
        self.sec = sec_name
        self.lines = lines
        self.masked = normalize_block_structures(mask_comments(lines))
        self.cards = []
        self.issues = []
        self.in_probchain = False
        self.cur_question = None
        self.cur_dialogue = None
        self.section_card = None
        self.pending_lead = []
        self.seq_base = seq_base
        self._card_no = 0
        self.stem_open = False   # 当前文本是否属于题目题干区
        self.between_buf = []    # 题间区域文本（下一个题目的引导）
        self.pending_subhead = None  # 待挂载的二级小标题 HTML（\subsection*）

    # ---- 卡片工厂 ----
    def _take_subhead(self, card):
        """把待挂载的二级小标题 HTML 挂到 card 顶部（一次性消费）。

        题卡（kind=question）由 g==3 的 \\item 分支**内联构造**，不经
        new_card()；若只在 new_card() 里消费，\\subsection* 会顺延到本节
        之后第一张经 new_card() 建出的卡片——曾把「复合函数的高阶偏导数
        与变量替换」（sec2.tex:261）挂到本节结论卡而非起始题卡
        （验收 issue sec2-i09）。两处共用本方法，保证「标题跟着它后面
        的第一张卡片走」。
        """
        if self.pending_subhead:
            card["subhead_html"] = self.pending_subhead
            self.pending_subhead = None
        return card

    def new_card(self, kind, line):
        self._card_no += 1
        card = {"id": "%s-%02d" % (self.sec, self._card_no),
                "kind": kind, "section": self.sec,
                "seq": self.seq_base + len(self.cards) + 1,
                "source": "%s:%d" % (self.sec, line)}
        if self.pending_lead:
            lead = "".join(self.pending_lead).strip()
            if lead:
                ctx = InlineCtx(card["id"])
                card["lead_html"] = lead_to_html(lead, ctx)
                for msg in ctx.issues:
                    self.issues.append("%s:%d: %s" % (self.sec, line, msg))
            self.pending_lead = []
        self._take_subhead(card)
        self.cards.append(card)
        return card

    def finalize_question(self, end_line):
        q = self.cur_question
        if q is None:
            return
        where = q.get("source", q["id"])
        qid = q.get("qid")
        if not qid:
            self.issues.append(
                "%s: 题目块缺少 `%% qid: <稳定题ID>` 注释（卡片身份退化为 %s）"
                % (where, q["id"]))
        elif qid in getattr(self, "_qid_seen", {}):
            self.issues.append(
                "%s: qid “%s” 与 %s 重复（卡片身份必须全章唯一）"
                % (where, qid, self._qid_seen[qid]))
        else:
            if not hasattr(self, "_qid_seen"):
                self._qid_seen = {}
            self._qid_seen[qid] = where
        for env, field in TEACHER_ENVS.items():
            if not q.get(field):
                self.issues.append(
                    "%s: 题目 %s 缺少 %s 环境（该卡%s为空）"
                    % (where, qid or q["id"], env,
                       "参考解答" if env == "solution" else "教学要点"))
        # 题干缓冲 → stem_html（槽位编号接续已登记的槽位，保证全题唯一）
        if q.get("_stem"):
            ctx = InlineCtx(q["id"], len(q.get("slots", [])))
            stem = inline_to_html("".join(q["_stem"]).strip(), ctx)
            for msg in ctx.issues:
                self.issues.append("%s: %s" % (where, msg))
            q["stem_html"] = stem
            q["slots"].extend(ctx.slots)
            del q["_stem"]
        self.cur_question = None

    def parse(self):
        text = "\n".join(self.masked)
        line_starts = []
        pos = 0
        for ln in self.masked:
            line_starts.append(pos)
            pos += len(ln) + 1

        def line_of(idx):
            lo, hi = 0, len(line_starts) - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if line_starts[mid] <= idx:
                    lo = mid
                else:
                    hi = mid - 1
            return lo + 1

        # ---- 注释标记预扫描（qid / 难度 / dialogue 绑定）----
        meta_at_line = {}
        for lineno, raw in enumerate(self.lines, 1):
            s = raw.strip()
            if not s.startswith("%"):
                continue
            m = RE_QID_META.match(s)
            if m:
                meta = {"qid": m.group(1)}
                rest = m.group(2) or ""
                md = re.search(r"难度:\s*([^\s|]+)", rest)
                if md:
                    meta["difficulty"] = md.group(1)
                meta_at_line[lineno] = meta
                continue
            mdd = RE_DIALOGUE_LINE.match(s)
            if mdd:
                meta_at_line[lineno] = {"dialogue_qid": mdd.group(1)}

        stack = []   # 帧: [env, start_line, buf(list), meta(dict)]

        def top():
            return stack[-1] if stack else None

        def route_append(s):
            """文本路由：子题/列表项 → 题干/题间 → 导语缓冲区。"""
            fr = top()
            if fr is None:
                self.pending_lead.append(s)
                return
            meta = fr[3]
            if meta.get("cur_part") is not None:
                meta["cur_part"]["buf"].append(s)
            elif meta.get("cur_item") is not None:
                meta["cur_item"]["buf"].append(s)
            elif meta.get("probchain"):
                # probchain 直属文本：题干开放期归题干，否则归题间引导
                if self.stem_open and self.cur_question is not None:
                    self.cur_question.setdefault("_stem", []).append(s)
                elif self.cur_question is not None and "\\selfcheck" in s:
                    # 容错支持：若 \selfcheck 写在 \end{teacherNote} 之后，仍正确归属于当前题目卡片
                    self.cur_question.setdefault("_stem", []).append(s)
                else:
                    self.between_buf.append(s)
            else:
                fr[2].append(s)

        def close_cur_part(fr, lineno):
            meta, q = fr[3], self.cur_question
            part = meta.get("cur_part")
            if part is None:
                return
            meta["cur_part"] = None
            if q is None:
                return
            ctx = InlineCtx(q["id"], len(q.get("slots", [])))
            html = inline_to_html("".join(part["buf"]).strip(), ctx)
            for msg in ctx.issues:
                self.issues.append("%s:%d: %s" % (self.sec, lineno, msg))
            q["parts"].append({"label": part["label"], "html": html})
            for s in ctx.slots:
                q["slots"].append(s)

        def close_cur_item(fr):
            meta = fr[3]
            item = meta.get("cur_item")
            if item is None:
                return
            meta["cur_item"] = None
            # 槽位归属：items_mode（知识/结论卡列表）→ 该卡片；
            # 题内 \item 子列表（sec1-05/sec3-08 的"选代表元试算" bullet）
            # → 当前题目卡。二者都必须把 ctx.slots 回灌，否则 HTML 渲染出
            # 选项组而 cards.json 牌组不登记 → check_html「选项组 69 个与
            # 牌组槽位 66 个不一致」，且 data-slot 退化为重复的 item-sN。
            card = meta.get("card")
            if card is not None:
                owner_id = card.get("id") or "item"
                slot_list = card.setdefault("slots", [])
            else:
                q = self.cur_question
                owner_id = q["id"] if q else "item"
                slot_list = q["slots"] if q is not None else None
            ctx = InlineCtx(owner_id,
                            len(slot_list) if slot_list is not None else 0)
            html = inline_to_html("".join(item["buf"]).strip(), ctx)
            for msg in ctx.issues:
                self.issues.append("%s:%s(item): %s" % (self.sec, item.get(
                    "line", "?"), msg))
            meta.setdefault("items", []).append(html)
            if slot_list is not None:
                for s in ctx.slots:
                    slot_list.append(s)

        prev_end = 0
        for m in RE_TOKEN.finditer(text):
            idx = m.start()
            if idx > prev_end:
                route_append(text[prev_end:idx])
            prev_end = m.end()
            g = m.lastindex

            if g == 1:  # \begin{env}
                env = m.group(1)
                if env not in BLOCK_ENVS:
                    route_append(m.group(0))
                    continue
                k = m.end()
                opt = None
                while k < len(text) and text[k] in " \t\n":
                    k += 1
                if k < len(text) and text[k] == "[":
                    k, opt, _ok = scan_bracket(text, k)
                fr = [env, line_of(idx), [], {}]
                stack.append(fr)
                meta = fr[3]
                if env == "probchain":
                    self.in_probchain = True
                    meta["probchain"] = True
                elif env in LIST_ENVS:
                    parent = stack[-2][3] if len(stack) >= 2 else {}
                    legacy_series = bool(opt and "series=probchain" in opt)
                    legacy_resume = bool(opt and "resume=probchain" in opt)
                    if parent.get("items_mode"):
                        # 知识卡/结论卡内的列表：条目直接进入卡片
                        meta["items_mode"] = True
                        meta["card"] = parent.get("card")
                    elif legacy_series:
                        # 旧写法题链起点：等价 probchain
                        self.in_probchain = True
                        meta["probchain"] = True
                    elif legacy_resume or parent.get("probchain"):
                        # probchain 直系列表（或旧写法续号）→ 子题收集
                        q = self.cur_question
                        if q is not None and not q.get("parts_opened"):
                            q["parts_opened"] = True
                            meta["parts"] = True
                        else:
                            meta["list"] = True
                    else:
                        meta["list"] = True
                elif env in DIALOG_ENVS:
                    card = self.new_card("dialogue", fr[1])
                    if opt and opt.strip():
                        card["title"] = opt.strip()
                    if env == "exampledialogue":
                        # 绑定注释在 \begin 之后数行内（% dialogue: qid=...）
                        for ln in range(fr[1], min(fr[1] + 3,
                                                    len(self.lines)) + 1):
                            mm = meta_at_line.get(ln)
                            if mm and "dialogue_qid" in mm:
                                card["bind_qid"] = mm["dialogue_qid"]
                                break
                    meta["card"] = card
                    self.cur_dialogue = card
                elif env in KNOWLEDGE_ENVS:
                    card_type = "knowledge" if env == "microknowledge" else ("hint" if env == "hintbox" else "conclusion")
                    card = self.new_card(card_type, fr[1])
                    if opt and opt.strip():
                        card["title"] = opt.strip()
                    elif env == "hintbox":
                        card["title"] = "解题指引与按需提示"
                    card.setdefault("items_html", [])
                    meta["card"] = card
                    meta["items_mode"] = True
                elif env in TEACHER_ENVS:
                    meta["teacher_env"] = env
                prev_end = max(prev_end, k)

            elif g == 2:  # \end{env}
                env = m.group(2)
                if env not in BLOCK_ENVS:
                    route_append(m.group(0))
                    continue
                k = len(stack) - 1
                while k >= 0 and stack[k][0] != env:
                    k -= 1
                if k < 0:
                    self.issues.append("%s:%d: \\end{%s} 没有配对的 \\begin"
                                       % (self.sec, line_of(idx), env))
                    continue
                while len(stack) - 1 > k:
                    fr = stack.pop()
                    if fr[3].get("parts"):
                        close_cur_part(fr, fr[1])
                    elif fr[3].get("items_mode") or fr[3].get("list"):
                        close_cur_item(fr)
                        self._flush_list(fr, stack)
                fr = stack.pop()
                meta = fr[3]
                content = "".join(fr[2])
                if meta.get("teacher_env"):
                    q = self.cur_question
                    field = TEACHER_ENVS[meta["teacher_env"]]
                    self.stem_open = False  # 教师内容结束 → 题干区关闭
                    if q is None:
                        self.issues.append(
                            "%s:%d: %s 出现在题目块之外（内容已忽略）"
                            % (self.sec, fr[1], env))
                    else:
                        ctx = InlineCtx(q["id"], len(q.get("slots", [])))
                        q[field] = inline_to_html(content.strip(), ctx)
                        for msg in ctx.issues:
                            self.issues.append("%s:%d: %s"
                                               % (self.sec, fr[1], msg))
                        for s in ctx.slots:
                            q["slots"].append(s)
                elif meta.get("parts"):
                    close_cur_part(fr, fr[1])
                    # 题干区保持开放：嵌套子题列表只是当前题目题干的一部分，
                    # \end{enumerate} 之后到下一个 \item 之前的文本仍是题干
                    # 续文（含 \ansspace 与 \fillin）。曾在此处无条件
                    # stem_open=False，导致续文被降级成题间引导、其中的
                    # \fillin 槽位不登记（HTML 渲染出选项组而 cards.json
                    # 无槽位 → check_html 槽位契约不一致，属静默内容丢失）。
                elif meta.get("items_mode") or meta.get("list"):
                    close_cur_item(fr)
                    self._flush_list(fr, stack)
                    # 知识/结论卡的非列表直排内容 → body_html
                    card = meta.get("card")
                    if card is not None and not card.get("items_html") \
                            and content.strip():
                        ctx = InlineCtx(card["id"],
                                        len(card.get("slots", [])))
                        card["body_html"] = inline_to_html(content.strip(),
                                                          ctx)
                        for msg in ctx.issues:
                            self.issues.append("%s:%d: %s"
                                               % (self.sec, fr[1], msg))
                        for s in ctx.slots:
                            card.setdefault("slots", []).append(s)
                elif meta.get("probchain"):
                    # A8：probchain 帧自身的裸缓冲 fr[2] 必须被消费。
                    # 进入这里的场景：probchain 内**第二个**顶层 enumerate
                    # （此时 q["parts_opened"] 已 True → :1104 落 meta["list"]）
                    # 关闭时经 _flush_list 把已渲染 HTML 回灌到父帧，而父帧是
                    # probchain、其 cur_part/cur_item 均为 None，于是落到
                    # fr[2]（_flush_list :1360）。旧实现只处理 _stem /
                    # between_buf / pending_lead，从不读 fr[2] → 整段题干
                    # （含 \fillin 与选项组）静默消失，而 \item 侧漏已经把槽位
                    # 注册进 q["slots"]：卡片留下**孤儿槽位**，check_html 的
                    # 「选项组 N 个与牌组槽位 M 个不一致」即由此而来。
                    # 处置与 route_append 的 probchain 直属文本口径一致：
                    # 题干开放期归当前题 _stem，否则归题间引导。
                    leftover = content.strip()
                    if leftover:
                        if self.stem_open and self.cur_question is not None:
                            self.cur_question.setdefault("_stem", []).append(leftover)
                        elif self.cur_question is not None:
                            self.between_buf.append(leftover)
                        else:
                            self.pending_lead.append(leftover)
                    self.finalize_question(fr[1])
                    self.in_probchain = False
                    self.stem_open = False
                    if self.between_buf:
                        self.pending_lead.append("".join(self.between_buf))
                        self.between_buf = []
                # dialogue/knowledge 卡：speakers/items 已增量写入

            elif g == 3:  # \item
                fr = top()
                if fr is None:
                    self.issues.append("%s:%d: \\item 出现在任何环境之外"
                                       % (self.sec, line_of(idx)))
                elif fr[3].get("probchain"):
                    self.finalize_question(line_of(idx))
                    q = {"id": None, "kind": "question", "section": self.sec,
                         "parts": [], "slots": [], "ansspace_count": 0,
                         "practice_mode": "guided"}
                    q["source_line"] = line_of(idx)
                    q["source"] = "%s:%d" % (self.sec, q["source_line"])
                    mm = meta_at_line.get(q["source_line"])
                    if mm and "qid" in mm:
                        q["qid"] = mm["qid"]
                        q["difficulty"] = mm.get("difficulty")
                    else:
                        for ln in range(q["source_line"] - 1,
                                        max(0, q["source_line"] - 8), -1):
                            mm2 = meta_at_line.get(ln)
                            if mm2 and "qid" in mm2:
                                q["qid"] = mm2["qid"]
                                q["difficulty"] = mm2.get("difficulty")
                                break
                    self._card_no += 1
                    q["id"] = "%s-%02d" % (self.sec, self._card_no)
                    q["seq"] = self.seq_base + len(self.cards) + 1
                    lead_parts = []
                    if self.pending_lead:
                        lead_parts.append("".join(self.pending_lead).strip())
                        self.pending_lead = []
                    if self.between_buf:
                        lead_parts.append("".join(self.between_buf).strip())
                        self.between_buf = []
                    lead = " ".join(x for x in lead_parts if x)
                    if lead:
                        lctx = InlineCtx(q["id"])
                        q["lead_html"] = lead_to_html(lead, lctx)
                        for msg in lctx.issues:
                            self.issues.append("%s:%d: %s"
                                               % (self.sec, q["source_line"], msg))
                    self.stem_open = True
                    # 题卡不经 new_card()，须在此消费待挂载的二级小标题，
                    # 否则它会顺延到后面第一张经 new_card() 建出的卡片。
                    self._take_subhead(q)
                    self.cards.append(q)
                    self.cur_question = q
                elif fr[3].get("parts"):
                    q = self.cur_question
                    close_cur_part(fr, line_of(idx))
                    if q is not None:
                        fr[3]["cur_part"] = {
                            "label": _part_label(len(q["parts"])),
                            "buf": [], "line": line_of(idx)}
                elif fr[3].get("items_mode") or fr[3].get("list"):
                    close_cur_item(fr)
                    fr[3]["cur_item"] = {"buf": [], "line": line_of(idx)}
                else:
                    route_append("\\item ")

            elif g == 4:  # \section*{title}
                self.finalize_question(line_of(idx))
                ctx = InlineCtx("sec")
                card = self.new_card("section", line_of(idx))
                card["title_html"] = inline_to_html(m.group(4).strip(), ctx)
                for msg in ctx.issues:
                    self.issues.append("%s:%d: %s"
                                       % (self.sec, line_of(idx), msg))
                self.section_card = card

            elif g == 9:  # \subsection*{title} → 卡片内二级小标题
                self.finalize_question(line_of(idx))
                ctx = InlineCtx("sub")
                html = inline_to_html(m.group(9).strip(), ctx)
                for msg in ctx.issues:
                    self.issues.append("%s:%d: %s"
                                       % (self.sec, line_of(idx), msg))
                # 与 \section* 不同：不新建节卡（节卡的罗马数字编号由
                # \section* 独占，二级小标题不参与编号），只挂到紧随其后的
                # 卡片顶部，学生版/教师版都能看到同一层级结构。
                # 若当前已处在某个块级环境内（知识卡/题面里的小标题），
                # 则原位置回灌已渲染 HTML，避免标题被挪到环境之外。
                if stack:
                    route_append("\n\n" + rawhtml_wrap(
                        '<h3 class="qc-subhead">%s</h3>' % html) + "\n\n")
                else:
                    self.pending_subhead = html

            elif g == 5:  # \qtype{...}
                if self.cur_question is not None:
                    self.cur_question["qtype"] = m.group(5).strip()

            elif g == 6:  # \practicemode{...}
                if self.cur_question is not None:
                    self.cur_question["practice_mode"] = m.group(6).strip()

            elif g == 7:  # \speaker{R}{T}
                card = self.cur_dialogue
                k = m.end()
                role = body = ""
                ok1 = ok2 = False
                while k < len(text) and text[k] in " \t\n":
                    k += 1
                if k < len(text) and text[k] == "{":
                    k, role, ok1 = scan_brace(text, k)
                    while k < len(text) and text[k] in " \t\n":
                        k += 1
                    if k < len(text) and text[k] == "{":
                        k, body, ok2 = scan_brace(text, k)
                prev_end = max(prev_end, k)
                if not (ok1 and ok2):
                    self.issues.append("%s:%d: \\speaker 参数不完整"
                                       % (self.sec, line_of(idx)))
                    continue
                ctx = InlineCtx("dlg")
                html = inline_to_html(body.strip(), ctx)
                for msg in ctx.issues:
                    self.issues.append("%s:%d: %s"
                                       % (self.sec, line_of(idx), msg))
                entry = {"role_html": inline_to_html(role.strip(), ctx),
                         "html": html, "teacher_only": ctx.teacher_only}
                if card is not None:
                    card.setdefault("speakers", []).append(entry)
                else:
                    self.issues.append("%s:%d: \\speaker 出现在对话环境之外"
                                       % (self.sec, line_of(idx)))

        if prev_end < len(text):
            route_append(text[prev_end:])
        self.finalize_question(len(self.lines) or 0)
        for fr in stack:
            self.issues.append("%s:%d: 环境 %s 到文件末尾未闭合"
                               % (self.sec, fr[1], fr[0]))
        # 残留导语挂到节卡（或生成尾卡）
        if self.pending_lead:
            lead = "".join(self.pending_lead).strip()
            if lead:
                lctx = InlineCtx(self.section_card["id"] if self.section_card
                                 is not None else self.sec)
                lead_html = lead_to_html(lead, lctx)
                for msg in lctx.issues:
                    self.issues.append("%s:%d: %s"
                                       % (self.sec, len(self.lines) or 0, msg))
                if self.section_card is not None and \
                        not self.section_card.get("lead_html"):
                    self.section_card["lead_html"] = lead_html
                else:
                    card = self.new_card("section", len(self.lines) or 0)
                    card["lead_html"] = lead_html
        return self.cards

    def _flush_list(self, fr, stack):
        """列表帧关闭：把 items 渲染为 <ol>，路由到父层文本流。"""
        meta = fr[3]
        items = meta.get("items", [])
        if not items:
            return
        html = '<ol class="qc-sublist">%s</ol>' % "".join(
            "<li>%s</li>" % it for it in items)
        card = meta.get("card")
        if meta.get("items_mode") and card is not None:
            card["items_html"].extend(items)
            return
        # 已渲染 HTML 回灌文本缓冲区：必须走 rawhtml 占位符，否则父层收尾时
        # 会对整段再做一次 inline_to_html → 二次转义，页面上出现
        # “&lt;span class="qc-math"&gt;” 之类的可见乱码（本缺陷即由此产生）。
        raw = rawhtml_wrap(_unwrap_rawhtml(html))
        parent = stack[-1] if stack else None
        if parent is not None:
            pmeta = parent[3]
            if pmeta.get("cur_part") is not None:
                pmeta["cur_part"]["buf"].append(raw)
            elif pmeta.get("cur_item") is not None:
                pmeta["cur_item"]["buf"].append(raw)
            else:
                parent[2].append(raw)
        else:
            self.pending_lead.append(raw)


def _part_label(n):
    """二级子题标签：(a), (b), ...（与 LaTeX enumerate,2 一致）。"""
    label = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        label = chr(ord("a") + r) + label
    return "(%s)" % label


# ---------------------------------------------------------------------------
# 项目级装配
# ---------------------------------------------------------------------------
def sec_inputs(project):
    r"""按 main.tex 的 \input 顺序返回切片文件名；无 main.tex 时按编号排序。"""
    project = os.path.abspath(project)
    main = os.path.join(project, "main.tex")
    names = []
    if os.path.exists(main):
        with open(main, encoding="utf-8", errors="replace") as f:
            for m in RE_INPUT.finditer(strip_comment(f.read())):
                name = m.group(1).strip()
                if re.match(r"sec[^/\\]*(\.tex)?$", name):
                    names.append(name if name.endswith(".tex")
                                 else name + ".tex")
    if not names and os.path.isdir(project):
        names = sorted((f for f in os.listdir(project)
                        if re.fullmatch(r"sec.*\.tex", f)
                        and f != "sec_template.tex"),
                       key=lambda n: (int(re.search(r"(\d+)", n).group(1))
                                      if re.search(r"(\d+)", n) else 0, n))
    return [n for n in names if os.path.exists(os.path.join(project, n))]


def load_main_title(project):
    """从 config.yaml 读取 main_title（无则退化学案）。"""
    cfg = os.path.join(project, "config.yaml")
    if os.path.exists(cfg):
        with open(cfg, encoding="utf-8", errors="replace") as f:
            m = RE_MAIN_TITLE.search(f.read())
        if m:
            v = m.group(1).strip()
            if v[:1] in ('"', "'") and v.rfind(v[0]) > 0:
                v = v[1:v.rfind(v[0])]
            return v.strip()
    return "自学案"


def parse_project(project):
    """解析项目目录 → (deck dict, issues list)。"""
    token = _CURRENT_PROJECT.set(os.path.abspath(project))
    try:
        return _parse_project(project)
    finally:
        _CURRENT_PROJECT.reset(token)


def _parse_project(project):
    project = os.path.abspath(project)
    secs = sec_inputs(project)
    issues = []
    if not secs:
        issues.append("未发现任何 sec*.tex（main.tex 未装配切片）")
    cards = []
    seq = 0
    for name in secs:
        with open(os.path.join(project, name), encoding="utf-8",
                  errors="replace") as f:
            lines = f.read().splitlines()
        parser = SecParser(os.path.splitext(name)[0], lines, seq_base=seq)
        sec_cards = parser.parse()
        seq += len(sec_cards)
        cards.extend(sec_cards)
        issues.extend(parser.issues)
    deck = {
        "schema": DECK_SCHEMA,
        "title": load_main_title(project),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source_files": secs,
        "cards": cards,
    }
    deck["counts"] = _deck_counts(cards)
    return deck, issues


def _deck_counts(cards):
    return {
        "cards": len(cards),
        "sections": sum(1 for c in cards if c["kind"] == "section"),
        "questions": sum(1 for c in cards if c["kind"] == "question"),
        "dialogues": sum(1 for c in cards if c["kind"] == "dialogue"),
        "knowledge": sum(1 for c in cards
                         if c["kind"] in ("knowledge", "conclusion")),
        "slots": sum(len(c.get("slots", [])) for c in cards),
        "solutions": sum(1 for c in cards if c.get("solution_html")),
        "teacher_notes": sum(1 for c in cards if c.get("teacher_note_html")),
    }


def validate_deck(deck):
    """牌组结构校验（卡片级硬约束）；返回问题列表（空 = 通过）。

    规则与 check_numbering.py 的切片级检查对应：
      1. qid 全章唯一（题目卡缺失 qid 记问题——卡片身份依赖 qid）；
      2. 每个题目卡恰好一个 solution 与一个 teacherNote；
      3. 每个槽位至少 3 个选项、参考答案（归一化后）是选项之一、选项不重复；
      4. 卡片 id 唯一；question 卡必须出现在某个 section 卡之后。
    """
    problems = []
    qid_seen = {}
    id_seen = set()
    seen_section = False
    for c in deck.get("cards", []):
        cid = c.get("id")
        where = c.get("source", cid)
        if not cid or cid in id_seen:
            problems.append("卡片 id 缺失或重复: %r" % cid)
        id_seen.add(cid)
        if c["kind"] == "question":
            if not seen_section:
                problems.append("%s: 题目卡出现在任何节标题链 HTML 之前（缺 \\section*）"
                                % where)
            qid = c.get("qid")
            if not qid:
                problems.append("%s: 题目卡缺少 qid（卡片稳定身份缺失）" % where)
            elif qid in qid_seen:
                problems.append("%s: qid “%s” 与 %s 重复"
                                % (where, qid, qid_seen[qid]))
            else:
                qid_seen[qid] = where
            for field, label in (("solution_html", "参考解答"),
                                 ("teacher_note_html", "教学要点")):
                if not c.get(field):
                    problems.append("%s: 题目 %s 缺少%s"
                                    % (where, qid or cid, label))
            for s in c.get("slots", []):
                opts = s.get("options") or []
                if not s.get("answer"):
                    problems.append("%s: 槽位 %s 缺少参考答案"
                                    % (where, s.get("id")))
                    continue
                if len(opts) < 3:
                    problems.append("%s: 槽位 %s 只有 %d 个选项（至少 3 个）"
                                    % (where, s.get("id"), len(opts)))
                    continue
                norms = [norm_opt(o) for o in opts]
                if norm_opt(s["answer"]) not in norms:
                    problems.append("%s: 槽位 %s 的参考答案不在选项中"
                                    % (where, s.get("id")))
                dup = sorted({x for x in norms if norms.count(x) > 1})
                if dup:
                    problems.append("%s: 槽位 %s 的选项重复（%s）"
                                    % (where, s.get("id"), ", ".join(dup)))
        elif c["kind"] == "section":
            seen_section = True
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description="TeX 源 → 卡片牌组解析")
    ap.add_argument("project", nargs="?", default=".")
    ap.add_argument("--json", metavar="PATH", help="把牌组写入 PATH")
    ap.add_argument("--pretty", action="store_true", help="缩进输出 JSON")
    ap.add_argument("--no-persist", action="store_true",
                    help="不写任何 cards.json（只打印到 stdout，供只读查看）")
    args = ap.parse_args(argv)
    if not os.path.isdir(args.project):
        print("[tex2cards] 项目目录不存在: %s" % args.project)
        return 1
    deck, issues = parse_project(args.project)
    problems = validate_deck(deck)
    text = json.dumps(deck, ensure_ascii=False,
                      indent=2 if args.pretty else None)
    # A13：裸跑（不带 --json）只把牌组打印到 stdout，磁盘上的 cards.json 于是
    # 停留在上一次渲染的旧版本 → check_render H7 对账报 220≠223 / 660≠669，
    # 而排查时看 stdout 全是新数字，极易误判成门禁假阳性。现在裸跑一律顺手
    # 刷新 <project>/cards.json 这个规范产物位置，stdout 行为不变；
    # --json PATH 仍只写 PATH（显式优先），--no-persist 完全只读。
    target = args.json
    if not target and not args.no_persist:
        target = os.path.join(args.project, "cards.json")
    if target:
        parent = os.path.dirname(os.path.abspath(target))
        if parent and not os.path.isdir(parent):
            print("[tex2cards] 输出目录不存在: %s" % parent)
            return 1
        with open(target, "w", encoding="utf-8") as f:
            f.write(text)
        print("[tex2cards] 牌组已写入 %s（%d 张卡片）"
              % (target, len(deck["cards"])))
    else:
        print(text)
    for msg in issues:
        print("[tex2cards] [提示] %s" % msg)
    for p in problems:
        print("[tex2cards] [问题] %s" % p)
    if problems:
        print("[tex2cards] 牌组校验未通过（%d 个问题）" % len(problems))
        return 1
    print("[tex2cards] 通过：%d 张卡片（题目 %d，槽位 %d）"
          % (deck["counts"]["cards"], deck["counts"]["questions"],
             deck["counts"]["slots"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
