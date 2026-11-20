#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""检查点库瘦身与体检（维护命令）。

背景：LangGraph 的 checkpoints / writes / blobs 三张表按步累积，
`history` 只增不减时库体积按 O(步数²) 膨胀（本项目一次真实事故：
27.7GB，导致断点恢复前的备份动作抛 WinError 112 磁盘空间不足，
把恢复通道整条堵死）。构图侧已做 history 截断（workflow/graph.py），
本命令负责**存量库**的回收：

    python scripts/prune_checkpoints.py <db|项目根> [--keep 3] [--vacuum]
                                        [--dry-run] [--inspect]

语义：
  * 每个线程只保留最近 --keep 个 checkpoint 及其 writes；
  * blobs 只保留被保留 checkpoint 的 channel_versions 引用到的
    (channel, version)——读路径见 workflow/checkpoints/sqlite_saver.py；
  * --vacuum 回收磁盘（需要约等于活数据体积的临时空间）；
  * 动作前后都打印体积/磁盘余量，--dry-run 只报数不写盘。

安全：默认先打印将删的行数，要求 --vacuum 才回收空间；
     删除在单事务内完成，失败整体回滚。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_PLUGIN_ROOT = os.path.dirname(_HERE)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)

DEFAULT_DB_REL = os.path.join(".langgraph", "courseware_checkpoints.sqlite")
DEFAULT_KEEP = 3


def human(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.2f%s" % (n, unit)
        n /= 1024.0
    return "%.2fGB" % n


def resolve_db(path: str) -> str:
    """接受库文件路径或项目根（自动补 .langgraph/courseware_checkpoints.sqlite）。"""
    p = os.path.abspath(path)
    if os.path.isfile(p):
        return p
    cand = os.path.join(p, DEFAULT_DB_REL)
    if os.path.isfile(cand):
        return cand
    cand_self = os.path.join(p, "..", DEFAULT_DB_REL)
    if os.path.isfile(cand_self):
        return os.path.abspath(cand_self)
    return p


def inspect(db: str) -> int:
    conn = sqlite3.connect(db, timeout=60)
    try:
        size = os.path.getsize(db)
        print("库文件: %s (%s)" % (db, human(size)))
        for table in ("checkpoints", "writes", "blobs"):
            try:
                n = conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
            except sqlite3.DatabaseError:
                n = -1
            print("  %-12s %8d 行" % (table, n))
        rows = conn.execute(
            "SELECT channel, COUNT(*), SUM(LENGTH(value)) FROM writes "
            "GROUP BY channel ORDER BY SUM(LENGTH(value)) DESC LIMIT 8").fetchall()
        if rows:
            print("writes 体积 TOP:")
            for ch, n, ln in rows:
                print("  %-20s %6d 行 %s" % (ch, n, human(ln)))
        ths = conn.execute(
            "SELECT thread_id, COUNT(*) FROM checkpoints GROUP BY thread_id "
            "ORDER BY COUNT(*) DESC LIMIT 8").fetchall()
        for th, n in ths:
            print("线程 %s: %d 个 checkpoint" % (th, n))
        return 0
    finally:
        conn.close()


def _json_serde():
    from workflow.checkpoints.sqlite_saver import _JsonOnlySerde
    return _JsonOnlySerde()


def prune(db: str, keep: int, vacuum: bool, dry_run: bool) -> int:
    size_before = os.path.getsize(db)
    print("库文件: %s (%s)" % (db, human(size_before)))
    conn = sqlite3.connect(db, timeout=60)
    try:
        threads = [r[0] for r in conn.execute(
            "SELECT DISTINCT thread_id FROM checkpoints").fetchall()]
        keep_ids = set()
        for th in threads:
            ids = [r[0] for r in conn.execute(
                "SELECT checkpoint_id FROM checkpoints WHERE thread_id=? "
                "ORDER BY rowid DESC LIMIT ?", (th, max(1, keep))).fetchall()]
            keep_ids.update(ids)
            total = conn.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE thread_id=?",
                (th,)).fetchone()[0]
            print("线程 %s: 共 %d 个 checkpoint，保留最近 %d 个"
                  % (th, total, len(ids)))

        marks = ",".join("?" * len(keep_ids)) or "''"
        args = tuple(keep_ids)
        del_writes = conn.execute(
            "SELECT COUNT(*) FROM writes WHERE checkpoint_id NOT IN (%s)" % marks,
            args).fetchone()[0]
        del_ckpt = conn.execute(
            "SELECT COUNT(*) FROM checkpoints WHERE checkpoint_id NOT IN (%s)"
            % marks, args).fetchone()[0]

        # blobs：只保留被保留 checkpoint 的 channel_versions 引用到的版本
        serde = _json_serde()
        keep_blobs = set()
        for th, ns, ctype, cblob in conn.execute(
                "SELECT thread_id, checkpoint_ns, checkpoint_type, checkpoint "
                "FROM checkpoints WHERE checkpoint_id IN (%s)" % marks,
                args).fetchall():
            cp = serde.loads_typed((ctype, cblob))
            for ch, ver in (cp.get("channel_versions") or {}).items():
                keep_blobs.add((str(th), str(ns), str(ch), str(ver)))
        all_blobs = conn.execute(
            "SELECT rowid, thread_id, checkpoint_ns, channel, version FROM blobs"
        ).fetchall()
        drop_blobs = [r[0] for r in all_blobs
                      if (r[1], r[2], r[3], r[4]) not in keep_blobs]

        print("将删除: checkpoints %d 行 / writes %d 行 / blobs %d 行（保留 %d 行）"
              % (del_ckpt, del_writes, len(drop_blobs), len(keep_blobs)))
        if dry_run:
            print("[dry-run] 未写盘")
            return 0

        with conn:
            conn.execute("DELETE FROM writes WHERE checkpoint_id NOT IN (%s)"
                         % marks, args)
            conn.execute("DELETE FROM checkpoints WHERE checkpoint_id NOT IN (%s)"
                         % marks, args)
            for i in range(0, len(drop_blobs), 5000):
                chunk = drop_blobs[i:i + 5000]
                conn.execute("DELETE FROM blobs WHERE rowid IN (%s)"
                             % ",".join("?" * len(chunk)), chunk)
    finally:
        conn.close()

    if vacuum:
        print("VACUUM 中（需要约等于活数据体积的临时空间）…")
        conn = sqlite3.connect(db, timeout=120)
        try:
            conn.execute("VACUUM")
            # 库在 WAL 模式下，主体文件体积要等 WAL 截断后才反映真实占用
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.DatabaseError:
                pass
        finally:
            conn.close()

    size_after = os.path.getsize(db)
    print("完成: %s → %s（释放 %s）"
          % (human(size_before), human(size_after),
             human(size_before - size_after)))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="检查点库瘦身与体检")
    ap.add_argument("target", help="检查点库路径或项目根目录")
    ap.add_argument("--keep", type=int, default=DEFAULT_KEEP,
                    help="每个线程保留最近 N 个 checkpoint（默认 %d）" % DEFAULT_KEEP)
    ap.add_argument("--vacuum", action="store_true", help="删除后回收磁盘")
    ap.add_argument("--dry-run", action="store_true", help="只报数不写盘")
    ap.add_argument("--inspect", action="store_true", help="只体检不删除")
    args = ap.parse_args(argv)

    db = resolve_db(args.target)
    if not os.path.isfile(db):
        print("找不到检查点库: %s" % db)
        return 2
    if args.inspect:
        return inspect(db)
    return prune(db, args.keep, args.vacuum, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
