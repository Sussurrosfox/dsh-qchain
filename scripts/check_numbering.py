#!/usr/bin/env python3
# -*- coding: utf-8 -*-
TOOL_VERSION = "2.2"
r"""
check_numbering.py — 切片装配与题链结构检查

扫描工作目录（以 main.tex 的 \input 顺序为准），检查：

  装配完整性（P0）：
  1. 磁盘上所有 sec*.tex 必须被 main.tex 引入（发现“文件存在但未装配”）；
  2. main.tex 引入的切片文件必须存在（--init 初始化模式下降级为警告，
     允许“骨架先行、暂无正文”的初始化检查）；
  3. 引入顺序必须与切片编号顺序一致（sec1, sec2, ... 单调递增）；
     重复引入同一切片、或不同文件名解析出相同编号，均判失败；
  4. main.tex 引入了切片但全部缺失时，按已发现问题判失败，
     不再以“未发现任何 sec*.tex”放行。

  题链结构（栈式校验，带行号）：
  5. TeX 感知的注释处理：\% 为转义字符，不会被误认为注释起点；
  6. \begin / \end 栈式配对：发现嵌套顺序错误、交叉闭合、未闭合环境；
  7. probchain 内必须至少有一个可见题目（其一级 enumerate 至少一个 \item），
     任何 enumerate/itemize 不得为空，\item 不得出现在列表环境之外，
     probchain 不得嵌套；
  8. [旧写法] series=probchain 必须恰好一次且位于首个含题链的文件，其余
     文件只能用 resume；series/resume 不得与 probchain 环境混用。

  逐题身份与答案关联（切片级硬约束）：
  9. 切片不得改写全局状态：\setcounter{pdprob}、\def\TeacherVersion、
     \ifdefined\TeacherVersion 出现在 sec*.tex 中即失败
     （题号由装配顺序渲染，双版差异只能由模板宏产生）；
 10. probchain 每个一级 \item 题块（至下一个一级 \item 或 \end{probchain}）
     必须恰好含一个 solution 和一个 teacherNote 环境；
 11. 每个一级 \item 之前应有 `% qid: <稳定题ID>` 注释：qid 全章唯一
     （重复判失败；缺失记警告，兼容旧工程）。显示题号是渲染结果，
     qid 才是跨节关联与验收记录使用的稳定身份。

  题目状态 practice_mode（轻量检查；旧文档不含 \practicemode 时不受影响）：
 12. \practicemode 取值只能是 guided / unprompted（缺省视为 guided），
     且必须出现在 probchain 题目块内、每块至多一次；
 13. 标为 unprompted 的题目块，其学生版可见区域不得含 \hintline、
     microknowledge 或 hint 环境等学生版可见提示标记。可见性由环境栈
     决定（solution/teacherNote 结束后恢复），全部 token 按字符位置
     单趟扫描。提示标记出现在题干区（\item 至首个教师环境）判失败；
     出现在本题教师内容结束之后（题间区域）记警告，需人工确认其服务
     后续题目而非本题提示。

   选择题化填空（\fillin[答案]{宽度}[选项1/选项2/...]，硬检查）：
  14. 每个 \fillin 必须提供参考答案，并在宽度参数之后配置选项；
      选项以 / 分隔，至少 3 个，参考答案（归一化后）必须是选项之一，
      且选项之间不得重复；选项为空、含空项或答案不在选项内均判失败
      （渲染形态与告警口径见 templates/header.tex 与
      references/tex-interface.md）。

  说明：双版 SUMMARY 计数一致性由 build.py 负责；数学正确性归教学验收。

退出码: 0=通过, 1=发现问题。
用法: python check_numbering.py [工作目录] [--init] [--json PATH]
"""
import argparse
import os
import re
import sys

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import evidence  # noqa: E402

SERIES = re.compile(r"\\begin\{enumerate\}\[[^\]]*series=probchain")
RESUME = re.compile(r"\\begin\{enumerate\}\[[^\]]*resume=probchain")
INPUT = re.compile(r"\\input\{([^{}]+)\}")
# 单趟合并扫描：按字符位置依次处理 begin/end、\item、\practicemode、提示标记
TOKEN = re.compile(
    r"\\(begin|end)\{([a-zA-Z*]+)\}"      # 1=kind 2=env
    r"|\\item\b"                           # 题目/列表项
    r"|\\practicemode\{([^{}]*)\}"         # 3=模式取值
    r"|\\hintline\b")                      # 提示行
PMODE_OK = ("guided", "unprompted")
# unprompted 题目块内禁止出现的学生版可见提示环境（begin 分支另行识别）
HINT_ENVS = ("microknowledge", "hint")
# 教师专属环境：环境栈内存在这些环境时，内容学生版不可见
TEACHER_ENVS = ("solution", "teacherNote")
# 切片禁止改写的全局状态（题号计数器与版本开关）。
# 语法级绕过封堵（C4）：宏名与花括号间允许任意空白（\setcounter {pdprob}），
# 并覆盖 \gdef/\edef/\xdef/\let/\futurelet/\ifcsname/\csname 等可改写
# 计数器与条件开关的原语。
FORBIDDEN = re.compile(
    r"\\setcounter\s*\{pdprob\}"
    r"|\\(?:g?def|edef|xdef)\s*\\TeacherVersion\b"
    r"|\\let\s*\\TeacherVersion\b"
    r"|\\futurelet\s*\\[A-Za-z]+\s*\\TeacherVersion\b"
    r"|\\ifdefined\s*\\TeacherVersion\b"
    r"|\\ifcsname\s*TeacherVersion\s*\\endcsname"
    r"|\\csname\s*TeacherVersion\s*\\endcsname")
