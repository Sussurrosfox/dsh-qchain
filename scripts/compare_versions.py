#!/usr/bin/env python3
# -*- coding: utf-8 -*-
TOOL_VERSION = "3.1"
r"""
compare_versions.py — 学生版/教师版一致性与防泄露对比检查 (PDF / HTML 双引擎支持)

检查项:
  1. 泄露扫描（硬失败）：学生版文本中不得出现教师版专属标记（【解】、【证明】、参考解答、教学要点等）。
  2. 疑似数学答案泄露（警告/人工复核）：从 sec*.tex 源中提取 \fillin 答案，检查是否在选项外泄露。
  3. 双版一致性（硬失败）：
     - PDF 模式：源文件 solution/teacherNote 数量与 student.log/teacher.log 的 SUMMARY 计数交叉核对。
     - HTML 模式：两版卡片页集合一致，教师版可见解答数 == 源计数，学生版可见解答数 == 0。
  4. 文本量与页数统计（诊断信息）。

A23 修正（v3.1）：HTML 侧泄露扫描过去把三类"设计上就该含答案"的落点当成疑似泄露，
24 条 review 全部为假阳性，`status=review` 又会让 build 节点 HALT 等人工复核：
  ① 选择题化填空的选项按钮 `<button class="qc-option" data-correct="true">`
     —— 正确答案按 design 就是其中一个可见选项；
  ② hidden 的 `qc-reveal qc-solution` 延迟发放揭示区；
  ③ 题干/知识卡正文里的固有短语（同一措辞在双版都出现，不是跨版本泄露）。
现在 ①② 由 evidence.ANSWER_REGION_CLASSES 在取可见文本时整体跳过，
③ 由 prose_index（源文本剔除 \fillin 答案位后的题面索引）降级为 info，
`--strict-answers` 仍可把 ③ 升级回 review。题干正文里出现不在选项中的答案
仍然照旧报 review——防泄露能力没有放松。

用法: python compare_versions.py [工作目录] [--format {both,pdf,html}] [选项]
退出码: 0=通过（含结构通过但有疑似答案项待复核）, 1=发现硬失败, 2=缺少依赖或输入。
"""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import evidence  # noqa: E402
import render_html  # noqa: E402
import check_numbering  # noqa: E402

DEFAULT_FORBID_CN = [
    "【解】", "【证明】", "【答】", "参考解答", "参考答案",
    "教学要点", "易错分析", "评分", "教师用书", "无提示练习",
]
DEFAULT_FORBID_EN = re.compile(r"\b(Solution|Answer|Proof)\b")
RE_SUMMARY = re.compile(r"\[problem-driven\] SUMMARY solution=(\d+),\s*teacherNote=(\d+),\s*fillin=(\d+)")
RE_ENV_TITLE = re.compile(r"\\begin\{(?:solution|teacherNote)\}\[([^\]]+)\]")
RE_QID = re.compile(r"(?m)^\s*%\s*qid:\s*([^\s%|]+)")


def mask_comments(text):
    out = []
    for line in text.splitlines():
        i = 0
        while True:
            j = line.find("%", i)
            if j < 0:
                out.append(line)
                break
            k = j - 1
            while k >= 0 and line[k] == "\\":
                k -= 1
            if (j - 1 - k) % 2 == 1:
                i = j + 1
            else:
                out.append(line[:j] + " " * (len(line) - j))
                break
    return "\n".join(out)


def suspect_issue_id(qid_or_source, norm, kind="fillin-answer-leak-suspect"):
    raw = "2|%s|%s|%s" % (kind, qid_or_source, norm)
    return "CMP-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def extract_fillin_answers(text):
    answers = []
    pos = 0
    while True:
        idx = text.find(r"\fillin", pos)
        if idx < 0:
            break
        i = idx + len(r"\fillin")
        while i < len(text) and text[i].isspace():
            i += 1
        if i < len(text) and text[i] == "[":
            depth = 1
            j = i + 1
            while j < len(text) and depth > 0:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == "[":
                    depth += 1
                elif text[j] == "]":
                    depth -= 1
                j += 1
            if depth == 0:
                answers.append(text[i + 1:j - 1])
                pos = j
                continue
        pos = idx + len(r"\fillin")
    return answers


def locate_fillin_answers(raw_text):
    masked = mask_comments(raw_text)
    qid_marks = [(m.start(), m.group(1)) for m in RE_QID.finditer(raw_text)]
    answers = extract_fillin_answers(masked)
    out = []
    pos = 0
    for raw in answers:
        i = masked.find(raw, pos)
        if i < 0:
            i = masked.find(raw)
        qid = None
        if i >= 0:
            pos = i + len(raw)
            before = [q for off, q in qid_marks if off <= i]
            qid = before[-1] if before else None
        out.append((raw, qid))
    return out


def strip_comments(text):
    out = []
    for line in text.splitlines():
        i = 0
        while True:
            j = line.find("%", i)
            if j < 0:
                out.append(line)
                break
            k = j - 1
            while k >= 0 and line[k] == "\\":
                k -= 1
            if (j - 1 - k) % 2 == 1:
                i = j + 1
            else:
                out.append(line[:j])
                break
    return "\n".join(out)


