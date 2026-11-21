#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""evidence.py — 受审输入清单与内容摘要（F05 共享模块）

六个脚本（build / check_numbering / check_dialogue / compare_versions /
deliver / make_review_pack）统一通过本模块计算输入证据，避免旧证据冒充
当前结果。本模块只做字面量解析（\input / \includegraphics 的静态参数），
不是完整 TeX 解释器：解析不了的动态路径显式记入 manifest 的
missing / unresolved 字段，绝不静默遗漏。

摘要语义（保守失效方案）：
  - 文件索引按项目相对路径排序，内容为文件 SHA256，修改时间不参与；
  - assembly_order 保留 main.tex 中 \input 的实际顺序，不排序；
    仅交换两个 \input 的顺序也会改变 content_digest；
  - 总摘要 = 对 {"files", "assembly_order", "missing", "unresolved"}
    做确定格式 JSON 序列化（排序键、无多余空白）后的 SHA256。

函数均为纯函数，不读写全局状态，便于用 unittest 固定行为：
  sha256_file(path)            -> str | None
  collect_inputs(project)      -> manifest dict
  content_digest(manifest)     -> str (64 hex)
  digest_paths(paths, overrides=None) -> (str, entries list)
  write_report(path, report)   -> None

F07 追加（材料/验收/疑似项证据，均为纯函数）：
  scan_tex_markers(text)       注释标记解析（兼容独立 % card: 与旧版
                               % qid: ... | card: 合并行）
  card_usages(project, secs)   切片卡片引用 → {card_id: {files, qids}}
  build_materials_index(project)  由材料包整理 materials.json 机器索引
  validate_material_chain(...) 材料链五核对（机械一致性，不证明真实性）
  validate_acceptance_json(...)  验收 JSON 记录一致性核对
  classify_junk_record(...)   占位废件判定（WP-5）：字面 "{...}"/
                               "{...md...}"/"<content>" 模板、纯空白、
                               明显过小且缺必备键等瞬态废件形态 →
                               结构化原因；与"格式坏"明确区分
  scan_acceptance_junk(...)   扫描 .pd/acceptance/ 各 scope 记录与
                               chapter.json 原文的占位废件 →
                               (junk_map, clean_scopes)
  validate_review_notes(...)   疑似项复核记录与当前报告/PDF 绑定核对
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from html.parser import HTMLParser

SCHEMA_VERSION = 2

INPUT_RE = re.compile(r"\\input\{([^{}]+)\}")
GRAPHICS_RE = re.compile(r"\\includegraphics(?:\[[^\]]*\])?\{([^{}]+)\}")
# \includegraphics 缺省扩展名时的探测顺序（与 pdftex/xetex 常用顺序一致）
GRAPHICS_EXTS = (".pdf", ".png", ".jpg", ".jpeg", ".eps")
# 配置与版本入口：始终作为受审输入（存在与否都会反映在 manifest 中）
ENTRY_FILES = ("student.tex", "teacher.tex", "main.tex",
               "config.yaml", "config.tex", "config-class.tex")


def sha256_file(path):
    """文件内容 SHA256（十六进制）；文件不存在返回 None。纯函数。"""
    if not os.path.exists(path):
        return None
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data):
    """字节内容 SHA256（十六进制）；data 为 None 时返回 None。纯函数。

    与 sha256_file 对偶：供「同一路径换一种内容口径」的调用方复用
    （典型：pdstate 把 config.yaml 的运行时调参键剥离后再参与摘要）。
    """
    if data is None:
        return None
    return hashlib.sha256(data).hexdigest()