QID = re.compile(r"^\s*%\s*qid:\s*([^\s%]+)")
# 显示公式（\[...\]）内的并列填空拥挤检测（见 check_fillin_display_crowding）：
# 显示公式只在 \\ 或 aligned 等显式换行处断行，选项组本身虽以 / 处 \allowbreak
# 相连，但在显示行内没有可用的自动断点 → 一行塞两个带长选项组的 \fillin 必然
# 越出版心被裁切（3.1.1 实测：学生版第 1 页右栏与教师版第 2 页 (a)(b)(d) 行，
# 第三项括号被版面右边界切掉）。阈值按“选项正文总字符数”计：单个选项组在
# 双栏版心内可安全折行，两组同处一行才拥挤；40 字符为实测安全线（sec1 L37
# 两组共 53 字符已溢出，两组共 10 字符的短选项不受影响）。
RE_DISPLAY_MATH = re.compile(r"\\\[(.+?)\\\]", re.S)
# 多行显示环境与 \[...\] 同属“显式分行才有断点”的场合：align/gather/equation/
# multline/eqnarray/flalign/alignat 及其带星号版本里，每个 \\ 之后才是新的显示行，
# 故拥挤判定必须按“行”而不是按整块进行（按整块判会把分布在两行的填空误判为
# 同一行拥挤，也会漏掉“某一行并列两组长选项”的真缺陷）。
RE_DISPLAY_ENV = re.compile(
    r"\\begin\{(align|gather|equation|multline|eqnarray|flalign|alignat)(\*?)\}"
    r"(.+?)\\end\{\1\2\}", re.S)
RE_MATH_ROW_BREAK = re.compile(r"\\\\\s*(?:\[[^\]]*\])?")
DISPLAY_CROWDED_OPT_CHARS = 40
DISPLAY_CROWDED_MIN_FILLINS = 2
# 可使用 \item 的列表环境（probchain 内部自带一级 enumerate，
# 其直接 \item 就是题目；choices/tasks 为选择题宏包环境）
LIST_ENVS = ("enumerate", "itemize", "description", "choices", "tasks",
             "probchain")

# 节序号（AA）：切片是**分头撰写**的，每片自己写 `\section*{II …}`，装配后
# 节序号完全靠作者自觉；既有门禁只校验切片装配完整性（编号不冲突、顺序一致），
# 从不校验「节序号本身」是否连续唯一。3.1.1 实测事故：sec3 的返修把节号从
# III 改成 IV 修重号，却与 sec4 的 IV 撞车，交付件出现 I→II→III→IV→IV，
# 而 check_numbering/check_scope/check_semantic 全绿放行（只能靠验收员肉眼发现）。
# 这里把节序号纳入确定性门禁：同一样式（罗马或阿拉伯）必须从 1 起严格连续。
RE_SECTION_TITLE = re.compile(r"\\section\*?\s*\{([^{}]*)\}")
RE_SECTION_NUMBER = re.compile(r"^\s*([IVXLCDM]+|\d+)(?=[\s~\\}）)、.．·:：]|$)")
ROMAN_VALUES = (("M", 1000), ("CM", 900), ("D", 500), ("CD", 400),
                ("C", 100), ("XC", 90), ("L", 50), ("XL", 40),
                ("X", 10), ("IX", 9), ("V", 5), ("IV", 4), ("I", 1))


def strip_comment(line):
    r"""去掉行内注释；\% 是转义字符，不作为注释起点。"""
    i = 0
    while True:
        j = line.find("%", i)
        if j < 0:
            return line
        k = j - 1
        while k >= 0 and line[k] == "\\":
            k -= 1
        if (j - 1 - k) % 2 == 1:  # 奇数个反斜杠 → \% 转义
            i = j + 1
        else:
            return line[:j]


def sec_inputs(workdir):
    r"""按 main.tex 的 \input 顺序返回切片文件名；无 main.tex 返回 None。"""
    main = os.path.join(workdir, "main.tex")
    if not os.path.exists(main):
        return None
    files = []
    with open(main, encoding="utf-8", errors="replace") as f:
        for line in f:
            for m in INPUT.finditer(strip_comment(line)):
                name = m.group(1)
                if re.match(r"sec[^/\\]*(\.tex)?$", name):
                    files.append(name if name.endswith(".tex")
                                 else name + ".tex")
    return files


def sec_key(name):
    m = re.search(r"(\d+)", name)
    return (int(m.group(1)) if m else 0, name)


def scan_bracket(text, k):
    r"""从 text[k]=='[' 起扫描配对 ]（\ 转义、{} 分组与 [] 嵌套感知）；
    返回 (新位置, 内容, 是否闭合)。

    A17：方括号必须按深度配对，不能"遇第一个 ] 即闭合"。\fillin 的答案/选项
    参数里写列向量、区间、矩阵记号时（如 \fillin[\det([\bm a_2,\bm a_1])]{2cm}
    [\det([\bm a_2,\bm a_1])/\cdots/\cdots]），旧实现会把参数截断成
    \det([\bm a_2,\bm a_1，其后紧跟的字符不再是 {宽度}，整个 \fillin 被静默
    跳过——选择题化填空门禁对它失效、shuffle 失去重排依据。同口径的正确实现
    早已存在于 compare_versions.py:70-97 extract_fillin_answers（只做 [] 深度，
    不做 {} 分组）；此处取两者并集：[] 与 {} 都按深度配对。

    \ 转义保证 \[ ... \] 显示数学定界符不会被当成参数边界（\[ 与 \] 作为
    转义对整体吃掉）。
    """
    n = len(text)
    k += 1
    buf, brace, sq, closed = [], 0, 1, False
    while k < n:
        c = text[k]
        if c == "\\" and k + 1 < n:
            buf.append(c)
            buf.append(text[k + 1])
            k += 2
            continue
        if c == "{":
            brace += 1
        elif c == "}" and brace > 0:
            brace -= 1
        elif c == "[":
            sq += 1
        elif c == "]":
            if sq > 1:
                sq -= 1
            elif brace == 0:
                closed = True
                k += 1
                break
        buf.append(c)
        k += 1
    return k, "".join(buf), closed


