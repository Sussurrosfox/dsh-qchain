#!/usr/bin/env python3
# -*- coding: utf-8 -*-
TOOL_VERSION = "1.5"
r"""
check_dialogue.py — 对话层（sectiondialogue / exampledialogue）结构与泄露检查

只验证结构与泄露，不以台词字面相似度判定质量；数学正确性归独立教学验收。
现有 check_numbering.py / build.py / compare_versions.py 仍是硬门槛，
本脚本与之并列执行、互不替代。

检查内容（sec*.tex 以 main.tex 的 \input 顺序为准）：

  配置与启用范围（对话层是可选特性，**默认关闭**）：
  1. config.yaml 未写 dialogue_enabled（缺键默认关闭）或其值为 false 时，
     任何对话块都判失败（配置矛盾）；取 true 时全部小节启用；取 sec0,sec1
     列表时只有列表内小节启用（用于分节逐步改造），列表外小节出现对话块判失败。
  2. 启用小节可用注释 `% dialogue: off-section <理由>` /
     `% dialogue: off-example <理由>` 单项关闭（理由必填）。

  sectiondialogue（section 开头对话）：
  3. 每个启用小节（含 probchain 的小节）有且仅有一个 sectiondialogue
     （dialogue_section_opening: false 时不得出现）；
  4. sectiondialogue 必须位于 \section* 之后、首个实质题/定义
     （probchain / microknowledge / knowledgebox）之前；
  5. 台词用 \speaker，句数严格控制（sectiondialogue 4-6 句，exampledialogue 3-4 句）。

  exampledialogue（入口引例对话）：
  6. 首个入口题（每个含 probchain 的小节的一级首 \item）之前必须有以
     `% dialogue: qid=<入口题qid>` 绑定的 exampledialogue
     （dialogue_example_opening: false 时不得出现）；
  7. exampledialogue 声明的 qid 必须存在于本切片题目中、全章不重复，
     且对话块必须位于被绑定题目之前；
  8. 台词句数：sectiondialogue 默认 4-6 句（上限 dialogue_max_section_turns，默认 8）；
     exampledialogue 默认 3-4 句（上限 dialogue_max_example_turns，默认 6）；
  9. 任何标 \practicemode{unprompted} 的题目不得配置 exampledialogue
     （对白构成实质提示时题目必须为 guided）。

  泄露与覆盖：
 10. 对话块内禁止 solution / teacherNote / \fillin / \ansspace
     （答案性内容只能放入 \dlgteacher{...}，学生版默认隐藏）；
 11. dialogue_require_coverage_hook: true 时，coverage-map.md 必须存在，
     且每个含 sectiondialogue 的小节有 dialogue-hook 记录行（含小节名），
     每个 exampledialogue 的 qid 在 coverage-map.md 中出现。

  语义反剧透门禁（v1.2 新增）：
 12. check_fillin_leak：扫描 exampledialogue 台词中是否出现紧随题目的
     \fillin 答案 token（基于归一化字符串相似度 >0.8 判定）；
 13. check_suspension_ending：对话块末句必须以 ？/!/？/! 结尾，且含悬置
     指示词；末句含断言标志词则判失败；
 14. check_conflict_density：对话块中必须至少含 2 处认知冲突触发词。

  A18 修复（v1.3）：
 15. `% dialogue: qid=<入口题qid>` 绑定注释允许写在 \begin{exampledialogue}
     之前（紧邻的注释/空行区间内），不强制移进块内；
 16. 泄露判定三条假阳性豁免：\begin{sectiondialogue}[标题] 的方括号标题
     参数不算台词；以 ？/? 结尾的设问句不参与判定；sectiondialogue 只对
     含数学记号的答案做判定（纯文字答案是学科固有词汇）。完整悬置词表见
     _SUSPENSION_WORDS（14 个，运行时/文档/错误文案同源生成）。

  WP-4 修复（v1.4）：
  17. 「coverage-map.md 缺少本小节的 dialogue-hook 承接记录」单列机器码
      DIALOGUE_HOOK_RECORD_MISSING（此前并入 DIALOGUE_OTHER，返修路由据此
      派 sec*.tex 专员，但违规本体在 coverage-map.md，派发单白名单永远
      写不了覆盖表）；消息文案与小节名 evidence 保持不变。

  WP-6 修复（v1.5）：
  18. CLI 新增 `--sections secN[,secM]` 作用域限定（T2 对话预检入口）：
      仍读全工程（hook 对账、qid 全章唯一、全局状态需要全量视野），但只
      报告作用域内小节的问题——`secN.tex:` 前缀命中才保留；全局/配置类
      问题（coverage-map 缺失、配置矛盾等）返修单白名单写不了，仍归
      t3 全量门禁按既定路由处理。作用域模式下不因「全部小节均无对话块」
      提前返回——整层缺失对话正是 T2 预检要抓的头号事故形态。无参调用
      的行为与报告字段完全不变（1.4 兼容）。
  19. 禁宏词表 FORBIDDEN_*_MACROS、断言标志词 _PREMATURE_RESOLUTION_WORDS、
      冲突触发词 _CONFLICT_WORDS_LIST 全部改为元组真源 + join 出 regex
      （对齐 _SUSPENSION_WORDS 的 A18-3 模式）：prompt 烘焙与防漂移测试
      都从这些常量逐字取词，regex 语义不变。

  未使用对话层的旧工程（无任何对话块）一律通过，行为完全不变。

退出码: 0=通过, 1=发现问题, 2=缺少依赖或输入。
用法: python check_dialogue.py [工作目录] [--sections secN[,secM]] [--json PATH]
"""
import argparse
import os
import re
import sys


for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from check_numbering import strip_comment, sec_inputs, scan_bracket, _scan_brace  # noqa: E402
from gen_config import load_config  # noqa: E402
import evidence  # noqa: E402

DIALOGUE_ENVS = ("sectiondialogue", "exampledialogue")
# 对话块内禁止出现的答案性内容（\dlgteacher 是唯一合法的教师专属通道）。
# WP-6：宏名以元组为唯一真源（begin 环境宏 / 独立 token 宏分开列），
# regex 由元组 join 生成——prompt 烘焙与 test_dialogue_preflight 防漂移
# 断言都从这里逐字取词（对齐 _SUSPENSION_WORDS 的 A18-3 模式）。
# A31（2026-11-27）：\ansspace 的手误拼写 \anspace / \anssspace 与简写
#   \ansace 现在都已在 header.tex 里 \providecommand 到权威宏（P7），
#   LaTeX 侧一律能编译——门禁若不跟着认，同一块答案区换个拼写就漏检。
FORBIDDEN_BEGIN_MACROS = ("solution", "teacherNote")
FORBIDDEN_TOKEN_MACROS = ("fillin", "ansspace", "anspace", "anssspace",
                          "ansace")
