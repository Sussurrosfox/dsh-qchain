#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
test_templates.py — 基于当前模板的回归测试（跨平台，Python 驱动）

分两组：
  A. 纯逻辑用例（无需 xelatex）：复现 struct.md §8 报告的反例，
     验证 check_numbering.py / compare_versions.py / gen_config.py /
     build.py 的控制逻辑修复。
  B. 真实编译用例（PATH 中有 xelatex 与 pdftotext 才运行，否则跳过）：
     用当前 templates 构造最小工程，验证教师版单栏、版本剥离、
     自动续号与三脚本全链路通过。

用法: python scripts/test_templates.py
退出码: 0=全部通过（跳过不计失败）, 1=存在失败。
"""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
TEMPLATES = os.path.join(SCRIPTS, "..", "templates")
PY = sys.executable

_DIALOGUE_LINE_RE = re.compile(r"(?m)^dialogue_enabled:.*$")


def set_dialogue_enabled(cfg_text, value):
    """显式改写 config.yaml 的 dialogue_enabled（对话层模板默认 false）。

    模板默认关闭后，需要启用对话层的用例必须自己写开关，不能依赖模板默认值；
    缺键时补写一行，保证 gen_config.py 仍能生成对应宏。
    """
    line = "dialogue_enabled: %s" % value
    if _DIALOGUE_LINE_RE.search(cfg_text):
        return _DIALOGUE_LINE_RE.sub(line, cfg_text, count=1)
    tail = "" if cfg_text.endswith("\n") else "\n"
    return cfg_text + tail + line + "\n"


def enable_dialogue(cfg_text):
    """显式启用对话层（模板默认关闭，见 set_dialogue_enabled）。"""
    return set_dialogue_enabled(cfg_text, "true")


_failures = []
_skips = []


def report(name, ok, detail=""):
    print("[%s] %s%s" % ("PASS" if ok else "FAIL", name,
                         (" — " + detail) if detail and not ok else ""))
    if not ok:
        _failures.append(name)


def skip(name, why):
    print("[SKIP] %s — %s" % (name, why))
    _skips.append(name)


def load(modname, filename):
    spec = importlib.util.spec_from_file_location(
        modname, os.path.join(SCRIPTS, filename))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def run(script, *argv):
    return subprocess.run([PY, os.path.join(SCRIPTS, script)] + list(argv),
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace")


def make_project(root, main_inputs, secs):
    """复制当前模板并写入 main.tex 与切片；生成配置。返回项目目录。"""
    for f in ("header.tex", "footer.tex", "config.yaml",
              "student.tex", "teacher.tex"):
        shutil.copy(os.path.join(TEMPLATES, f), os.path.join(root, f))
    lines = ["\\input{header.tex}", "", "\\begin{document}",
             "\\begin{center}", "  {\\Huge \\textbf{\\pdMainTitle}}",
             "\\end{center}", "\\raggedcolumns", "\\pdBeginColumns", ""]
    lines += ["\\input{%s}" % n for n in main_inputs]
    lines += ["", "\\input{footer.tex}"]
    with open(os.path.join(root, "main.tex"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    for name, body in secs.items():
        with open(os.path.join(root, name), "w", encoding="utf-8") as f:
            f.write(body)
    r = run("gen_config.py", "--project", root)
    assert r.returncode == 0, r.stdout + r.stderr
    return root


def numbered_section(sec_text, numeral):
    r"""把切片首个 \section* 标题改成流水线约定的「罗马序号 + 空格」形态。

    契约（优先级高于用例，见 prompts/subagent_prompt.md:80）：
    「小节标题统一以大写罗马数字加空格开头（`I `、`II `、`III `……），
    形如 \section*{I 小节标题}……严禁使用中文数字（一、二、三）」。
    check_numbering.py 的 AA 门禁（check_section_numbers，HEAD dde354e 新增）
    对**多切片**工程强制核对节序号：缺序号即 error（装配后重号的唯一定量
    防线）。单切片工程该门禁直接跳过，故只有 t_real_build /
    t_real_build_dialogue 这类双切片用例需要显式编号。
    """
    out = []
    done = False
    for line in sec_text.split("\n"):
        if not done and line.startswith("\\section*{"):
            out.append("\\section*{%s %s" % (numeral, line[len("\\section*{"):]))
            done = True
        else:
            out.append(line)
    return "\n".join(out)


SEC_OK = r"""\section*{第一节}
\begin{microknowledge}[核心定义与记号]
加法基础。
\end{microknowledge}
\begin{probchain}
% qid: t-entry
\item \qtype{进入题} 计算 $1+1=$\fillin[$2$]{15mm}[1/2/3/4]。
\ansspace{1cm}
\begin{solution}
$2$。
\end{solution}
\begin{teacherNote}
观察加法。
\end{teacherNote}
% qid: t-identify
\item \qtype{辨认题} 判断：$2+2=4$ 是否成立？\fillin[成立]{15mm}[成立/不成立/无法判定]
\ansspace{1cm}
\begin{solution}
成立。
\end{solution}
\begin{teacherNote}
确认判据。
\end{teacherNote}
\end{probchain}
\begin{knowledgebox}[本节结论]
加法事实。
\end{knowledgebox}
"""


# ---------------------------------------------------------------- A. 纯逻辑

SEC_DLG = r"""\section*{第一节}
\begin{sectiondialogue}[入口]
\speaker{$\Psi$}{逆命题是否成立？}
\speaker{$\gamma$}{未必，先看一个反例。}
\speaker{$\beta$}{我枚举阶数。}
\speaker{$\alpha$}{难道数一数就能代替证明？}
\speaker{$\Psi$}{本节任务 SECTASKMARK：动笔验算这个猜测！}
\end{sectiondialogue}
\begin{exampledialogue}[引例]
% dialogue: qid=t-entry
\speaker{$\Psi$}{难道该猜测 ENTRYQMARK 成立？}
\speaker{$\alpha$}{若存在则指数就是 2。\dlgteacher{（DLGSECRET 确认矛盾。）}}
\speaker{$\gamma$}{未必，为何不能反着看？}
\speaker{$\Psi$}{究竟谁对，动笔算一算便知！}
\end{exampledialogue}
\begin{microknowledge}[核心定义与记号]
加法基础。
\end{microknowledge}
\begin{probchain}
% qid: t-entry
\item \qtype{进入题} 计算 $1+1=$\fillin[$2$]{15mm}[1/2/3/4]。
\ansspace{1cm}
\begin{solution}
$2$。
\end{solution}
\begin{teacherNote}
观察加法。
\end{teacherNote}
\end{probchain}
\begin{knowledgebox}[本节结论]
加法事实。
\end{knowledgebox}
"""

COVERAGE_DLG = ("| dialogue-hook | sec1 | 逆命题冲突 | 承接 t-entry |\n"
                "| t-entry | sec1 | 进入题 | guided |\n")


def t_dialogue_checks():
    """check_dialogue.py：结构、位置、绑定、泄露、配置范围。"""
    import re as _re

    def proj(sec, cov=COVERAGE_DLG, cfg_patch=None):
        d = tempfile.mkdtemp()
        make_project(d, ["sec1.tex"], {"sec1.tex": sec})
        if cov is not None:
            with open(os.path.join(d, "coverage-map.md"), "w",
                      encoding="utf-8") as f:
                f.write(cov)
        # 对话层是可选特性且默认关闭：本用例默认显式启用，
        # 再由各断言自己改写开关验证 false / 列表范围。
        if cfg_patch is None:
            cfg_patch = enable_dialogue
        if cfg_patch:
            p = os.path.join(d, "config.yaml")
            with open(p, encoding="utf-8") as f:
                c = f.read()
            with open(p, "w", encoding="utf-8") as f:
                f.write(cfg_patch(c))
        return d

    ok = []
    # 含两种对话块的合规工程 → 通过
    d = proj(SEC_DLG)
    r = run("check_dialogue.py", d)
    ok.append(r.returncode == 0)
    # 缺 sectiondialogue → 失败
    d = proj(_re.sub(r"(?s)\\begin\{sectiondialogue\}.*?"
                     r"\\end\{sectiondialogue\}\n?", "", SEC_DLG))
    r = run("check_dialogue.py", d)
    ok.append(r.returncode == 1 and "缺少 sectiondialogue" in r.stdout)
    # 对话块混入 solution → 泄露判失败
    d = proj(SEC_DLG.replace("\\speaker{$\\beta$}{我枚举阶数。}",
                             "\\speaker{$\\beta$}{枚举。} "
                             "\\begin{solution}泄露\\end{solution}"))
    r = run("check_dialogue.py", d)
    ok.append(r.returncode == 1 and "对话块内禁止" in r.stdout)
    # exampledialogue 绑定不存在的 qid → 失败
    d = proj(SEC_DLG.replace("% dialogue: qid=t-entry",
                             "% dialogue: qid=t-nope"))
    r = run("check_dialogue.py", d)
    ok.append(r.returncode == 1 and "不是本切片题目 qid" in r.stdout)
    # 旧工程：dialogue_enabled: false 且无对话块 → 完全沿用旧流程
    d = proj(SEC_OK, cov=None,
             cfg_patch=lambda c: set_dialogue_enabled(c, "false"))
    r = run("check_dialogue.py", d)
    ok.append(r.returncode == 0 and "未使用对话层" in r.stdout)
    # 列表形式：sec1 不在启用列表却含对话块 → 失败
    d = proj(SEC_DLG,
             cfg_patch=lambda c: set_dialogue_enabled(c, "sec2"))
    r = run("check_dialogue.py", d)
    ok.append(r.returncode == 1 and "启用范围" in r.stdout)
    # 缺 coverage-map.md → 失败
    d = proj(SEC_DLG, cov=None)
    r = run("check_dialogue.py", d)
    ok.append(r.returncode == 1 and "coverage-map.md" in r.stdout)
    # unprompted 入口题配对话 → 失败
    d = proj(SEC_DLG.replace("\\item \\qtype{进入题}",
                             "\\item \\practicemode{unprompted} "
                             "\\qtype{进入题}"))
    r = run("check_dialogue.py", d)
    ok.append(r.returncode == 1 and "unprompted" in r.stdout)
    report("对话层结构/泄露/配置检查（check_dialogue）", all(ok), str(ok))

def t_fillin_parser():
    """V6：fillin 答案含花括号不得吞入宽度与尾部；V11：选项解析。"""
    cv = load("cv", "compare_versions.py")
    cases = [
        (r"\fillin[\frac{1}{2}]{20mm} TAIL", ["\\frac{1}{2}"]),
        (r"\fillin[是]{20mm}", ["是"]),
        (r"\fillin{20mm}", []),
        (r"\fillin[a\]b]{20mm}", ["a\\]b"]),
        (r"x \fillin[$e^{x}$]{25mm} y", ["$e^{x}$"]),
        # 选择题化填空：宽度之后的 [选项...] 不得被当作答案扫入
        (r"\fillin[\frac{1}{2}]{20mm}[1/3/2/3]", ["\\frac{1}{2}"]),
        (r"\fillin[成立]{15mm}[成立/不成立/无法判定]", ["成立"]),
    ]
    bad = [(src, cv.extract_fillin_answers(src), want)
           for src, want in cases
           if cv.extract_fillin_answers(src) != want]
    report("fillin 答案解析（V6）", not bad, str(bad))

    entry_cases = [
        (r"\fillin[$2$]{15mm}[1/2/3/4]",
         [("$2$", "15mm", "1/2/3/4")]),
        (r"\fillin[成立]{15mm} TAIL",
         [("成立", "15mm", None)]),
        (r"\fillin[\frac{1}{2}]{20mm}[1/3/2/3]",
         [("\\frac{1}{2}", "20mm", "1/3/2/3")]),
        (r"\fillin{20mm}", [(None, "20mm", None)]),
        # 注释性质由 mask_comments 保证，此处只验证解析器宽容度
        (r"\fillin [是] {20mm} [是/否/不一定]",
         [("是", "20mm", "是/否/不一定")]),
    ]
    bad2 = [(src, cv.extract_fillin_entries(src), want)
            for src, want in entry_cases
            if cv.extract_fillin_entries(src) != want]
    report("fillin 三元组解析（V11 选项）", not bad2, str(bad2))

    # 选项序列归一化：剔除合法选项出现，保留选项之外的答案命中。
    # 112ca3e：PDF 侧 \fillin 选项渲染为全角 `（甲／乙／丙）`，旧实现只吐
    # 半角形态 → 选项区从未被抹掉（答案按钮文本漏进学生版泄露扫描）。
    # 现实现吐全部字形变体；C2 红线：绝不单独吐本空正确选项（"2" 不在列）。
    seqs = cv.option_sequences(r"\fillin[$2$]{15mm}[$2$/$3$/$4$] "
                               r"% \fillin[成立]{15mm}[是/否]")
    want = ["2/3/4", "(2/3/4)", "（2/3/4）",
            "2／3／4", "(2／3／4)", "（2／3／4）"]
    report("选项序列归一化（V11）",
           seqs == want and "2" not in seqs, str(seqs))


def t_fillin_options_gate():
    """V11：check_numbering.py 选择题化填空门禁。"""
    def proj(sec):
        d = tempfile.mkdtemp()
        make_project(d, ["sec1.tex"], {"sec1.tex": sec})
        return d
    base = ("\\section*{第一节}\n"
            "\\begin{microknowledge}[核心定义与记号]加法。\\end{microknowledge}\n"
            "\\begin{probchain}\n"
            "% qid: t-entry\n"
            "\\item \\qtype{进入题} 计算 $1+1=$\n"
            "@FILLIN@\n"
            "\\ansspace{1cm}\n"
            "\\begin{solution}$2$。\\end{solution}\n"
            "\\begin{teacherNote}观察。\\end{teacherNote}\n"
            "\\end{probchain}\n"
            "\\begin{knowledgebox}[本节结论]结论。\\end{knowledgebox}\n")
    ok = []
    # 合规：3 个选项且含答案
    d = proj(base.replace("@FILLIN@", r"\fillin[$2$]{15mm}[1/2/3/4]。"))
    r = run("check_numbering.py", d)
    ok.append(r.returncode == 0)
    # 缺选项 → 失败
    d = proj(base.replace("@FILLIN@", r"\fillin[$2$]{15mm}。"))
    r = run("check_numbering.py", d)
    ok.append(r.returncode == 1 and "未配置选项" in r.stdout)
    # 少于 3 个选项 → 失败
    d = proj(base.replace("@FILLIN@", r"\fillin[$2$]{15mm}[1/2]。"))
    r = run("check_numbering.py", d)
    ok.append(r.returncode == 1 and "至少 3 个" in r.stdout)
    # 答案不在选项中 → 失败
    d = proj(base.replace("@FILLIN@", r"\fillin[$2$]{15mm}[1/3/5]。"))
    r = run("check_numbering.py", d)
    ok.append(r.returncode == 1 and "不在选项" in r.stdout)
    # 选项重复 → 失败
    d = proj(base.replace("@FILLIN@", r"\fillin[$2$]{15mm}[2/2/3]。"))
    r = run("check_numbering.py", d)
    ok.append(r.returncode == 1 and "重复" in r.stdout)
    # 空项 → 失败
    d = proj(base.replace("@FILLIN@", r"\fillin[$2$]{15mm}[/2/3]。"))
    r = run("check_numbering.py", d)
    ok.append(r.returncode == 1 and "空项" in r.stdout)
    # 缺答案 → 失败
    d = proj(base.replace("@FILLIN@", r"\fillin{15mm}[1/2/3]。"))
    r = run("check_numbering.py", d)
    ok.append(r.returncode == 1 and "缺少参考答案" in r.stdout)
    # 注释掉的 \fillin 不参与检查
    d = proj(base.replace("@FILLIN@",
                          r"% \fillin[$2$]{15mm}" + "\n" + r"见上。"))
    r = run("check_numbering.py", d)
    ok.append(r.returncode == 0)
    report("选择题化填空门禁（V11）", all(ok), str(ok))


def t_knowledge_boxes_gate():
    """P0: check_numbering.py 强制校验 knowledgebox 与 microknowledge 门禁。"""
    def proj(sec):
        d = tempfile.mkdtemp()
        make_project(d, ["sec1.tex"], {"sec1.tex": sec})
        return d
    base = ("\\section*{第一节}\n"
            "\\begin{microknowledge}[核心定义与记号]加法。\\end{microknowledge}\n"
            "\\begin{probchain}\n"
            "% qid: t-entry\n"
            # $ 定界符必须成对：adc70c8 起 check_numbering 的
            # check_math_delims_balanced 会按整文件未转义 $ 的奇偶性报错。
            # 旧夹具写成 `$1+1=\fillin[$2$]`（漏掉 `=` 后那个收尾 $），
            # 整文件 5 个 $ 为奇数 → 门禁正当报错。契约形态见 SEC_OK：
            # `$1+1=$\fillin[$2$]{15mm}[...]`（公式外再进 \fillin 的答案参数）。
            "\\item \\qtype{进入题} 计算 $1+1=$\\fillin[$2$]{15mm}[1/2/3/4]。\n"
            "\\ansspace{1cm}\n"
            "\\begin{solution}$2$。\\end{solution}\n"
            "\\begin{teacherNote}观察。\\end{teacherNote}\n"
            "\\end{probchain}\n"
            "\\begin{knowledgebox}[本节结论]结论。\\end{knowledgebox}\n")
    ok = []
    # 完整双框结构 → 通过
    d = proj(base)
    r = run("check_numbering.py", d)
    ok.append(r.returncode == 0)
    # 缺失 knowledgebox → 失败
    no_kb = base.replace("\\begin{knowledgebox}[本节结论]结论。\\end{knowledgebox}\n", "")
    d = proj(no_kb)
    r = run("check_numbering.py", d)
    ok.append(r.returncode == 1 and "缺失章节末知识总结框" in r.stdout)
    # 缺失 microknowledge → 失败
    no_mk = base.replace("\\begin{microknowledge}[核心定义与记号]加法。\\end{microknowledge}\n", "")
    d = proj(no_mk)
    r = run("check_numbering.py", d)
    ok.append(r.returncode == 1 and "缺失前置知识卡" in r.stdout)
    report("知识框与微知识卡强制门禁（P0）", all(ok), str(ok))


def t_config_parser():
    """V10：引号内 # 两种解析路径结果一致。"""
    gc = load("gc", "gen_config.py")
    text = 'main_title: "Title # subtitle"\ncolumns: 2\n'
    got = gc.parse_flat_yaml(text)
    ok = got.get("main_title") == "Title # subtitle"
    try:
        import yaml
        ref = {k: str(v) for k, v in yaml.safe_load(text).items()}
        ok = ok and got == ref
    except ImportError:
        pass
    errs = gc.validate({"columns": "0", "orientation": "sideways",
                        "margin_top": "1", "bogus_key": "x"})
    report("配置解析与校验（V10）", ok and len(errs) == 4,
           "got=%r errs=%r" % (got, errs))