# 历史私有名保留：模块内旧调用点与外部脚本都在用
_scan_bracket = scan_bracket


def _scan_brace(text, k):
    """从 text[k]=='{' 起扫描配对 }；返回 (新位置, 内容, 是否闭合)。"""
    n = len(text)
    k += 1
    buf, brace, closed = [], 0, False
    while k < n:
        c = text[k]
        if c == "{":
            brace += 1
        elif c == "}":
            if brace == 0:
                closed = True
                k += 1
                break
            brace -= 1
        buf.append(c)
        k += 1
    return k, "".join(buf), closed


def scan_fillins(text):
    r"""扫描 \fillin[答案]{宽度}[选项1/选项2/...]，返回
    [(start, answer, width, options)]；answer/options 可为 None，
    括号未闭合等无法解析的写法跳过（不生成候选，不误报）。"""
    out = []
    i, n = 0, len(text)
    while True:
        j = text.find("\\fillin", i)
        if j < 0:
            break
        k = j + len("\\fillin")
        while k < n and text[k] in " \t\n":
            k += 1
        answer = None
        if k < n and text[k] == "[":
            k, answer, ok = scan_bracket(text, k)
            if not ok:
                i = k
                continue
            while k < n and text[k] in " \t\n":
                k += 1
        if k >= n or text[k] != "{":
            i = k
            continue
        k, _width, ok = _scan_brace(text, k)
        if not ok:
            i = k
            continue
        while k < n and text[k] in " \t\n":
            k += 1
        options = None
        if k < n and text[k] == "[":
            k, options, ok = scan_bracket(text, k)
            if not ok:
                i = k
                continue
        i = k
        out.append((j, answer, _width, options))
    return out


def split_options(text, sep="/"):
    r"""切分选项，支持 {} 与 [] 嵌套保护、\/ 转义。

    规则：
    1. 在花括号 {} 内的 sep（如 {\mathbf{Z}/p\mathbf{Z}}）不作为分隔符；
    2. 在方括号 [] 内的 sep 同样不作为分隔符——区间/列向量选项
       （如 [0,\pi/2]/[0,\pi]/[0,1]）里的 / 属于数学记号，不是选项分隔符；
    3. 紧跟反斜杠的 \sep (如 \/) 为转义字符，不作为分隔符；
    4. 顶层未转义的 sep 作为选项分隔符。

    A17：第 2 条是补上的。原来只保护 {}，导致 [0,\pi/2] 被切成
    "[0,\pi" 与 "2]" 两段，参考答案比对必然失败（误报「不在选项中」）。

    M10：sep="/" 时全角 "／" 同权作为顶层分隔符。渲染层（compare_versions
    A23 / render_smoke.OPTION_GROUP_RE）历来把 （甲／乙／丙）与 (甲/乙/丙)
    视为同一形态；解析层若只认半角，LLM 写出的全角分隔选项会被当成单个
    选项——「选项不足 3 个」假报 + HTML 渲出一颗巨型按钮。半角仍是唯一
    权威出稿格式（shuffle_options 出稿即半角），全角只作入稿兼容。
    """
    if text is None:
        return []
    seps = {sep}
    if sep == "/":
        seps.add("／")
    items = []
    buf = []
    brace_depth = 0
    bracket_depth = 0
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
            if text[i + 1] == sep:
                buf.append("\\" + sep)
                i += 2
                continue
            else:
                buf.append(c)
                buf.append(text[i + 1])
                i += 2
                continue
        if c == "{":
            brace_depth += 1
            buf.append(c)
        elif c == "}":
            if brace_depth > 0:
                brace_depth -= 1
            buf.append(c)
        elif c == "[":
            bracket_depth += 1
            buf.append(c)
        elif c == "]":
            if bracket_depth > 0:
                bracket_depth -= 1
            buf.append(c)
        elif c in seps and brace_depth == 0 and bracket_depth == 0:
            items.append("".join(buf))
            buf = []
        else:
            buf.append(c)
        i += 1
    items.append("".join(buf))
    return items


def norm_opt(s):
    r"""选项/答案归一化：去空白、$、{} 与反斜杠，便于跨模式比对。
    同时将 \quotgrp{A}{B} / \quotring{A}{B} 映射为 A/B，将 \/ 映射为 /。
    """
    if not s:
        return ""
    # 将 \quotgrp{A}{B} 和 \quotring{A}{B} 展开为 A/B
    s = re.sub(r"\\quot(?:grp|ring)\{([^}]+)\}\{([^}]+)\}", r"\1/\2", s)
    # 将转义斜杠 \/ 规范化为 /
    s = s.replace(r"\/", "/")
    return re.sub(r"[\s\\{}$]", "", s)