def normalize_answer(ans):
    s = strip_comments(ans)
    s = re.sub(r"\\[a-zA-Z]+", "", s)
    s = re.sub(r"[\s${}\[\]()_^\\]", "", s)
    return s


def extract_bracket_arg(text, start):
    if start >= len(text) or text[start] != "[":
        return None, start
    depth = 1
    j = start + 1
    while j < len(text) and depth > 0:
        if text[j] == "\\":
            j += 2
            continue
        if text[j] == "[":
            depth += 1
        elif text[j] == "]":
            depth -= 1
        j += 1
    if depth == 0:
        return text[start + 1:j - 1], j
    return None, start


def extract_brace_arg(text, start):
    if start >= len(text) or text[start] != "{":
        return None, start
    depth = 1
    j = start + 1
    while j < len(text) and depth > 0:
        if text[j] == "\\":
            j += 2
            continue
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
        j += 1
    if depth == 0:
        return text[start + 1:j - 1], j
    return None, start


def extract_fillin_entries(raw_text):
    text = mask_comments(raw_text)
    entries = []
    pos = 0
    while True:
        idx = text.find(r"\fillin", pos)
        if idx < 0:
            break
        i = idx + len(r"\fillin")
        while i < len(text) and text[i].isspace():
            i += 1
        ans_raw, i = extract_bracket_arg(text, i)
        while i < len(text) and text[i].isspace():
            i += 1
        w_raw, i = extract_brace_arg(text, i)
        while i < len(text) and text[i].isspace():
            i += 1
        opts_raw, i = extract_bracket_arg(text, i)
        entries.append((ans_raw, w_raw, opts_raw))
        pos = max(i, idx + len(r"\fillin"))
    return entries


def option_sequences(raw_text):
    """选项区域在成品文本里的字面形态（用于比对前先抹除选项区）。

    A23：PDF 侧 \fillin[答案]{宽度}[选项] 渲染成 `（甲／乙／丙）`（全角括号 +
    全角斜杠，见 render_smoke.py 的填空选项页判定），旧实现只吐半角
    `甲/乙/丙`，于是选项区从来没被抹掉过——正确答案按钮的文本原样留在
    学生版里，必然被泄露扫描命中。这里把常见字面形态全部列出。

    C2 红线保留：只抹"整个选项区"与单个**干扰项**，绝不单独抹本空正确
    选项文本——否则与正确选项同形的题干泄露会被一并抹掉（防泄露盲区）。
    """
    entries = extract_fillin_entries(raw_text)
    seqs = []
    for ans_raw, _w, opts_raw in entries:
        if not opts_raw:
            continue
        items = [re.sub(r"\s+", "", normalize_answer(x))
                 for x in check_numbering.split_options(opts_raw, "/") if x.strip()]
        if not items:
            continue
        for sep in ("/", "／"):
            joined = sep.join(items)
            if len(joined) >= 2:
                seqs.append(joined)
            for lp, rp in (("(", ")"), ("（", "）")):
                wrapped = lp + joined + rp
                if len(wrapped) >= 2:
                    seqs.append(wrapped)
        ans_norm = re.sub(r"\s+", "", normalize_answer(ans_raw or ""))
        for item in items:
            if len(item) >= 2 and item != ans_norm:
                seqs.append(item)
    return seqs


def option_skeletons(raw_text):
    r"""每道 \fillin 选项组的“字形骨架集合”，供选项区容错掩蔽用。

    事故复盘：选项掩蔽原先只按 `甲/乙/丙` 与 `（甲/乙/丙）` 的字面串整段
    replace。但 PDF 里数学选项会被渲染成真字形（`$W\ne\varnothing$` →
    `W≠∅`），而 normalize_answer 会把 `\ne\varnothing` 整段剥掉只剩 `W`，
    字面串因此永远匹配不上 → 选项区没被掩掉 → 选项里本来就印着的正确
    答案被判“疑似泄露”（3.1.1 学案 CMP-03c06c3d116d / CMP-c250671ef8ec
    两例即此，属假阳性，逼得人工复核）。

    这里改用“字形骨架”判等：只保留中日韩字与字母数字，逐项比对整组。
    C2 红线不放宽——仍然只抹**整个选项区**（成对的圆/全角括号 + 斜杠分隔
    且逐项对得上），绝不单独抹本空的正确选项文本。
    """
    out = []
    for _ans_raw, _w, opts_raw in extract_fillin_entries(raw_text):
        if not opts_raw:
            continue
        items = [re.sub(r"\s+", "", normalize_answer(x))
                 for x in check_numbering.split_options(opts_raw, "/") if x.strip()]
        if len(items) < 2:
            continue
        out.append(frozenset(_skeleton(normalize_answer(x)) for x in items))
    return out


def _skeleton(text):
    r"""去掉空白与一切非「字/字母/数字」字符，得到渲染无关的字形骨架。"""
    return re.sub(r"[^0-9A-Za-z\u3400-\u4dbf\u4e00-\u9fff]", "", text or "")


def _group_hits(parts, items):
    r"""整组选项与括号内分项的字形骨架匹配计数（容错：分项内混入排版噪声）。"""
    hits = 0
    for it in items:
        if not it:
            continue
        for p in parts:
            if p == it or (len(it) >= 2 and it in p):
                hits += 1
                break
    return hits