def t_assembly_missing_and_dup():
    """V3/V4：缺失切片与重复装配必须失败。"""
    with tempfile.TemporaryDirectory() as d:
        make_project(d, ["sec404.tex"], {})
        r = run("check_numbering.py", d)
        ok1 = r.returncode == 1 and "不存在" in r.stdout
    with tempfile.TemporaryDirectory() as d:
        make_project(d, ["sec1.tex", "sec1.tex"], {"sec1.tex": SEC_OK})
        r = run("check_numbering.py", d)
        ok2 = r.returncode == 1 and "重复装配" in r.stdout
    with tempfile.TemporaryDirectory() as d:
        make_project(d, [], {})  # 真空工程允许跳过
        r = run("check_numbering.py", d)
        ok3 = r.returncode == 0
    with tempfile.TemporaryDirectory() as d:
        make_project(d, ["sec404.tex"], {})
        r = run("check_numbering.py", d, "--init")
        ok4 = r.returncode == 0 and "警告" in r.stdout
    report("装配缺失/重复/空工程/--init（V3,V4）",
           ok1 and ok2 and ok3 and ok4)


def t_item_level_checks():
    """逐题答案关联、禁用宏、qid 唯一性。"""
    # 缺 solution 的题必须报错
    sec_bad = SEC_OK.replace("\\begin{solution}\n成立。\n\\end{solution}\n", "")
    with tempfile.TemporaryDirectory() as d:
        make_project(d, ["sec1.tex"], {"sec1.tex": sec_bad})
        r = run("check_numbering.py", d)
        ok1 = r.returncode == 1 and "solution" in r.stdout
    # 切片改写全局计数器 / 版本开关必须报错
    sec_evil = SEC_OK.replace("\\begin{probchain}",
                              "\\setcounter{pdprob}{0}\n\\begin{probchain}")
    with tempfile.TemporaryDirectory() as d:
        make_project(d, ["sec1.tex"], {"sec1.tex": sec_evil})
        r = run("check_numbering.py", d)
        ok2 = r.returncode == 1 and "全局状态" in r.stdout
    # qid 重复必须报错；缺失只警告
    sec_dup = SEC_OK + SEC_OK
    with tempfile.TemporaryDirectory() as d:
        make_project(d, ["sec1.tex"], {"sec1.tex": sec_dup})
        r = run("check_numbering.py", d)
        ok3 = r.returncode == 1 and "qid" in r.stdout
    with tempfile.TemporaryDirectory() as d:
        make_project(d, ["sec1.tex"],
                     {"sec1.tex": SEC_OK.replace("% qid: t-entry\n", "")})
        r = run("check_numbering.py", d)
        ok4 = r.returncode == 0 and "qid" in r.stdout
    report("逐题答案关联/禁用宏/qid（V5 源级防线）",
           ok1 and ok2 and ok3 and ok4)