def check_fillin_options(name, text, problems):
    r"""选择题化填空门禁：每个 \fillin 必须提供参考答案，并在宽度参数
    之后配置 [选项1/选项2/选项3]——至少 3 项、参考答案（归一化后）是
    选项之一、选项不重复、无空项。"""
    for pos, answer, _width, options in scan_fillins(text):
        lineno = text.count("\n", 0, pos) + 1
        where = "%s:%d" % (name, lineno)
        ans = (answer or "").strip()
        if not ans:
            problems.append(
                "%s: \\fillin 缺少参考答案（选择题化填空须写 "
                "\\fillin[答案]{宽度}[选项1/选项2/选项3]）" % where)
            continue
        if options is None or not options.strip():
            problems.append(
                "%s: \\fillin[%s] 未配置选项（每个空之后必须追加 "
                "[选项1/选项2/选项3]，学生直接圈选完成填空）"
                % (where, ans))
            continue
        opts = [o.strip() for o in split_options(options, "/")]
        if any(not o for o in opts):
            problems.append(
                "%s: \\fillin[%s] 选项存在空项（/ 分隔符前后都必须有内容）"
                % (where, ans))
            continue
        if len(opts) < 3:
            problems.append(
                "%s: \\fillin[%s] 只有 %d 个选项，至少 3 个（参考答案加"
                "至少两个干扰项）" % (where, ans, len(opts)))
            continue
        norms = [norm_opt(o) for o in opts]
        if norm_opt(ans) not in norms:
            problems.append(
                "%s: \\fillin[%s] 的参考答案不在选项 %s 中（答案必须是选项"
                "之一）" % (where, ans, "/".join(opts)))
            continue
        dup = sorted({n for n in norms if norms.count(n) > 1})
        if dup:
            problems.append(
                "%s: \\fillin[%s] 的选项存在重复（%s）"
                % (where, ans, ", ".join(dup)))


def _display_blocks(text):
    r"""返回所有“需要显式分行才有断点”的数学块：[(start, body)]，按起点排序。

    覆盖 \[...\] 与 align/gather/equation/multline/eqnarray/flalign/alignat
    及其星号版本。alignat 用同一正则即可：其内容同样是 \\ 分行的显示行。
    """
    blocks = [(m.start(), m.group(1)) for m in RE_DISPLAY_MATH.finditer(text)]
    blocks += [(m.start(3), m.group(3)) for m in RE_DISPLAY_ENV.finditer(text)]
    blocks.sort()
    return blocks


def check_fillin_display_crowding(name, text, problems):
    r"""显示公式内并列多个带选项组的 \fillin 的拥挤检测（按显示行判定）。

    \[...\] 与 align/gather/... 只在显式换行处断行；选项组虽在 / 处带
    \allowbreak，但显示行内没有自动断点，因此同一显示行并列两个带长选项组的
    填空时，整行会越出版心，最右侧一项及其括号被版面右边界裁切（学生版与教师版
    同时出现，属实质排版缺陷，不是“轻微 Overfull 告警”）。修法：显式分行
    （gather/aligned 或拆成两个 \[ ... \]），或改写为行内公式。
    """
    for start, body in _display_blocks(text):
        # 按 \\ 切行，行内再统计；偏移用于报行号
        offset = 0
        for seg in RE_MATH_ROW_BREAK.split(body):
            fills = [f for f in scan_fillins(seg) if (f[3] or "").strip()]
            if len(fills) >= DISPLAY_CROWDED_MIN_FILLINS:
                opt_chars = sum(len((f[3] or "").strip()) for f in fills)
                if opt_chars >= DISPLAY_CROWDED_OPT_CHARS:
                    # 行号取该显示行首个非空白字符所在行（body 常以换行开头，
                    # 直接用块起点会指到 \begin{align} 那一行，返修按行号定位会落空）
                    lead = len(seg) - len(seg.lstrip())
                    lineno = text.count("\n", 0, start + offset + lead) + 1
                    problems.append(
                        "%s:%d: 同一显示行内并列 %d 个带选项组的 \\fillin"
                        "（选项正文合计 %d 字符），显示行无法在选项之间断行，整行会越出"
                        "版心、最右一项被裁切；请显式分行（gather/aligned 或拆成两个"
                        " \\[...\\]），或改写为行内公式"
                        % (name, lineno, len(fills), opt_chars))
            offset += len(seg) + 2  # 补上被切掉的 \\ 长度，行号按近似位置计算


RE_INLINE_MATH_DOLLAR = re.compile(r"(?<!\\)\$")


def check_math_delims_balanced(name, text, problems):
    r"""行内公式 $ 配对检测：整文件 $ 个数为奇数时指出可疑行。

    只报「整文件确实不配对」这一种情况，因此零误报：跨行书写但在全文件
    层面成对的数学段不会被误判。之所以必须有这条：xelatex 对多打或少打
    一个 $ 只回「Missing $ inserted.」，既不指行也不指因，返修专员在整节里
    反复找不到（3.1.1 的 sec3 L131 连修两轮未中）。这里把行号直接点名。
    """
    dollars = RE_INLINE_MATH_DOLLAR.findall(text)
    if len(dollars) % 2 == 0:
        return
    odd_lines = []
    for idx, line in enumerate(text.split("\n"), 1):
        if len(RE_INLINE_MATH_DOLLAR.findall(line)) % 2 == 1:
            odd_lines.append(idx)
    hint = "、".join(str(x) for x in odd_lines[:6])
    if len(odd_lines) > 6:
        hint += " 等"
    problems.append(
        "%s: 行内公式 $ 定界符不配对（全文件未转义 $ 共 %d 个，为奇数），"
        "可疑行为第 %s 行；请补写或删去多余的 $（常见于 \\item 行内公式末尾"
        "多打一个 $）" % (name, len(dollars), hint))


def int_to_roman(value):
    out = []
    for sym, val in ROMAN_VALUES:
        while value >= val:
            out.append(sym)
            value -= val
    return "".join(out)


def roman_to_int(text):
    """罗马数字转整数；非**规范写法**返回 None。

    规范写法校验用「贪心转换 + 回写比对」：IIII 贪心算得 4，但规范写法是 IV，
    回写不一致即判非法——否则 IIII 会被当成第 4 节而与 IV 静默等价。
    """
    s = (text or "").upper()
    if not s or any(ch not in "IVXLCDM" for ch in s):
        return None
    total = 0
    i = 0
    for sym, val in ROMAN_VALUES:
        while s.startswith(sym, i):
            total += val
            i += len(sym)
    if i != len(s) or total <= 0 or int_to_roman(total) != s:
        return None
    return total