RE_OPTION_GROUP = re.compile(r"[（(]([^（）()]{1,300})[）)]")


def bracket_spans(text):
    r"""所有成对圆/全角括号区间 [(start, end, inner)]，**支持嵌套**。

    为什么必须支持嵌套：PDF 正文里选项组内是允许带括号的数学（实测
    `…gcd(a,b) 每个Wi都含0）…`）。原先用 `[^（）()]{1,300}` 的正则与
    「向左找最近开括号、遇闭括号即放弃」的扫描，都会被选项内容里的
    `(a,b)` 这类小括号带偏 → 选项区既掩不掉也认不出，正确选项再次被判
    疑似泄露（CMP-03c06c3d116d / CMP-c250671ef8ec 两例的真实形态）。
    这里改用栈式配对：每个闭括号与最近的未闭合开括号配成区间，内层区间
    也一并返回，调用方按「最小包含区间」或「合并覆盖」自行取用。
    """
    stack, spans = [], []
    for i, ch in enumerate(text or ""):
        if ch in "(（":
            stack.append(i)
        elif ch in ")）":
            if stack:
                start = stack.pop()
                spans.append((start, i + 1, (text or "")[start + 1:i]))
    return spans


def _smallest_span_containing(spans, idx):
    r"""包住 idx 的最小括号区间（最内层）；没有则返回 None。"""
    best = None
    for start, end, inner in spans:
        if start < idx < end - 1:
            if best is None or (end - start) < (best[1] - best[0]):
                best = (start, end, inner)
    return best


def mask_option_groups(text, skeleton_sets):
    r"""把学生版成品文本里的**整个选项区**抹成空（按字形骨架容错匹配）。"""
    if not skeleton_sets:
        return text
    sets = [s for s in skeleton_sets if s]
    spans = []
    for start, end, inner in bracket_spans(text):
        parts = [_skeleton(p) for p in re.split(r"[/／]", inner)]
        if len(parts) < 2:
            continue
        group = frozenset(p for p in parts if p)
        if any(group == s for s in sets):
            spans.append((start, end))
            continue
        # 容错：排版把后文并进了最后一个分项时，只要整组选项骨架都能在
        # 分项里找到（子串也算），仍认定是同一组选项区。
        for s in sets:
            if len(parts) >= len(s) and _group_hits(parts, s) == len(s):
                spans.append((start, end))
                break
    if not spans:
        return text
    # 合并重叠区间（外层区间覆盖内层），保证抹除不留缺口
    spans.sort()
    merged = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    out, last = [], 0
    for a, b in merged:
        if a < last:
            continue
        out.append(text[last:a])
        last = b
    out.append(text[last:])
    return "".join(out)


def option_groups(raw_text):
    r"""[(答案骨架, 整组选项骨架集合)]：判断“命中是否落在选项区内”的依据。

    为什么不能只靠字面串掩蔽：PDF 排版会把选项组与后文段落交错
    （实测 `（对加法和数乘封闭/非空/3.先算两个具体向量组的表出…Wi⊂W）`），
    整组字面串永远对不上，掩蔽必然失效。这里改用**结构证据**：
    命中位置若处在一对圆（全角）括号内，且该括号内以斜杠分隔、并且
    至少有两个分项与同一个 \\fillin 的选项骨架对上（答案 + 至少一个干扰项），
    就认定为“印在选项组里”——选项组本来就整组印在学生版上，属设计可见。
    """
    out = []
    for ans_raw, _w, opts_raw in extract_fillin_entries(raw_text):
        if not opts_raw:
            continue
        # 选项也必须先过 normalize_answer 再取骨架：直接对原文取骨架会把
        # `\bm`/`\varnothing` 当成字母留下来（→ “含bm0”），与渲染文本
        # 永远对不上，掩蔽再次失效。
        items = frozenset(
            _skeleton(normalize_answer(x))
            for x in check_numbering.split_options(opts_raw, "/")
            if _skeleton(normalize_answer(x)))
        if len(items) < 2:
            continue
        out.append((_skeleton(normalize_answer(ans_raw or "")), items))
    return out


UNTERMINATED_GROUP_SCAN = 400


def _option_region_parts(flat_text, idx):
    r"""命中所在的「选项区候选分项列表」，先走配对区间，再走截断兜底。

    第二档兜底的必要性：选项组在 PDF 里可能被分栏/换行切断，抽取文本中
    外层闭括号丢失（实测 `（对加法和数乘封闭/非空/ 3.先算…（矩阵乘法…`
    ——第三个选项与闭括号都在后文），此时按配对区间永远找不到。
    兜底只做「从最近的左括号起、按 / 切分」，且判定端仍要求 ≥2 项与同一道
    填空的选项骨架对上，因此不会把正文单蹦的答案洗白。
    """
    span = _smallest_span_containing(bracket_spans(flat_text), idx)
    if span:
        parts = [_skeleton(p) for p in re.split(r"[/／]", span[2])]
        parts = [p for p in parts if p]
        if len(parts) >= 2:
            return parts
    opener = -1
    for k in range(idx - 1, max(-1, idx - UNTERMINATED_GROUP_SCAN), -1):
        if flat_text[k] in "(（":
            opener = k
            break
    if opener < 0:
        return []
    tail = flat_text[opener + 1:opener + 1 + UNTERMINATED_GROUP_SCAN]
    close = [tail.find(c) for c in ")）" if tail.find(c) >= 0]
    if close:
        tail = tail[:min(close)]
    parts = [_skeleton(p) for p in re.split(r"[/／]", tail)]
    return [p for p in parts if p]