def t_visibility_scan():
    """V7/V8：题干区提示判失败；题后区域记警告；单行结构不误报。"""
    # V7：unprompted 题教师内容之后的可见 microknowledge → 警告不静默
    sec_post = SEC_OK.replace(
        "\\begin{solution}\n$2$。\n\\end{solution}",
        "\\begin{solution}\n$2$。\n\\end{solution}\n"
        "\\begin{microknowledge}[补充]\n后续定义。\n\\end{microknowledge}")
    sec_post = sec_post.replace("\\item \\qtype{进入题}",
                                "\\item \\practicemode{unprompted} "
                                "\\qtype{进入题}")
    with tempfile.TemporaryDirectory() as d:
        make_project(d, ["sec1.tex"], {"sec1.tex": sec_post})
        r = run("check_numbering.py", d)
        ok1 = r.returncode == 0 and "教师内容之后" in r.stdout
    # 题干区（solution 之前）的提示标记 → 失败
    sec_stem = sec_post.replace(
        "\\item \\practicemode{unprompted} \\qtype{进入题}",
        "\\item \\practicemode{unprompted} \\qtype{进入题} "
        "\\begin{microknowledge}[提示]\n看这里。\n\\end{microknowledge}")
    with tempfile.TemporaryDirectory() as d:
        make_project(d, ["sec1.tex"], {"sec1.tex": sec_stem})
        r = run("check_numbering.py", d)
        ok2 = r.returncode == 1 and "提示标记" in r.stdout
    # V8：同一行开启题链、标记模式并闭合，不误报“题块之外”
    sec_line = ("\\section*{S}\n"
                "\\begin{microknowledge}[核心定义与记号]定义。\\end{microknowledge}\n"
                "\\begin{probchain}\n% qid: one\n"
                "\\item \\practicemode{guided} Q\n\\ansspace{1cm}\n"
                "\\begin{solution}A\\end{solution}\n"
                "\\begin{teacherNote}N\\end{teacherNote}\n"
                "\\end{probchain}\n"
                "\\begin{knowledgebox}[本节结论]结论。\\end{knowledgebox}\n")
    with tempfile.TemporaryDirectory() as d:
        make_project(d, ["sec1.tex"], {"sec1.tex": sec_line})
        r = run("check_numbering.py", d)
        ok3 = r.returncode == 0
    report("可见性扫描与单行结构（V7,V8）", ok1 and ok2 and ok3,
           "stem_ok=%s post_ok=%s line_ok=%s" % (ok2, ok1, ok3))