def read_section_title(workdir, name):
    """读切片的首个 \\section 标题 → (原文标题, 行号, 序号原文, 序号数值)。"""
    path = os.path.join(workdir, name)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except OSError:
        return None
    lines = [strip_comment(ln).rstrip("\n") for ln in raw.splitlines()]
    for idx, line in enumerate(lines):
        m = RE_SECTION_TITLE.search(line)
        if not m:
            continue
        title = m.group(1).strip()
        num = RE_SECTION_NUMBER.match(title)
        if not num:
            return {"file": name, "line": idx + 1, "title": title,
                    "token": None, "value": None}
        token = num.group(1)
        value = int(token) if token.isdigit() else roman_to_int(token)
        if token.isdigit() is False and value is None:
            # 形如 IVX 的伪罗马数字：按非法处理
            value = None
        return {"file": name, "line": idx + 1, "title": title,
                "token": token, "value": value}
    return None


def check_section_numbers(workdir, files, problems, warnings):
    """AA：节序号必须从 1 起严格连续（罗马/阿拉伯任一样式，全篇统一）。

    只报**确定性**缺陷：缺序号、序号无法解析、样式混用、重复或跳号。
    节标题用自然语言（不写序号）时无法机械推断**具体值**，但「无法核对」
    本身就是确定性缺陷：切片是分头撰写的，谁也保证不了别人的序号，装配后
    重号只有这条门禁能拦（契约见 prompts/subagent_prompt.md:80「小节标题
    统一以大写罗马数字加空格开头……严禁使用中文数字」）。因此缺序号按 error
    处理并点名文件行号，不降级为警告——旧注释写「降级为警告」与实现不符，
    曾让人误以为该改门禁而不是改夹具。
    """
    found = []
    for name in files:
        info = read_section_title(workdir, name)
        if info is None:
            warnings.append("%s: 未找到 \\section 标题" % name)
            continue
        found.append(info)
    if len(found) < 2:
        return
    missing = [f for f in found if f["value"] is None]
    if missing:
        problems.append(
            "节序号无法机械核对（%s）：每个切片必须在 \\section 标题开头写出"
            "节序号（罗马 I/II/III 或阿拉伯 1/2/3），否则装配后可能出现重号"
            % ", ".join("%s:%d「%s」" % (f["file"], f["line"], f["title"][:24])
                        for f in missing))
        return
    styles = {"roman" if not f["token"].isdigit() else "arabic" for f in found}
    if len(styles) > 1:
        problems.append(
            "节序号样式混用（罗马/阿拉伯）：%s"
            % ", ".join("%s→%s" % (f["file"], f["token"]) for f in found))
        return
    values = [f["value"] for f in found]
    expected = list(range(1, len(values) + 1))
    if values == expected:
        return
    dup = sorted({v for v in values if values.count(v) > 1})
    detail = ", ".join("%s:%d「%s」= %d"
                       % (f["file"], f["line"], f["title"][:28], f["value"])
                       for f in found)
    if dup:
        problems.append(
            "节序号重复：%s 被多个切片占用（期望 %s）。装配后学生版会出现"
            "重号，与目录/交叉引用口径冲突。—— %s"
            % ("、".join(str(d) for d in dup),
               "、".join(str(e) for e in expected), detail))
    else:
        problems.append(
            "节序号不连续（期望 %s）：%s"
            % ("、".join(str(e) for e in expected), detail))