def inside_option_group(flat_text, idx, hit_norm, groups):
    r"""命中 idx 是否落在「同一道填空的选项组」括号内（结构证据，非字面串）。

    括号配对按嵌套处理：选项正文里允许出现 `(a,b)` 这类小括号（实测
    `…gcd(a,b) 每个Wi都含0）…`），旧的「遇闭括号即放弃」扫描会把这类
    命中误判为正文泄露。这里取「包住命中的最内层括号区间」，再要求区间内
    以斜杠分成 ≥2 项、且有 ≥2 项与同一道 \\fillin 的选项骨架对上（答案 +
    至少一个干扰项）——C2 红线不放宽：括号里只有答案本身仍不算选项区。
    """
    hit_skel = _skeleton(hit_norm)
    if not hit_skel or idx < 0 or idx >= len(flat_text):
        return False
    parts = _option_region_parts(flat_text, idx)
    if len(parts) < 2:
        return False
    for ans_skel, items in groups:
        if not ans_skel or ans_skel != hit_skel:
            continue
        if _group_hits(parts, items) >= 2:
            return True
    return False


def any_inside_option_group(flat_text, hit_norm, groups):
    r"""页面上**任一**出现位置落在选项组括号内即认定「设计可见」。

    为什么必须遍历所有出现位置：泄露扫描用的是**掩蔽后**的页面文本，而掩蔽
    本身已经把大部分选项组抹掉了，只剩个别「闭括号被分栏/换行切断」的残组
    （实测 `（对加法和数乘封闭//（矩阵乘法…`）。若只取 `flat_text.find(norm)`
    那一处，很可能取到正文里另一处同名命中 → 结构证据判定在错误位置失效，
    假阳性又回来了。所以这里逐处尝试，命中任一即判可见。
    """
    if not hit_norm or not flat_text:
        return False
    start = 0
    while True:
        idx = flat_text.find(hit_norm, start)
        if idx < 0:
            return False
        if inside_option_group(flat_text, idx, hit_norm, groups):
            return True
        start = idx + 1


def prose_index(raw_text):
    """A23：题面自身文本的归一化索引（剔除 \\fillin 的答案位与选项位之后）。

    答案串若仍能在题面里找到，说明它是题目/知识卡的固有措辞（双版都有），
    不是"学生版泄露了教师版内容"——这一类应降级为 info，而不是每轮都
    触发 review → HALT → 人工复核。剔除答案位是必需的：否则每个答案
    都因为自己的 \\fillin[...] 参数而"出现在题面里"，索引失去判别力。
    """
    masked = mask_comments(raw_text)
    out, i, n = [], 0, len(masked)
    while i < n:
        idx = masked.find(r"\fillin", i)
        if idx < 0:
            out.append(masked[i:])
            break
        out.append(masked[i:idx])
        j = idx + len(r"\fillin")
        while j < n and masked[j].isspace():
            j += 1
        if j < n and masked[j] == "[":
            depth, k = 1, j + 1
            while k < n and depth > 0:
                if masked[k] == "\\":
                    k += 2
                    continue
                if masked[k] == "[":
                    depth += 1
                elif masked[k] == "]":
                    depth -= 1
                k += 1
            if depth == 0:
                j = k
        # 跳过可选的 {宽度} 与 [选项] 参数，只保留题面正文
        while j < n and masked[j] in " \t":
            j += 1
        if j < n and masked[j] == "{":
            depth, k = 1, j + 1
            while k < n and depth > 0:
                if masked[k] == "\\":
                    k += 2
                    continue
                if masked[k] == "{":
                    depth += 1
                elif masked[k] == "}":
                    depth -= 1
                k += 1
            if depth == 0:
                j = k
        while j < n and masked[j].isspace():
            j += 1
        if j < n and masked[j] == "[":
            _opts, j = extract_bracket_arg(masked, j)
        i = j
    return normalize_answer("".join(out))


def sec_sources(workdir):
    try:
        names = sorted(os.listdir(workdir))
    except OSError:
        return []
    return [n for n in names
            if re.fullmatch(r"sec.*\.tex", n) and n != "sec_template.tex"]


def find_hits(pages, needle):
    hits = []
    for pno, text in enumerate(pages, 1):
        idx = text.find(needle)
        if idx >= 0:
            start = max(0, idx - 20)
            end = min(len(text), idx + len(needle) + 20)
            hits.append((pno, text[start:end]))
    return hits


def find_hits_re(pages, pattern):
    hits = []
    for pno, text in enumerate(pages, 1):
        m = pattern.search(text)
        if m:
            start = max(0, m.start() - 20)
            end = min(len(text), m.end() + 20)
            hits.append((pno, text[start:end]))
    return hits