def t_second_pass_failure():
    """V2：第二遍编译失败不得继承第一遍成功状态。"""
    from unittest import mock
    b = load("build", "build.py")
    with tempfile.TemporaryDirectory() as d:
        for t in ("student.tex",):
            open(os.path.join(d, t), "w").write("x")
        calls = {"n": 0}

        def fake_run(cmd, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                open(os.path.join(d, "student.pdf"), "w").write("p")
                open(os.path.join(d, "student.log"), "w").write(
                    "[problem-driven] SUMMARY solution=1, "
                    "teacherNote=1, fillin=0\n[problem-driven] 学生版已剥离\n")
                return subprocess.CompletedProcess(cmd, 0, "ok")
            return subprocess.CompletedProcess(cmd, 1, "! boom")

        class A:
            max_retry = 0
            timeout = 60
        with mock.patch.object(b.subprocess, "run", fake_run):
            ok, _ = b.compile_target(d, "student", A())
    report("第二遍失败判失败（V2）", not ok)


def t_multicol_warning_scan():
    """V1 门禁：multicol 收到 1 栏的自动改版警告必须判失败。"""
    b = load("build2", "build.py")

    class A:
        allow_mdframed_breaks = False
        max_overfull_pt = 10.0
        max_underfull_student = None
        max_underfull_teacher = 3
        strict = False
    log = ("Package multicol Warning: Using `1' columns doesn't seem a "
           "good idea.\n I therefore use two columns instead on input "
           "line 20.\n")
    errors, _ = b.scan_log(log, "teacher", A())
    report("multicol 1 栏告警判失败（V1 门禁）", bool(errors))


def t_missing_summary_evidence():
    """V9：日志/SUMMARY 证据缺失默认返回 2，--diagnostic 明示跳过。"""
    with tempfile.TemporaryDirectory() as d:
        make_project(d, ["sec1.tex"], {"sec1.tex": SEC_OK})
        # 手工制造最小可读 PDF（无内容页），不生成日志
        for name in ("student.pdf", "teacher.pdf"):
            with open(os.path.join(d, name), "wb") as f:
                f.write(MINIMAL_PDF)
        if not shutil.which("pdftotext"):
            skip("证据缺失处理（V9）", "无 pdftotext")
            return
        r = run("compare_versions.py", d)
        ok1 = r.returncode == 2 and "证据缺失" in r.stdout
        r2 = run("compare_versions.py", d, "--diagnostic")
        ok2 = r2.returncode in (0, 1) and "已跳过" in r2.stdout
        report("证据缺失不得谎报通过（V9）", ok1 and ok2,
               "rc=%s/%s" % (r.returncode, r2.returncode))


# 最小可读 PDF（单空白页，poppler 可重构 xref）
MINIMAL_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n")


# ------------------------------------------------------- A2. F1-F4 门禁与安全演练回归

def t_knowledge_in_teacher_zone():
    """Case 1 (F1): 验证知识框/微知识卡藏在 solution/teacherNote 教师专属区中被 check_pedagogy 与 check_numbering 拒绝。"""
    def proj(sec):
        d = tempfile.mkdtemp()
        make_project(d, ["sec1.tex"], {"sec1.tex": sec})
        return d

    ok = []
    # 1. 知识框藏在 solution 中（外部缺失），check_pedagogy 与 check_numbering 均应拦截
    sec_kb_in_sol = (
        "\\section*{第一节}\n"
        "\\begin{microknowledge}[核心定义与记号]加法。\\end{microknowledge}\n"
        "\\begin{probchain}\n"
        "% qid: t-entry\n"
        "\\item \\qtype{进入题} 计算 $1+1=\\fillin[$2$]{15mm}[1/2/3/4]。\n"
        "\\ansspace{1cm}\n"
        "\\begin{solution}\n"
        "$2$。\n"
        "\\begin{knowledgebox}[本节结论]藏在解答中的结论框。\\end{knowledgebox}\n"
        "\\end{solution}\n"
        "\\begin{teacherNote}观察。\\end{teacherNote}\n"
        "\\end{probchain}\n"
    )
    d = proj(sec_kb_in_sol)
    r_ped = run("check_pedagogy.py", d)
    r_num = run("check_numbering.py", d)
    ok.append(r_ped.returncode == 1 and "缺失章节末知识总结框" in r_ped.stdout)
    ok.append(r_num.returncode == 1 and "缺失章节末知识总结框" in r_num.stdout)

    # 2. 微知识卡藏在 teacherNote 中（外部缺失），check_pedagogy 与 check_numbering 均应拦截
    sec_mk_in_note = (
        "\\section*{第一节}\n"
        "\\begin{probchain}\n"
        "% qid: t-entry\n"
        "\\item \\qtype{进入题} 计算 $1+1=\\fillin[$2$]{15mm}[1/2/3/4]。\n"
        "\\ansspace{1cm}\n"
        "\\begin{solution}$2$。\\end{solution}\n"
        "\\begin{teacherNote}\n"
        "观察。\n"
        "\\begin{microknowledge}[核心定义与记号]藏在教师批注中的知识卡。\\end{microknowledge}\n"
        "\\end{teacherNote}\n"
        "\\end{probchain}\n"
        "\\begin{knowledgebox}[本节结论]结论。\\end{knowledgebox}\n"
    )
    d = proj(sec_mk_in_note)
    r_ped = run("check_pedagogy.py", d)
    r_num = run("check_numbering.py", d)
    ok.append(r_ped.returncode == 1 and "缺失前置微知识卡" in r_ped.stdout)
    ok.append(r_num.returncode == 1 and "缺失前置知识卡" in r_num.stdout)

    report("教师区知识框与微知识卡拦截（F1 教师区可见性门禁）", all(ok), str(ok))


def t_microknowledge_position_gate():
    """Case 2 (F1): 验证 microknowledge 放在 probchain 题目后面时被 check_pedagogy 拒绝。"""
    def proj(sec):
        d = tempfile.mkdtemp()
        make_project(d, ["sec1.tex"], {"sec1.tex": sec})
        return d

    ok = []
    # 1. microknowledge 放置在 probchain 之后（认知颠倒）
    sec_mk_after = (
        "\\section*{第一节}\n"
        "\\begin{probchain}\n"
        "% qid: t-entry\n"
        "\\item \\qtype{进入题} 计算 $1+1=\\fillin[$2$]{15mm}[1/2/3/4]。\n"
        "\\ansspace{1cm}\n"
        "\\begin{solution}$2$。\\end{solution}\n"
        "\\begin{teacherNote}观察。\\end{teacherNote}\n"
        "\\end{probchain}\n"
        "\\begin{microknowledge}[核心定义与记号]加法。\\end{microknowledge}\n"
        "\\begin{knowledgebox}[本节结论]结论。\\end{knowledgebox}\n"
    )
    d = proj(sec_mk_after)
    r = run("check_pedagogy.py", d)
    ok.append(r.returncode == 1 and "所有前置知识卡均出现在题目之后" in r.stdout)

    # 2. knowledgebox 出现在题链中间（probchain 之前），未在节末
    sec_kb_before = (
        "\\section*{第一节}\n"
        "\\begin{microknowledge}[核心定义与记号]加法。\\end{microknowledge}\n"
        "\\begin{knowledgebox}[本节结论]提前出现的结论。\\end{knowledgebox}\n"
        "\\begin{probchain}\n"
        "% qid: t-entry\n"
        "\\item \\qtype{进入题} 计算 $1+1=\\fillin[$2$]{15mm}[1/2/3/4]。\n"
        "\\ansspace{1cm}\n"
        "\\begin{solution}$2$。\\end{solution}\n"
        "\\begin{teacherNote}观察。\\end{teacherNote}\n"
        "\\end{probchain}\n"
    )
    d = proj(sec_kb_before)
    r = run("check_pedagogy.py", d)
    ok.append(r.returncode == 1 and "knowledgebox 出现在题链中间而非节末" in r.stdout)

    report("微知识卡与知识框相对位置门禁（F1 语义相对位置）", all(ok), str(ok))


def t_knowledgebox_closure_gate():
    """Case 3 (F1): 验证 knowledgebox 未闭合或 \\end 掉入教师区时被 check_pedagogy 拒绝。"""
    def proj(sec):
        d = tempfile.mkdtemp()
        make_project(d, ["sec1.tex"], {"sec1.tex": sec})
        return d

    ok = []
    # 1. knowledgebox 未闭合（无 \\end{knowledgebox}）
    sec_unclosed = (
        "\\section*{第一节}\n"
        "\\begin{microknowledge}[核心定义与记号]加法。\\end{microknowledge}\n"
        "\\begin{probchain}\n"
        "% qid: t-entry\n"
        "\\item \\qtype{进入题} 计算 $1+1=\\fillin[$2$]{15mm}[1/2/3/4]。\n"
        "\\ansspace{1cm}\n"
        "\\begin{solution}$2$。\\end{solution}\n"
        "\\begin{teacherNote}观察。\\end{teacherNote}\n"
        "\\end{probchain}\n"
        "\\begin{knowledgebox}[本节结论]未闭合结论框。\n"
    )
    d = proj(sec_unclosed)
    r = run("check_pedagogy.py", d)
    ok.append(r.returncode == 1 and "knowledgebox 环境未闭合（缺少对应的学生可见 \\end{knowledgebox}）" in r.stdout)

    # 2. \\end{knowledgebox} 错误落入 solution 教师区
    sec_end_in_teacher = (
        "\\section*{第一节}\n"
        "\\begin{microknowledge}[核心定义与记号]加法。\\end{microknowledge}\n"
        "\\begin{knowledgebox}[本节结论]提前开启。\n"
        "\\begin{probchain}\n"
        "% qid: t-entry\n"
        "\\item \\qtype{进入题} 计算 $1+1=\\fillin[$2$]{15mm}[1/2/3/4]。\n"
        "\\ansspace{1cm}\n"
        "\\begin{solution}\n"
        "$2$。\n"
        "\\end{knowledgebox}\n"
        "\\end{solution}\n"
        "\\begin{teacherNote}观察。\\end{teacherNote}\n"
        "\\end{probchain}\n"
    )
    d = proj(sec_end_in_teacher)
    r = run("check_pedagogy.py", d)
    ok.append(r.returncode == 1 and "错误落入教师区" in r.stdout)

    report("知识框闭合性与防掉入教师区门禁（F1 闭合性）", all(ok), str(ok))


def t_option_quality_gate():
    """Case 4 (F2): 验证 check_option_quality 能够拦截数值等价与 LaTeX 表面等价的重复选项。"""
    def proj(sec):
        d = tempfile.mkdtemp()
        make_project(d, ["sec1.tex"], {"sec1.tex": sec})
        return d

    base = (
        "\\section*{第一节}\n"
        "\\begin{microknowledge}[核心定义与记号]加法。\\end{microknowledge}\n"
        "\\begin{probchain}\n"
        "% qid: t-entry\n"
        "\\item \\qtype{进入题} 计算：\n"
        "@FILLIN@\n"
        "\\ansspace{1cm}\n"
        "\\begin{solution}$2$。\\end{solution}\n"
        "\\begin{teacherNote}观察。\\end{teacherNote}\n"
        "\\end{probchain}\n"
        "\\begin{knowledgebox}[本节结论]结论。\\end{knowledgebox}\n"
    )
    ok = []
    # 1. 数值等价：0.5 与 \frac{1}{2} 数值等价，应被 check_option_quality 拦截
    d = proj(base.replace("@FILLIN@", r"\fillin[$0.5$]{15mm}[0.5/\frac{1}{2}/2/3]。"))
    r = run("check_option_quality.py", d)
    ok.append(r.returncode == 1 and "数值等价" in r.stdout)

    # 2. LaTeX 表面等价：\mathbf{2} 与 \mathrm{2} 表面归一化重复，应被 check_option_quality 拦截
    d = proj(base.replace("@FILLIN@", r"\fillin[$2$]{15mm}[$\mathbf{2}$/\mathrm{2}/3/4]。"))
    r = run("check_option_quality.py", d)
    ok.append(r.returncode == 1 and "表面归一化后存在重复" in r.stdout)

    # 3. 合规选项无重复无数值等价，应通过
    d = proj(base.replace("@FILLIN@", r"\fillin[$2$]{15mm}[1/2/3/4]。"))
    r = run("check_option_quality.py", d)
    ok.append(r.returncode == 0)

    report("选择题选项质量门禁（F2 表面与数值等价拦截）", all(ok), str(ok))


def t_coverage_qid_fallback_block():
    """Case 5 (F4): 验证 coverage-map 与切片题目 qid 错配时，check_budget 检测到 _fallback_matches 并硬阻断。"""
    def proj(sec, cov):
        d = tempfile.mkdtemp()
        make_project(d, ["sec1.tex"], {"sec1.tex": sec})
        with open(os.path.join(d, "coverage-map.md"), "w", encoding="utf-8") as f:
            f.write(cov)
        return d

    ok = []
    # 1. coverage-map 中的 qid 与切片不匹配（期待 mismatched_qid，切片实际为 t-entry），触发 fallback 并被 check_budget 硬阻断
    cov_bad = (
        "| node_id | section | delivery_role | problem | teach_method | pitfall | planned_minutes |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| N1 | sec1.tex | core | mismatched_qid | 启发式点拨 | 易混淆概念 | 5 |\n"
    )
    d = proj(SEC_OK, cov_bad)
    r = run("check_budget.py", d)
    ok.append(r.returncode == 1 and "未精确匹配" in r.stdout and "顺序兜底" in r.stdout)

    # 2. coverage-map 中的 qid 正确匹配切片中的 t-entry 与 t-identify，不触发 fallback 阻断
    cov_good = (
        "| node_id | section | delivery_role | problem | carrier_qid | teach_method | pitfall | planned_minutes |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| t-entry | sec1.tex | core | t-entry | t-entry | 启发式点拨 | 易混淆概念 | 5 |\n"
        "| t-identify | sec1.tex | support | t-identify | t-identify | 验证法 | 误判真假 | 5 |\n"
    )
    d = proj(SEC_OK, cov_good)
    r = run("check_budget.py", d)
    ok.append(r.returncode == 0 and "未精确匹配" not in r.stdout)

    report("覆盖身份精确匹配与防静默兜底硬阻断（F4）", all(ok), str(ok))


# ------------------------------------------------------- B. 真实编译用例

def t_real_build_dialogue():
    """对话层真实编译：含两种对话块的 section 与无对话的旧 section 混合装配。"""
    if not (shutil.which("xelatex") and shutil.which("pdftotext")):
        skip("真实构建对话层工程", "缺少 xelatex 或 pdftotext")
        return
    import re as _re
    with tempfile.TemporaryDirectory() as d:
        sec2_old = SEC_OK.replace("第一节", "第二节") \
            .replace("t-entry", "t2-entry").replace("t-identify", "t2-identify")
        # 双切片工程必须写节序号（check_numbering AA；契约见 numbered_section）
        make_project(d, ["sec1.tex", "sec2.tex"],
                     {"sec1.tex": numbered_section(SEC_DLG, "I"),
                      "sec2.tex": numbered_section(sec2_old, "II")})
        # 分节逐步改造：只对 sec1 启用对话层
        p = os.path.join(d, "config.yaml")
        with open(p, encoding="utf-8") as f:
            c = f.read()
        with open(p, "w", encoding="utf-8") as f:
            f.write(set_dialogue_enabled(c, "sec1"))
        r = run("gen_config.py", "--project", d)
        assert r.returncode == 0, r.stdout + r.stderr
        # 流水线纪律：构建前先执行选择题选项随机打乱（t2_shuffle_options 节点）
        r = run("shuffle_options.py", d)
        assert r.returncode == 0, r.stdout + r.stderr
        with open(os.path.join(d, "coverage-map.md"), "w",
                  encoding="utf-8") as f:
            f.write(COVERAGE_DLG)
        r = run("check_numbering.py", d)
        ok = r.returncode == 0
        r = run("check_dialogue.py", d)
        ok = ok and r.returncode == 0
        r = run("build.py", d)
        ok = ok and r.returncode == 0
        if not ok:
            report("真实构建对话层工程", False, (r.stdout or "")[-1500:])
            return
        r = run("compare_versions.py", d)
        ok2 = r.returncode == 0
        cv = load("cv_dlg", "compare_versions.py")
        stu = "\n".join(cv.pdf_pages_text(os.path.join(d, "student.pdf")))
        tea = "\n".join(cv.pdf_pages_text(os.path.join(d, "teacher.pdf")))
        # 本环境 poppler 对 CJK 文本抽取不可靠（既有工程同样如此），
        # 故可见性断言使用 ASCII 标记；双栏换行问题用去空白规避
        stu_c = _re.sub(r"\s+", "", stu)
        tea_c = _re.sub(r"\s+", "", tea)
        # 学生版：可见提问与任务，不见 \dlgteacher 秘句
        ok3 = "SECTASKMARK" in stu_c and "ENTRYQMARK" in stu_c
        ok4 = "DLGSECRET" not in stu_c
        ok5 = "DLGSECRET" in tea_c
        # 旧 section（无对话块）行为不变：题号连续 1..3（sec1 一题 + sec2 两题）
        nums = _re.findall(r"(?m)^\s*(\d+)\.", stu)
        ok6 = sorted(nums) == ["1", "2", "3"]
        # dialogue_student_reveal: full 时学生版应显示 \dlgteacher 内容
        with open(p, encoding="utf-8") as f:
            c = f.read()
        with open(p, "w", encoding="utf-8") as f:
            f.write(c.replace("dialogue_student_reveal: prompt_only",
                              "dialogue_student_reveal: full"))
        r = run("gen_config.py", "--project", d)
        ok7 = r.returncode == 0
        r = run("build.py", d)
        ok7 = ok7 and r.returncode == 0
        stu2 = "\n".join(cv.pdf_pages_text(os.path.join(d, "student.pdf")))
        ok7 = ok7 and "DLGSECRET" in _re.sub(r"\s+", "", stu2)
        report("真实构建对话层工程",
               ok and ok2 and ok3 and ok4 and ok5 and ok6 and ok7,
               "gates=%s compare=%s stu_dlg=%s hide=%s show=%s nums=%r full=%s"
               % (ok, ok2, ok3, ok4, ok5, nums, ok7))


def t_real_build():
    if not (shutil.which("xelatex") and shutil.which("pdftotext")):
        skip("真实构建最小工程（V1/V5 链路）", "缺少 xelatex 或 pdftotext")
        return
    with tempfile.TemporaryDirectory() as d:
        # 双切片工程必须写节序号（check_numbering AA；契约见 numbered_section）
        secs = {"sec1.tex": numbered_section(SEC_OK, "I"),
                "sec2.tex": numbered_section(
                    SEC_OK.replace("第一节", "第二节")
                    .replace("t-entry", "t2-entry").replace("t-identify",
                                                            "t2-identify"),
                    "II")}
        make_project(d, ["sec1.tex", "sec2.tex"], secs)
        # 流水线纪律：构建前先执行选择题选项随机打乱（t2_shuffle_options 节点）
        r = run("shuffle_options.py", d)
        assert r.returncode == 0, r.stdout + r.stderr
        r = run("check_numbering.py", d)
        ok = r.returncode == 0
        r = run("build.py", d)
        ok = ok and r.returncode == 0
        if not ok:
            report("真实构建最小工程（V1/V5 链路）", False,
                   (r.stdout or "")[-1500:])
            return
        with open(os.path.join(d, "teacher.log"),
                  encoding="utf-8", errors="replace") as f:
            tlog = f.read()
        # V1：教师版必须是真正单栏，不得出现 multicol 自动改版警告
        ok1 = "doesn't seem a good idea" not in tlog
        r = run("compare_versions.py", d)
        ok2 = r.returncode == 0
        # 题号连续且无重复：学生版文本中题号 1..4 各出现一次
        cv = load("cv2", "compare_versions.py")
        pages = cv.pdf_pages_text(os.path.join(d, "student.pdf"))
        text = "\n".join(pages)
        nums = re.findall(r"(?m)^\s*(\d+)\.", text)
        ok3 = sorted(nums) == ["1", "2", "3", "4"]
        report("真实构建最小工程（V1/V5 链路）", ok1 and ok2 and ok3,
               "single_col=%s compare=%s numbering=%s nums=%r"
               % (ok1, ok2, ok3, nums))


# --------------------------------------- C. 答题留白宏 \ansspace（P7 回归）
#
# 缺陷复盘（CA_11.2 self/teacher.log:1510）：
#   旧模板两版 \ansspace 语义不一致——
#     教师版  \newcommand{\ansspace}[1]{\par\vspace{0.4ex}}
#     学生版  \newcommand{\ansspace}[1]{\vspace{#1}}
#   于是 (a) 切片写「\ansspace{0.6cm}\\」时，教师版 \par 之后紧跟 \\ 立刻
#   「! LaTeX Error: There's no line here to end.」整章编译失败，学生版却通过；
#   (b) 同一份切片的留白位置在两版里不一致（教师版在段落之后，学生版嵌在段内）。
#   (c) 旧注释谎称「标准答题留白宏 \anssspace（双 s）」且「两分支在各自分支内已
#   定义 \anssspace」——\anssspace 从未定义，写了就是 Undefined control sequence。
# 本组断言把这三条钉死：双版定义都必须「\par + \vspace + 吞掉尾随 \\」，三种写法
# （\ansspace{X} / \ansspace{X}\\ / \anssspace{X}）在教师版与学生版下都要真编译通过，
# 且「独占一行」与「尾随换行符」两种写法的双版页数必须完全一致（语义等价的硬证据）。

# 注意：定义体首行的 `{%` 里那个 % 本身就是注释（吃掉换行，标准 LaTeX 习惯），
# 剥注释后只剩 `{`，故此处不能把 `%` 写进正则。
ANS_DEF_RE = re.compile(r"\\newcommand\{\\ansspace\}\[1\]\{")

# 五种可编译拼写：权威宏两种写法 + 三个转发别名。
ANS_SPELLINGS = (
    ("bare", r"\ansspace{%s}"),
    ("trailing", r"\ansspace{%s}\\"),
    ("triple_s", r"\anssspace{%s}"),
    ("alias_single_s", r"\anspace{%s}"),
    ("alias_ansace", r"\ansace{%s}"),
)

# 冒烟切片的留白高度（各不相同，便于在 PDF 上看出留白真的发生）
ANS_HEIGHTS = ("0.8cm", "1.2cm", "1.5cm", "2cm")

_ANS_SMOKE_CACHE = {}


def _read_template(name):
    with open(os.path.join(TEMPLATES, name), encoding="utf-8") as f:
        return f.read()


def _strip_latex_comments(src):
    r"""删除 LaTeX 注释（未转义的 % 到行尾），只留真代码。

    静态断言必须看「代码真相」而不是注释：header.tex 的历史复盘注释里逐字引用了
    旧的错误定义 `\newcommand{\ansspace}[1]{\vspace{#1}}`，不剥注释的话断言会把
    这段引用当成真定义（本次开发中确实踩过一次：defs[0] 抽到的是注释里的旧写法）。
    """
    return re.sub(r"(?m)(?<!\\)%.*$", "", src)


def _ansspace_defs():
    r"""按出现顺序抽出 header.tex 里 \ansspace 的定义体（教师版在前、学生版在后）。

    用花括号配平扫描而不是正则整段匹配：定义体内部有 `\@ifnextchar\\{...}` 这样的
    嵌套花括号与连续的 `\\`，正则很容易在第一个 `}` 就断掉。
    """
    src = _strip_latex_comments(_read_template("header.tex"))
    bodies = []
    for m in ANS_DEF_RE.finditer(src):
        depth = 0
        for j in range(m.end() - 1, len(src)):
            if src[j] == "{":
                depth += 1
            elif src[j] == "}":
                depth -= 1
                if depth == 0:
                    bodies.append(src[m.end():j])
                    break
    return bodies


def _ansspace_static_checks():
    """返回 [(名称, ok, detail)]：header.tex / sec_template.tex 的静态契约。"""
    hdr = _strip_latex_comments(_read_template("header.tex"))
    sec = _read_template("sec_template.tex")
    defs = _ansspace_defs()
    tea = re.sub(r"\s+", "", defs[0] if len(defs) > 0 else "")
    stu = re.sub(r"\s+", "", defs[1] if len(defs) > 1 else "")
    out = [
        # 权威定义只能有两处：教师分支一份、学生分支一份（多一份=某分支覆盖了另一分支）
        ("留白宏权威定义恰好两处（教师/学生各一）", len(defs) == 2,
         "defs=%d" % len(defs)),
        # 教师版：\par 收束段落 → 0.4ex → 窥视并吞掉尾随 \\
        (r"教师版=\par+\vspace{0.4ex}+吞尾随\\",
         "\\par\\vspace{0.4ex}" in tea and "\\@ifnextchar\\\\" in tea,
         tea),
        # 学生版：与教师版同构，只有高度换成切片给的 #1（留白位置因此两版一致）
        (r"学生版=\par+\vspace{#1}+吞尾随\\",
         "\\par\\vspace{#1}" in stu and "\\@ifnextchar\\\\" in stu,
         stu),
        # 旧定义必须彻底消失：学生版裸 \vspace 正是双版位置不一致的根因
        ("旧版裸 \\vspace 定义已消失",
         "\\newcommand{\\ansspace}[1]{\\par\\vspace{0.4ex}}" not in hdr
         and "\\newcommand{\\ansspace}[1]{\\vspace{#1}}" not in hdr,
         "header.tex"),
        # 三种写法都必须有定义：\ansspace（权威）+ \ansspace 的双 s/单 s/ansace 手误拼写
        ("三 s 写法 \\anssspace 已定义并转发权威宏",
         "\\providecommand{\\anssspace}[1]{\\ansspace{#1}}" in hdr, ""),
        ("单 s 写法 \\anspace 已定义并转发权威宏",
         "\\providecommand{\\anspace}[1]{\\ansspace{#1}}" in hdr, ""),
        ("手误拼写 \\ansace 已定义并转发权威宏（check_pedagogy 认定其为答题空白）",
         "\\providecommand{\\ansace}[1]{\\ansspace{#1}}" in hdr, ""),
        # 吞行宏本体：只吞一个 \\，并吞掉 \\* 的星号
        ("共享吞行宏 \\pdAnsGobbleNext 已定义",
         "\\def\\pdAnsGobbleNext#1{\\@ifnextchar*{\\pdAnsGobbleStar}{}}" in hdr
         and "\\def\\pdAnsGobbleStar*{}" in hdr, ""),
        # \@ifnextchar 里的 @ 是字母，故定义必须包在 \makeatletter/\makeatother 之间
        ("\\makeatletter 与 \\makeatother 配平",
         hdr.count("\\makeatletter") == hdr.count("\\makeatother"),
         "%d/%d" % (hdr.count("\\makeatletter"),
                    hdr.count("\\makeatother"))),
        # 切片模板必须同时示范两种写法（否则切片作者仍会以为 \\ 会炸）
        ("切片模板同时示范「独占一行」与「尾随换行符」",
         "\\ansspace{1.2cm}\\\\" in sec, "sec_template.tex"),
    ]
    return out


def _ans_section(numeral, spellings, title, heights=None):
    r"""生成答题留白冒烟切片：每问一个留白点，轮流使用 spellings 里的写法。

    heights 缺省用 ANS_HEIGHTS；给一个长列表即可造出「大留白」变体（用于证明留白
    真的生效：学生版累积高度会撑破一页，教师版压成 0.4ex 仍是一页）。

    环境体必须逐行写（`\begin{solution}` / 内容 / `\end{solution}` 各占一行）：
    学生版把 solution 交给 comment 包按行吞掉，`\begin{solution}内容\end{solution}`
    挤在一行会让它找不到收尾标记而一路扫到文件末尾，报
    「File ended while scanning use of \next.」——这是**用例**的写法问题，
    不是模板问题（教师版是真环境，同一行也能过，故只有学生版炸）。
    """
    lines = [r"\section*{%s %s}" % (numeral, title),
             r"\begin{probchain}"]
    for i, h in enumerate(heights or ANS_HEIGHTS, 1):  # noqa: E501
        tpl = spellings[(i - 1) % len(spellings)]
        lines += [r"%% qid: ans-%d" % i,
                  r"\item \qtype{进入题} 第 %d 问：写出推导过程。" % i,
                  tpl % h,
                  r"\begin{solution}",
                  r"略。",
                  r"\end{solution}",
                  r"\begin{teacherNote}",
                  r"留白校验。",
                  r"\end{teacherNote}"]
    lines.append(r"\end{probchain}")
    return "\n".join(lines) + "\n"


def _xelatex(workdir, target, passes=2):
    """在 workdir 内按 build.py 的参数跑 xelatex（默认双 pass）。

    返回 (errors, pages, log)：errors 为日志里所有「! ...」行，pages 取自
    「Output written on <file> (N pages...」。
    """
    cmd = ["xelatex", "-halt-on-error", "-interaction=nonstopmode",
           target + ".tex"]
    for _ in range(passes):
        r = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=300)
        if r.returncode != 0:
            break
    log = ""
    p = os.path.join(workdir, target + ".log")
    if os.path.exists(p):
        with open(p, encoding="utf-8", errors="replace") as f:
            log = f.read()
    errors = re.findall(r"(?m)^!\s?(.*)$", log)
    m = re.search(r"Output written on [^(]+\((\d+) pages?", log)
    return errors, (int(m.group(1)) if m else 0), log


