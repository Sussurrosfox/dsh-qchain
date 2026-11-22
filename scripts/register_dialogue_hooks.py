#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""dialogue-hook 承接记录自动登记器（WP-7）。

事故背景（hook 死锁）
--------------------
check_dialogue.py 要求每个含 ``sectiondialogue`` 的小节在 coverage-map.md
里有一行「dialogue-hook 承接记录」，而记录行须含**实际对话标题**——只有对话
写出来之后标题才存在。coverage-map.md 是 T1 产物，T2 返修单的白名单只有
secN.tex，写不了覆盖表 → 生产现场（RC-2）只能靠人工 plan 破局。

本脚本把登记变成引擎职责：解析各 secN.tex 的
sectiondialogue/exampledialogue 标题与 ``% dialogue: qid=`` 绑定，幂等确保
coverage-map.md 存在「## dialogue-hook 承接记录」小节及每节一行。

行格式（与 check_dialogue.py 的校验逐条对齐）
--------------------------------------------
::

    - dialogue-hook sec6: 当映射的全体遇上“加法”（sectiondialogue）＋ 把两个映射“加”起来试试（exampledialogue，绑定 qid=sec6-q1）

* 行内同时含 ``dialogue-hook`` 与 token 边界小节名 → 过 L916-923 的
  DIALOGUE_HOOK_RECORD_MISSING 检查；
* 每个绑定的 qid 以 token 边界出现在行内 → 过 L953-958 的
  「未在 coverage-map.md 登记」检查。

幂等策略
--------
* 行已存在且与期望行逐字节一致 → skip（零改动）；
* 行存在但标题/qid 漂移（.tex 后改了标题）→ **原位更新**该行——门禁保留
  校验职责：register 更新、check_dialogue 校验通过；
* 行不存在 → 追加到**最后一处**「## dialogue-hook 承接记录」标题下（无标题
  则在文件末尾新建小节；coverage-map.md 整个缺失则新建文件）。
* 人工 RC-2 时代留下的散文行 / 多处标题不重排、不合并——只要仍过检就不动
  （除非该 stem 的首条 hook 行与当前 .tex 漂移，原位更新）。

结果台账 ``.pd/repairs/dialogue-hooks.result.json``
--------------------------------------------------
engine 执行者、逐节 action（registered/updated/skipped）记录——它是
check_agent_audit.py 的引擎写者来源之一（dialogue-hooks.result.json 的
written 语义与 patch_artifact 台账一致）。

用法
----
    python scripts/register_dialogue_hooks.py <self_dir> [--json <result.json>]

``--json`` 缺省落 ``<self_dir>/.pd/repairs/dialogue-hooks.result.json``。
退出码：0 成功（含「没有对话块、无可登记」的正常空转）；2 参数/解析级失败。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# check_dialogue 是对话层解析的权威实现（TOKEN/栈/绑定区间全在它手里）；
# register 只复用它的 scan_file/strip_comment，绝不另立解析器造成口径漂移。
import check_dialogue  # noqa: E402
from check_numbering import scan_bracket, sec_inputs, strip_comment  # noqa: E402

TOOL_NAME = "register_dialogue_hooks.py"
HOOK_HEADING = "## dialogue-hook 承接记录"
LEDGER_REL = ".pd/repairs/dialogue-hooks.result.json"

#: 切片文件名（check_numbering/sec_inputs 同口径：sec 开头 + .tex）。
_SEC_FILE = re.compile(r"^(sec[0-9A-Za-z_-]+)\.tex$")
#: token 边界正则——与 check_dialogue L918/L954 的 M3/M4 匹配同款，
#: 裸子串匹配会把 sec1 误认进 sec10 的记录行。
_TOKEN_BOUND = r"(?<![0-9A-Za-z_-])%s(?![0-9A-Za-z_-])"

SECTION_ENV = "sectiondialogue"
EXAMPLE_ENV = "exampledialogue"


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_text(path: str, text: str) -> None:
    d = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".regdlg-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _dialogue_title(lines, block) -> "str | None":
    r"""提取 ``\begin{sectiondialogue}[标题]`` 的方括号标题。

    check_dialogue.scan_file 对该方括号参数**跳过但不存**（A18-2a：它是环境
    标签不是台词），所以标题必须在此重新提取。与 scan_file 同口径：在
    strip_comment 后的行上找 begin token，向后跳空白，``[`` 起用
    check_numbering.scan_bracket 配对扫描；无括号 / 未闭合 / 空 → None
    （登记行退化为「本节开篇对话/本节入口对话」占位标题，仍过检）。
    """
    idx = block["start"] - 1
    if 0 <= idx < len(lines):
        line = strip_comment(lines[idx])
        m = re.search(r"\\begin\{%s\}" % re.escape(block["env"]), line)
        if m:
            k = m.end()
            while k < len(line) and line[k] in " \t":
                k += 1
            if k < len(line) and line[k] == "[":
                _k2, title, ok = scan_bracket(line, k)
                if ok and title.strip():
                    return title.strip()
    return None