def normalize_pdf_text(text):
    """PDF 抽取文本的规范化：行内连续空白压成一个空格、去尾部空行。

    只抹平排版造成的空白差异，不动任何字符（标点、汉字、公式符号原样保留），
    因此「规范化后仍不同」= 学生可见内容真的不同。
    """
    lines = [re.sub(r"[ \t\u3000]+", " ", ln).rstrip() for ln in (text or "").splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def pdf_content_digest(path, timeout=120):
    """PDF 的**学生可见内容身份**：抽取文本 → 规范化 → sha256。

    为什么需要（2026-11-21 事故，与 A24 的 HTML 侧同构）：
      `student_pdf_sha256` 是**字节**摘要，而 PDF 字节里混着与教学内容无关的
      编译期因子——`\\today` 之类的时间宏、xdvipdfmx 写入的 /CreationDate 与
      trailer /ID。同一份源在**另一天**编译，字节必变、内容一字未变，于是
      「验收记录绑定的哈希与当前构建不一致」把所有教学验收判成过期，
      逼着整链重做 T4——这就是「交付后改一个字要整链重跑」的真身。
      教学验收审的是学生看到的内容，所以绑定必须落在内容身份上。

    返回 None：文件不存在或无 `pdftotext`（调用方回退到字节口径，保持严格）。
    纯读，不改任何文件。
    """
    if not path or not os.path.isfile(path):
        return None
    exe = shutil.which("pdftotext")
    if not exe:
        return None
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(suffix=".txt", prefix="qc-pdftxt-")
        os.close(fd)
        proc = subprocess.run([exe, "-layout", "-enc", "UTF-8", path, tmp],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout)
        if proc.returncode != 0:
            return None
        with open(tmp, "rb") as f:
            raw = f.read()
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    text = raw.decode("utf-8", "replace")
    return sha256_bytes(normalize_pdf_text(text).encode("utf-8"))



def _strip_comments(text):
    r"""TeX 感知的注释剥离：\% 是转义字符，不作为注释起点。"""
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
            if (j - 1 - k) % 2 == 1:  # 奇数个反斜杠 → 转义
                i = j + 1
            else:
                out.append(line[:j])
                break
    return "\n".join(out)


def _norm_rel(project, base_rel, target):
    """把 TeX 引用路径规整为项目相对路径（posix 分隔符）。

    返回 (rel 或 None, 是否越界/非法)。target 含反斜杠（动态宏路径）
    时返回 (None, True) 由调用方记入 unresolved。
    """
    if "\\" in target or "{" in target or "}" in target:
        return None, True
    base_dir = os.path.dirname(os.path.join(project, base_rel))
    ap = os.path.abspath(os.path.join(base_dir, target))
    root = os.path.abspath(project)
    if ap != root and not ap.startswith(root + os.sep):
        return None, True  # 越出项目根，无法纳入摘要
    return ap[len(root) + 1:].replace(os.sep, "/"), False


def collect_inputs(project):
    r"""收集受审输入清单。返回 manifest dict（见模块 docstring）。

    manifest 字段：
      project        项目绝对路径（不参与摘要）
      files          [{"path": 相对路径, "sha256": ...}]，按路径排序
      assembly_order main.tex 中全部字面量 \input 目标的实际顺序（不排序）；
                     无 main.tex 时退化为磁盘上 sec*.tex 的排序清单
      missing        被引用但不存在的相对路径（排序）
      unresolved     [{"source","target","kind"}]，动态/越界路径（排序）
    """
    project = os.path.abspath(project)
    files = {}
    missing = set()
    unresolved = []
    assembly_order = []
    visited = set()

    def add_existing(rel):
        if rel not in files:
            files[rel] = sha256_file(os.path.join(project, rel))

    def parse_tex(rel):
        if rel in visited:
            return
        visited.add(rel)
        path = os.path.join(project, rel)
        if not os.path.exists(path):
            missing.add(rel)
            return
        add_existing(rel)
        with open(path, encoding="utf-8", errors="replace") as f:
            text = _strip_comments(f.read())
        for m in INPUT_RE.finditer(text):
            target = m.group(1).strip()
            if not target:
                continue
            if not os.path.splitext(target)[1]:
                target += ".tex"
            trel, bad = _norm_rel(project, rel, target)
            if bad:
                unresolved.append({"source": rel, "target": m.group(1),
                                   "kind": "input"})
                continue
            if rel == "main.tex":
                assembly_order.append(trel)
            if trel.endswith(".tex"):
                parse_tex(trel)
            else:
                if os.path.exists(os.path.join(project, trel)):
                    add_existing(trel)
                else:
                    missing.add(trel)
        for m in GRAPHICS_RE.finditer(text):
            raw = m.group(1).strip()
            if not raw:
                continue
            grel, bad = _norm_rel(project, rel, raw)
            if bad:
                unresolved.append({"source": rel, "target": raw,
                                   "kind": "graphics"})
                continue
            if os.path.splitext(raw)[1]:
                if os.path.exists(os.path.join(project, grel)):
                    add_existing(grel)
                else:
                    missing.add(grel)
                continue
            found = False
            for ext in GRAPHICS_EXTS:
                cand = grel + ext
                if os.path.exists(os.path.join(project, cand)):
                    add_existing(cand)
                    found = True
                    break
            if not found:
                missing.add(grel)

    for name in ENTRY_FILES:
        rel = name.replace(os.sep, "/")
        if name.endswith(".tex"):
            parse_tex(rel)
        elif os.path.exists(os.path.join(project, rel)):
            add_existing(rel)
        else:
            missing.add(rel)

    if not os.path.exists(os.path.join(project, "main.tex")):
        # 无 main.tex：退化为磁盘切片扫描（保持与旧行为兼容的输入范围）
        for f in sorted(os.listdir(project)) if os.path.isdir(project) else []:
            if re.fullmatch(r"sec.*\.tex", f):
                assembly_order.append(f)
                parse_tex(f)

    return {
        "project": project,
        "files": [{"path": p, "sha256": files[p]} for p in sorted(files)],
        "assembly_order": assembly_order,
        "missing": sorted(missing),
        "unresolved": sorted(unresolved,
                             key=lambda u: (u["source"], u["kind"],
                                            u["target"])),
    }


def content_digest(manifest):
    """受审内容总摘要：确定格式 JSON（排序键、无空白）的 SHA256。

    只覆盖 files / assembly_order / missing / unresolved；项目绝对路径
    与文件修改时间不参与，保证同内容同摘要。
    """
    payload = {k: manifest.get(k) for k in
               ("files", "assembly_order", "missing", "unresolved")}
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def digest_paths(paths, overrides=None):
    r"""对若干文件/目录的内容求确定性摘要（纯函数，不看 mtime）。

    paths 中文件以其路径尾部为键，目录递归展开为 "<dirname>/<相对路径>"
    键；键排序后连同内容 SHA256 做确定格式 JSON 序列化再求总摘要。
    不存在的路径记 sha256=None（反映在摘要中，不静默遗漏）。

    D3：键冲突修复——旧实现以 basename 为键，同名输入静默互相覆盖
    （被覆盖者永远不参与摘要与 stale 判定）。现按键冲突逐级上溯父目录名
    直至唯一；无冲突时键与旧版完全一致（行为兼容）。
    返回 (hexdigest, entries)，entries 为 [{"path", "sha256"}] 排序清单。

    overrides: {路径: bytes}——以给定字节**代替该路径的文件内容**参与摘要。
    用于把「运行时调参」从受审输入中剥离（pdstate 对 config.yaml 的归一化：
    改派发并发/模型路由/返修预算不得作废已冻结的候选）。语义约束：
    路径仍须存在（不存在一律记 None，不静默放行）；只换内容口径，不增删
    条目。键按 normpath(abspath) 归一，调用方不必关心相对/绝对写法；
    overrides 为空时行为与旧版完全一致。
    """
    norm_overrides = {}
    for key, data in (overrides or {}).items():
        if data is None:
            continue
        norm_overrides[os.path.normpath(os.path.abspath(key))] = data

    def _digest_one(p):
        norm = os.path.normpath(os.path.abspath(p))
        if norm in norm_overrides:
            return sha256_bytes(norm_overrides[norm])
        return sha256_file(p)

    # 第一遍：收集 (完整路径, sha256, 首选键)
    collected = []
    for p in paths:
        if os.path.isfile(p):
            collected.append((os.path.normpath(p), _digest_one(p), None))
        elif os.path.isdir(p):
            base = os.path.basename(os.path.normpath(p))
            for root, _dirs, names in os.walk(p):
                for n in names:
                    ap = os.path.join(root, n)
                    rel = os.path.relpath(ap, p).replace(os.sep, "/")
                    # 目录展开键天然含 dirname 前缀，冲突概率低，保留旧口径
                    collected.append((os.path.normpath(ap), _digest_one(ap),
                                      "%s/%s" % (base, rel)))
        else:
            collected.append((os.path.normpath(p), None, None))

    # 第二遍：分配唯一键（首选键冲突时逐级上溯路径尾部）
    entries = {}
    used = {}
    for full, sha, preferred in collected:
        if preferred is not None and preferred not in used:
            key = preferred
        else:
            parts = full.replace("\\", "/").split("/")
            key = parts[-1]
            depth = 2
            while key in used and used[key] != full and depth <= len(parts):
                key = "/".join(parts[-depth:])
                depth += 1
            if key in used and used[key] != full:
                key = full  # 兜底：完整路径必唯一
        used[key] = full
        entries[key] = sha
    ordered = [{"path": k, "sha256": entries[k]} for k in sorted(entries)]
    blob = json.dumps(ordered, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest(), ordered


def write_report(path, report):
    """把结构化报告写入 PATH（统一交付证据格式）；path 为空时不写。"""
    if not path:
        return
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)


# ======================= HTML 可见文本与卡片解析 =======================
class _VisibleTextParser(HTMLParser):
    """可见文本抽取：完整标签栈判定隐藏容器（嵌套安全）。

    ``skip_classes``：A23 防泄露扫描用的「可见但设计上含答案」区域类名
    （``qc-options`` 选择题选项组、``qc-reveal`` 延迟发放揭示区）。
    这些区域对学生**本就可见**，把它们的文本算进"泄露"会把设计当成缺陷；
    跳过它们不影响真泄露检测——答案若出现在题干正文里，仍然会被扫到。

    ``include_hidden``：True 时不再跳过 ``hidden``/``display:none`` 容器
    （A24 内容身份用，见 html_card_pages）。
    """

    SKIP = {"script", "style", "template", "noscript"}
    VOID = {"br", "img", "hr", "input", "meta", "link", "area", "base",
            "col", "embed", "source", "track", "wbr"}

    def __init__(self, skip_classes=(), include_hidden=False):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip_depth = 0
        self.skip_classes = tuple(skip_classes or ())
        self.region_depth = 0
        self.include_hidden = bool(include_hidden)
        self.stack = []            # [[tag, hidden_flag], ...] 开标签栈
        self.cards = []            # [(card_id, text_parts)]
        self.cur_card = None

    def _hidden(self, tag, attrs):
        d = dict(attrs)
        if "hidden" in d:
            return True
        style = (d.get("style") or "").replace(" ", "").lower()
        return "display:none" in style

    def _skipped_region(self, attrs):
        cls = (dict(attrs).get("class") or "").split()
        return any(c in self.skip_classes for c in cls)

    def _in_hidden(self):
        if self.include_hidden:
            return False
        return any(h for _t, h in self.stack)

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip_depth += 1
            return
        hidden = self._hidden(tag, attrs)
        if tag not in self.VOID:
            self.stack.append([tag, hidden])
        if self._skipped_region(attrs):
            self.region_depth += 1
        d = dict(attrs)
        if tag == "section" and "qc-card" in (d.get("class") or ""):
            self.cur_card = d.get("id") or ""
            self.cards.append((self.cur_card, []))

    def handle_startendtag(self, handle):
        pass  # 自闭合标签无文本、不入栈

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            if self.skip_depth:
                self.skip_depth -= 1
            return
        if tag in self.VOID:
            return
        for k in range(len(self.stack) - 1, -1, -1):
            if self.stack[k][0] == tag:
                del self.stack[k:]
                break
        if tag == "section" and self.cur_card is not None:
            self.cur_card = None

    def handle_data(self, data):
        if self.skip_depth or self.region_depth or self._in_hidden():
            return
        self.parts.append(data)
        if self.cur_card is not None:
            self.cards[-1][1].append(data)


def html_visible_text(path):
    """HTML 文件的可见文本（规范化空白）；文件不可读返回 None。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            html = f.read()
    except OSError:
        return None
    p = _VisibleTextParser()
    p.feed(html)
    p.close()
    return "\n".join("".join(p.parts).split())


def html_card_pages(path, skip_classes=(), include_hidden=False):
    """按卡片页返回 [(card_id, text), ...]（可见文本，隐藏揭示区除外）。

    ``skip_classes``：额外跳过的区域类名（见 _VisibleTextParser）。
    ``include_hidden``：True 时把 ``hidden``/``display:none`` 容器内的文字
    也收进结果（A24 的内容身份用——"延迟可见"仍是交付内容，不得因隐藏
    而逃过验收绑定）；默认 False 保持"学生当下可见"语义。
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            html = f.read()
    except OSError:
        return None
    p = _VisibleTextParser(skip_classes=skip_classes,
                           include_hidden=include_hidden)
    p.feed(html)
    p.close()
    return [(cid, "\n".join("".join(parts).split()))
            for cid, parts in p.cards]


#: A23：防泄露扫描要跳过的「可见但设计上含答案」区域。
#: qc-options = 选择题化填空的选项组（正确答案按 design 就是其中一个按钮）；
#: qc-reveal  = 延迟发放的参考解答/教学要点揭示区（学生版带 hidden）。
ANSWER_REGION_CLASSES = ("qc-options", "qc-reveal")


#: A24：验收记录里「学生版 HTML 内容身份」的字段名。
HTML_CONTENT_FIELD = "student_html_content_digest"

#: 2026-11-21：验收记录里「学生版 PDF 内容身份」的字段名（与 HTML 侧同构）。
#: 字节摘要（student_pdf_sha256）只作审计证据；验收时效以内容身份为准，
#: 因为 PDF 字节里混着编译期因子（\today、/CreationDate、trailer /ID），
#: 换一天重编译就会让「源没动过」的验收被判过期。
PDF_CONTENT_FIELD = "student_pdf_content_digest"


def html_student_content_digest(path):
    """学生版 HTML 的**内容**摘要：卡片 ID 序列 + 每张卡的可见文本（A24）。

    A24：验收记录过去绑定 student.html 的原始字节 sha256，而
    render_html.py:356 每次构建都会把 time.strftime 的 ``GENERATED_AT``
    写进页面——于是字节哈希**每次重新构建都变**，内容一字未改时整份教学
    验收也被判过期，逼操作者删 .pd/acceptance/* + claims + 回滚 checkpoint
    重跑 T4。但教学验收审的是**内容**，不是渲染字节：构建时间戳、KaTeX
    本地/CDN、CSS、资产路径都不改变学生看到什么。

    这里给出一个对渲染层不敏感、对内容敏感的身份：卡片 ID 序列 + 每张
    卡的**全部**文本（空白归一化，不跳过任何区域——选项、隐藏揭示区的
    文字同样是学生可见内容的一部分；隐藏只是"延迟可见"，写进隐藏区的
    答案若能被改动而验收不失效，就等于给后门留缝）。

    返回 sha256 十六进制串；文件不存在或解析不出卡片页时返回 ``None``
    （= "算不出内容身份"，调用方按 fail-close 处理，不得当作通过）。
    """
    pages = html_card_pages(path, include_hidden=True)
    if not pages:
        return None
    blob = json.dumps(
        [[cid, re.sub(r"\s+", "", text)] for cid, text in pages],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()



# ======================= F07：材料/验收/疑似项证据 =======================
# 注释标记解析：同时兼容独立行 `% card: CARD-10` 与旧版合并行
# `% qid: sec4-entry | 题型: ... | card: CARD-10`；新写作只输出独立行。
_QID_PART = re.compile(r"\bqid:\s*([^\s%|]+)")
_CARD_PART = re.compile(r"\bcard:\s*([A-Za-z]+-\d+)")
_CARD_HEADER = re.compile(
    r"\*\*卡片 ID\*\*:\s*`([A-Za-z]+-\d+)`\s*\|\s*"
    r"\*\*对应需求\*\*:\s*`([A-Za-z]+-\d+)`\s*\|\s*"
    r"\*\*状态\*\*:\s*`([A-Za-z-]+)`")
_ANCHOR = re.compile(r"([\w./\\-]+\.tex)`?\s*(L[\d-]+)")


def scan_tex_markers(text):
    """逐行扫描 TeX 注释标记（qid / card），兼容独立行与旧版合并行。

    返回 [{"line", "qid", "card"}]（qid/card 可为 None），按行号有序。
    供 deliver/make_review_pack 与后续检查脚本复用，不要另写解析器。
    """
    events = []
    for lineno, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s.startswith("%"):
            continue
        mq = _QID_PART.search(s)
        mc = _CARD_PART.search(s)
        if mq or mc:
            events.append({"line": lineno,
                           "qid": mq.group(1) if mq else None,
                           "card": mc.group(1) if mc else None})
    return events


def card_usages(project, sec_files):
    """切片中的卡片引用 → {card_id: {"files": [...], "qids": [...]}}。

    卡片归属于其前面最近的 qid 注释（合并行则取同行的 qid）。
    """
    usage = {}
    for name in sec_files:
        path = os.path.join(project, name)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            events = scan_tex_markers(f.read())
        cur_qid = None
        for ev in events:
            if ev["qid"]:
                cur_qid = ev["qid"]
            if ev["card"]:
                u = usage.setdefault(ev["card"], {"files": [], "qids": []})
                if name not in u["files"]:
                    u["files"].append(name)
                qid = ev["qid"] or cur_qid
                if qid and qid not in u["qids"]:
                    u["qids"].append(qid)
    return usage


def _parse_pack_cards(text):
    """解析材料包中的卡片块，返回 [{card_id, requirement_id, status,
    source_type, verification_text}]（status 为精确字符串，不子串匹配）。"""
    cards = []
    heads = list(_CARD_HEADER.finditer(text))
    for i, m in enumerate(heads):
        block = text[m.end():heads[i + 1].start() if i + 1 < len(heads)
                       else len(text)]
        mtype = re.search(r"\*\*材料类型\*\*:\s*`?([A-Z-]+)`?", block)
        mver = re.search(r"\*\*核验结论\*\*:\s*(.+)", block)
        cards.append({
            "card_id": m.group(1),
            "requirement_id": m.group(2),
            "status": m.group(3),
            "source_type": mtype.group(1) if mtype else "",
            "verification_text": mver.group(1).strip() if mver else "",
        })
    return cards


def build_materials_index(project, sec_files=None):
    """由 material-pack-*.md 的已有证据整理 .pd/materials.json 机器索引
    （不替代原来源摘录）。返回 index dict；供独立小入口或 F08 迁移调用。"""
    project = os.path.abspath(project)
    if sec_files is None:
        manifest = collect_inputs(project)
        sec_files = [f for f in manifest["assembly_order"]
                     if re.match(r"sec", os.path.basename(f))]
    usage = card_usages(project, sec_files)
    cards = []
    packs = sorted(f for f in os.listdir(project)
                   if re.fullmatch(r"material-pack-.*\.md", f))
    for pk in packs:
        with open(os.path.join(project, pk), encoding="utf-8",
                  errors="replace") as f:
            for c in _parse_pack_cards(f.read()):
                anchor = _ANCHOR.search(c["verification_text"])
                if c["source_type"] == "SELF-CONTAINED":
                    locator = "SELF-CONTAINED: 数据与复算过程见核验结论"
                else:
                    locator = ("%s %s" % (anchor.group(1), anchor.group(2))
                               if anchor else "")
                cards.append({
                    "card_id": c["card_id"],
                    "requirement_id": c["requirement_id"],
                    "status": c["status"],
                    "source_type": c["source_type"],
                    "source_locator": locator,
                    "verification_locator": "%s#%s" % (pk, c["card_id"]),
                    "used_by_qids": usage.get(c["card_id"], {}).get(
                        "qids", []),
                })
    cards.sort(key=lambda c: c["card_id"])
    return {"schema_version": SCHEMA_VERSION,
            "tool": "evidence.py build_materials_index",
            "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "cards": cards}


def validate_material_chain(project, index, sec_files):
    """材料链五核对（机械一致性；来源与计算的真实性归审读，不在此证明）。

    返回问题列表（空 = 通过）：
      1. 正文引用的卡片在索引中存在且 status 精确等于 approved；
      2. 卡片的 requirement_id 在 research-brief.md 中存在；
      3. 材料包中有该卡片的 approved 批准记录（精确状态匹配）；
      4. 原文/复算证据定位（source_locator/verification_locator）非空；
      5. 引用卡片的实际 qid 在 coverage-map.md 中存在。
    """
    problems = []
    usage = card_usages(project, sec_files)
    cards = {c.get("card_id"): c for c in (index or {}).get("cards", [])}
    if usage and not cards:
        problems.append("正文引用卡片 %s，但 materials.json 无卡片记录"
                        % ", ".join(sorted(usage)))
        return problems

    def _read(name):
        path = os.path.join(project, name)
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()

    brief = _read("research-brief.md")
    coverage = _read("coverage-map.md")
    packs = {}
    for f in os.listdir(project):
        if re.fullmatch(r"material-pack-.*\.md", f):
            packs[f] = _read(f)

    for cid, u in sorted(usage.items()):
        where = "/".join(u["files"])
        c = cards.get(cid)
        if c is None:
            problems.append("切片 %s 引用卡片 %s，但 materials.json 无索引"
                            % (where, cid))
            continue
        # 1. 状态精确相等：unapproved 不得误匹配
        if c.get("status") != "approved":
            problems.append("卡片 %s 状态为 %r，只有 approved 可进入正文"
                            % (cid, c.get("status")))
        # 2. requirement 在 research-brief 中存在
        req = c.get("requirement_id") or ""
        if brief is None:
            problems.append("缺少 research-brief.md，无法核对卡片 %s 的需求 %s"
                            % (cid, req))
        elif not re.search(r"\b%s\b" % re.escape(req), brief):
            problems.append("卡片 %s 对应需求 %s 不在 research-brief.md 中"
                            % (cid, req))
        # 3. 材料包有批准记录（精确状态）
        approved_in_pack = any(
            pc["card_id"] == cid and pc["status"] == "approved"
            for text in packs.values() for pc in _parse_pack_cards(text))
        if not approved_in_pack:
            problems.append("卡片 %s 在任何 material-pack-*.md 中都无 "
                            "approved 批准记录" % cid)
        # 4. 原文/复算证据定位存在
        if not c.get("source_locator"):
            problems.append("卡片 %s 缺少原文锚点/复算证据定位 "
                            "（source_locator 为空）" % cid)
        if not c.get("verification_locator"):
            problems.append("卡片 %s 缺少核验记录定位 "
                            "（verification_locator 为空）" % cid)
        # 5. 实际 qid 在 coverage 中存在
        for qid in u["qids"]:
            if coverage is None:
                problems.append("缺少 coverage-map.md，无法登记卡片 %s 的 "
                                "实际 qid %s" % (cid, qid))
            elif qid not in coverage:
                problems.append("卡片 %s 引用于 qid %s，但 coverage-map.md "
                                "中不存在该 qid" % (cid, qid))
    return problems


_ACCEPTANCE_REQUIRED = ("schema_version", "scope", "reviewed_qids",
                        "content_digest", "student_pdf_sha256",
                        "conclusion", "reviewer_role", "stage1_record",
                        "stage2_record", "issues")
_ISSUE_REQUIRED = ("id", "qid", "part", "code", "evidence", "status",
                   "resolution", "verified_digest")

# ---------------------------------------------------------------------------
# 修复卡 14：合并终审投影（v2）验收证据
# ---------------------------------------------------------------------------
# 判别式刻意用 review_kind 而**不是** schema_version：旧 v1 记录的
# schema_version 本来就是 SCHEMA_VERSION(=2)，拿版本号当判别式会把历史记录
# 误判成新格式、进而放松旧校验。因此：
#   - 记录里出现 review_kind  → 走 v2 分支（合并终审确定性投影）；
#   - 否则                    → 走下面原封不动的 v1 分支（历史档仍须满足它
#                                自己的全部字段，绝不被新格式放松）。
_ACCEPTANCE_V2_REQUIRED = ("schema_version", "review_kind", "scope",
                           "reviewed_qids", "content_digest", "output_format",
                           "conclusion", "reviewer_role", "issues",
                           "source_comparison", "content_review_refs",
                           "delivery_check_ref", "derived_from")
#: 已知审读种类（未知种类显式拒绝，避免未来种类被旧校验默默放过）
_ACCEPTANCE_REVIEW_KINDS = ("combined_source_fidelity",)
#: 各输出格式必备交付产物（html-only 不含 PDF：不得用零 hash 伪造 PDF 证明）
_ACCEPTANCE_FORMAT_ARTIFACTS = {
    "html": ("student.html",),
    "pdf": ("student.pdf",),
    "both": ("student.pdf", "student.html"),
}
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_ZERO_DIGEST = "0" * 64


def _is_real_digest(value):
    """真实指纹：64 位小写十六进制且不是全零占位。"""
    return (isinstance(value, str) and bool(_DIGEST_RE.match(value))
            and value != _ZERO_DIGEST)


def _issue_lifecycle_problems(issues, scope, required=None):
    """issue 追溯字段 + 生命周期（v1/v2 同一口径）。"""
    problems = []
    keys = required or _ISSUE_REQUIRED
    for it in issues or []:
        if not isinstance(it, dict):
            problems.append("验收记录 %s 的 issue 必须是对象: %r" % (scope, it))
            continue
        missing = [k for k in keys if k not in it]
        if missing:
            problems.append("验收记录 %s 的 issue 缺少字段 %s: %r"
                            % (scope, ",".join(missing), it.get("id")))
            continue
        status = it.get("status")
        if status == "open":
            continue
        if status == "fixed":
            if not it.get("resolution") or not it.get("verified_digest"):
                problems.append("issue %s 标记 fixed 但缺少改后位置或复验摘要"
                                % it.get("id"))
        elif status == "withdrawn":
            res = str(it.get("resolution") or "").strip()
            if not res or res in ("综合考虑", "已处理"):
                problems.append("issue %s 标记 withdrawn 但未说明误报依据"
                                % it.get("id"))
        else:
            problems.append("issue %s 状态非法: %r（允许 open/fixed/withdrawn）"
                            % (it.get("id"), status))
    return problems


def _pdf_byte_drift_verdict(scope, recorded_content, current_content,
                            warnings=None):
    """PDF 字节摘要与当前构建不一致时的判定（v1 / v2 共用同一口径）。

    2026-11-21 设计级隐患：PDF 字节里混着编译期因子（切片作者行的 ``\\today``
    渲染出的日期、xdvipdfmx 的 ``/CreationDate``、trailer ``/ID``）。同一份源
    换一天重编译，字节必变、学生看到的字一个没变，却把整份教学验收判成过期，
    逼着整链重跑 T4（真实事故：交付后只改 sec4 一个字）。

    判据 = 审读当时登记的 PDF **内容身份**（学生可见文本抽取摘要）：
      - 与当前内容身份一致 → 只记 warning，验收维持有效，返回 None；
      - 内容身份不一致，或根本没登记（无法区分编译漂移与内容漂移）→ 硬失败，
        返回 problem 文案（fail-close：不许因为「没记」就默认放行）。
    """
    if current_content and recorded_content and recorded_content == current_content:
        if warnings is not None:
            warnings.append(
                "验收记录 %s 绑定的 student.pdf 字节哈希已变，但学生可见内容一致"
                "（编译期时间戳/\\today 之类），验收维持有效" % scope)
        return None
    return ("验收记录 %s 绑定的 student.pdf 哈希与当前构建不一致（内容身份 %s）"
            % (scope, "也未登记" if not recorded_content else "已改变"))


def _validate_acceptance_v2(rec, current_digest=None, student_pdf_sha=None,
                            student_html_sha=None,
                            student_html_content_sha=None, warnings=None,
                            student_pdf_content_sha=None):
    """校验合并终审投影的验收证据（v2）。

    与 v1 的差别只有「证据从哪来」：v1 是审读员直接写的盲审记录，v2 是宿主从
    合并终审主产物确定性投影出来的记录，因此**不要求** stage1_record /
    stage2_record（不得伪造旧盲审体验），但要求更强的可核性：

      - 显式声明 review_kind（未知种类拒绝）；
      - content_review_refs（审读员当时看到的产物指纹）与 delivery_check_ref
        （本轮磁盘实测指纹）**必须分离**：前者是历史，后者是本轮机械验收；
      - 两份引用都必须携带真实 64 位摘要（零 hash / 占位摘要按伪造证据失败）；
      - derived_from 必须能对回父主产物与派发身份；
      - html-only 显式不含 PDF 证明：不得出现 student.pdf 指纹。；
       - ``student_html_content_sha``（A24）：同 v1 口径——字节哈希不一致时，以学生版 HTML 的**内容**身份（student_html_content_digest）判定验收是否仍然覆盖当剈产物；渲染层变动只记账，内容变动才失效。
    """
    problems = []
    scope = (rec or {}).get("scope", "?")
    for k in _ACCEPTANCE_V2_REQUIRED:
        if k not in rec:
            problems.append("验收记录 %s.json 缺少字段 %s（v2 合并终审投影）"
                            % (scope, k))
    if problems:
        return problems

    kind = str(rec.get("review_kind") or "")
    if kind not in _ACCEPTANCE_REVIEW_KINDS:
        problems.append("验收记录 %s 的 review_kind=%r 不受支持（已知 %s）"
                        % (scope, kind, "/".join(_ACCEPTANCE_REVIEW_KINDS)))
    fmt = str(rec.get("output_format") or "")
    if fmt not in _ACCEPTANCE_FORMAT_ARTIFACTS:
        problems.append("验收记录 %s 的 output_format=%r 非法（允许 %s）"
                        % (scope, rec.get("output_format"),
                           "/".join(_ACCEPTANCE_FORMAT_ARTIFACTS)))
    if rec.get("conclusion") not in ("PASS", "REVISE", "NEEDS_EVIDENCE"):
        problems.append("验收记录 %s 结论非法: %r" % (scope, rec.get("conclusion")))
    if not isinstance(rec.get("reviewed_qids"), list):
        problems.append("验收记录 %s 的 reviewed_qids 必须是数组" % scope)
    if not str(rec.get("reviewer_role") or "").strip():
        problems.append("验收记录 %s 缺少 reviewer_role（审读身份必须角色化）"
                        % scope)
    text = rec.get("source_comparison")
    if not isinstance(text, str) or len(text.strip()) < 8:
        problems.append("验收记录 %s 缺少 source_comparison（忠实性审读证据不得为空）"
                        % scope)
    problems.extend(_issue_lifecycle_problems(rec.get("issues"), scope))

    # ---- derived_from：投影必须能对回父主产物与派发身份 ----
    derived = rec.get("derived_from")
    if not isinstance(derived, dict):
        problems.append("验收记录 %s 的 derived_from 必须是对象（投影必须可溯源）"
                        % scope)
        derived = {}
    else:
        version = derived.get("projection_schema_version")
        if not (isinstance(version, int) and not isinstance(version, bool)):
            problems.append("验收记录 %s 的 derived_from.projection_schema_version"
                            " 缺失或非法：%r（不兼容旧档必须显式拒绝）"
                            % (scope, version))
        if str(derived.get("scope") or "") != str(scope):
            problems.append("验收记录 %s 的 derived_from.scope=%r 与记录 scope 不一致"
                            % (scope, derived.get("scope")))
        for key in ("review_artifact", "dispatch_id"):
            if not str(derived.get(key) or "").strip():
                problems.append("验收记录 %s 的 derived_from 缺少 %s"
                                % (scope, key))
        if not _is_real_digest(derived.get("review_artifact_sha256")):
            problems.append("验收记录 %s 的 derived_from.review_artifact_sha256 不是"
                            "真实摘要（不得用零 hash 冒充父产物）" % scope)

    # ---- content_review_refs vs delivery_check_ref：双重证据必须分离 ----
    content = rec.get("content_review_refs")
    if not isinstance(content, dict) or not content:
        problems.append("验收记录 %s 缺少 content_review_refs（内容审读引用不可缺）"
                        % scope)
        content = {}
    if not _is_real_digest(content.get("review_artifact_sha256")):
        problems.append("验收记录 %s 的 content_review_refs.review_artifact_sha256 "
                        "不是真实摘要" % scope)
    content_digests = content.get("artifact_digests")
    if not isinstance(content_digests, dict) or not content_digests:
        problems.append("验收记录 %s 的 content_review_refs.artifact_digests 必须是"
                        "非空对象（审读员当时看到的交付产物指纹）" % scope)
        content_digests = {}
    if derived and str(content.get("review_artifact_sha256") or "") != str(
            derived.get("review_artifact_sha256") or ""):
        problems.append("验收记录 %s 的 content_review_refs 与 derived_from 指向的"
                        "父产物摘要不一致" % scope)
    if derived and str(content.get("dispatch_id") or "") != str(
            derived.get("dispatch_id") or ""):
        problems.append("验收记录 %s 的 content_review_refs 与 derived_from 的派发"
                        "身份不一致" % scope)

    delivery = rec.get("delivery_check_ref")
    if not isinstance(delivery, dict) or not delivery:
        problems.append("验收记录 %s 缺少 delivery_check_ref（本轮机械验收引用不可缺）"
                        % scope)
        delivery = {}
    delivery_digests = delivery.get("artifact_digests")
    if not isinstance(delivery_digests, dict) or not delivery_digests:
        problems.append("验收记录 %s 的 delivery_check_ref.artifact_digests 必须是"
                        "非空对象（本轮磁盘实测产物指纹）" % scope)
        delivery_digests = {}
    # C7 的「分离」是**溯源分离**，不是「指纹数值必须不同」：同一轮里审读员
    # 看到的正是本轮产物，两份指纹本就应当相等；若强行要求不等，只会把人逼去
    # 伪造第二套指纹（或把正常同轮审读判死）。真正的分离要求是：内容审读引用
    # 必须能追到父主产物 + 派发身份 + 当时的切片指纹（历史），交付核验引用
    # 必须显式标明「本轮磁盘实测」来源（当下）。二者混淆/缺失即失败。
    for key in ("review_artifact", "dispatch_id", "section_digest"):
        if not str(content.get(key) or "").strip():
            problems.append("验收记录 %s 的 content_review_refs 缺少 %s（内容审读"
                            "引用必须可溯源到父产物/派发/切片）" % (scope, key))
    if not str(delivery.get("source") or "").strip():
        problems.append("验收记录 %s 的 delivery_check_ref 缺少 source（交付核验"
                        "必须标明是本轮机械实测，不得与历史审读混淆）" % scope)
    if rec.get("content_review_reused") is True and content_digests and \
            delivery_digests and content_digests == delivery_digests:
        problems.append("验收记录 %s 声明 content_review_reused=true，但内容审读"
                        "指纹与本轮交付实测完全相同（复用标记与证据自相矛盾）"
                        % scope)

    for label, digests in (("content_review_refs", content_digests),
                           ("delivery_check_ref", delivery_digests)):
        for rel, value in sorted(digests.items()):
            if not _is_real_digest(value):
                problems.append("验收记录 %s 的 %s[%s]=%r 不是真实摘要（零 hash/"
                                "占位摘要按伪造证据失败）" % (scope, label, rel, value))

    wanted = _ACCEPTANCE_FORMAT_ARTIFACTS.get(fmt, ())
    for rel in wanted:
        if not _is_real_digest(delivery_digests.get(rel)):
            problems.append("验收记录 %s 的 delivery_check_ref 缺少 %s 的实测指纹"
                            "（%s 格式必须绑定该交付产物）" % (scope, rel, fmt))
    if fmt == "html":
        if rec.get("student_pdf_sha256"):
            problems.append("验收记录 %s 为 html-only，却带 student_pdf_sha256"
                            "（不得伪造 PDF 交付证明）" % scope)
        if "student.pdf" in delivery_digests or "student.pdf" in content_digests:
            problems.append("验收记录 %s 为 html-only，却声明 student.pdf 指纹"
                            "（PDF 按格式显式不适用）" % scope)

    if rec.get("conclusion") == "PASS":
        open_ids = [str(it.get("id")) for it in (rec.get("issues") or [])
                    if isinstance(it, dict) and it.get("status") == "open"]
        if open_ids:
            problems.append("验收记录 %s 结论为 PASS，但存在未处理的 open issue: %s"
                            % (scope, ", ".join(open_ids)))
        if current_digest is not None and rec.get("content_digest") != current_digest:
            problems.append("验收记录 %s 绑定的内容摘要与当前摘要不一致"
                            "（旧 PASS 不能冒充当前结果）" % scope)
        if student_pdf_sha is not None:
            bound = delivery_digests.get("student.pdf") or rec.get("student_pdf_sha256")
            if bound and bound != student_pdf_sha:
                recorded = (content_digests.get(PDF_CONTENT_FIELD)
                            or rec.get(PDF_CONTENT_FIELD))
                verdict = _pdf_byte_drift_verdict(
                    scope, recorded, student_pdf_content_sha, warnings)
                if verdict:
                    problems.append(verdict)
        if student_html_sha is not None:
            bound = (delivery_digests.get("student.html")
                     or rec.get("student_html_sha256"))
            if bound and bound != student_html_sha:
                # A24：同 v1 口径——字节不同不等于内容不同，渲染层变动
                # （GENERATED_AT / KaTeX 本地或 CDN / CSS / 资产路径）不该让
                # 整份教学验收过期；内容身份一致 → 记账放行，否则硬失败。
                # 注意取**审读当时**的内容身份（content_review_refs），不能用
                # delivery_check_ref——那是本轮磁盘实测，与当前值比恒等，
                # 等于把这道校验关掉。
                recorded = (content_digests.get(HTML_CONTENT_FIELD)
                            or rec.get(HTML_CONTENT_FIELD))
                if student_html_content_sha and recorded \
                        and recorded == student_html_content_sha:
                    if warnings is not None:
                        warnings.append(
                            "验收记录 %s 绑定的 student.html 字节哈希已变，但"
                            "学生可见内容一致（渲染层变动），验收维持有效"
                            % scope)
                else:
                    problems.append(
                        "验收记录 %s 绑定的 student.html 哈希与当前构建不一致"
                        "（内容身份 %s）"
                        % (scope,
                           "也未登记" if not recorded else "已改变"))
    return problems


def _is_reused_acceptance(rec):
    """该验收记录是否为 scope 级复用记录（t4_review_batch_nodes 盖入
    reuse_binding.reused=True，并附 delivery_check_ref 本轮磁盘实测指纹）。

    复用记录的时效由 plan 时的四重对账（scope_content_digest /
    chapter_digest / review_rule_version / macro_semantic_digest）保证，
    不是由全局 workspace 摘要保证——把全局摘要套到复用记录会把
    「他节变更后本节合法复用」误判成过期（v2 路径同此口径）。
    """
    binding = (rec or {}).get("reuse_binding") if isinstance(rec, dict) else None
    return isinstance(binding, dict) and binding.get("reused") is True


def _delivery_digests(rec, review=False):
    """从 acceptance 记录提取产物指纹字典（若无则空）。

    ``review=False``（默认）：取 ``delivery_check_ref.artifact_digests``，
    复用重测指纹代表「本轮磁盘实测」，优先于停留在外部审读时刻的
    顶层 student_pdf_sha256/student_html_sha256（与 _validate_acceptance_v2
    的回退口径一致）。

    ``review=True``（A24）：取 ``content_review_refs.artifact_digests``，即
    **审读员当时**看到的产物指纹。判「字节是否变」用前者；取「审读当时的
    内容身份」必须用后者——拿前者与当前值比恒等，等于把 A24 那道校验关掉。

    值统一剥掉可选的 ``sha256:`` 前缀，与 sha256_file / 顶层字段的裸十六进制
    口径对齐。
    """
    if not isinstance(rec, dict):
        return {}
    key = "content_review_refs" if review else "delivery_check_ref"
    ref = rec.get(key)
    if isinstance(ref, dict) and isinstance(ref.get("artifact_digests"), dict):
        out = {}
        for rel, value in ref["artifact_digests"].items():
            if isinstance(value, str) and value.startswith("sha256:"):
                out[rel] = value[len("sha256:"):]
            else:
                out[rel] = value
        return out
    return {}


# ---------------------------------------------------------------------------
# WP-5：占位废件判定（瞬态失败通道）
#
# 事故实录：T4 验收子 Agent 曾把验收记录写成 5 字节 "{...}"、16 字节
# "   <content>\n   "、10 字节 "{...md...}" 的字面占位垃圾；派发台账照样
# status=ok，fan-in 解析失败后 node_t4_verify_acceptance 把它当一轮重新
# 派发，白烧 acceptance_rounds 熔断轮次。废件本质是子 Agent 瞬态失败
# （类似空输出 content_error），应走瞬态重试，不应烧验收轮次——判定入口
# 收敛在本节，供 delivery_nodes 调用。判废只看「形态」，不看结论对错：
# 格式坏但内容真实（≥阈值、有结构）的记录仍走原 PARSE_ERROR / 绑定校验
# 通道，绝不判废件。
# ---------------------------------------------------------------------------

#: 占位废件疑点阈值（字节）：验收 json / md 记录小于该值即为疑点，
#: 结合必备键缺失（json）或结构标记缺失（md）判废。
JUNK_SUSPECT_BYTES = 200

#: 事故实录中的字面占位形态（去空白后精确等于其一 → literal_placeholder）。
_JUNK_LITERALS = frozenset({
    "{...}", "{...md...}", "<content>", "</content>", "<placeholder>",
    "{placeholder}", "TODO", "FIXME", "占位", "待补充",
})

#: 占位 token 串（去空白后整串由这些 token 拼成 → 废件模板形态）。
_JUNK_TOKEN_RE = re.compile(
    r"^(?:\{\.{2,}\}|\{\.{2,}md\.{2,}\}|</?content>|<placeholder>"
    r"|\{placeholder\}|TODO|FIXME|占位|待补|待补充|%s|%d|\.{3,}|…)+$",
    re.IGNORECASE,
)

#: markdown 结构标记（标题/列表/表格行首）：tiny md 缺全部结构标记才判废。
_MD_STRUCTURE_RE = re.compile(
    r"^(?:#{1,6}[ \t]|[-*+][ \t]|\d+\.[ \t]|\|)", re.MULTILINE)

#: stage1/stage2_record 的占位值白名单（键齐全但过程记录为空/占位）。
_JUNK_VALUE_TRIVIAL = ("", ".", "..", "...", "…", "TODO", "FIXME",
                       "占位", "待补", "待补充", "N/A", "n/a", "-")


def looks_like_placeholder(text):
    """整文件级占位模板判定（json/md 通用布尔便捷入口）。

    纯空白 / 空文件 / 去空白后恰由已知占位 token 拼成 → True；
    其余一律 False（保守：宁可漏判废件，不可误伤真实记录）。
    """
    if text is None:
        return True
    if not isinstance(text, str):
        return False
    squeezed = re.sub(r"\s+", "", text)
    if not squeezed:
        return True
    return bool(_JUNK_TOKEN_RE.match(squeezed))


def _junk_form(raw):
    """raw 去空白后命中占位 token 串 → (code, squeezed)；否则 None。"""
    squeezed = re.sub(r"\s+", "", raw)
    if not squeezed:
        return ("whitespace_only", squeezed)
    if _JUNK_TOKEN_RE.match(squeezed):
        code = "literal_placeholder" if squeezed in _JUNK_LITERALS \
            else "template_placeholder"
        return (code, squeezed)
    return None


def _classify_junk_dict(rec):
    """已解析为 dict 的记录：tiny 缺必备键 / stage 过程记录占位值判废。"""
    if "review_kind" in rec:
        required = _ACCEPTANCE_V2_REQUIRED
    else:
        required = _ACCEPTANCE_REQUIRED
    missing = [k for k in required if k not in rec]
    blob = json.dumps(rec, ensure_ascii=False, sort_keys=True)
    size = len(blob.encode("utf-8"))
    if missing:
        if size < JUNK_SUSPECT_BYTES:
            return {
                "code": "tiny_missing_keys",
                "detail": "记录仅 %d 字节且缺必备键: %s"
                          % (size, ",".join(missing[:6])),
            }
        return None  # 键缺失是格式问题，交给 validate_acceptance_json
    # 键齐全但 v1 过程记录是占位值（stage1/stage2 只有省略号/TODO/占位；
    # v2 无此字段，不检查——fan-in 的 _EMPTY_STAGE_RECORD 是真实句子）
    if "review_kind" not in rec and "stage1_record" in rec:
        stages = [str(rec.get("stage1_record") or "").strip(),
                  str(rec.get("stage2_record") or "").strip()]
        if all(s in _JUNK_VALUE_TRIVIAL for s in stages):
            return {
                "code": "placeholder_values",
                "detail": "stage1/stage2_record 为占位值: %r" % (stages,),
            }
    return None


def classify_junk_record(source, kind="json"):
    """占位废件判定（WP-5）：非废件返回 None，废件返回结构化原因。

    ``source``：验收记录文件原文（str），或已解析的记录 dict；
    ``kind``：``"json"``（.pd/acceptance/<scope>.json / chapter.json）
    或 ``"md"``（<scope>-source-vs-output.md）。

    返回 ``{"code": ..., "detail": ...}``，code 闭集：
      - ``whitespace_only``      纯空白 / 空文件（子 Agent 没写内容）；
      - ``literal_placeholder`` 去空白后恰为已知字面占位形态
                                 （"{...}"、"{...md...}"、"<content>" 等）；
      - ``template_placeholder`` 由占位 token 拼接的模板串；
      - ``not_object``          json 能解析但根节点不是对象；
      - ``tiny_unparsable``     < JUNK_SUSPECT_BYTES 字节且解析失败；
      - ``tiny_missing_keys``   < JUNK_SUSPECT_BYTES 字节且缺必备键；
      - ``tiny_no_structure``   < JUNK_SUSPECT_BYTES 字节且 md 无任何
                                 结构标记（标题/列表/表格）；
      - ``placeholder_values``  v1 键齐全但 stage1/stage2_record 为占位值。

    与"格式坏"的边界（刻意保守，只收瞬态占位形态）：
      - json 解析失败但 ≥ 阈值 → None（真实内容写坏格式，走原
        PARSE_ERROR 通道）；
      - dict 缺必备键但 ≥ 阈值 → None（交给 validate_acceptance_json）；
      - md 无结构但 ≥ 阈值 → None。
    """
    if kind not in ("json", "md"):
        raise ValueError("kind 必须是 json 或 md: %r" % (kind,))
    if isinstance(source, dict):
        return _classify_junk_dict(source)
    if source is None:
        return {"code": "whitespace_only", "detail": "记录为空（无内容）"}
    if not isinstance(source, str):
        return None
    size = len(source.encode("utf-8"))
    form = _junk_form(source)
    if form is not None:
        code, squeezed = form
        return {"code": code,
                "detail": "占位模板形态（%d 字节）: %r" % (size, squeezed[:40])}
    if kind == "md":
        if size < JUNK_SUSPECT_BYTES and not _MD_STRUCTURE_RE.search(source):
            return {"code": "tiny_no_structure",
                    "detail": "md 记录仅 %d 字节且无任何结构标记" % size}
        return None
    # kind == "json"
    try:
        parsed = json.loads(source)
    except ValueError:
        if size < JUNK_SUSPECT_BYTES:
            return {"code": "tiny_unparsable",
                    "detail": "json 记录仅 %d 字节且不可解析" % size}
        return None  # 真实内容写坏格式：走原 PARSE_ERROR 通道
    if not isinstance(parsed, dict):
        return {"code": "not_object",
                "detail": "json 根节点不是对象: %s" % type(parsed).__name__}
    return _classify_junk_dict(parsed)


def scan_acceptance_junk(self_dir, scopes, chapter_source=None):
    """扫描验收记录的占位废件（WP-5）。

    检查 ``.pd/acceptance/`` 下 ``<scope>.json`` 与
    ``<scope>-source-vs-output.md``（scopes 逐个），以及调用方传入的
    chapter.json 原文 ``chapter_source``（None = 文件缺失，跳过）。

    返回 ``(junk_map, clean_scopes)``：
      - ``junk_map``：{scope: [{"file": 相对路径, "kind": "json"|"md",
        "code": ..., "detail": ...}, ...]}；chapter.json 原文废件记在键
        ``"chapter"`` 下；
      - ``clean_scopes``：本轮记录真实存在且非废件的 scope 集合
        （供瞬态重试连败清零；记录缺失的 scope 不进任何一边）。

    语义边界：文件缺失不算废件（那是 missing_artifacts / NEEDS_EVIDENCE
    语义）；IO 失败按「无法判定」处理，不进 junk_map。
    """
    junk_map = {}
    clean = set()
    base = os.path.join(self_dir, ".pd", "acceptance")
    for sec in scopes or []:
        if not isinstance(sec, str) or not sec:
            continue
        rel_json = ".pd/acceptance/%s.json" % sec
        rel_md = ".pd/acceptance/%s-source-vs-output.md" % sec
        reasons = []
        raw_json = None
        try:
            with open(os.path.join(base, sec + ".json"),
                      "r", encoding="utf-8-sig") as f:
                raw_json = f.read()
            reason = classify_junk_record(raw_json, kind="json")
            if reason is not None:
                reasons.append(dict(reason, file=rel_json, kind="json"))
        except OSError:
            raw_json = None
        try:
            with open(os.path.join(base, sec + "-source-vs-output.md"),
                      "r", encoding="utf-8-sig") as f:
                raw_md = f.read()
            reason = classify_junk_record(raw_md, kind="md")
            if reason is not None:
                reasons.append(dict(reason, file=rel_md, kind="md"))
        except OSError:
            pass
        if reasons:
            junk_map[sec] = reasons
        elif raw_json is not None:
            # .json 真实存在且非废件（md 缺失不判废）：连败清零依据
            clean.add(sec)
    if chapter_source is not None:
        reason = classify_junk_record(chapter_source, kind="json")
        if reason is not None:
            junk_map.setdefault("chapter", [dict(
                reason, file=".pd/acceptance/chapter.json", kind="json")])
        else:
            clean.add("chapter")
    return junk_map, clean


def validate_acceptance_json(rec, current_digest=None, student_pdf_sha=None,
                             student_html_sha=None,
                             student_html_content_sha=None, warnings=None,
                             student_pdf_content_sha=None):
    """校验 .pd/acceptance/<scope>.json 的记录一致性（不代替实际审读）。

    返回问题列表（空 = 通过）。规则：
      - 必需字段齐全；conclusion ∈ PASS/REVISE/NEEDS_EVIDENCE；
      - conclusion=PASS 时不得有 status=open 的 issue，且绑定当前
        content_digest 与产物哈希（调用方提供时）；
      - status=fixed 的 issue 必须有改后位置（resolution）与复验摘要
        （verified_digest）；status=withdrawn 必须给出误报依据
        （resolution 非空且不得只填“综合考虑”）。
    ``student_html_content_sha``（A24）：学生版 HTML 的**内容**摘要
    （html_student_content_digest）。字节哈希不一致时，若记录带
    ``student_html_content_digest`` 且与它相等，说明只是渲染层变动
    （GENERATED_AT 时间戳 / KaTeX 本地或 CDN / CSS / 资产路径），学生可见
    内容没变——教学验收维持有效，只往 ``warnings`` 记一条账，不再让整份
    验收过期。内容身份不一致、或记录没带内容摘要（无法区分）时，仍然是
    硬失败：旧 PASS 不得因字节改了名就冒充新内容的结果。
    """
    # 卡14：v2 = 合并终审确定性投影（判别式 review_kind，不看 schema_version：
    # 旧 v1 记录的 schema_version 本来就是 2，拿版本号判别会放松历史档校验）。
    if isinstance(rec, dict) and "review_kind" in rec:
        return _validate_acceptance_v2(
            rec,
            current_digest=current_digest,
            student_pdf_sha=student_pdf_sha,
            student_html_sha=student_html_sha,
            student_html_content_sha=student_html_content_sha,
            warnings=warnings,
            student_pdf_content_sha=student_pdf_content_sha,
        )
    problems = []
    scope = (rec or {}).get("scope", "?")
    for k in _ACCEPTANCE_REQUIRED:
        if k not in rec:
            problems.append("验收记录 %s.json 缺少字段 %s" % (scope, k))
    if problems:
        return problems
    if rec["conclusion"] not in ("PASS", "REVISE", "NEEDS_EVIDENCE"):
        problems.append("验收记录 %s 结论非法: %r" % (scope, rec["conclusion"]))
    if not isinstance(rec["reviewed_qids"], list):
        problems.append("验收记录 %s 的 reviewed_qids 必须是数组" % scope)
    open_issues = []
    for it in rec["issues"]:
        for k in _ISSUE_REQUIRED:
            if k not in it:
                problems.append("验收记录 %s 的 issue 缺少字段 %s: %r"
                                % (scope, k, it.get("id")))
                break
        else:
            if it["status"] == "open":
                open_issues.append(it["id"])
            elif it["status"] == "fixed":
                if not it["resolution"] or not it["verified_digest"]:
                    problems.append("issue %s 标记 fixed 但缺少改后位置或复验摘要"
                                    % it["id"])
            elif it["status"] == "withdrawn":
                res = (it["resolution"] or "").strip()
                if not res or res in ("综合考虑", "已处理"):
                    problems.append("issue %s 标记 withdrawn 但未说明误报依据"
                                    % it["id"])
            else:
                problems.append("issue %s 状态非法: %r（允许 open/fixed/"
                                "withdrawn）" % (it["id"], it["status"]))
    if rec["conclusion"] == "PASS":
        if open_issues:
            problems.append("验收记录 %s 结论为 PASS，但存在未处理的 open "
                            "issue: %s" % (scope, ", ".join(open_issues)))
        if current_digest is not None \
                and rec["content_digest"] != current_digest \
                and not _is_reused_acceptance(rec):
            problems.append("验收记录 %s 绑定的内容摘要与当前摘要不一致"
                            "（旧 PASS 不能冒充当前结果）" % scope)
        delivery_digests = _delivery_digests(rec)
        if student_pdf_sha is not None:
            bound = delivery_digests.get("student.pdf") or rec.get("student_pdf_sha256")
            if bound and bound != student_pdf_sha:
                review_digests = _delivery_digests(rec, review=True)
                recorded = (review_digests.get(PDF_CONTENT_FIELD)
                            or rec.get(PDF_CONTENT_FIELD))
                verdict = _pdf_byte_drift_verdict(
                    scope, recorded, student_pdf_content_sha, warnings)
                if verdict:
                    problems.append(verdict)
        if student_html_sha is not None:
            bound = delivery_digests.get("student.html") or rec.get("student_html_sha256")
            if bound and bound != student_html_sha:
                # A24：字节不同不等于内容不同。渲染层变动（GENERATED_AT
                # 时间戳、KaTeX 本地/CDN、CSS、资产路径）不该让整份教学
                # 验收过期——验收审的是学生可见内容。有内容身份且一致 → 记账
                # 放行；否则保持硬失败。
                # 取审读当时的内容身份（content_review_refs / 顶层字段），
                # 不用 delivery_check_ref——那是本轮磁盘实测，恒等即失效。
                review_digests = _delivery_digests(rec, review=True)
                recorded = (review_digests.get(HTML_CONTENT_FIELD)
                            or rec.get(HTML_CONTENT_FIELD))
                if student_html_content_sha and recorded \
                        and recorded == student_html_content_sha:
                    if warnings is not None:
                        warnings.append(
                            "验收记录 %s 绑定的 student.html 字节哈希已变，但"
                            "学生可见内容一致（渲染层变动），验收维持有效"
                            % scope)
                else:
                    problems.append(
                        "验收记录 %s 绑定的 student.html 哈希与当前构建不一致"
                        "（内容身份 %s）"
                        % (scope,
                           "也未登记" if not recorded else "已改变"))
    return problems


def validate_review_notes(notes, compare_report, compare_report_sha,
                          input_digest, pdf_sha256=None, html_sha256=None,
                          html_content_sha256=None, warnings=None):
    """校验 .pd/review-notes.json 与当前 compare 报告/交付物产物的绑定关系。

    返回问题列表（空 = 通过）：报告文件哈希、输入摘要、产物哈希必须
    与当前一致（上次同名文件不能替代本次审查）；compare 报告中的每条
    疑似项（severity=review 的 issue_id）都必须有带判断与证据的复核记录。

    A24：html_sha256 字节绑定允许用 notes 里的 html_content_sha256
    （学生可见内容身份，render_html.py:356 的 GENERATED_AT 时间戳每次
    渲染都让字节漂移但内容不变）做等价放行——字节不一致但内容身份一致
    时记入 warnings（非 problem），复核维持有效。pdf/compare/input_digest
    无此豁免：它们的哈希只在内容真变时漂，重签即人工结论转移。
    """
    problems = []
    for k in ("schema_version", "compare_report_sha256", "input_digest", "decisions"):
        if k not in notes:
            problems.append("review-notes.json 缺少字段 %s" % k)
    if problems:
        return problems
    if notes["compare_report_sha256"] != compare_report_sha:
        problems.append("review-notes.json 绑定的 compare 报告哈希与当前报告"
                        "不一致（旧复核记录不覆盖新报告）")
    if notes["input_digest"] != input_digest:
        problems.append("review-notes.json 绑定的输入摘要与当前不一致")
    if pdf_sha256 is not None and "pdf_sha256" in notes:
        for k in ("student", "teacher"):
            if (notes["pdf_sha256"] or {}).get(k) != (pdf_sha256 or {}).get(k):
                problems.append("review-notes.json 绑定的 %s.pdf 哈希与当前构建"
                                "不一致（旧复核不覆盖新 PDF）" % k)
    if html_sha256 is not None and "html_sha256" in notes:
        for k in ("student", "teacher"):
            if (notes["html_sha256"] or {}).get(k) != (html_sha256 or {}).get(k):
                recorded = (notes.get("html_content_sha256") or {}).get(k)
                current = (html_content_sha256 or {}).get(k) \
                    if isinstance(html_content_sha256, dict) else None
                if recorded and current and recorded == current:
                    if warnings is not None:
                        warnings.append(
                            "review-notes.json 绑定的 %s.html 字节哈希已变，"
                            "但学生可见内容一致（渲染层变动），复核维持有效" % k)
                    continue
                problems.append("review-notes.json 绑定的 %s.html 哈希与当前构建"
                                "不一致（旧复核不覆盖新 HTML；内容身份%s，"
                                "内容未变时可用 redeliver.py 重签渲染层绑定）"
                                % (k, "未登记" if not recorded else "已改变"))
    issue_ids = {i["issue_id"] for i in compare_report.get("issues", [])
                 if i.get("severity") == "review" and i.get("issue_id")}
    decided = set()
    for d in notes["decisions"]:
        if not isinstance(d, dict) or not d.get("issue_id"):
            problems.append("review-notes.json 存在缺少 issue_id 的复核记录")
            continue
        if d.get("judgment") and d.get("evidence"):
            decided.add(d["issue_id"])
        else:
            problems.append("疑似项 %s 的复核记录缺少判断或证据"
                            % d["issue_id"])
    for missing in sorted(issue_ids - decided):
        problems.append("compare 疑似项 %s 未有复核判断（漏审）" % missing)
    for extra in sorted(decided - issue_ids):
        problems.append("复核记录包含本次报告中不存在的疑似项 %s（过期记录）"
                        % extra)
    return problems


def _main():
    """独立小入口：python evidence.py materials-index <project> [--out PATH]

    由材料包已有证据整理生成 materials.json（默认写到 --out；不加 --out
    时打印到 stdout，绝不自动写入项目 .pd/）。
    """
    import argparse
    ap = argparse.ArgumentParser(description="evidence 共用证据工具")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("materials-index",
                       help="由 material-pack-*.md 生成 materials.json")
    p.add_argument("project")
    p.add_argument("--out", help="输出路径（缺省打印到 stdout）")
    args = ap.parse_args()
    if args.cmd == "materials-index":
        if not os.path.isdir(args.project):
            print("[evidence] 项目目录不存在: %s" % args.project)
            return 2
        index = build_materials_index(args.project)
        if args.out:
            write_report(args.out, index)
            print("[evidence] materials.json 已写入 %s（%d 张卡片）"
                  % (args.out, len(index["cards"])))
        else:
            print(json.dumps(index, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(_main())