def ansspace_smoke(spellings, title, heights=None):
    """在临时目录里构建教师版+学生版；用完即删，不碰仓库也不碰 examples/。"""
    with tempfile.TemporaryDirectory(prefix="qchain_p7_") as d:
        make_project(d, ["sec1.tex"],
                     {"sec1.tex": _ans_section("I", spellings, title,
                                               heights)})
        out = {}
        for target in ("teacher", "student"):
            errors, pages, log = _xelatex(d, target)
            out[target] = {"errors": errors, "pages": pages, "log": log}
    return out


def _ansspace_build_smoke():
    """真实编译冒烟：返回 (ok, detail, pages 表)。同一进程内只跑一次。"""
    if _ANS_SMOKE_CACHE:
        return (_ANS_SMOKE_CACHE["ok"], _ANS_SMOKE_CACHE["detail"],
                _ANS_SMOKE_CACHE["tbl"])
    variants = (
        # (名称, 写法列表, 小节标题, 留白高度列表)
        ("bare", [r"\ansspace{%s}"], "答题留白（独占一行）", None),
        ("trailing", [r"\ansspace{%s}\\"], "答题留白（尾随换行符）", None),
        ("mixed", [tpl for _, tpl in ANS_SPELLINGS], "答题留白（三写法混排）",
         None),
        # 下面两个变体**题目数完全相同、只有留白高度不同**，用来证明「留白真的
        # 占版面、教师版真的压缩」：
        #   short8 = 8 问 × 小高度（0.8/1.2/1.5/2cm 循环）
        #   tall8  = 8 问 × 8cm（学生版 A3 横向双栏每页约 49cm，64cm 必然翻页）
        # 期望：学生版 tall8 > short8（高度吃版面）；教师版 tall8 == short8
        # （每处留白恒为 0.4ex，高度参数对教师版版面没有影响）。
        # 若 \vspace 被吞掉（例如只剩一个 \par），学生版两者会相等，断言即失败。
        ("short8", [r"\ansspace{%s}"], "答题留白（8 问小高度）",
         list(ANS_HEIGHTS) * 2),
        ("tall8", [r"\ansspace{%s}\\"], "答题留白（8 问 × 8cm）",
         ["8cm"] * 8),
    )
    results = {}
    for name, spellings, title, heights in variants:
        results[name] = ansspace_smoke(spellings, title, heights)
    tbl, detail = {}, []
    for name, _, _, _ in variants:
        for version in ("teacher", "student"):
            r = results[name][version]
            tbl[(name, version)] = r["pages"]
            if r["errors"]:
                detail.append("%s/%s 编译错误 %r" % (name, version,
                                                    r["errors"][:3]))
            if "no line here to end" in r["log"]:
                detail.append("%s/%s 出现 There's no line here to end"
                              % (name, version))
            if r["pages"] <= 0:
                detail.append("%s/%s 未产出页数" % (name, version))
    # 语义等价的硬证据：同一版本下页数必须完全一致
    for version in ("teacher", "student"):
        if tbl[("bare", version)] != tbl[("trailing", version)]:
            detail.append("%s 两写法页数不一致 bare=%d trailing=%d"
                          % (version, tbl[("bare", version)],
                             tbl[("trailing", version)]))
        if tbl[("bare", version)] != tbl[("mixed", version)]:
            detail.append("%s 三写法混排页数不一致 bare=%d mixed=%d"
                          % (version, tbl[("bare", version)],
                             tbl[("mixed", version)]))
    # 学生版留白必须真的吃版面；教师版必须对这种高度不敏感（压缩为 0.4ex）
    if tbl[("tall8", "student")] <= tbl[("short8", "student")]:
        detail.append("学生版大留白未撑出版面：8×8cm=%d 页 <= 8×小高度=%d 页"
                      % (tbl[("tall8", "student")],
                         tbl[("short8", "student")]))
    if tbl[("tall8", "teacher")] != tbl[("short8", "teacher")]:
        detail.append("教师版受留白高度影响：8×8cm=%d 页 != 8×小高度=%d 页"
                      % (tbl[("tall8", "teacher")],
                         tbl[("short8", "teacher")]))
    ok = not detail
    _ANS_SMOKE_CACHE.update(ok=ok, detail=detail, tbl=tbl)
    return ok, detail, tbl