def count_visible_blocks(html_text, cls_fragment):
    blocks = re.findall(r'<div class="[^"]*%s[^"]*"([^>]*)>' % re.escape(cls_fragment), html_text)
    return sum(1 for attrs in blocks if "hidden" not in attrs)


# =============================================================================
#  PDF 检查器 (依赖 pdftotext)
# =============================================================================

def pdf_pages_text(pdf):
    r = subprocess.run(["pdftotext", pdf, "-"], capture_output=True)
    if r.returncode != 0:
        return None
    raw = r.stdout.decode("utf-8", errors="replace")
    pages = raw.split("\x0c")
    if pages and not pages[-1].strip():
        pages.pop()
    return pages


def compare_pdf_version(workdir, args, report, src_texts, raw_texts, forbid):
    stu_pdf = os.path.join(workdir, "student.pdf")
    tea_pdf = os.path.join(workdir, "teacher.pdf")
    if not (os.path.exists(stu_pdf) and os.path.exists(tea_pdf)):
        return ["缺少 student.pdf 或 teacher.pdf"]

    report["pdf_sha256"] = {
        "student": evidence.sha256_file(stu_pdf),
        "teacher": evidence.sha256_file(tea_pdf)
    }

    if not shutil.which("pdftotext"):
        if args.diagnostic:
            print("[compare] [跳过] 缺少 pdftotext，跳过 PDF 文本提取对比")
            return []
        return ["系统未安装 pdftotext，无法执行 PDF 文本抽取对比"]

    stu_pages = pdf_pages_text(stu_pdf)
    tea_pages = pdf_pages_text(tea_pdf)
    if stu_pages is None or tea_pages is None:
        return ["pdftotext 抽取文本失败"]

    report["evidence"]["pdf_text_sha256"] = {
        "student": hashlib.sha256("\n".join(stu_pages).encode("utf-8")).hexdigest(),
        "teacher": hashlib.sha256("\n".join(tea_pages).encode("utf-8")).hexdigest()
    }

    problems = []

    # 1. 禁用词检查
    for w in forbid:
        hits = find_hits(stu_pages, w)
        for pno, ctx in hits:
            problems.append("学生版 PDF 第 %d 页出现禁用标记 “%s”: …%s…" % (pno, w, ctx))

    if "EN" not in args.allow:
        for pno, ctx in find_hits_re(stu_pages, DEFAULT_FORBID_EN):
            problems.append("学生版 PDF 第 %d 页出现英文教师标记: …%s…" % (pno, ctx))

    # 2. 答案泄漏检查
    if not args.no_answer_check:
        seen, answers = set(), []
        # C2：短答案不再静默跳过——单独记账，默认记 info（短串误报率高），
        # --strict-answers 下升级为 review 待复核，绝不不留痕迹。
        seen_short, short_answers = set(), []
        opt_seqs = set()
        opt_sets, opt_groups = [], []
        prose = {}
        for fname in src_texts:
            for raw, qid in locate_fillin_answers(raw_texts[fname]):
                norm = normalize_answer(raw)
                if norm and len(norm) < args.answer_min_len:
                    if norm not in seen_short:
                        seen_short.add(norm)
                        short_answers.append((raw.strip(), norm, qid, fname))
                    continue
                if len(norm) >= args.answer_min_len and norm not in seen:
                    seen.add(norm)
                    answers.append((raw.strip(), norm, qid, fname))
            opt_seqs.update(option_sequences(raw_texts[fname]))
            opt_sets.extend(option_skeletons(raw_texts[fname]))
            opt_groups.extend(option_groups(raw_texts[fname]))
            prose[fname] = prose_index(raw_texts[fname])

        # 先做整组结构掩蔽、再抹单项：顺序反了会先把干扰项抹掉，
        # 剩下的残组永远对不上整组骨架（3.1.1 学案假阳性的直接成因）。
        # plain_pages 保留**掩蔽前**的页面文本：选项区结构证据必须在原始
        # 文本上判定，否则掩蔽自己把证据抹掉（残组 `（答案//` → 只剩 1 项
        # 对上 → 假阳性复活）。
        plain_pages = [re.sub(r"\s+", "", p) for p in stu_pages]
        pages = [mask_option_groups(p, opt_sets) for p in plain_pages]
        for seq in sorted(opt_seqs, key=len, reverse=True):
            pages = [p.replace(seq, "") for p in pages]

        for raw, norm, qid, fname in short_answers:
            report["issues"].append({
                "severity": "review" if args.strict_answers else "info",
                "issue_id": suspect_issue_id(qid or fname, norm, "pdf-short-answer-unchecked"),
                "kind": "pdf-short-answer-unchecked",
                "qid": qid,
                "location": None,
                "message": ("答案 “%s” 归一化后仅 %d 字符，低于 answer-min-len=%d，"
                            "未参与泄露全文比对（短串误报率高）；--strict-answers "
                            "可将其升级为待复核疑似项" % (raw[:30], len(norm), args.answer_min_len))
            })

        for raw, norm, qid, fname in answers:
            hits = find_hits(pages, norm)
            for pno, ctx in hits:
                # A23：答案串在本节题面自身文本里（剔除答案位之后）→ 题干固有
                # 措辞，双版都有，不算跨版本泄露；--strict-answers 仍升级。
                inherent = norm in (prose.get(fname) or "")
                # A25：命中落在同一道填空的选项组括号内（结构证据）→ 选项本就
                # 整组印在学生版，属设计可见，不是跨版本泄露。
                # 用 plain_pages（掩蔽前）且遍历全部出现位置，见函数文档。
                in_options = any_inside_option_group(plain_pages[pno - 1],
                                                     norm, opt_groups)
                if inherent:
                    severity = "review" if args.strict_answers else "info"
                    kind = "pdf-fillin-inherent"
                    msg = ("答案 “%s” 出现在学生版 PDF 第 %d 页，"
                           "但该串同时存在于本题题面/知识卡自身文本"
                           "（双版一致，属题目固有措辞，非跨版本泄露）: …%s…"
                           % (raw[:30], pno, ctx[:40]))
                elif in_options:
                    severity = "review" if args.strict_answers else "info"
                    kind = "pdf-fillin-option-region"
                    msg = ("答案 “%s” 出现在学生版 PDF 第 %d 页的选项组括号内"
                           "（该空的选项既然整组印在学生版上，正确项本就在可见"
                           "选项里，属选择题化填空的设计形态，非跨版本泄露）: …%s…"
                           % (raw[:30], pno, ctx[:40]))
                else:
                    severity = "review"
                    kind = "pdf-fillin-leak"
                    msg = ("学生版 PDF 第 %d 页疑似泄露 \\fillin 答案 “%s” (需人工复核): …%s…"
                           % (pno, raw[:30], ctx[:40]))
                report["issues"].append({
                    "severity": severity,
                    "issue_id": suspect_issue_id(qid or fname, norm, kind),
                    "kind": kind,
                    "qid": qid,
                    "location": {"page": pno, "context": re.sub(r"\s+", " ", ctx)[:80]},
                    "message": msg
                })
                break

    # 3. 日志 SUMMARY 计数交叉核对
    missing_evidence = []

    def parse_log(tname):
        lp = os.path.join(workdir, tname + ".log")
        if not os.path.exists(lp):
            return None
        with open(lp, encoding="utf-8", errors="replace") as f:
            m = RE_SUMMARY.search(f.read())
            return {"solution": int(m.group(1)), "teacherNote": int(m.group(2)), "fillin": int(m.group(3))} if m else None

    s_sum = parse_log("student")
    t_sum = parse_log("teacher")
    if s_sum is None:
        missing_evidence.append("student.log 缺失或不含 [problem-driven] SUMMARY 行")
    if t_sum is None:
        missing_evidence.append("teacher.log 缺失或不含 [problem-driven] SUMMARY 行")

    if missing_evidence:
        for msg in missing_evidence:
            print("[compare] [证据缺失] %s" % msg)
        if not args.diagnostic:
            msg = ("[compare] 计数核对所需证据缺失（%s），无法完成检查；"
                   "证据缺失不得按通过处理。若仅作诊断，请加 --diagnostic。"
                   % "；".join(missing_evidence))
            print(msg)
            report["status"] = "error"
            report["evidence"]["missing_evidence"] = missing_evidence
            report["issues"].append({"severity": "error", "message": msg})
            return problems, True
        else:
            print("[compare] --diagnostic 模式：已跳过源级计数与日志核对。")
            report["evidence"]["skipped"] = missing_evidence
    elif s_sum and t_sum:
        for k in ("solution", "teacherNote", "fillin"):
            if s_sum[k] != t_sum[k]:
                problems.append("PDF 日志双版 %s 计数不一致 (%d != %d)" % (k, s_sum[k], t_sum[k]))

    return problems, False