def check_file(workdir, name, problems, warnings, qid_seen):
    """栈式校验单个切片文件；返回 (含probchain, series数, resume数, enum数)。"""
    path = os.path.join(workdir, name)
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    # H2（幽灵换行）：readlines 的行自带尾随 \n，strip_comment 保留它；
    # 直接 join("\n") 会给每行再叠一个换行——行号换算
    # text.count("\n", 0, pos)+1 全部错位（≈2N-1），门禁报的 sec:N 行号
    # 与真实文件对不上，返修指引指错行。先 rstrip("\n") 再 join，
    # 保证 N 行文本恰含 N-1 个换行、行号与文件一一对齐。
    text = "\n".join(strip_comment(ln).rstrip("\n") for ln in lines)
    n_series = len(SERIES.findall(text))
    n_resume = len(RESUME.findall(text))
    has_probchain = "\\begin{probchain}" in text

    for m in FORBIDDEN.finditer(text):
        problems.append(
            "%s: 切片不得改写全局状态（%s）；题号由装配顺序渲染，"
            "双版差异只能由模板宏产生" % (name, m.group(0)))

    # 栈式 begin/end 校验：帧 = [环境名, 起始行, 一级 \item 数]
    stack = []          # 环境帧
    prob_visible = {}   # probchain 帧起始行 -> 一级题目数
    # 当前题目块（probchain 一级 \item）状态，用于逐题与 practice_mode 检查
    cur_item = None
    pending_qid = None  # 最近看到的 % qid: 注释（归属于下一个一级题目）

    def visible():
        """学生版可见性由环境栈决定，solution/teacherNote 结束后自动恢复。"""
        return not any(fr[0] in TEACHER_ENVS for fr in stack)

    def finish_item(end_line):
        """结算当前题目块：逐题答案关联 + unprompted 提示标记 + qid。"""
        nonlocal cur_item
        if not cur_item:
            return
        for env in TEACHER_ENVS:
            n = cur_item["envs"].get(env, 0)
            if n != 1:
                problems.append(
                    "%s:%d: 题目块应恰好含一个 %s 环境（实际 %d 个）"
                    % (name, cur_item["line"], env, n))
        if cur_item["mode"] == "unprompted":
            if cur_item["hints"]:
                problems.append(
                    "%s:%d: unprompted 题目块内出现学生版可见提示标记"
                    "（第 %s 行），无提示练习只能保留题干、必要已知条件和 \\ansspace"
                    % (name, cur_item["line"],
                       ", ".join(str(n) for n in cur_item["hints"][:5])))
            if cur_item["post_hints"]:
                warnings.append(
                    "%s:%d: unprompted 题的教师内容之后出现学生版可见提示标记"
                    "（第 %s 行），请确认其服务后续题目而非本题提示"
                    % (name, cur_item["line"],
                       ", ".join(str(n) for n in cur_item["post_hints"][:5])))
        qid = cur_item["qid"]
        if qid is None:
            warnings.append(
                "%s:%d: 题目块缺少 `%% qid: <稳定题ID>` 注释"
                "（跨节关联与验收记录需要稳定身份）" % (name, cur_item["line"]))
        elif qid in qid_seen:
            problems.append(
                "%s:%d: qid “%s” 与 %s 重复，稳定题身份必须全章唯一"
                % (name, cur_item["line"], qid, qid_seen[qid]))
        else:
            qid_seen[qid] = "%s:%d" % (name, cur_item["line"])
        cur_item = None

    for lineno, raw in enumerate(lines, 1):
        mq = QID.match(raw)
        if mq:
            pending_qid = mq.group(1)
        line = strip_comment(raw)
        # 全部 token 按字符位置单趟处理（同一行内 \item 与 \practicemode
        # 的先后关系由位置决定，不受换行影响）
        for m in TOKEN.finditer(line):
            tok = m.group(0)
            if tok.startswith("\\item"):
                # \item 必须位于列表环境内；计入最内层列表的一级计数
                top_list = None
                for frame in reversed(stack):
                    if frame[0] in LIST_ENVS:
                        top_list = frame
                        break
                if top_list is None:
                    problems.append("%s:%d: \\item 出现在列表环境之外"
                                    % (name, lineno))
                else:
                    top_list[2] += 1
                    if top_list[0] == "probchain":
                        finish_item(lineno)
                        cur_item = {"line": lineno, "mode": "guided",
                                    "mode_set": False, "hints": [],
                                    "post_hints": [], "teacher_closed": False,
                                    "envs": {}, "qid": pending_qid}
                        pending_qid = None
                continue
            if tok.startswith("\\hintline"):
                if cur_item and visible():
                    (cur_item["post_hints"] if cur_item["teacher_closed"]
                     else cur_item["hints"]).append(lineno)
                continue
            if tok.startswith("\\practicemode"):
                value = m.group(3).strip()
                if value not in PMODE_OK:
                    problems.append(
                        "%s:%d: \\practicemode 取值非法（“%s”），只能是 guided 或 unprompted"
                        % (name, lineno, value))
                if cur_item is None:
                    problems.append(
                        "%s:%d: \\practicemode 出现在 probchain 题目块之外"
                        % (name, lineno))
                elif cur_item["mode_set"]:
                    problems.append(
                        "%s:%d: 同一题目块内 \\practicemode 重复出现（首次在第 %d 行）"
                        % (name, lineno, cur_item["line"]))
                else:
                    cur_item["mode"] = value
                    cur_item["mode_set"] = True
                continue
            kind, env = m.group(1), m.group(2)
            if kind == "begin":
                if env == "probchain":
                    for frame in stack:
                        if frame[0] == "probchain":
                            problems.append(
                                "%s:%d: probchain 嵌套于第 %d 行的 probchain 内"
                                % (name, lineno, frame[1]))
                if cur_item is not None and env in TEACHER_ENVS:
                    cur_item["envs"][env] = cur_item["envs"].get(env, 0) + 1
                if cur_item and visible() and env in HINT_ENVS:
                    (cur_item["post_hints"] if cur_item["teacher_closed"]
                     else cur_item["hints"]).append(lineno)
                stack.append([env, lineno, 0])
            else:  # end
                if not stack:
                    problems.append("%s:%d: \\end{%s} 没有配对的 \\begin"
                                    % (name, lineno, env))
                    continue
                if stack[-1][0] != env:
                    open_desc = ", ".join("%s(第%d行)" % (fr[0], fr[1])
                                          for fr in stack)
                    problems.append(
                        "%s:%d: \\end{%s} 与当前未闭合环境交叉闭合（栈: %s）"
                        % (name, lineno, env, open_desc))
                    # 尝试恢复：弹出到匹配位置
                    for k in range(len(stack) - 1, -1, -1):
                        if stack[k][0] == env:
                            del stack[k:]
                            break
                    continue
                frame = stack.pop()
                if frame[0] in TEACHER_ENVS and cur_item is not None:
                    cur_item["teacher_closed"] = True  # 之后为题间区域
                if frame[0] in LIST_ENVS and frame[0] != "probchain" \
                        and frame[2] == 0:
                    problems.append("%s:%d: %s 环境内没有任何 \\item"
                                    % (name, frame[1], frame[0]))
                if frame[0] == "probchain":
                    finish_item(lineno)
                    prob_visible[frame[1]] = frame[2]
    finish_item(lines and len(lines) or 0)
    for frame in stack:
        problems.append("%s: 环境 %s（第 %d 行 \\begin）到文件末尾未闭合"
                        % (name, frame[0], frame[1]))
    check_fillin_options(name, text, problems)
    check_fillin_display_crowding(name, text, problems)
    check_math_delims_balanced(name, text, problems)
    teacher_spans = [(m.start(), m.end())
                     for m in re.finditer(r"\\begin\{(solution|teacherNote)\}.*?\\end\{\1\}", text, re.S)]
    has_knowledgebox = any(not any(a <= m.start() < b for a, b in teacher_spans)
                           for m in re.finditer(r"\\begin\{knowledgebox\}", text))
    has_microknowledge = any(not any(a <= m.start() < b for a, b in teacher_spans)
                             for m in re.finditer(r"\\begin\{microknowledge\}", text))
    if not has_knowledgebox:
        # m2 文案对齐：本门禁只校验「学生可见区存在 knowledgebox」（存在性
        # 硬底线，不受 advisory 影响）；节末位置/闭合性/题链次序由
        # check_pedagogy 的 placement 检查把关。旧文案自称"节末"但本检查
        # 并不判位置——返修方按文案找错位会修错方向。
        problems.append(
            "%s: 缺失章节末知识总结框（学生可见区必须包含 \\begin{knowledgebox}...\\end{knowledgebox}；本门禁只判存在性，节末位置与闭合性由 check_pedagogy 门禁把关）"
            % name)
    if not has_microknowledge:
        problems.append(
            "%s: 缺失前置知识卡（题目前必须提供所需的对象、运算与记号，至少包含一个 \\begin{microknowledge}...\\end{microknowledge} 实线框）"
            % name)
    for start_line, n_items in prob_visible.items():
        if n_items == 0:
            problems.append("%s:%d: probchain 内没有可见题目"
                            "（一级 enumerate 缺少 \\item）"
                            % (name, start_line))
    n_enum = len(re.findall(r"\\begin\{enumerate\}", text))
    return has_probchain, n_series, n_resume, n_enum