def _smoke_table(tbl):
    return ("bare 教师/学生=%d/%d，trailing 教师/学生=%d/%d，"
            "mixed 教师/学生=%d/%d，short8 教师/学生=%d/%d，"
            "tall8(8×8cm) 教师/学生=%d/%d"
            % (tbl[("bare", "teacher")], tbl[("bare", "student")],
               tbl[("trailing", "teacher")], tbl[("trailing", "student")],
               tbl[("mixed", "teacher")], tbl[("mixed", "student")],
               tbl[("short8", "teacher")], tbl[("short8", "student")],
               tbl[("tall8", "teacher")], tbl[("tall8", "student")]))


def t_ansspace_macro_contract():
    """P7 静态契约：双版 \ansspace 定义同构、三种写法齐备。"""
    checks = _ansspace_static_checks()
    bad = ["%s(%s)" % (n, d) for n, ok, d in checks if not ok]
    report("答题留白宏 \\ansspace 双版语义统一（P7 静态契约）", not bad,
           "失败项=%r" % bad)


def t_ansspace_build_smoke():
    """P7 真实编译：三种写法 × 教师版/学生版，全部 0 error 且页数口径一致。"""
    if not shutil.which("xelatex"):
        skip("答题留白宏真实编译冒烟（P7）", "缺少 xelatex")
        return
    ok, detail, tbl = _ansspace_build_smoke()
    report("答题留白宏真实编译冒烟（P7：三种写法 × 教师/学生双版）", ok,
           "；".join(detail))
    print("      冒烟页数表：%s" % _smoke_table(tbl))