FORBIDDEN_IN_DLG = re.compile(
    r"\\begin\{(?:%s)\}|\\(?:%s)\b"
    % ("|".join(FORBIDDEN_BEGIN_MACROS), "|".join(FORBIDDEN_TOKEN_MACROS)))
SPEAKER = re.compile(r"\\speaker\{")
# 注释标记：绑定 qid / 单节关闭
DLG_QID = re.compile(r"^\s*%\s*dialogue:\s*qid=([^\s%]+)")
DLG_OFF = re.compile(r"^\s*%\s*dialogue:\s*(off-section|off-example)\s*(.*)$")
QID = re.compile(r"^\s*%\s*qid:\s*([^\s%]+)")
TOKEN = re.compile(
    r"\\(begin|end)\{([a-zA-Z*]+)\}"      # 1=kind 2=env
    r"|\\item\b"
    r"|\\practicemode\{([^{}]*)\}"         # 3=模式取值
    r"|\\section\*")
LIST_ENVS = ("enumerate", "itemize", "description", "choices", "tasks",
             "probchain")
# “首个实质题/定义”环境：sectiondialogue 必须结束于它们之前
SUBSTANTIVE_ENVS = ("probchain", "microknowledge", "knowledgebox")


class Cfg:
    """对话配置（缺省值与 references/tex-interface.md 配置字段表一致）。"""
    section_opening = True
    example_opening = True
    max_section_turns = 8
    max_example_turns = 6
    require_coverage_hook = True


def dialogue_config(workdir, problems):
    """读取 config.yaml 的对话配置；返回 (enabled, cfg)。

    enabled: None=未启用；'all'=全部小节；或启用小节名集合（如 {'sec0'}）。
    """
    path = os.path.join(workdir, "config.yaml")
    cfg = Cfg()
    raw = {}
    if os.path.exists(path):
        try:
            raw = load_config(path)
        except (OSError, ValueError) as e:
            problems.append("config.yaml 解析失败: %s" % e)
            raw = {}
    # 兼容 skill4 建议的嵌套写法（dialogue: 下方缩进子键）
    nested = raw.get("dialogue")
    if isinstance(nested, dict):
        for k, v in nested.items():
            raw.setdefault("dialogue_" + str(k),
                           str(v).lower() if isinstance(v, bool) else str(v))

    def boo(key, default):
        v = raw.get(key)
        return default if v is None else str(v).strip().lower() == "true"

    def num(key, default):
        try:
            return int(str(raw.get(key)).strip())
        except (TypeError, ValueError):
            return default

    cfg.section_opening = boo("dialogue_section_opening", Cfg.section_opening)
    cfg.example_opening = boo("dialogue_example_opening", Cfg.example_opening)
    cfg.max_section_turns = num("dialogue_max_section_turns",
                                Cfg.max_section_turns)
    cfg.max_example_turns = num("dialogue_max_example_turns",
                                Cfg.max_example_turns)
    cfg.require_coverage_hook = boo("dialogue_require_coverage_hook",
                                    Cfg.require_coverage_hook)

    en = str(raw.get("dialogue_enabled", "")).strip().lower()
    if en in ("", "false"):
        enabled = None
    elif en == "true":
        enabled = "all"
    else:
        enabled = {s.strip() for s in en.split(",") if s.strip()}
    return enabled, cfg


def scan_file(workdir, name):
    r"""单趟扫描切片。

    返回 dict：
      section_line  首个 \section* 行号（无则 None）
      first_sub     首个实质题/定义（probchain/microknowledge/knowledgebox）行号
      blocks        对话块 [{env,start,end,speakers,qid,forbidden:[(行,token)]}]
      items         probchain 一级题目 [{line,qid,mode}]（按出现顺序）
      offs          {off-section/off-example: (行号, 理由)}
      qids          本文件全部题目 qid -> 题目起始行号
    A18-1：绑定注释 `% dialogue: qid=<入口题qid>` 允许写在
    `\begin{exampledialogue}` 之前——只要它落在紧邻该 begin 的注释/空行
    区间内即视为有效（作者习惯把注释写在环境标签上方）。写在块内仍兼容。
    A18-2a：`\begin{sectiondialogue}[标题]` 的方括号参数是环境标签而非
    台词，start_col 跳过它，否则标题里的术语会被当成"说出的答案"。
    """
    path = os.path.join(workdir, name)
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    section_line = None
    first_sub = None
    blocks = []
    items = []
    offs = {}
    qids = {}
    stack = []          # [env, start_line]
    cur_dlg = None
    pending_qid = None
    pre_dlg_qid = None   # A18-1：写在 \begin{...} 之前的绑定注释
    cur_item = None

    def close_dialogue(end_line):
        nonlocal cur_dlg
        if cur_dlg is not None:
            cur_dlg["end"] = end_line
            blocks.append(cur_dlg)
            cur_dlg = None

    def finish_item():
        nonlocal cur_item
        if cur_item is not None:
            items.append(cur_item)
            cur_item = None

    for lineno, raw in enumerate(lines, 1):
        mq = QID.match(raw)
        if mq:
            pending_qid = mq.group(1)
        md = DLG_QID.match(raw)
        if md:
            if cur_dlg is not None:
                cur_dlg["qid"] = md.group(1)
            else:
                # A18-1：注释写在 \begin 之前（紧邻的注释/空行区间内）同样有效
                pre_dlg_qid = md.group(1)
        mo = DLG_OFF.match(raw)
        if mo:
            offs[mo.group(1)] = (lineno, mo.group(2).strip())

        line = strip_comment(raw)
        dlg_began = False
        for m in TOKEN.finditer(line):
            tok = m.group(0)
            if tok.startswith("\\item"):
                top_list = None
                for frame in reversed(stack):
                    if frame[0] in LIST_ENVS:
                        top_list = frame
                        break
                if top_list is not None and top_list[0] == "probchain":
                    finish_item()
                    cur_item = {"line": lineno, "qid": pending_qid,
                                "mode": "guided"}
                    if pending_qid:
                        qids.setdefault(pending_qid, lineno)
                    pending_qid = None
                continue
            if tok.startswith("\\practicemode"):
                if cur_item is not None:
                    cur_item["mode"] = m.group(3).strip()
                continue
            if tok.startswith("\\section"):
                if section_line is None:
                    section_line = lineno
                continue
            kind, env = m.group(1), m.group(2)
            if kind == "begin":
                if env in SUBSTANTIVE_ENVS and first_sub is None:
                    first_sub = lineno
                if env in DIALOGUE_ENVS:
                    close_dialogue(lineno)  # 防御：上一块未闭合先结算
                    # 记录精确范围（begin token 之后起算），内容计数延后统一处理
                    start_col = m.end()
                    # A18-2a：跳过 \begin{sectiondialogue}[标题] 的方括号参数。
                    # 该参数是环境标签（作者的引导语），不是任何角色说出的台词；
                    # 不跳过就会把标题里的术语当成答案泄露——sec3
                    # `\begin{sectiondialogue}[交换两列，值变不变]` 即此坑。
                    k = m.end()
                    while k < len(line) and line[k] in " \t":
                        k += 1
                    if k < len(line) and line[k] == "[":
                        k2, _title, _ok = scan_bracket(line, k)
                        if _ok:
                            start_col = k2
                    cur_dlg = {"env": env, "start": lineno, "end": None,
                               "start_col": start_col, "end_col": None,
                               "speakers": 0,
                               "qid": pre_dlg_qid, "forbidden": []}
                    pre_dlg_qid = None
                    dlg_began = True
                stack.append([env, lineno])
            else:  # end
                if stack and stack[-1][0] == env:
                    stack.pop()
                else:
                    # 配对错误由 check_numbering.py 报告，此处尽力恢复
                    for k in range(len(stack) - 1, -1, -1):
                        if stack[k][0] == env:
                            del stack[k:]
                            break
                if env in DIALOGUE_ENVS and cur_dlg is not None:
                    cur_dlg["end_col"] = m.start()  # end token 之前为止
                    close_dialogue(lineno)
        # A18-1：实质性内容出现即让"块前绑定注释"失效，防止把远处某个注释
        # 误绑到后面的对话块（注释行与空行 strip 后为空，不会打断）。
        if line.strip() and not dlg_began:
            pre_dlg_qid = None
    finish_item()
    if cur_dlg is not None:
        cur_dlg["end"] = len(lines)
        cur_dlg["end_col"] = len(strip_comment(lines[-1])) if lines else 0
        blocks.append(cur_dlg)

    # 按精确行列范围提取块内文本（去注释），统一统计台词与违禁 token
    for b in blocks:
        seg = []
        for ln in range(b["start"], b["end"] + 1):
            text = strip_comment(lines[ln - 1])
            if ln == b["start"]:
                text = text[b["start_col"]:]
            if ln == b["end"] and b["end_col"] is not None:
                text = text[:b["end_col"]]
            seg.append((ln, text))
        for ln, text in seg:
            b["speakers"] += len(SPEAKER.findall(text))
            for fm in FORBIDDEN_IN_DLG.finditer(text):
                b["forbidden"].append((ln, fm.group(0)))
    return {"section_line": section_line, "first_sub": first_sub,
            "blocks": blocks, "items": items, "offs": offs, "qids": qids}


