#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""check_consistency.py — 跨切片一致性门禁（XC）

为什么需要它（2026-11-20 事故）：T4 五节验收各自只审**本片**，跨切片的矛盾
无人负责。实际后果：
  * sec3 的返修把节序号 III 改成 IV，与 sec4 撞成 I→II→III→IV→IV（装配后
    重号），五节验收全 PASS，交付后人工翻页才发现；
  * sec2 的「§ II」引用在节序号漂移后指向了别的节；
  * 同一术语在两节各定义一次（前置卡重复），学生读到两套口径；
  * 页首主标题与首节标题口径不一致（课程编号 vs 教材节号）长期无门禁。

本门禁只做**可机械判定**的部分（宁可少判，不猜语义）：
    XC-01  跨切片 § 节号引用必须指向真实存在的节（自指／悬空 → error）
    XC-02  「上一节／下一节」不得越界（首节无上、末节无下 → error）
    XC-03  术语定义重复：definition / knowledgebox 标题术语跨切片重复 → warning
    XC-04  主标题口径：main_title / main_subtitle 与首节标题必须能对上
           （副标题为空且三者互不含 → warning，提示补 main_subtitle）
    XC-05  前置卡（microknowledge）标题术语跨切片重复 → warning

显式不在本门禁范围（不得据此判「跨切片已核」）：语义级断言互相矛盾
（如 sec0「只讨论有限生成」与 sec1「本节不受限」）、记号体系冲突（A/B 过渡
矩阵互换）、证明策略前后矛盾——这些只能由语义审读/真人复核判定，本脚本在
evidence 里如实声明。

运行:
    python -X utf8 scripts\check_consistency.py <self_dir>
    python -X utf8 scripts\check_consistency.py <self_dir> --json <报告路径>