def main():
    t_fillin_parser()
    t_fillin_options_gate()
    t_knowledge_boxes_gate()
    t_config_parser()
    t_assembly_missing_and_dup()
    t_item_level_checks()
    t_visibility_scan()
    t_second_pass_failure()
    t_multicol_warning_scan()
    t_missing_summary_evidence()
    t_dialogue_checks()
    t_knowledge_in_teacher_zone()
    t_microknowledge_position_gate()
    t_knowledgebox_closure_gate()
    t_option_quality_gate()
    t_coverage_qid_fallback_block()
    t_ansspace_macro_contract()
    t_ansspace_build_smoke()
    t_real_build_dialogue()
    t_real_build()
    print("=" * 60)
    if _failures:
        print("失败 %d 项: %s" % (len(_failures), ", ".join(_failures)))
        return 1
    print("全部通过（跳过 %d 项: %s）"
          % (len(_skips), ", ".join(_skips) or "无"))
    return 0


# ------------------------------------------------ pytest 可收集入口（P7）
#
# 本文件主体是脚本式套件（t_* + main()，全部用例靠 main() 顺序驱动），pytest 按
# 约定只收集 test_* 函数，因此历史上 `pytest scripts/test_templates.py` 一条都收
# 不到（"no tests collected"，exit 1）。此处只为 P7 新增可收集的 pytest 入口：
# 复用同一批实现（_ansspace_static_checks / _ansspace_build_smoke），不另写一份
# 判定逻辑，避免脚本与 pytest 两条入口判定漂移。既有 t_* 用例保持原样不动。