# ---------------------------------------------------------------------------
# v1.2 新增：语义反剧透门禁三函数
# ---------------------------------------------------------------------------

# 规则 A：\fillin 答案泄露检测
_FILLIN_ANSWER = re.compile(r"\\fillin\s*\[([^\]]*)\]")
# \speaker{角色}{台词} — 台词部分允许含 \bm{u} 等嵌套大括号，末尾以 } 加可选空白结尾
# 使用 \}\s*$ 而非 }$ 以匹配 strip_comment 后行末可能残留的空白/换行
_SPEAKER_LINE = re.compile(r"\\speaker\{[^}]*\}\{(.*)\}\s*$")


def _normalize_math(s):
    """归一化数学字符串用于相似度比较：去空白、转小写、去反斜杠与
    LaTeX 装饰符（$ ~ ^ 等；C3：$...$ 包裹的答案不得因残留 $ 而漏检）。"""
    return re.sub(r"[\s\\{}$~^&#]", "", s).lower()


_MATH_WRAPPERS = {
    "left", "right", "displaystyle", "textstyle", "limits", "quad", "qquad",
    "mathrm", "mathnormal", "mathit", "mathbf", "text", "bigl", "bigr",
    "Bigl", "Bigr", "biggl", "biggr", "Biggl", "Biggr", "enspace",
    "thinspace", "!", ",", ";", ":", " ",
}

_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")

_INTERVAL_RE = re.compile(r"\[[^\[\]]*\]")


def _is_textual_answer(ans):
    """答案是否为纯文字（无数学符号）：中文词或英文词。"""
    return not re.search(r"[\\$^_{}0-9+\-=<>()\[\]|/·]", ans)


def _atoms(s):
    r"""把 LaTeX 片段切成原子序列（控制词按名、其余逐字符）。

    丢弃排版包裹（\left/\right/\displaystyle/\mathrm 等）与间距宏、结构花
    括号，\dfrac/\tfrac 归一为 frac。这样 `\mathrm{d}x` 与 `\dfrac{\pi}{2}`
    等写法差异不再造成假阳性，同时保留公式内容本身的可比对性。
    """
    out = []
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            m = re.match(r"\\([A-Za-z]+|.)", s[i:])
            if m:
                w = m.group(1)
                if w in ("frac", "dfrac", "tfrac"):
                    out.append("frac")
                elif w not in _MATH_WRAPPERS:
                    out.append(w)
                i += m.end()
                continue
            i += 1
            continue
        if c in " \t\r\n":
            i += 1
            continue
        if c in "{}$&":
            i += 1
            continue
        out.append(c)
        i += 1
    return out


def _strip_intervals(s):
    r"""剥掉方括号区间内容：台词写“[0,π/2]”并不等于说出答案 π/2。"""
    prev = None
    while prev != s:
        prev = s
        s = _INTERVAL_RE.sub("", s)
    return s


def _longest_common_run(a, b):
    """a、b 原子序列的最长连续公共段长度（子串可在任意位置出现）。"""
    if not a or not b:
        return 0
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    best = 0
    for off in range(-len(short) + 1, len(long_)):
        k = 0
        for j in range(len(short)):
            if 0 <= off + j < len(long_) and long_[off + j] == short[j]:
                k += 1
                best = max(best, k)
            else:
                k = 0
    return best


