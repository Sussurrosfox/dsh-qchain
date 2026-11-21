#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""rework_section.py — 按切片局部重做通道（RL）

为什么需要它（2026-11-20 事故复盘第 ⑥ 项）：交付后只想改**一节**的内容
（3.1.1 的 sec4 节序号 IV→V 就一个字符），当时只能：
  改字 → deliver.py 被语义/验收/溯源三道证据门禁拦死（设计如此：内容变了，
  旧证据就失效）→ 走 retry_gate 把整条图从 T4_DELIVERED 拨回 T3_CHECKS_PENDING
  → 五节全部重跑一遍门禁、T4 重新派发多批验收子 Agent。
明明是单节勘误，却付出整链重跑的代价与预算。

本工具把「单节重做」收敛成一次原子动作：
  1. 校验目标切片存在，记下改动前后的 sha256（内容是否真的变了）；
  2. 把该切片**已失效**的证据搬进 `.pd/rework/<时间戳>/`（搬走而非删除：
     证据链留档，事后可审计「当时凭什么 PASS」）；
        .pd/semantic/<sec>.json            语义审读结论
        .pd/acceptance/<sec>.json          教学验收结论
        .pd/acceptance/<sec>-source-vs-output.md
        并在 .pd/semantic/ 下同步清掉 <sec>-*.json 变体
  3. 写台账 `.pd/rework/<时间戳>/index.json`（谁批准、为什么、搬了哪些文件、
     各自 sha256、改动前后摘要、当时的 stage）；
  4. `--reopen` 时自动登记一次 retry_gate 把图从终态拨回 T3，让流水线**只**
     对缺证据/摘要不符的切片重新审读与验收（其余切片沿用 PASS 记录）。
     该动作需要真人署名（--approved-by），Agent 不得自我豁免。

不做的事（明确边界）：
  * 不改切片正文（谁改内容谁负责；本工具只处理证据失效）；
  * 不跳门禁（重开后仍要过 check_semantic / check_provenance / T4 验收）；
  * 不删证据（一律搬进 .pd/rework/ 留档）。

用法:
    python -X utf8 scripts\rework_section.py <self_dir> --section sec4 \
        --reason "节序号 IV 与 sec3 重号，按用户授权改为 V" [--approved-by 用户]
        [--reopen] [--thread-id qchain_session] [--dry-run]