def _scan_included_forbidden(workdir, name, seen, problems):
    """C4：递归扫描切片内 \\input 引入的非 sec 命名 .tex 文件的 FORBIDDEN 违规。

    模板层文件（header/config/main 等）合法使用双版开关宏，排除在外；
    其余被切片引入的 .tex 内容与切片同责，不得改写全局状态。
    """
    _TEMPLATES = {"header.tex", "footer.tex", "config.tex",
                  "config-class.tex", "student.tex", "teacher.tex",
                  "main.tex", "sec_template.tex"}
    if name in seen:
        return
    seen.add(name)
    path = os.path.join(workdir, name)
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = "\n".join(strip_comment(ln).rstrip("\n") for ln in f)
    except OSError:
        return
    base = os.path.basename(name)
    if base not in _TEMPLATES and not re.fullmatch(r"sec.*\.tex", base):
        for m in FORBIDDEN.finditer(text):
            problems.append(
                "%s: 被切片引入的文件不得改写全局状态（%s）；题号由装配"
                "顺序渲染，双版差异只能由模板宏产生" % (name, m.group(0)))
    for m in INPUT.finditer(text):
        tgt = m.group(1).strip()
        if not tgt.endswith(".tex"):
            tgt += ".tex"
        if re.search(r"[/\\]|\.\.", tgt):
            continue  # 越界/子目录引用由 evidence.collect_inputs 记账
        _scan_included_forbidden(workdir, tgt, seen, problems)


#: 问题消息 → 机器码。N0 起每个问题都带 code：路由层据此判断「修复动作是否落在
#: sec*.tex 之内」，而不是靠门禁名一律派作者重写。未匹配到的落 NUMBERING_OTHER。
_PROBLEM_CODES = (
    (re.compile(r"\\fillin.*(选项|参考答案|空项)"), "NUMBERING_FILLIN_OPTIONS"),
    (re.compile(r"\\item 出现在列表环境之外|没有配对的 \\begin|交叉闭合|未闭合"
                r"|环境内没有任何 \\item"), "NUMBERING_ENV_UNBALANCED"),
    (re.compile(r"恰好含一个 .* 环境"), "NUMBERING_TEACHER_ENV_COUNT"),
    (re.compile(r"unprompted 题目块内出现学生版可见提示标记"), "NUMBERING_HINT_VISIBLE"),
    (re.compile(r"qid .* 重复"), "NUMBERING_DUPLICATE_QID"),
    (re.compile(r"\\practicemode"), "NUMBERING_PRACTICEMODE"),
    (re.compile(r"probchain 嵌套"), "NUMBERING_PROBCHAIN_NESTED"),
    (re.compile(r"不得改写全局状态"), "NUMBERING_FORBIDDEN_GLOBAL"),
    (re.compile(r"缺失章节末知识总结框"), "NUMBERING_KNOWLEDGEBOX_MISSING"),
    (re.compile(r"缺失前置知识卡"), "NUMBERING_MICROKNOWLEDGE_MISSING"),
    (re.compile(r"probchain 内没有可见题目"), "NUMBERING_PROBCHAIN_EMPTY"),
    (re.compile(r"series=probchain|resume=probchain"), "NUMBERING_LEGACY_SERIES"),
    (re.compile(r"未在 main\.tex 中装配|重复装配|切片编号 .* 同时占用"
                r"|切片引入顺序"), "NUMBERING_ASSEMBLY"),
)


def problem_code(message):
    """问题消息 → 机器码（NUMBERING_*）。"""
    for rx, code in _PROBLEM_CODES:
        if rx.search(message or ""):
            return code
    return "NUMBERING_OTHER"


def _item(severity, message):
    """统一 issue 形态：severity + code + message + artifact（定位切片用）。"""
    art = ""
    m = re.match(r"^(sec[0-9A-Za-z]+)\.tex", message or "")
    if m:
        art = m.group(1) + ".tex"
    return {"severity": severity, "code": problem_code(message),
            "message": message, "artifact": art}