def _is_leak(ans, frag):
    r"""答案泄露判定（C4：按数学原子序列判定，消除 LaTeX 宏假阳性，降低阈值）。

    规则：
    ① 归一化字符串完全相等 → 泄露；
    ② 纯文字答案（中文/英文词，无数学符号）：归一化后互相包含且长度 ≥2 →
       泄露（“取极限”含答案“极限”属主流泄露形态）；
    ③ 含数学符号的答案：先把台词片段里的方括号区间内容剥掉，再按原子序列
       求最长连续公共段；公共段长度 ≥3 且覆盖较长一侧的 0.6 以上才判泄露。
       这样 `\mathrm{d}x`、`n-1` 里的 `-1`、区间 `[0,π/2]` 里的 `π/2` 不再
       误报，而“台词整句照抄答案公式”仍然被抓住。
    """
    a_norm, b_norm = _normalize_math(ans), _normalize_math(frag)
    if not a_norm or not b_norm:
        return False
    if a_norm == b_norm:
        return True
    if _is_textual_answer(ans):
        if len(a_norm) < 2:
            return False
        return a_norm in b_norm or (len(b_norm) >= 3 and b_norm in a_norm)
    fa = _atoms(ans)
    fb = _atoms(_strip_intervals(frag))
    if not fa or not fb:
        return False
    if fa == fb:
        return True
    run = _longest_common_run(fa, fb)
    # 单字符答案（0/1/π 等）不判泄露：台词里出现孤立数字 0、1 太普遍，
    # 单字符泄露的实际危害极低（选择项里有干扰项可核对）。
    if len(fa) <= 1:
        return False
    # 短答案（2~4 原子）按“整段是否原样出现”判定：run == len(fa) 即泄露。
    if len(fa) <= 4:
        return run == len(fa)
    if run < 3:
        return False
    # 泄露的前件是“答案被完整说出来”：覆盖度按答案侧（fa）计，而非较长侧。
    # 台词句子普遍比答案长，按较长侧计会漏掉“台词直接念出答案”的真泄露。
    return run >= 0.7 * len(fa)


def _scan_fillin_answers_block(text):
    """跨行扫描文本块内全部 \\fillin[答案] 的答案（括号配对感知，C3）。

    旧实现逐行用 [^\\]]* 匹配，跨行答案完全豁免泄露检测。
    返回答案原文列表（未闭合的残缺写法跳过，由 check_numbering 记账）。
    """
    answers = []
    pos = 0
    while True:
        idx = text.find("\\fillin", pos)
        if idx < 0:
            break
        # 词边界：\fillinX 等自定义宏不算
        nxt = idx + len("\\fillin")
        if nxt < len(text) and (text[nxt].isalpha()):
            pos = nxt
            continue
        k = nxt
        while k < len(text) and text[k] in " \t\n":
            k += 1
        if k < len(text) and text[k] == "[":
            k, ans, closed = scan_bracket(text, k)
            if closed and ans.strip():
                answers.append(ans.strip())
            pos = k
        else:
            pos = nxt
    return answers


def check_fillin_leak(name, s, scanned_lines, problems):
    r"""规则 A：检测对话台词是否泄露题目的 \fillin 答案。

    C3 修复：① 支持跨行 fillin 答案；② sectiondialogue 同样受检
    （其位置在全部题目之前，任何答案都构成剧透，与全部题目答案比对）；
    ③ 判定使用 _is_leak（含子串包含）。

    A18 修复（三条假阳性豁免，均只放宽判定、不删规则）：
    A18-2b 设问句豁免：台词行以 ？/? 结尾时该行不参与判定。设问是在
      "提出"术语（"这形状为何偏偏成立？"），不是在"给出"答案；真泄露是
      断言句（"所以答案是 D_1/D"）。sec1「分子」、sec4「$D_1/D$」即此坑。
    A18-2c sectiondialogue 纯文字答案豁免：sectiondialogue 位于全部题目
      之前、承担话题热身职能，只对含数学记号的答案（$D_1/D$、公式、数值）
      做判定；纯中文/英文词答案（分子/不变/变号/转置定理）是学科固有
      词汇，对话里出现不等于剧透——sec8 两个答案即此坑。exampledialogue
      绑定到具体题目、紧跟题干，仍做全量检查。
    """
    blocks = s["blocks"]
    qids = s["qids"]
    lines = scanned_lines

    # 全文件答案清单（供 sectiondialogue 使用）：整文件跨行扫描
    full_text = "\n".join(strip_comment(ln) for ln in lines)
    all_answers = _scan_fillin_answers_block(full_text)

    for b in blocks:
        if b["env"] not in DIALOGUE_ENVS:
            continue

        if b["env"] == "sectiondialogue":
            # A18-2c：只保留含数学记号的答案（见函数 docstring）
            fillin_answers = [a for a in all_answers
                              if not _is_textual_answer(a)]
        else:
            if b["qid"] is None:
                continue
            if b["qid"] not in qids:
                continue  # 已由其他规则报缺失
            item_line = qids[b["qid"]]
            # 提取该题目块（从 item_line 到下一个 probchain 级 \item 或文件末）。
            # M11：旧实现在块内逐行裸搜 `\\item\b`，第一个嵌套子 \item
            # （多小问题的 enumerate 小问）就截断——后半小问的 \fillin
            # 答案全数漏检。probchain 级题目边界用 scan 阶段栈式判定建好
            # 的 s["items"]（嵌套子 \item 不在内），下一个一级题目的行号
            # 即本块终点。
            next_lines = [it["line"] for it in s["items"]
                          if it["line"] > item_line]
            block_end = next_lines[0] if next_lines else len(lines) + 1
            block_lines = lines[item_line - 1:block_end - 1]
            fillin_answers = _scan_fillin_answers_block(
                "\n".join(strip_comment(ln) for ln in block_lines))

        if not fillin_answers:
            continue

        # 提取对话块台词文本（非 \dlgteacher 部分）
        # A18-2b：按 \\speaker 拆出台词，在台词上判定，不在原始行上判定。
        dlg_text_lines = _iter_speaker_speeches(b, lines)

        # 对每个 fillin answer token 扫描台词
        for ans in fillin_answers:
            found_leak = False
            for ln, text in dlg_text_lines:
                if found_leak:
                    break
                # A18-2b：设问句豁免。以 ？/? 结尾的台词是在"提出"术语，
                # 不是在"给出"答案；真泄露形态是断言句。
                if text.rstrip().endswith(("？", "?")):
                    continue
                # C3：片段提取覆盖 CJK 连续片段（纯中文答案此前永不参与比对）
                math_frags = re.findall(
                    r"\$[^$]+\$|[A-Za-z\\][^\s,;！？!?。，]{2,}"
                    r"|[一-鿿][^\s,;！？!?。，]{1,}", text)
                for frag in math_frags:
                    if _is_leak(ans, frag):
                        problems.append(
                            "%s:%d: [ERROR] dialogue-answer-leak: 台词提前泄露了"
                            "题目 qid=%s 的 \\fillin 答案 '%s'（匹配片段 '%s'）"
                            % (name, ln, b["qid"] or "<sectiondialogue>",
                               ans, frag))
                        found_leak = True
                        break  # 跳出 frag 循环；外层 ln 循环由 found_leak 控制