# =============================================================================
#  HTML 检查器
# =============================================================================

def compare_html_version(workdir, args, report, src_texts, raw_texts, forbid):
    stu_html = os.path.join(workdir, "student.html")
    tea_html = os.path.join(workdir, "teacher.html")
    if not (os.path.exists(stu_html) and os.path.exists(tea_html)):
        return ["缺少 student.html 或 teacher.html"]

    report["html_sha256"] = {
        "student": evidence.sha256_file(stu_html),
        "teacher": evidence.sha256_file(tea_html)
    }

    stu_pages_tuples = evidence.html_card_pages(stu_html)
    tea_pages_tuples = evidence.html_card_pages(tea_html)
    if stu_pages_tuples is None or tea_pages_tuples is None:
        return ["解析 student.html 或 teacher.html 失败"]

    stu_pages = [t for _cid, t in stu_pages_tuples]

    # A23：泄露扫描专用视图——跳过"可见但设计上含答案"的区域
    # （选择题选项组 / 延迟发放揭示区）。卡片一致性等其他检查仍用全量可见文本。
    stu_scan_tuples = evidence.html_card_pages(
        stu_html, skip_classes=evidence.ANSWER_REGION_CLASSES)
    scan_pages = ([t for _cid, t in stu_scan_tuples]
                  if stu_scan_tuples is not None else list(stu_pages))

    problems = []

    # 1. 禁用词检查
    for w in forbid:
        hits = find_hits(stu_pages, w)
        for pno, ctx in hits:
            problems.append("学生版 HTML 第 %d 个卡片页出现禁用标记 “%s”: …%s…" % (pno, w, ctx))

    if "EN" not in args.allow:
        for pno, ctx in find_hits_re(stu_pages, DEFAULT_FORBID_EN):
            problems.append("学生版 HTML 第 %d 个卡片页出现英文教师标记: …%s…" % (pno, ctx))

    # 2. 答案泄漏检查
    if not args.no_answer_check:
        seen, answers = set(), []
        # C2：短答案不再静默跳过——单独记账，默认记 info（短串误报率高），
        # --strict-answers 下升级为 review 待复核，绝不不留痕迹。
        seen_short, short_answers = set(), []
        opt_seqs = set()
        opt_sets, opt_groups = [], []
        prose = {}
        for fname in src_texts:
            for raw, qid in locate_fillin_answers(raw_texts[fname]):
                norm = normalize_answer(raw)
                if norm and len(norm) < args.answer_min_len:
                    if norm not in seen_short:
                        seen_short.add(norm)
                        short_answers.append((raw.strip(), norm, qid, fname))
                    continue
                if len(norm) >= args.answer_min_len and norm not in seen:
                    seen.add(norm)
                    answers.append((raw.strip(), norm, qid, fname))
            opt_seqs.update(option_sequences(raw_texts[fname]))
            opt_sets.extend(option_skeletons(raw_texts[fname]))
            opt_groups.extend(option_groups(raw_texts[fname]))
            prose[fname] = prose_index(raw_texts[fname])

        plain_pages = [re.sub(r"\s+", "", p) for p in scan_pages]
        pages = [mask_option_groups(p, opt_sets) for p in plain_pages]
        for seq in sorted(opt_seqs, key=len, reverse=True):
            pages = [p.replace(seq, "") for p in pages]

        for raw, norm, qid, fname in short_answers:
            report["issues"].append({
                "severity": "review" if args.strict_answers else "info",
                "issue_id": suspect_issue_id(qid or fname, norm, "html-short-answer-unchecked"),
                "kind": "html-short-answer-unchecked",
                "qid": qid,
                "location": None,
                "message": ("答案 “%s” 归一化后仅 %d 字符，低于 answer-min-len=%d，"
                            "未参与泄露全文比对（短串误报率高）；--strict-answers "
                            "可将其升级为待复核疑似项" % (raw[:30], len(norm), args.answer_min_len))
            })

        for raw, norm, qid, fname in answers:
            hits = find_hits(pages, norm)
            for pno, ctx in hits:
                # A23：答案串在本节题面自身文本里（剔除答案位之后）→ 题干固有
                # 措辞，双版都有，不算跨版本泄露；--strict-answers 仍升级。
                inherent = norm in (prose.get(fname) or "")
                in_options = any_inside_option_group(plain_pages[pno - 1],
                                                     norm, opt_groups)
                if inherent:
                    severity = "review" if args.strict_answers else "info"
                    kind = "html-fillin-inherent"
                    msg = ("答案 “%s” 出现在学生版 HTML 第 %d 个卡片页，"
                           "但该串同时存在于本题题面/知识卡自身文本"
                           "（双版一致，属题目固有措辞，非跨版本泄露）: …%s…"
                           % (raw[:30], pno, ctx[:40]))
                elif in_options:
                    severity = "review" if args.strict_answers else "info"
                    kind = "html-fillin-option-region"
                    msg = ("答案 “%s” 出现在学生版 HTML 第 %d 个卡片页的选项"
                           "区域内（选项整组印在学生版，属选择题化填空的设计"
                           "形态，非跨版本泄露）: …%s…"
                           % (raw[:30], pno, ctx[:40]))
                else:
                    severity = "review"
                    kind = "html-fillin-leak"
                    msg = ("学生版 HTML 第 %d 个卡片页疑似泄露 \\fillin 答案 “%s” (需人工复核): …%s…"
                           % (pno, raw[:30], ctx[:40]))
                report["issues"].append({
                    "severity": severity,
                    "issue_id": suspect_issue_id(qid or fname, norm, kind),
                    "kind": kind,
                    "qid": qid,
                    "location": {"page": pno, "context": re.sub(r"\s+", " ", ctx)[:80]},
                    "message": msg
                })
                break

    # 3. 卡片一致性核对
    n_sol_src = sum(len(re.findall(r"\\begin\{solution\}", t)) for t in src_texts.values())
    stu_ids = [cid for cid, _ in stu_pages_tuples]
    tea_ids = [cid for cid, _ in tea_pages_tuples]
    if stu_ids != tea_ids:
        problems.append("HTML 双版卡片页不一致: 学生版 %d 页 / 教师版 %d 页" % (len(stu_ids), len(tea_ids)))

    with open(tea_html, encoding="utf-8", errors="replace") as f:
        t_raw = f.read()
    with open(stu_html, encoding="utf-8", errors="replace") as f:
        s_raw = f.read()

    tea_vis_sol = count_visible_blocks(t_raw, "qc-reveal qc-solution")
    stu_vis_sol = count_visible_blocks(s_raw, "qc-reveal qc-solution")
    stu_vis_note = count_visible_blocks(s_raw, "qc-teacher-note")

    if tea_vis_sol != n_sol_src:
        problems.append("教师版 HTML 可见参考解答 %d 与源 solution=%d 不一致" % (tea_vis_sol, n_sol_src))
    if stu_vis_sol != 0:
        problems.append("学生版 HTML 存在 %d 处可见参考解答（应收入隐藏区）" % stu_vis_sol)
    if stu_vis_note != 0:
        problems.append("学生版 HTML 存在 %d 处可见教学要点" % stu_vis_note)

    return problems