def main():
    ap = argparse.ArgumentParser(description="切片装配与题链结构检查")
    ap.add_argument("workdir", nargs="?", default=".")
    ap.add_argument("--init", action="store_true",
                    help="初始化检查：允许引入的切片暂不存在（降级为警告）")
    ap.add_argument("--json", metavar="PATH", help="写入结构化检查结果")
    args = ap.parse_args()
    workdir = os.path.abspath(args.workdir)
    problems = []
    warnings = []

    # ---- F05：输入证据摘要（本检查不读 PDF，pdf_sha256 恒为 null） ----
    manifest = evidence.collect_inputs(workdir)
    digest = evidence.content_digest(manifest)
    report = {"schema_version": evidence.SCHEMA_VERSION,
              "tool": "check_numbering.py", "tool_version": TOOL_VERSION,
              "scope": {"workdir": workdir, "files": []},
              "input_digest": digest, "pdf_sha256": None,
              "status": "pass", "issues": [], "evidence": {}}
    if manifest["missing"] or manifest["unresolved"]:
        report["evidence"]["missing_inputs"] = manifest["missing"]
        report["evidence"]["unresolved_inputs"] = manifest["unresolved"]

    def emit_report():
        report["issues"] = ([_item("error", p) for p in problems]
                            + [_item("warning", w) for w in warnings])
        if args.json:
            evidence.write_report(args.json, report)
            print("[check_numbering] 结构化报告已写入 %s" % args.json)

    inputs = sec_inputs(workdir)
    if inputs is None:
        print("[check_numbering] 未发现 main.tex，退化为文件名排序（"
              "无法检查装配完整性）。")
        # 模板文件不是内容切片，退化路径同样排除（与下方 on_disk 同口径）
        inputs = sorted((f for f in os.listdir(workdir)
                         if re.fullmatch(r"sec.*\.tex", f)
                         and f != "sec_template.tex"), key=sec_key)
    else:
        # ---- 装配完整性检查 ----
        on_disk = {f for f in os.listdir(workdir)
                   if re.fullmatch(r"sec.*\.tex", f)
                   and f != "sec_template.tex"}
        not_assembled = sorted(on_disk - set(inputs), key=sec_key)
        for f in not_assembled:
            problems.append("切片 %s 存在但未在 main.tex 中装配（漏 \\input）"
                            % f)
        missing = [f for f in inputs
                   if not os.path.exists(os.path.join(workdir, f))]
        for f in missing:
            msg = "main.tex 引入的切片 %s 不存在" % f
            (warnings if args.init else problems).append(
                msg + ("（--init 模式，仅警告）" if args.init else ""))
        # 重复装配：同一路径出现多次，或不同文件名解析出相同编号
        seen_names = set()
        for f in inputs:
            if f in seen_names:
                problems.append("main.tex 重复装配同一切片 %s" % f)
            seen_names.add(f)
        keys = [sec_key(f)[0] for f in inputs]
        seen_keys = {}
        for f, k in zip(inputs, keys):
            if k in seen_keys:
                problems.append("切片编号 %d 被 %s 与 %s 同时占用"
                                % (k, seen_keys[k], f))
            seen_keys.setdefault(k, f)
        if keys != sorted(keys):
            problems.append("main.tex 的切片引入顺序与编号顺序不一致: %s"
                            % ", ".join(inputs))

    files = [f for f in inputs
             if os.path.exists(os.path.join(workdir, f))]
    report["scope"]["files"] = files
    if not files:
        # 先处理已发现的问题；只有真正空的工程才允许“跳过”
        for w in warnings:
            print("[check_numbering] [警告] " + w)
        if problems:
            print("[check_numbering] 发现 %d 个问题:" % len(problems))
            for p in problems:
                print("  - " + p)
            report["status"] = "fail"
            emit_report()
            return 1
        print("[check_numbering] 未发现任何 sec*.tex，跳过。")
        report["status"] = "pass"
        emit_report()
        return 0

    series_seen = 0
    used_probchain_env = False
    used_legacy = False

    legacy_mode = False  # 已有文件使用 series/resume 旧写法
    qid_seen = {}        # qid -> 首次出现位置（全章唯一）

    for idx, name in enumerate(files):
        has_pc, n_series, n_resume, n_enum = check_file(
            workdir, name, problems, warnings, qid_seen)
        if has_pc:
            used_probchain_env = True
        if legacy_mode and idx > 0 and n_enum and not has_pc \
                and n_series == 0 and n_resume == 0:
            problems.append("%s: 旧写法题链缺少 resume=probchain，"
                            "编号将重新从 1 开始" % name)
        if n_series or n_resume:
            used_legacy = True
            legacy_mode = True
            series_seen += n_series
            if n_series and idx != 0:
                problems.append("%s: series=probchain 出现在非首个切片文件中"
                                % name)
            if n_series > 1:
                problems.append("%s: series=probchain 出现 %d 次（应至多 1 次）"
                                % (name, n_series))

    if used_legacy and not used_probchain_env and series_seen == 0:
        problems.append("旧写法题链缺少 series=probchain 起点（首个切片未声明 series）")
    if used_legacy and used_probchain_env:
        problems.append("probchain 环境与 series/resume 旧写法混用，题号将错位，请统一为 probchain")

    # C4：FORBIDDEN 扫描扩展到切片 \input 引入的非 sec 命名 .tex 文件
    _inc_seen = set()
    for name in files:
        _scan_included_forbidden(workdir, name, _inc_seen, problems)

    # AA：节序号连续性（装配后重号的唯一定量防线）
    check_section_numbers(workdir, files, problems, warnings)

    report["status"] = "fail" if problems else "pass"
    report["evidence"]["qid_count"] = len(qid_seen)
    emit_report()

    for w in warnings:
        print("[check_numbering] [警告] " + w)
    if problems:
        print("[check_numbering] 发现 %d 个问题:" % len(problems))
        for p in problems:
            print("  - " + p)
        return 1
    print("[check_numbering] 通过：%d 个切片文件装配完整、题链结构一致。"
          % len(files))
    return 0


if __name__ == "__main__":
    sys.exit(main())