def _desired_line(stem, sec_title, exa_parts) -> "str | None":
    """组装该节的规范登记行；无任何对话块 → None（不登记）。

    exa_parts: [(title_or_None, qid_or_None)] —— qid 为 None 表示该块缺少
    绑定注释（check_dialogue 会另行报错；登记行如实写「未绑定」不崩）。
    """
    segs = []
    if sec_title is not None:
        segs.append(f"{sec_title}（{SECTION_ENV}）")
    for title, qid in exa_parts:
        if qid is None:
            segs.append(f"本节入口对话（{EXAMPLE_ENV}，未绑定 qid）")
        elif title is not None:
            segs.append(f"{title}（{EXAMPLE_ENV}，绑定 qid={qid}）")
        else:
            segs.append(f"本节入口对话（{EXAMPLE_ENV}，绑定 qid={qid}）")
    if not segs:
        return None
    return f"- dialogue-hook {stem}: " + "＋".join(segs)


def _iter_section_records(self_dir):
    """逐切片收集 (stem, desired_line, sec_title, example_qids)。"""
    inputs = sec_inputs(self_dir)
    if inputs is None:
        try:
            inputs = sorted(
                f for f in os.listdir(self_dir)
                if re.fullmatch(r"sec.*\.tex", f) and f != "sec_template.tex")
        except OSError:
            inputs = []
    for name in inputs:
        m = _SEC_FILE.match(name or "")
        if not m:
            continue
        stem = m.group(1)
        path = os.path.join(self_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            scanned = check_dialogue.scan_file(self_dir, name)
        except (OSError, ValueError):
            continue
        sec_dlgs = [b for b in scanned["blocks"] if b["env"] == SECTION_ENV]
        exa_dlgs = [b for b in scanned["blocks"] if b["env"] == EXAMPLE_ENV]
        if not sec_dlgs and not exa_dlgs:
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        sec_title = _dialogue_title(lines, sec_dlgs[0]) if sec_dlgs else None
        exa_parts = []
        for b in exa_dlgs:
            exa_parts.append((_dialogue_title(lines, b), b.get("qid")))
        line = _desired_line(stem, sec_title, exa_parts)
        if line:
            yield stem, line, sec_title, [q for _t, q in exa_parts if q]


def _last_heading_index(cur_lines) -> int:
    """最后一处 hook 标题行的下标；无 → -1。"""
    idx = -1
    for i, ln in enumerate(cur_lines):
        if ln.strip() == HOOK_HEADING:
            idx = i
    return idx


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _prev_endorsement(self_dir: str, disk_sha: str) -> "dict | None":
    """上一版台账里「仍与盘面摘要一致」的写者背书（没有则 None）。

    为什么要沿用：本工具第二次（幂等）运行不改盘面，若把 written 清空，
    第一次运行留下的引擎背书就消失了——coverage-map.md 仍旧不等于 T1 派发
    台账里的 agent digest，check_agent_audit 会立刻判 EVIDENCE_STALE。沿用
    的条件是摘要仍然相等，所以「之后被别人改过」的旧背书一律作废。
    """
    path = os.path.join(self_dir, *LEDGER_REL.split("/"))
    if not disk_sha or not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    written = data.get("written")
    if not isinstance(written, list):
        return None
    for entry in written:
        if not isinstance(entry, dict):
            continue
        rel = str(entry.get("path") or "").replace("\\", "/")
        after = str(entry.get("after_sha256") or "")
        if rel == "coverage-map.md" and after and after == disk_sha:
            return {"op": str(entry.get("op") or "register"), "path": rel,
                    "after_sha256": after, "changed": bool(entry.get("changed")),
                    "sections": entry.get("sections"),
                    "carried_forward": True}
    return None


def _result(self_dir, sections_out, coverage_created, written,
            registered, updated, skipped):
    """统一的结果台账结构（落盘口径与只算不落盘口径完全一致）。"""
    return {
        "schema_version": 1,
        "tool": TOOL_NAME,
        "worker": "engine",
        "self_dir": os.path.abspath(self_dir),
        "reason": "dialogue-hook 承接记录自动登记（WP-7：coverage-map.md "
                  "为 T1 产物、T2 返修单白名单写不了，登记由引擎兜底）",
        "applied_at": _iso_now(),
        "coverage_map": "coverage-map.md",
        "coverage_map_created": coverage_created,
        "written": written,
        "sections": sections_out,
        "registered": registered,
        "updated": updated,
        "skipped": skipped,
        "ok": True,
    }


def register_hooks(self_dir, write=True):
    """扫描全部切片并对账 coverage-map.md；返回结果 dict。

    write=False 时只算不落盘（供测试/预览）；返回值与落盘口径完全一致。
    """
    records = list(_iter_section_records(self_dir))
    sections_out = []
    registered = updated = skipped = 0
    coverage_path = os.path.join(self_dir, "coverage-map.md")

    # 没有任何对话块可登记 → 直接空转：**不建** coverage-map.md 骨架。
    # 骨架只该在「确实要写承接记录」时兜底；否则 T1 产物丢失（该由
    # check_dialogue 报 DIALOGUE_COVERAGE_MISSING 的全局问题）会被洗成下游的
    # 表格格式错误——根因与错误码错位，连对话层默认关闭的工程也会被牵连。
    if not records:
        return _result(self_dir, [], False, [], 0, 0, 0)

    text = None
    coverage_created = False
    if os.path.isfile(coverage_path):
        # utf-8-sig：别让 BOM 混进行首，破坏「逐字节相等 → skip」的幂等判定。
        with open(coverage_path, encoding="utf-8-sig", errors="replace") as f:
            text = f.read()
    if text is None:
        # coverage-map.md 整个缺失：登记器先建骨架再登记（图内自救），
        # 但骨架首行留阻断性诊断标记，别让「T1 产物丢失」看起来像正常表格。
        coverage_created = True
        text = ("<!-- coverage-map.md 由 register_dialogue_hooks.py 重建："
                "原 T1 产物缺失，本文件仅承载 dialogue-hook 承接记录 -->\n")

    cur_lines = text.splitlines(True)
    changed = coverage_created
    pending_appends = []
    for stem, line, sec_title, qids in records:
        stem_pat = re.compile(_TOKEN_BOUND % re.escape(stem))
        found = None
        for i, ln in enumerate(cur_lines):
            if "dialogue-hook" in ln and stem_pat.search(ln):
                found = i
                break
        if found is None:
            pending_appends.append((stem, line, sec_title, qids))
            action = "registered"
            registered += 1
        elif cur_lines[found].rstrip("\r\n") == line:
            action = "skipped"
            skipped += 1
        else:
            # 标题/qid 漂移：原位更新该行，保留原行尾风格（CRLF 工程不得混行尾）。
            eol = "\r\n" if cur_lines[found].endswith("\r\n") else "\n"
            cur_lines[found] = line + eol
            action = "updated"
            updated += 1
            changed = True
        sections_out.append({
            "section": stem, "action": action, "line": line,
            "sectiondialogue_title": sec_title, "example_qids": qids,
        })

    if pending_appends:
        insert_at = _last_heading_index(cur_lines)
        if insert_at < 0:
            # 无标题 → 文件末尾新建小节（保证正文以换行结尾）。
            if cur_lines and not cur_lines[-1].endswith("\n"):
                cur_lines[-1] += "\n"
            cur_lines.append("\n" + HOOK_HEADING + "\n")
            insert_at = len(cur_lines) - 1
        pos = insert_at + 1
        for stem, line, _t, _q in pending_appends:
            cur_lines.insert(pos, line + "\n")
            pos += 1
        changed = True

    # 只有**真的写盘**才记 written[]，且必须带 after_sha256：
    # check_agent_audit.py 的引擎写者索引按 {path, after_sha256==盘面摘要}
    # 认账。缺了摘要会让 coverage-map.md 被判 EVIDENCE_STALE——本节点唯一
    # 的用途第一次生效就误阻断交付；而「没改动也记一条」又会给任意摘要白洗，
    # 所以 changed=False 时只**沿用**上一版仍与盘面一致的背书（摘要不等即丢）。
    written = []
    if changed and write:
        _atomic_write_text(coverage_path, "".join(cur_lines))
        written = [{"op": "register", "path": "coverage-map.md",
                    "after_sha256": _sha256_file(coverage_path),
                    "changed": True, "sections": len(records)}]
    elif write and os.path.isfile(coverage_path):
        carried = _prev_endorsement(self_dir, _sha256_file(coverage_path))
        written = [carried] if carried else []

    return _result(self_dir, sections_out, coverage_created, written,
                   registered, updated, skipped)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="dialogue-hook 承接记录自动登记器（幂等，WP-7）")
    ap.add_argument("self_dir", help="self 工作区目录")
    ap.add_argument("--json", default=None,
                    help="结果台账路径（缺省 .pd/repairs/dialogue-hooks.result.json）")
    args = ap.parse_args(argv)

    self_dir = os.path.abspath(args.self_dir)
    if not os.path.isdir(self_dir):
        print("[register_dialogue_hooks] self 目录不存在: %s" % self_dir,
              file=sys.stderr)
        return 2
    try:
        result = register_hooks(self_dir, write=True)
    except (OSError, ValueError) as exc:
        print("[register_dialogue_hooks] 登记失败: %s" % exc, file=sys.stderr)
        return 2

    out_path = args.json or os.path.join(self_dir, *LEDGER_REL.split("/"))
    try:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    except OSError as exc:
        # 台账写不进去同样是「2 参数/解析级失败」，不要把裸栈抛给子进程调用方。
        print("[register_dialogue_hooks] 结果台账写入失败: %s" % exc,
              file=sys.stderr)
        return 2

    print("[register_dialogue_hooks] 承接记录登记完成：新增 %d、更新 %d、"
          "幂等跳过 %d（coverage-map.md%s）"
          % (result["registered"], result["updated"], result["skipped"],
             "（重建）" if result["coverage_map_created"] else ""))
    for sec in result["sections"]:
        if sec["action"] != "skipped":
            print("  * %s: %s" % (sec["action"], sec["line"]))
    print("[register_dialogue_hooks] 台账: %s" % out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