# 规则 B：末句悬置检测
# A18-3：词表以元组为唯一真源，regex、模块 docstring、错误文案全部由它生成，
# 杜绝"运行时词表比文档长"的漂移（作者看不到完整要求就必然多轮返修）。
_SUSPENSION_WORDS = (
    "验算", "计算", "证明", "检验", "究竟", "能否", "谁对",
    "动笔", "算一算", "写出", "代入", "核验", "检查", "验证",
)
_SUSPENSION_INDICATORS = re.compile("|".join(_SUSPENSION_WORDS))
_SUSPENSION_HINT = "/".join(_SUSPENSION_WORDS)
# WP-6：断言标志词（过早收束黑名单）同样以元组为唯一真源 + join 出 regex，
# 词序保持 1.4 原序（regex 语义与错误文案取词均不变）。
_PREMATURE_RESOLUTION_WORDS = (
    "由此可见", "必然成立", "所以答案是", "显然等于",
    "因此等于", "可以得到", "由上可知", "结论是",
)
_PREMATURE_RESOLUTION = re.compile("|".join(_PREMATURE_RESOLUTION_WORDS))


def _iter_speaker_speeches(b, lines):
    """产出块内每个 \\speaker{角色}{台词} 的 (行号, 台词)（A18-2b）。

    必须在台词上做"设问句豁免"：原始行是 `\\speaker{B}{...？}`，行尾是
    `}` 而不是问号，直接 endswith("？") 永假（A18 首版即此坑）。
    """
    seg = []
    for ln in range(b["start"], b["end"] + 1):
        raw = lines[ln - 1]
        if r"\dlgteacher" in raw:
            continue
        text = strip_comment(raw)
        if ln == b["start"]:
            text = text[b["start_col"]:]
        if ln == b["end"] and b["end_col"] is not None:
            text = text[:b["end_col"]]
        seg.append((ln, text))
    out = []
    for ln, text in seg:
        pos = 0
        while True:
            idx = text.find("\\speaker{", pos)
            if idx < 0:
                break
            k = idx + len("\\speaker")
            k, _role, ok1 = _scan_brace(text, k)
            if not ok1:
                break
            while k < len(text) and text[k] in " \t":
                k += 1
            if k >= len(text) or text[k] != "{":
                break
            k, speech, ok2 = _scan_brace(text, k)
            if not ok2:
                break
            out.append((ln, speech))
            pos = k
    return out


def _extract_last_speaker_text(b, lines):
    """提取对话块最后一个 \\speaker{}{} 的台词文本（多行台词聚合，C3）。

    旧实现为单行正则：多行 \\speaker 使 last_text=None，悬置结尾门禁
    整体跳过。现对块内去注释文本做括号配对扫描，取最后一个 \\speaker
    的第二个花括号参数。
    """
    seg = []
    for ln in range(b["start"], b["end"] + 1):
        raw = lines[ln - 1]
        if r"\dlgteacher" in raw:
            continue
        text = strip_comment(raw)
        if ln == b["start"]:
            text = text[b["start_col"]:]
        if ln == b["end"] and b["end_col"] is not None:
            text = text[:b["end_col"]]
        seg.append((ln, text))
    full = "\n".join(t for _ln, t in seg)
    idx = full.rfind("\\speaker{")
    if idx < 0:
        return None, None
    k = idx + len("\\speaker")
    k, _role, ok1 = _scan_brace(full, k)
    if not ok1:
        return None, None
    while k < len(full) and full[k] in " \t\n":
        k += 1
    if k >= len(full) or full[k] != "{":
        return None, None
    k, speech, ok2 = _scan_brace(full, k)
    if not ok2:
        return None, None
    # 近似行号：台词起点之前的换行数 → 对应 seg 行
    before = full[:k - len(speech) - 1]
    approx = b["start"] + before.count("\n")
    return speech.strip(), min(approx, b["end"])


def check_suspension_ending(name, b, lines, problems):
    r"""规则 B：对话块末句必须是悬置句（设问或指向计算检验的行动句）。

    检测逻辑：
    1. 末句必须以 ？/?/！/! 结尾；
    2. 末句必须含悬置指示词之一（词表见 _SUSPENSION_WORDS）；
    3. 末句若含断言标志词（由此可见/必然成立/所以答案是/显然等于），判定失败。
    """
    last_text, last_ln = _extract_last_speaker_text(b, lines)
    if last_text is None:
        return  # 无台词，已由其他规则处理

    ends_with_question = bool(re.search(r"[？?！!]\s*$", last_text))
    has_suspension = bool(_SUSPENSION_INDICATORS.search(last_text))
    has_resolution = bool(_PREMATURE_RESOLUTION.search(last_text))

    if has_resolution:
        problems.append(
            "%s:%d: [ERROR] dialogue-premature-resolution: 对话末句违背悬置原则，"
            "过早给出了确定性结论（含断言标志词：%s）"
            % (name, last_ln,
               _PREMATURE_RESOLUTION.search(last_text).group(0)))
    elif not ends_with_question or not has_suspension:
        problems.append(
            "%s:%d: [ERROR] dialogue-suspension-missing: 对话末句不符合悬置原则——"
            "须以 ？/！/？/! 结尾且含悬置指示词【%s】"
            "（当前末句：%s）"
            % (name, last_ln, _SUSPENSION_HINT, last_text[:80]))


# 规则 C：认知冲突密度检测
# WP-6：触发词表以元组为唯一真源 + join 出 regex（词序保持 1.4 原序），
# docstring、prompt 烘焙与防漂移测试同源取词。
_CONFLICT_WORDS_LIST = (
    "凭什么", "难道", "为何", "矛盾", "不对", "偏偏",
    "并非", "未必", "破绽", "疑问",
)
_CONFLICT_WORDS = re.compile("|".join(_CONFLICT_WORDS_LIST))
_MIN_CONFLICT_COUNT = 2