"""

import argparse
import datetime as _dt
import glob
import hashlib
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
if PLUGIN not in sys.path:
    sys.path.insert(0, PLUGIN)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

SCHEMA = "qchain-rework-section/1"
REWORK_DIR = os.path.join(".pd", "rework")
SEMANTIC_REL = os.path.join(".pd", "semantic")
ACCEPTANCE_REL = os.path.join(".pd", "acceptance")


def _sha_file(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def _now():
    return _dt.datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")


def section_stem(section):
    """'sec4' / 'sec4.tex' / 'self/sec4.tex' → 'sec4'。"""
    base = os.path.basename(str(section or "").strip().replace("\\", "/"))
    return base[:-4] if base.endswith(".tex") else base


def resolve_section_file(self_dir, stem):
    """定位切片文件；找不到返回 ''（绝不猜同名目录）。"""
    for cand in (stem + ".tex", stem):
        path = os.path.join(self_dir, cand)
        if os.path.isfile(path):
            return path
    return ""


def evidence_targets(self_dir, stem):
    """该切片已失效、需要搬走的证据文件（存在才返回）。"""
    out = []
    direct = [
        os.path.join(self_dir, SEMANTIC_REL, stem + ".json"),
        os.path.join(self_dir, ACCEPTANCE_REL, stem + ".json"),
        os.path.join(self_dir, ACCEPTANCE_REL, stem + "-source-vs-output.md"),
    ]
    for path in direct:
        if os.path.isfile(path):
            out.append(path)
    # 语义审读的变体（<sec>-*.json，如 sec4-round2.json）
    for path in sorted(glob.glob(
            os.path.join(self_dir, SEMANTIC_REL, stem + "-*.json"))):
        if os.path.isfile(path) and path not in out:
            out.append(path)
    return out


def _candidate_dbs(self_dir):
    """checkpoint 库候选：self 内 → 项目根（3.1.1 实际把库放在项目根）→ 常见名。"""
    out = [os.path.join(self_dir, ".langgraph",
                        "courseware_checkpoints.sqlite"),
           os.path.join(os.path.dirname(self_dir), ".langgraph",
                        "courseware_checkpoints.sqlite"),
           os.path.join(self_dir, "pipeline_state.db"),
           os.path.join(os.path.dirname(self_dir), "pipeline_state.db")]
    return [p for p in out if os.path.exists(p)]


def _latest_thread(db_path):
    """库里最近活跃的 thread_id（--thread-id 未写时用它兜底，绝不猜错就静默）。"""
    try:
        import sqlite3
        con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
        try:
            row = con.execute(
                "SELECT thread_id FROM checkpoints GROUP BY thread_id "
                "ORDER BY MAX(rowid) DESC LIMIT 1").fetchone()
        finally:
            con.close()
        return str(row[0]) if row and row[0] else ""
    except Exception:
        return ""


def current_stage(self_dir, thread_id):
    """读图状态；读不到返回 ('', '')。线程缺失时回退到库里最近活跃线程。"""
    try:
        import workflow.runner as runner
        db = _candidate_dbs(self_dir)
        if not db:
            return "", ""
        graph = runner.get_graph(db_path=db[0])

        def _read(tid):
            state = graph.get_state({"configurable": {"thread_id": tid}})
            return dict(getattr(state, "values", {}) or {})

        values = _read(thread_id)
        if not values:
            latest = _latest_thread(db[0])
            if latest:
                values = _read(latest)
        return str(values.get("stage") or ""), str(values.get("run_id") or "")
    except Exception:
        return "", ""


def plan_rework(self_dir, stem):
    """纯计划：不落盘（--dry-run 与测试都用它）。"""
    sec_path = resolve_section_file(self_dir, stem)
    targets = evidence_targets(self_dir, stem) if sec_path else []
    return {
        "schema_version": SCHEMA,
        "section": stem,
        "section_file": os.path.relpath(sec_path, self_dir).replace("\\", "/")
        if sec_path else "",
        "section_sha256": _sha_file(sec_path) if sec_path else "",
        "evidence": [{"path": os.path.relpath(p, self_dir).replace("\\", "/"),
                      "sha256": _sha_file(p)} for p in targets],
        "missing_section": not bool(sec_path),
    }


def apply_rework(self_dir, stem, reason, approved_by="", dry_run=False,
                 thread_id="qchain_session", reopen=False, db_path=None):
    """执行局部重做；返回台账字典（dry_run 时不搬文件、不登记恢复）。"""
    plan = plan_rework(self_dir, stem)
    if plan["missing_section"]:
        raise ValueError("切片文件不存在：%s（在 %s 下找不到 %s.tex）"
                         % (stem, self_dir, stem))

    before_stage, run_id = current_stage(self_dir, thread_id)
    ledger = dict(plan)
    ledger.update({
        "reason": str(reason or "").strip(),
        "approved_by": str(approved_by or "").strip(),
        "requested_at": _dt.datetime.now().astimezone().isoformat(
            timespec="seconds"),
        "thread_id": thread_id,
        "run_id": run_id,
        "stage_before": before_stage,
        "reopened": False,
        "moved": [],
        "dry_run": bool(dry_run),
    })
    if not ledger["reason"]:
        raise ValueError("必须写 --reason：局部重做要留下「为什么这一节不算数」的依据")
    if reopen and not ledger["approved_by"]:
        raise ValueError(
            "--reopen 会把终态拨回 T3 重过门禁，必须由真人署名（--approved-by）")

    if dry_run:
        ledger["would_move"] = [e["path"] for e in plan["evidence"]]
        return ledger

    stamp = _now()
    dest_dir = os.path.join(self_dir, REWORK_DIR, stamp)
    os.makedirs(dest_dir, exist_ok=True)
    for entry in plan["evidence"]:
        src = os.path.join(self_dir, entry["path"])
        dst = os.path.join(dest_dir, os.path.basename(src))
        shutil.move(src, dst)
        ledger["moved"].append({**entry, "moved_to": os.path.relpath(
            dst, self_dir).replace("\\", "/")})

    if reopen:
        import workflow.recovery as recovery
        db_cands = _candidate_dbs(self_dir)
        result = recovery.recover(
            self_dir, action="retry_gate",
            approved_by=ledger["approved_by"], thread_id=thread_id,
            db_path=db_path or (db_cands[0] if db_cands else None),
            reason="局部重做切片 %s：%s" % (stem, ledger["reason"]))
        ledger["reopened"] = True
        ledger["recovery"] = {
            "checkpoint_id": result.get("checkpoint_id"),
            "as_node": result.get("as_node"),
            "stage": (result.get("patch") or {}).get("stage"),
            "reopened_from_terminal": bool(
                result.get("reopened_from_terminal")
                or result.get("before_stage") in ("T4_DELIVERED",)),
            "ledger_path": result.get("ledger_path"),
        }
        ledger["stage_after"] = ledger["recovery"]["stage"]

    with open(os.path.join(dest_dir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(ledger, f, ensure_ascii=False, indent=2)
        f.write("\n")
    ledger["ledger_path"] = os.path.relpath(
        os.path.join(dest_dir, "index.json"), self_dir).replace("\\", "/")
    return ledger


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="按切片局部重做：搬走该节已失效证据并（可选）重开图")
    ap.add_argument("self_dir", nargs="?", default=".",
                    help="工作区 self 目录（含 sec*.tex）")
    ap.add_argument("--section", required=True, help="切片名，如 sec4 或 sec4.tex")
    ap.add_argument("--reason", default="", help="为什么这一节要重做（必填）")
    ap.add_argument("--approved-by", default="", help="真人批准备案（--reopen 必填）")
    ap.add_argument("--reopen", action="store_true",
                    help="同时登记 retry_gate 把图从终态拨回 T3 重过门禁")
    ap.add_argument("--thread-id", default="qchain_session")
    ap.add_argument("--db", default=None, help="checkpoint 库路径（缺省用工作区内的）")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不动盘")
    args = ap.parse_args(argv)

    self_dir = os.path.abspath(args.self_dir)
    if not os.path.isdir(self_dir):
        print("[rework] 工作区不存在：%s" % self_dir)
        return 2
    stem = section_stem(args.section)
    try:
        ledger = apply_rework(
            self_dir, stem, args.reason,
            approved_by=args.approved_by, dry_run=args.dry_run,
            thread_id=args.thread_id, reopen=args.reopen, db_path=args.db)
    except ValueError as exc:
        print("[rework] %s" % exc)
        return 1
    except Exception as exc:  # 恢复被拒等：不吞，如实报
        print("[rework] 执行失败：%s" % exc)
        return 1

    if args.dry_run:
        print("[rework] （dry-run）切片 %s（%s）将有 %d 份证据被搬走："
              % (stem, ledger["section_file"], len(ledger["evidence"])))
        for path in ledger.get("would_move") or []:
            print("  - " + path)
        print("[rework] 当前 stage=%s；如需真正执行请去掉 --dry-run"
              % (ledger["stage_before"] or "(未知)"))
        return 0

    print("[rework] 切片 %s 局部重做已登记（批准人 %s）"
          % (stem, ledger["approved_by"] or "(未署名)"))
    print("[rework] 搬走证据 %d 份 → %s"
          % (len(ledger["moved"]), os.path.dirname(ledger["ledger_path"])))
    for item in ledger["moved"]:
        print("  - %s → %s" % (item["path"], item["moved_to"]))
    if ledger["reopened"]:
        print("[rework] 已重开：stage %s → %s（checkpoint %s）"
              % (ledger["stage_before"] or "?",
                 ledger["stage_after"] or "?", (ledger["recovery"] or {}).get("checkpoint_id")))
        print("[rework] 下一步：qchain_pipeline action=resume（只会重审缺证据的切片）")
    else:
        print("[rework] 未重开图。补 --reopen --approved-by <真人> 即可让流水线"
              "只重做该节的审读与验收。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