def _pytest_skip(name, why):
    """pytest 下走 SKIP；无 pytest 时退回脚本式 skip()。"""
    try:
        import pytest
    except ImportError:
        skip(name, why)
        return
    pytest.skip(why)


def test_ansspace_macro_contract():
    """\ansspace 双版定义同构 + 三种写法齐备（纯静态，无需 xelatex）。"""
    bad = [(n, d) for n, ok, d in _ansspace_static_checks() if not ok]
    assert not bad, "P7 静态契约失败项: %r" % (bad,)


def test_ansspace_compile_smoke():
    """三种写法 × 教师版/学生版真编译：0 error，页数口径一致且留白真生效。"""
    if not shutil.which("xelatex"):
        _pytest_skip("答题留白宏真实编译冒烟（P7）", "缺少 xelatex")
        return
    ok, detail, tbl = _ansspace_build_smoke()
    assert ok, "冒烟失败: %s（页数表 %s）" % ("；".join(detail),
                                            _smoke_table(tbl))
    assert tbl[("bare", "teacher")] == tbl[("trailing", "teacher")], _smoke_table(tbl)
    assert tbl[("bare", "student")] == tbl[("trailing", "student")], _smoke_table(tbl)
    # 三写法混排与独占一行的留白总量完全相同 → 双版页数必须一致
    assert tbl[("bare", "teacher")] == tbl[("mixed", "teacher")], _smoke_table(tbl)
    assert tbl[("bare", "student")] == tbl[("mixed", "student")], _smoke_table(tbl)
    # 留白真的生效：同题目数下，8×8cm 在学生版撑出版面，在教师版毫无影响
    assert tbl[("tall8", "student")] > tbl[("short8", "student")], \
        _smoke_table(tbl)
    assert tbl[("tall8", "teacher")] == tbl[("short8", "teacher")], \
        _smoke_table(tbl)
    assert tbl[("bare", "teacher")] > 0 and tbl[("bare", "student")] > 0, \
        _smoke_table(tbl)


if __name__ == "__main__":
    sys.exit(main())