def main():
    ap = argparse.ArgumentParser(description="学生版/教师版一致性与防泄露对比检查")
    ap.add_argument("workdir", nargs="?", default=".")
    ap.add_argument("--format", choices=["both", "pdf", "html"], default=None)
    ap.add_argument("--forbid", nargs="*", default=[])
    ap.add_argument("--allow", nargs="*", default=[])
    ap.add_argument("--answer-min-len", type=int, default=4)
    ap.add_argument("--no-answer-check", action="store_true")
    ap.add_argument("--strict-answers", action="store_true")
    ap.add_argument("--diagnostic", action="store_true")
    ap.add_argument("--json", metavar="PATH")
    args = ap.parse_args()

    workdir = os.path.abspath(args.workdir)
    fmt = args.format or render_html.load_config_value(workdir, "output_format", "both")
    fmt = fmt.strip().lower()
    if fmt not in ("pdf", "html", "both"):
        fmt = "both"

    manifest = evidence.collect_inputs(workdir)
    digest = evidence.content_digest(manifest)

    report = {
        "schema_version": evidence.SCHEMA_VERSION,
        "tool": "compare_versions.py",
        "tool_version": TOOL_VERSION,
        "scope": {"workdir": workdir, "format": fmt, "diagnostic": args.diagnostic},
        "input_digest": digest,
        "pdf_sha256": None,
        "html_sha256": None,
        "status": "pass",
        "issues": [],
        "evidence": {}
    }

    # 收集源文件
    src_texts = {}
    raw_texts = {}
    for name in sec_sources(workdir):
        with open(os.path.join(workdir, name), encoding="utf-8", errors="replace") as f:
            raw_texts[name] = f.read()
        src_texts[name] = strip_comments(raw_texts[name])

    forbid = [w for w in DEFAULT_FORBID_CN + args.forbid if w not in args.allow]
    for text in src_texts.values():
        for title in RE_ENV_TITLE.findall(text):
            bracketed = title if title.startswith("【") else f"【{title}】"
            if bracketed not in forbid and bracketed not in args.allow:
                forbid.append(bracketed)

    problems = []

    has_pdf = os.path.exists(os.path.join(workdir, "student.pdf")) and os.path.exists(os.path.join(workdir, "teacher.pdf"))
    has_html = os.path.exists(os.path.join(workdir, "student.html")) and os.path.exists(os.path.join(workdir, "teacher.html"))

    missing_evidence_fatal = False
    # C2：输出格式要求的产物缺失即证据缺失（旧实现在 both 下缺 PDF 时
    # 静默跳过全部 PDF 侧防泄露检查，与"证据缺失不得按通过处理"纪律相悖）。
    if fmt in ("pdf", "both") and not has_pdf:
        problems.append("输出格式为 %s，但缺少 student.pdf/teacher.pdf，"
                        "PDF 侧防泄露检查无法执行（证据缺失不得按通过处理）" % fmt)
    if fmt in ("html", "both") and not has_html:
        problems.append("输出格式为 %s，但缺少 student.html/teacher.html，"
                        "HTML 侧防泄露检查无法执行（证据缺失不得按通过处理）" % fmt)
    if not has_pdf and not has_html:
        problems.append("缺少构建产物（student.pdf/teacher.pdf 或 student.html/teacher.html），请先完成构建。")
    else:
        # 1. 运行 PDF 对比
        if fmt in ("pdf", "both") and has_pdf:
            p_res, has_missing = compare_pdf_version(workdir, args, report, src_texts, raw_texts, forbid)
            problems.extend(p_res)
            if has_missing:
                missing_evidence_fatal = True

        # 2. 运行 HTML 对比
        if fmt in ("html", "both") and has_html:
            h_res = compare_html_version(workdir, args, report, src_texts, raw_texts, forbid)
            problems.extend(h_res)

    for p in problems:
        print("[compare] [错误] %s" % p)
        report["issues"].append({"severity": "error", "message": p})

    if missing_evidence_fatal:
        if args.json:
            evidence.write_report(args.json, report)
        return 2

    # 判定状态
    has_error = bool(problems)
    has_review = any(i.get("severity") == "review" for i in report["issues"])
    if args.strict_answers and has_review:
        has_error = True

    if has_error:
        report["status"] = "fail"
    elif has_review:
        report["status"] = "review"
    else:
        report["status"] = "pass"

    print("[compare] 对比结果: %s (错误 %d, 待复核 %d)"
          % (report["status"].upper(), len(problems),
             sum(1 for i in report["issues"] if i.get("severity") == "review")))

    if args.json:
        evidence.write_report(args.json, report)
        print("[compare] 结构化报告已写入 %s" % args.json)

    return 1 if has_error else 0


if __name__ == "__main__":
    sys.exit(main())