def check_conflict_density(name, b, lines, problems):
    r"""规则 C：对话块中必须至少含 2 处认知冲突触发词。

    触发词表：凭什么、难道、为何、矛盾、不对、偏偏、并非、未必、破绽、疑问。
    缺乏冲突词说明对话沦为平铺直叙，直接报警。
    """
    full_text = []
    for ln in range(b["start"], b["end"] + 1):
        raw = lines[ln - 1]
        if r"\dlgteacher" in raw:
            continue  # 仅检查学生可见台词
        text = strip_comment(raw)
        if ln == b["start"]:
            text = text[b["start_col"]:]
        if ln == b["end"] and b["end_col"] is not None:
            text = text[:b["end_col"]]
        full_text.append(text)

    combined = "\n".join(full_text)
    matches = _CONFLICT_WORDS.findall(combined)
    if len(matches) < _MIN_CONFLICT_COUNT:
        found = "、".join(matches) if matches else "（无）"
        problems.append(
            "%s:%d: [ERROR] dialogue-conflict-density: %s 对话块认知冲突触发词不足 %d 处"
            "（仅找到：%s）——对话沦为平铺直叙，缺乏有效认知冲突"
            % (name, b["start"], b["env"], _MIN_CONFLICT_COUNT, found))


#: WP-6：小节问题前缀（`secN.tex:` 或 `secN.tex:行:`）；作用域过滤按它裁剪。
_SEC_PREFIX = re.compile(r"^(sec[0-9A-Za-z_-]+)\.tex")


def _scope_filter(problems, scoped):
    """WP-6：只保留作用域内小节的问题（`secN.tex:` 前缀命中才保留）。

    全局/配置类问题（无 sec 前缀：coverage-map 缺失、配置矛盾等）与作用域
    外小节的问题一律剔除——T2 返修单白名单只有 secN.tex，全局问题归
    t3 全量门禁按既定路由处理。scoped 为 None（无参调用）时原样返回。
    """
    if not scoped:
        return problems
    out = []
    for p in problems:
        m = _SEC_PREFIX.match(p or "")
        if m and m.group(1) in scoped:
            out.append(p)
    return out


def _parse_scope(sections):
    """WP-6：--sections 参数 → 小节名集合（容忍 `.tex` 后缀与空白）。

    返回 None 表示无有效作用域（调用方按全量处理或直接报错）。
    """
    scoped = set()
    for s in (sections or ()):
        name = str(s).strip()
        if name.endswith(".tex"):
            name = name[:-4]
        if name:
            scoped.add(name)
    return scoped or None


