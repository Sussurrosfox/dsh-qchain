#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Z：检查点库瘦身命令 + 恢复备份策略的用例。

事故背景（2026-11-20）：本项目检查点库膨胀到 27.7GB（history 无界 +
blobs 累积），``pdstate.py recover`` 在改状态前执行 ``shutil.copy2`` 整份备份，
于是抛 ``WinError 112 磁盘空间不足``，把「改外部条件后重跑门禁」这条唯一
合法恢复通道整条堵死。修复分两件：

  1. ``workflow/recovery.py`` 的备份改为「先预检磁盘余量 → 优先写紧凑快照
     （VACUUM INTO）→ 回退逐页 backup」，余量不足时抛可自救的 RecoveryError；
  2. ``scripts/prune_checkpoints.py`` 给出存量库的回收命令（checkpoints /
     writes / blobs 一致保留最近 N 个检查点）。

本文件同时守住两条语义：瘦身后最新状态仍可读；blobs 只按保留集裁剪。
"""

import os
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
if PLUGIN not in sys.path:
    sys.path.insert(0, PLUGIN)

from workflow import recovery as rec  # noqa: E402
from workflow.checkpoints import SqliteSaver  # noqa: E402

import prune_checkpoints as pc  # noqa: E402


def _cfg(thread="t1"):
    return {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}


def _checkpoint(cid, step, values, prev_id=None):
    """构造最小可用 checkpoint（saver.put 要求 channel_values 与 id）。"""
    cfg = _cfg()
    cfg["configurable"]["checkpoint_id"] = prev_id
    return cfg, {
        "id": cid,
        "channel_values": dict(values),
        "channel_versions": {k: "v%d-%s" % (step, k) for k in values},
        "versions_seen": {},
        "updated_channels": list(values),
    }


class PruneCheckpointsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qcprune")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.db = os.path.join(self.tmp, "ckpt.sqlite")
        self.saver = SqliteSaver(self.db)

    def _write_states(self, n=4, pad=""):
        seen = []
        prev = None
        for i in range(n):
            cid = "ckpt-%02d" % i
            cfg, cp = _checkpoint(cid, i, {"v": i, "history": ["step-%d" % i],
                                           "pad": pad}, prev)
            new_versions = cp["channel_versions"]
            out = self.saver.put(cfg, cp, {"source": "loop", "step": i},
                                 new_versions)
            prev = out["configurable"]["checkpoint_id"]
            seen.append(cid)
        return seen

    def test_keep_latest_state_readable(self):
        self._write_states(4)
        code = pc.prune(self.db, keep=1, vacuum=False, dry_run=False)
        self.assertEqual(code, 0)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0], 1)
        finally:
            conn.close()
        tup = self.saver.get_tuple(_cfg())
        self.assertIsNotNone(tup)
        # 最新写入的值仍可取回（blobs 裁剪没有误删活数据）
        self.assertEqual(tup.checkpoint["channel_values"]["v"], 3)

    def test_dry_run_keeps_untouched(self):
        self._write_states(3)
        before = os.path.getsize(self.db)
        self.assertEqual(pc.prune(self.db, keep=1, vacuum=False, dry_run=True), 0)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0], 3)
        finally:
            conn.close()
        self.assertGreaterEqual(os.path.getsize(self.db), before)

    def test_blobs_pruned_to_referenced_versions(self):
        self._write_states(3)
        conn = sqlite3.connect(self.db)
        try:
            before = conn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]
        finally:
            conn.close()
        pc.prune(self.db, keep=1, vacuum=False, dry_run=False)
        conn = sqlite3.connect(self.db)
        try:
            after = conn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]
        finally:
            conn.close()
        self.assertLess(after, before)
        self.assertEqual(self.saver.get_tuple(_cfg()).checkpoint["channel_values"]["v"], 2)

    def test_resolve_db_from_project_root(self):
        self._write_states(1)
        root = os.path.join(self.tmp, "proj")
        os.makedirs(os.path.join(root, ".langgraph"))
        target = os.path.join(root, ".langgraph", "courseware_checkpoints.sqlite")
        with open(target, "wb") as f:
            f.write(open(self.db, "rb").read())
        self.assertEqual(pc.resolve_db(root), target)

    @staticmethod
    def _total_bytes(path):
        total = os.path.getsize(path) if os.path.isfile(path) else 0
        for suffix in ("-wal", "-shm"):
            extra = path + suffix
            if os.path.isfile(extra):
                total += os.path.getsize(extra)
        return total

    def test_vacuum_shrinks_file(self):
        self._write_states(40, pad="x" * 40000)
        before = self._total_bytes(self.db)
        pc.prune(self.db, keep=1, vacuum=True, dry_run=False)
        self.assertLess(self._total_bytes(self.db), before)


class BackupStrategyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qcbak")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.db = os.path.join(self.tmp, "ckpt.sqlite")
        self.saver = SqliteSaver(self.db)
        cfg, cp = _checkpoint("c1", 1, {"v": 1})
        self.saver.put(cfg, cp, {"source": "loop", "step": 1},
                       cp["channel_versions"])

    def test_backup_is_readable_copy(self):
        bak = self.db + ".bak"
        info = rec.backup_checkpoint_db(self.db, bak)
        self.assertTrue(os.path.isfile(bak))
        self.assertIn(info["strategy"], ("vacuum_into", "sqlite_backup"))
        self.assertGreater(info["backup_size"], 0)
        # 副本能被 saver 直接打开并读出同一状态
        copy = SqliteSaver(bak)
        self.assertEqual(copy.get_tuple(_cfg()).checkpoint["channel_values"]["v"], 1)

    def test_insufficient_space_raises_actionable_error(self):
        import shutil as _sh
        real = _sh.disk_usage
        try:
            _sh.disk_usage = lambda p: type("U", (), {
                "total": 1 << 40, "used": 1 << 40, "free": 1024})()
            with self.assertRaises(rec.RecoveryError) as ctx:
                rec.backup_checkpoint_db(self.db, self.db + ".bak")
        finally:
            _sh.disk_usage = real
        msg = str(ctx.exception)
        self.assertIn("prune_checkpoints.py", msg)
        self.assertIn("--vacuum", msg)

    def test_error_message_reports_sizes(self):
        self.assertIn("GB", rec._human_bytes(3 * 1024 ** 3))
        self.assertIn("KB", rec._human_bytes(2048))


if __name__ == "__main__":
    unittest.main(verbosity=2)