退出码: 0 = pass（含仅有 warning），1 = fail。
"""

import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import evidence  # noqa: E402

TOOL_VERSION = "1.0"

RE_SEC_TEX = re.compile(r"^sec.*\.tex$")
RE_SECTION_TITLE = re.compile(r"\\section\*?\s*\{([^{}]*)\}")
RE_SECTION_NUMBER = re.compile(r"^\s*([IVXLCDM]+|\d+)(?=[\s~\\}）)、.．·:：]|$)")
#: 正文里的节号引用：§ II / §IV / \S III（中文材料偶见 \S 误写）。
#: 排除小数节号（教材式 § 3.1.1 不是本讲义内部节号）与更长数字串。
RE_SECTION_REF = re.compile(
    r"(?:§|\\S)\s*([IVXLCDM]{1,6}|\d{1,3})(?![\d.．][\d．]|[A-Za-z0-9])")
#: \section*{...} 标题行：标题里的「§ 3.1.1」是教材节号，不是讲义内部引用
RE_SECTION_TITLE_LINE = re.compile(r"\\section\*?\s*\{[^{}]*\}")
RE_REL_PREV = re.compile(r"上一?节|上节")
RE_REL_NEXT = re.compile(r"下一?节|下节")
#: 术语卡标题：\begin{definition}[术语] / \begin{knowledgebox}[标题] / \begin{microknowledge}[标题]
RE_TERM_CARD = re.compile(
    r"\\begin\{(definition|knowledgebox|microknowledge)\}\s*\[([^\[\]]{1,80})\]",
    re.MULTILINE)
RE_COMMENT_LINE = re.compile(r"(?<!\\)%.*")
#: 通用框标题（每节都会出现一次，不构成「跨切片两套口径」）：本节结论 / 小结 / 阅读约定 …
RE_GENERIC_TITLE = re.compile(r"本节|整节|本小节|小结|总结|回顾|阅读约定|结论框")
#: 编译期求值的时间宏：每次重编译都产出不同字节（PDF /CreationDate、trailer
#: /ID 另算），而学生看到的「日期」也随之变。切片里写死它们，等于让交付产物
#: 的身份随编译日期漂移——验收绑定、版本比对、局部重做全部跟着抖。
#: 2026-11-21 事故：release 与验收记录绑定的 PDF 字节不同，差异只有日期行一行。
RE_VOLATILE_TIME = re.compile(r"\\(today|year|month|day|time)\b")

ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}

#: 消息前缀 [XC-nn] → 结构化 code（与 workflow/issues.py 的 CODE_ROUTES 对齐）
XC_CODES = {
    "XC-01": "XC_SECTION_REF",
    "XC-02": "XC_RELATIVE_REF",
    "XC-03": "XC_DUP_TERM",
    "XC-04": "XC_MAIN_TITLE",
    "XC-05": "XC_DUP_PREREQ",
    "XC-06": "XC_VOLATILE_TIME",
}
RE_XC_PREFIX = re.compile(r"^\[(XC-\d\d)\]")


def _code_of(message):
    """从消息前缀取分类码；无前缀的归 XC_OTHER（不静默丢弃）。"""
    m = RE_XC_PREFIX.match(str(message or "").strip())
    return XC_CODES.get(m.group(1), "XC_OTHER") if m else "XC_OTHER"


def roman_to_int(text):
    """严格罗马数字 → int；非法（如 IIII）返回 None。"""
    s = str(text or "").strip().upper()
    if not s or any(ch not in ROMAN_VALUES for ch in s):
        return None
    total = 0
    prev = 0
    for ch in reversed(s):
        val = ROMAN_VALUES[ch]
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    # 回写比对：IIII → 4 但标准写法是 IV，判非法（否则会与 IV 静默等价）
    if int_to_roman(total) != s:
        return None
    return total


def int_to_roman(n):
    if n <= 0 or n > 3999:
        return ""
    table = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"),
             (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"),
             (5, "V"), (4, "IV"), (1, "I")]
    out = []
    for val, sym in table:
        while n >= val:
            out.append(sym)
            n -= val
    return "".join(out)


def _strip_comments(text):
    return "\n".join(RE_COMMENT_LINE.sub("", line) for line in text.splitlines())


def section_files(workdir):
    try:
        names = sorted((f for f in os.listdir(workdir)
                        if RE_SEC_TEX.match(f) and f != "sec_template.tex"))
    except OSError:
        return []
    return names


def _sec_key(name):
    m = re.search(r"(\d+)", name)
    return (int(m.group(1)) if m else 0, name)


def read_text(workdir, name):
    try:
        with open(os.path.join(workdir, name), "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def section_numbers(files, texts):
    """{文件名: 节序号 int 或 None}，以及 序号 → 文件名 映射。"""
    nums = {}
    for name in files:
        m = RE_SECTION_TITLE.search(_strip_comments(texts.get(name, "")))
        if not m:
            nums[name] = None
            continue
        n = RE_SECTION_NUMBER.match(m.group(1))
        if not n:
            nums[name] = None
            continue
        raw = n.group(1)
        nums[name] = roman_to_int(raw) if not raw.isdigit() else int(raw)
    return nums


def _lineno(text, idx):
    return text.count("\n", 0, idx) + 1


def check_cross_refs(files, texts, nums, problems, warnings):
    """XC-01：跨切片节号引用必须指向存在的节；不得自指。"""
    existing = {v for v in nums.values() if v}
    for name in files:
        raw = texts.get(name, "")
        text = _strip_comments(raw)
        # 标题行里的「§ 3.1.1」是教材节号，掩蔽掉再扫正文，避免误判悬空引用
        masked = RE_SECTION_TITLE_LINE.sub(
            lambda m: " " * len(m.group(0)), text)
        own = nums.get(name)
        for m in RE_SECTION_REF.finditer(masked):
            token = m.group(1)
            ref = roman_to_int(token) if not token.isdigit() else int(token)
            line = _lineno(text, m.start())
            if ref is None:
                messages = "%s:%d 节号引用「§ %s」不是合法节号（罗马数字非法或超范围）"
                problems.append("[XC-01] " + messages % (name, line, token))
                continue
            if not existing:
                continue          # 没有任何可解析节号，无从核对（另行报错）
            if ref not in existing:
                problems.append(
                    "[XC-01] %s:%d 节号引用「§ %s」= %d，但装配后只有节 %s（悬空引用）"
                    % (name, line, token, ref,
                       "、".join(str(x) for x in sorted(existing))))
            elif own and ref == own:
                warnings.append(
                    "[XC-01] %s:%d 节号引用「§ %s」指向本节自身（= %d），跨节指代多半写错"
                    % (name, line, token, own))


def check_relative_refs(files, texts, problems):
    """XC-02：「上一节/下一节」不得越界。"""
    if not files:
        return
    first, last = files[0], files[-1]
    text_first = _strip_comments(texts.get(first, ""))
    for m in RE_REL_PREV.finditer(text_first):
        problems.append("[XC-02] %s:%d 出现「%s」，但这是首个切片（不存在上一节）"
                        % (first, _lineno(text_first, m.start()), m.group(0)))
    text_last = _strip_comments(texts.get(last, ""))
    for m in RE_REL_NEXT.finditer(text_last):
        problems.append("[XC-02] %s:%d 出现「%s」，但这是末个切片（不存在下一节）"
                        % (last, _lineno(text_last, m.start()), m.group(0)))


def check_duplicate_terms(files, texts, warnings):
    """XC-03/05：定义卡与前置卡的标题术语跨切片重复。"""
    seen = {}
    for name in files:
        text = _strip_comments(texts.get(name, ""))
        for m in RE_TERM_CARD.finditer(text):
            env, title = m.group(1), m.group(2).strip()
            key = re.sub(r"\s+", "", title).replace("$", "")
            # 单字术语文书里很常见（如「秩」「基」），不能按长度 2 过滤；
            # 只跳过空标题与纯标点
            if not key or not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", key):
                continue
            if RE_GENERIC_TITLE.search(title):
                continue      # 「本节结论」这类通用框标题属正常复现，不算重复定义
            line = _lineno(text, m.start())
            prev = seen.get(key)
            if prev:
                tag = "XC-05" if env == "microknowledge" else "XC-03"
                msg = ("[%s] %s:%d 与 %s:%d 重复定义/前置同一个术语「%s」（%s）——"
                       "跨切片两套口径会让学生读到互相矛盾的界定"
                       % (tag, name, line, prev[0], prev[1], title, env))
                warnings.append(msg)
            else:
                seen[key] = (name, line)


def check_main_title(workdir, files, texts, warnings):
    """XC-04：main_title / main_subtitle 与首节标题的口径对账。"""
    cfg = {}
    cfg_path = os.path.join(workdir, "config.yaml")
    try:
        if os.path.exists(cfg_path):
            import gen_config
            cfg = gen_config.load_config(cfg_path) or {}
    except Exception as exc:  # 配置读不动不应阻断门禁，但要如实告知
        warnings.append("config.yaml 读取失败（%s），主标题口径未核对" % exc)
        cfg = {}
    main_title = str(cfg.get("main_title") or "").strip()
    subtitle = str(cfg.get("main_subtitle") or "").strip()
    first = files[0] if files else ""
    m = RE_SECTION_TITLE.search(_strip_comments(texts.get(first, "")))
    sec_title = ""
    if m:
        sec_title = RE_SECTION_NUMBER.sub("", m.group(1)).strip()
        # 去掉 \quad / \, 这类排版命令与 § 号，只留语义标题
        sec_title = re.sub(r"\\[a-zA-Z]+", " ", sec_title)
        sec_title = sec_title.lstrip("§ ~").strip()
    if not main_title or not sec_title:
        return

    def _norm(s):
        return re.sub(r"[\s§\\{}]", "", re.sub(r"\\[a-zA-Z]+", "", s))

    a, b, c = _norm(main_title), _norm(subtitle), _norm(sec_title)
    covered = (a == b or a == c or b == c or a in c or c in a or (b and (b in c or c in b)))
    if not covered:
        warnings.append(
            "[XC-04] 主标题口径对不上：main_title=「%s」，main_subtitle=「%s」，首节标题=「%s」。"
            "若主标题是课程/讲义编号而首节标题是教材节号，请补 main_subtitle 写明对应关系"
            % (main_title, subtitle or "(空)", sec_title))


def check_volatile_time(files, texts, warnings):
    """XC-06：切片里出现 \\today / \\year / \\month / \\day / \\time（告警）。

    只告警不阻断：写「授课日期」是合理需求，但要让它显式写死。用编译期宏
    时，同一份源每次重编译的学生可见文本都变一次，验收记录的 PDF 内容身份
    必然过期——问题不在门禁误报，而在产物身份本来就不稳定。
    """
    for name in files:
        text = _strip_comments(texts.get(name, ""))
        for m in RE_VOLATILE_TIME.finditer(text):
            warnings.append(
                "[XC-06] %s:%d 使用了编译期时间宏 %s：每次重编译都会改变学生"
                "可见文本（进而改变 PDF 内容身份），交付产物的验收绑定会随之"
                "失效。请改写成显式文字（如「2026 年 11 月 21 日」）"
                % (name, _lineno(text, m.start()), m.group(0)))


def run(workdir):
    problems = []
    warnings = []
    files = section_files(workdir)
    texts = {name: read_text(workdir, name) for name in files}
    nums = section_numbers(files, texts)

    if not files:
        warnings.append("未发现 sec*.tex（无可检查的跨切片内容）")
    else:
        missing_num = [n for n in files if nums.get(n) is None]
        if missing_num and len(files) > 1:
            warnings.append("以下切片无法解析节序号，跨切片核对受限：%s"
                            % "、".join(sorted(missing_num, key=_sec_key)))
        check_cross_refs(files, texts, nums, problems, warnings)
        check_relative_refs(files, texts, problems)
        check_duplicate_terms(files, texts, warnings)
        check_main_title(workdir, files, texts, warnings)
        check_volatile_time(files, texts, warnings)

    return problems, warnings, files, nums


def main():
    ap = argparse.ArgumentParser(description="跨切片一致性门禁（XC）")
    ap.add_argument("workdir", nargs="?", default=".")
    ap.add_argument("--json", metavar="PATH", help="写入结构化检查结果")
    args = ap.parse_args()
    workdir = os.path.abspath(args.workdir)

    manifest = evidence.collect_inputs(workdir)
    digest = evidence.content_digest(manifest)
    report = {"schema_version": evidence.SCHEMA_VERSION,
              "tool": "check_consistency.py", "tool_version": TOOL_VERSION,
              "scope": {"workdir": workdir, "files": []},
              "input_digest": digest, "pdf_sha256": None,
              "status": "pass", "issues": [], "evidence": {}}

    problems, warnings, files, nums = run(workdir)
    report["scope"]["files"] = files
    report["evidence"]["section_numbers"] = {f: nums.get(f) for f in files}
    report["evidence"]["not_covered"] = [
        "语义级断言互相矛盾（如「只讨论有限生成」与「本节不受限」）",
        "记号体系冲突（同一符号在不同切片指不同对象）",
        "证明策略/方法前后矛盾",
        "以上只能由语义审读（check_semantic）与真人复核判定，本门禁不担保",
    ]
    report["issues"] = ([{"severity": "error", "code": _code_of(p), "message": p}
                         for p in problems]
                        + [{"severity": "warning", "code": _code_of(w),
                            "message": w}
                           for w in warnings])
    report["status"] = "fail" if problems else "pass"
    if args.json:
        parent = os.path.dirname(os.path.abspath(args.json))
        if parent:
            os.makedirs(parent, exist_ok=True)
        evidence.write_report(args.json, report)
        print("[check_consistency] 结构化报告已写入 %s" % args.json)

    for w in warnings:
        print("[check_consistency] [警告] " + w)
    if problems:
        print("[check_consistency] 发现 %d 个跨切片矛盾:" % len(problems))
        for p in problems:
            print("  - " + p)
        return 1
    print("[check_consistency] 通过：%d 个切片的节序号引用、相对指代、"
          "术语卡与主标题口径一致。" % len(files))
    return 0


if __name__ == "__main__":
    sys.exit(main())