def check(workdir, sections=None):
    """检查对话层；sections=None 为全量检查（行为与 1.4 逐字节一致）。

    WP-6：sections=['secN', ...] 时只报告作用域内小节的问题——仍读全
    self（hook 对账、qid 全章唯一、全局状态需要全量视野），返回前用
    _scope_filter 裁剪；全局/配置类问题不进 T2 返修单（白名单写不了）。
    """

    problems = []
    warnings = []
    enabled, cfg = dialogue_config(workdir, problems)
    scoped = _parse_scope(sections)

    inputs = sec_inputs(workdir)
    if inputs is None:
        # 模板文件不是内容切片，退化路径同样排除（与 check_numbering 同口径）
        inputs = sorted(f for f in os.listdir(workdir)
                        if re.fullmatch(r"sec.*\.tex", f)
                        and f != "sec_template.tex")
    files = [f for f in inputs
             if os.path.exists(os.path.join(workdir, f))]

    scanned = {name: scan_file(workdir, name) for name in files}
    all_blocks = [(n, b) for n, s in scanned.items() for b in s["blocks"]]
    evidence = {
        "dialogue_blocks": len(all_blocks),
        "sectiondialogue": sum(1 for _n, b in all_blocks
                               if b["env"] == "sectiondialogue"),
        "exampledialogue": sum(1 for _n, b in all_blocks
                               if b["env"] == "exampledialogue")}

    # ---- 未使用对话层的旧工程：完全沿用旧流程 ----
    # WP-6：作用域模式仅在「对话层未启用」时才走这条早退；「启用但整层
    # 缺失对话块」必须落进下方主路径逐节检查——整层缺失正是 T2 对话预检
    # 要抓的头号事故形态（无参调用保持 1.4 原样早退）。
    if not all_blocks and (scoped is None or enabled is None):
        for name, s in scanned.items():
            for key, off in s["offs"].items():
                if not off[1]:
                    problems.append("%s:%d: `%% dialogue: %s` 必须填写理由"
                                    % (name, off[0], key))
        has_off = any(s["offs"] for s in scanned.values())
        if enabled and not has_off:
            problems.append(
                "config.yaml 声明 dialogue_enabled=%s，但全部小节均无对话块；"
                "未准备好启用对话层时请改回 false，或只列出已改造小节"
                % ("true" if enabled == "all"
                   else ",".join(sorted(enabled))))
        return _scope_filter(problems, scoped), warnings, evidence

    if enabled is None:
        problems.append("存在对话块，但 config.yaml 未启用对话层"
                        "（dialogue_enabled 缺省或为 false）：配置矛盾")

    # ---- 覆盖承接（coverage-map.md）----
    coverage = ""
    if cfg.require_coverage_hook:
        cov_path = os.path.join(workdir, "coverage-map.md")
        if not os.path.exists(cov_path):
            problems.append("使用对话层但缺少 coverage-map.md，无法登记对话承接"
                            "（dialogue_require_coverage_hook: true）")
        else:
            with open(cov_path, encoding="utf-8", errors="replace") as f:
                coverage = f.read()

    dlg_qid_seen = {}   # 对话绑定 qid -> 首次位置（全章唯一）
    for name, s in scanned.items():
        stem = re.sub(r"\.tex$", "", name)
        blocks = s["blocks"]
        sec_dlgs = [b for b in blocks if b["env"] == "sectiondialogue"]
        exa_dlgs = [b for b in blocks if b["env"] == "exampledialogue"]
        is_active = (enabled == "all" or
                     (isinstance(enabled, set) and stem in enabled))
        off_sec = s["offs"].get("off-section")
        off_exa = s["offs"].get("off-example")
        for key, off in (("off-section", off_sec), ("off-example", off_exa)):
            if off and not off[1]:
                problems.append("%s:%d: `%% dialogue: %s` 必须填写理由"
                                % (name, off[0], key))

        if enabled is not None and not is_active:
            for b in blocks:
                problems.append(
                    "%s:%d: 小节不在 dialogue_enabled 启用范围内，不得出现 %s"
                    "（先在 config.yaml 登记再改造）" % (name, b["start"], b["env"]))
            continue
        if enabled is None:
            continue  # 配置矛盾已报错，不再逐项展开

        # ---- 关闭标记与对话块互斥 ----
        if off_sec and sec_dlgs:
            problems.append("%s: 已声明 `%% dialogue: off-section`，"
                            "但仍存在 sectiondialogue" % name)
        if off_exa and exa_dlgs:
            problems.append("%s: 已声明 `%% dialogue: off-example`，"
                            "但仍存在 exampledialogue" % name)

        # ---- sectiondialogue：数量、位置、回合、覆盖承接 ----
        if cfg.section_opening and not off_sec and s["items"]:
            if not sec_dlgs:
                problems.append(
                    "%s: 启用小节缺少 sectiondialogue（应在 \\section* 之后、"
                    "首个实质题/定义之前；不适用时加 `%% dialogue: off-section"
                    " <理由>` 并在 overview-guide/coverage-map 说明）" % name)
            elif len(sec_dlgs) > 1:
                problems.append("%s: sectiondialogue 出现 %d 个，每节至多一个"
                                % (name, len(sec_dlgs)))
        if not cfg.section_opening and sec_dlgs:
            problems.append("%s: dialogue_section_opening: false，"
                            "但存在 sectiondialogue（配置矛盾）" % name)
        for b in sec_dlgs:
            if s["section_line"] and b["start"] < s["section_line"]:
                problems.append("%s:%d: sectiondialogue 位于 \\section* 之前"
                                % (name, b["start"]))
            if s["first_sub"] and b["end"] and b["end"] > s["first_sub"]:
                problems.append(
                    "%s:%d: sectiondialogue 必须结束于首个实质题/定义"
                    "（第 %d 行）之前" % (name, b["start"], s["first_sub"]))
            if b["speakers"] == 0:
                problems.append("%s:%d: sectiondialogue 内没有 \\speaker 台词"
                                % (name, b["start"]))
            if b["speakers"] > cfg.max_section_turns:
                problems.append(
                    "%s:%d: sectiondialogue 台词 %d 句超过上限 %d"
                    "（dialogue_max_section_turns）"
                    % (name, b["start"], b["speakers"], cfg.max_section_turns))
            # M3：token 级匹配——裸子串 `stem in ln` 会把 sec1 误匹配进
            # 含 sec10/sec11 的记录行（承接记录看似存在，实际缺失漏检）。
            if coverage and not any(
                    "dialogue-hook" in ln
                    and re.search(r"(?<![0-9A-Za-z_-])%s(?![0-9A-Za-z_-])"
                                  % re.escape(stem), ln)
                    for ln in coverage.splitlines()):
                problems.append(
                    "%s: coverage-map.md 缺少本小节的 dialogue-hook 承接记录"
                    "（记录行须含 dialogue-hook 与小节名 %s）" % (name, stem))

        # ---- exampledialogue：全局开关、绑定、位置、回合 ----
        if not cfg.example_opening and exa_dlgs:
            problems.append("%s: dialogue_example_opening: false，"
                            "但存在 exampledialogue（配置矛盾）" % name)
        for b in exa_dlgs:
            if b["qid"] is None:
                problems.append("%s:%d: exampledialogue 缺少 "
                                "`%% dialogue: qid=<题ID>` 绑定注释"
                                % (name, b["start"]))
            else:
                if b["qid"] not in s["qids"]:
                    problems.append("%s:%d: exampledialogue 绑定的 qid “%s” "
                                    "不是本切片题目 qid"
                                    % (name, b["start"], b["qid"]))
                elif b["end"] and b["end"] > s["qids"][b["qid"]]:
                    problems.append(
                        "%s:%d: exampledialogue 必须位于被绑定题目"
                        "（qid=%s，第 %d 行）之前"
                        % (name, b["start"], b["qid"], s["qids"][b["qid"]]))
                if b["qid"] in dlg_qid_seen:
                    problems.append("%s:%d: exampledialogue 绑定的 qid “%s” "
                                    "与 %s 重复（对话绑定必须全章唯一）"
                                    % (name, b["start"], b["qid"],
                                       dlg_qid_seen[b["qid"]]))
                else:
                    dlg_qid_seen[b["qid"]] = "%s:%d" % (name, b["start"])
                # M4：token 级匹配——裸子串 `qid in coverage` 会把 Q1
                # 误判为已在含 Q10 的登记行中登记（未登记漏检）。
                if coverage and not re.search(
                        r"(?<![0-9A-Za-z_-])%s(?![0-9A-Za-z_-])"
                        % re.escape(b["qid"]), coverage):
                    problems.append("%s:%d: exampledialogue 绑定的 qid “%s” "
                                    "未在 coverage-map.md 登记"
                                    % (name, b["start"], b["qid"]))
            if b["speakers"] == 0:
                problems.append("%s:%d: exampledialogue 内没有 \\speaker 台词"
                                % (name, b["start"]))
            if b["speakers"] > cfg.max_example_turns:
                problems.append(
                    "%s:%d: exampledialogue 台词 %d 句超过上限 %d"
                    "（dialogue_max_example_turns）"
                    % (name, b["start"], b["speakers"], cfg.max_example_turns))

        # ---- 首个入口题必须有绑定的 exampledialogue ----
        if cfg.example_opening and not off_exa and s["items"]:
            entry = s["items"][0]
            bound = [b for b in exa_dlgs
                     if b["qid"] is not None and b["qid"] == entry["qid"]]
            if entry["qid"] is None:
                problems.append("%s:%d: 首个入口题缺少 `%% qid:` 注释，"
                                "无法绑定 exampledialogue"
                                % (name, entry["line"]))
            elif not bound:
                problems.append(
                    "%s:%d: 首个入口题（qid=%s）之前缺少以 "
                    "`%% dialogue: qid=%s` 绑定的 exampledialogue"
                    % (name, entry["line"], entry["qid"], entry["qid"]))

        # ---- 任何 unprompted 题都不得配置 exampledialogue（对白即实质提示）----
        mode_by_qid = {it["qid"]: it for it in s["items"] if it["qid"]}
        for b in exa_dlgs:
            it = mode_by_qid.get(b["qid"]) if b["qid"] else None
            if it and it["mode"] == "unprompted":
                problems.append(
                    "%s:%d: unprompted 题（qid=%s）不得配置 exampledialogue；"
                    "对白提供实质提示时题目必须标为 guided"
                    % (name, b["start"], b["qid"]))

        # ---- 对话块内泄露 ----
        for b in blocks:
            for ln, tok in b["forbidden"]:
                problems.append(
                    "%s:%d: 对话块内禁止 %s（答案性内容只能放入 "
                    "\\dlgteacher{...}，教师版专属）" % (name, ln, tok))

        # ---- v1.2 语义反剧透门禁（规则 A/B/C）----
        _file_path = os.path.join(workdir, name)
        try:
            with open(_file_path, encoding="utf-8", errors="replace") as _f:
                _lines = _f.readlines()
        except OSError:
            _lines = []
        if _lines:
            # 规则 A：fillin 答案泄露
            check_fillin_leak(name, s, _lines, problems)
            # 规则 B/C：对每个对话块检测末句悬置与冲突密度
            for b in blocks:
                check_suspension_ending(name, b, _lines, problems)
                check_conflict_density(name, b, _lines, problems)

    # WP-6：作用域限定——只返回作用域内小节的问题（无参调用 scoped=None
    # 时 _scope_filter 原样透传，行为不变）。
    return _scope_filter(problems, scoped), warnings, evidence


#: WP-4（v1.4）：dialogue-hook 承接记录缺失的专属码——coverage-map.md 文件
#: 在、记录行缺。违规本体在覆盖表（补一行含 dialogue-hook 与小节名的记录），
#: 路由目标必须是 coverage-map.md；旧版并入 DIALOGUE_OTHER 导致派 secN 返修、
#: 派发单白名单写不了覆盖表而烧穿预算（docs/fix-plan-20261119.md WP-4）。
DIALOGUE_HOOK_RECORD_MISSING = "DIALOGUE_HOOK_RECORD_MISSING"

#: 问题消息 → 机器码。N0 起每个问题都带 code：路由层据此判断「修复动作是否落在
#: sec*.tex 之内」。对话层结构问题绝大多数是内容问题，但引擎配置与覆盖表要分开。
_PROBLEM_CODES = (
    (re.compile(r"config\.yaml 解析失败|工作目录不存在"), "DIALOGUE_CONFIG_ERROR"),
    (re.compile(r"缺少 coverage-map\.md"), "DIALOGUE_COVERAGE_MISSING"),
    # WP-4：承接记录行缺失（文件本身存在）单列成码；与上一条「文件整体
    # 缺失」的字面量方向相反（缺少 coverage-map.md / coverage-map.md 缺少），
    # 互不误伤。
    (re.compile(r"coverage-map\.md 缺少本小节的 dialogue-hook 承接记录"),
     DIALOGUE_HOOK_RECORD_MISSING),
    (re.compile(r"已声明 .*off-(?:section|example)"), "DIALOGUE_OPTOUT_MISSING"),
)


def problem_code(message):
    """问题消息 → 机器码（DIALOGUE_*）。"""
    for rx, code in _PROBLEM_CODES:
        if rx.search(message or ""):
            return code
    # 兜底对齐 NUMBERING_OTHER 模式：未知问题走显式兜底码，
    # 而不是伪装成已知的 DIALOGUE_STRUCTURE（issues.CODE_ROUTES 两侧已登记）。
    return "DIALOGUE_OTHER"


def _item(severity, message):
    """统一 issue 形态：severity + code + message + artifact（定位切片用）。"""
    art = ""
    m = re.match(r"^(sec[0-9A-Za-z]+)\.tex", message or "")
    if m:
        art = m.group(1) + ".tex"
    return {"severity": severity, "code": problem_code(message),
            "message": message, "artifact": art}


def main():
    ap = argparse.ArgumentParser(description="对话层结构与泄露检查")
    ap.add_argument("workdir", nargs="?", default=".")
    ap.add_argument("--sections", metavar="secN[,secM]",
                    help="作用域限定（WP-6 T2 对话预检）：只报告指定小节的"
                         "对话问题；全局/配置类问题仍归全量门禁")
    ap.add_argument("--json", metavar="PATH", help="写入结构化检查结果")
    args = ap.parse_args()
    workdir = os.path.abspath(args.workdir)
    if not os.path.isdir(workdir):
        print("[check_dialogue] 工作目录不存在: %s" % workdir)
        if args.json:
            evidence.write_report(args.json, {
                "schema_version": evidence.SCHEMA_VERSION,
                "tool": "check_dialogue.py", "tool_version": TOOL_VERSION,
                "scope": {"workdir": workdir},
                "input_digest": None, "html_sha256": None,
                "status": "error",
                "issues": [_item("error", "工作目录不存在: %s" % workdir)],
                "evidence": {}})
            print("[check_dialogue] 结构化报告已写入 %s" % args.json)
        return 2

    # WP-6：--sections 作用域限定。空名/纯空白一律拒绝（宁可显式失败，
    # 也不静默退化成全量检查——T2 预检的返修单裁剪依赖明确作用域）。
    sections = None
    if args.sections is not None:
        sections = [s.strip() for s in args.sections.split(",")]
        if not any(sections):
            print("[check_dialogue] --sections 未给出任何有效小节名: %r"
                  % args.sections)
            return 2
    problems, warnings, ev = check(workdir, sections)

    # ---- F05：输入证据摘要（本检查不读 HTML，html_sha256 恒为 null） ----
    manifest = evidence.collect_inputs(workdir)
    digest = evidence.content_digest(manifest)
    if manifest["missing"] or manifest["unresolved"]:
        ev = dict(ev)
        ev["missing_inputs"] = manifest["missing"]
        ev["unresolved_inputs"] = manifest["unresolved"]

    if args.json:
        # WP-6：--sections 时报告 scope 增记 sections（无参调用字段不变）。
        scope = {"workdir": workdir}
        if sections:
            scope["sections"] = [s for s in sections if s]
        report = {"schema_version": evidence.SCHEMA_VERSION,
                  "tool": "check_dialogue.py", "tool_version": TOOL_VERSION,
                  "scope": scope,
                  "input_digest": digest, "html_sha256": None,
                  "status": "fail" if problems else "pass",
                  "issues": ([_item("error", p) for p in problems]
                             + [_item("warning", w) for w in warnings]),
                  "evidence": ev}
        evidence.write_report(args.json, report)
        print("[check_dialogue] 结构化报告已写入 %s" % args.json)

    for w in warnings:
        print("[check_dialogue] [警告] " + w)
    if problems:
        print("[check_dialogue] 发现 %d 个问题:" % len(problems))
        for p in problems:
            print("  - " + p)
        return 1
    if sections:
        # WP-6：作用域通过——只对作用域小节负责（全工程另有全量门禁）。
        print("[check_dialogue] 通过：作用域小节（%s）未发现对话问题。"
              % ",".join(s for s in sections if s))
        return 0
    if ev["dialogue_blocks"]:
        print("[check_dialogue] 通过：对话块 %d 个（sectiondialogue=%d, "
              "exampledialogue=%d）。"
              % (ev["dialogue_blocks"], ev["sectiondialogue"],
                 ev["exampledialogue"]))
    else:
        print("[check_dialogue] 通过：未使用对话层，沿用旧流程。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
