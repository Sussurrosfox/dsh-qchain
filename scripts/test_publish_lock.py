#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_publish_lock.py — 发布锁（并发发布争用）回归测试。

事故背景（2026-11-20）：流水线的 t4_promote_and_deliver 与手工 `deliver.py`
并发跑时共用同一个 `.release-staging`（prepare_staging 开头就 rmtree 再
makedirs），互相删对方半成品 → 两次 exit 2「最终交付门禁未通过」，真因被吞在
互删里。修复：发布链路持 `.pd/deliver.lock` 独占，撞锁立即失败并指名占用者，
过期锁（持锁进程已死 / 超过 TTL）自动接管。

    PL-01  空工作区可获锁，锁文件带 pid/owner/时间；release 释放
    PL-02  同一进程内重复 with（嵌套）不死锁（atomic_release→prepare_staging）
    PL-03  活进程持锁 → 第二次 acquire 抛 PublishLocked 且文案指名 pid/owner
    PL-04  持锁进程已死（pid 不可能存在）→ 视为过期锁并接管
    PL-05  超 TTL 的活锁 → 接管
    PL-06  锁文件损坏（非 JSON）→ 视为过期并接管
    PL-07  atomic_release 全程持锁：发布结束后锁文件不存在
    PL-08  另一个发布进程持锁时 atomic_release 直接 PublishLocked，不动既有 release

运行: python -X utf8 scripts\test_publish_lock.py
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import deliver  # noqa: E402


def _dead_pid():
    """找一个「必然不存在」的 pid（很大且未在跑）。"""
    for pid in range(4000000, 4000200):
        if not deliver._pid_alive(pid):
            return pid
    return 4000099


class TestPublishLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pdir = self.tmp.name
        deliver._PUBLISH_LOCK_STATE.update({"depth": 0, "path": None})

    def tearDown(self):
        deliver._PUBLISH_LOCK_STATE.update({"depth": 0, "path": None})

    def _lock_path(self):
        return deliver.publish_lock_path(self.pdir)

    def _write_lock(self, **doc):
        path = self._lock_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False)

    # -- PL-01 -----------------------------------------------------------
    def test_acquire_and_release(self):
        with deliver.publish_lock(self.pdir):
            self.assertTrue(os.path.isfile(self._lock_path()))
            with open(self._lock_path(), encoding="utf-8") as f:
                doc = json.load(f)
            self.assertEqual(doc["schema"], "qchain-deliver-lock/1")
            self.assertEqual(doc["pid"], os.getpid())
            self.assertIn("deliver.py", doc["owner"])
        self.assertFalse(os.path.exists(self._lock_path()))

    # -- PL-02 -----------------------------------------------------------
    def test_reentrant_nesting(self):
        with deliver.publish_lock(self.pdir, "outer"):
            with deliver.publish_lock(self.pdir, "inner"):
                self.assertTrue(os.path.isfile(self._lock_path()))
            # 内层退出后锁仍在（外层还持有）
            self.assertTrue(os.path.isfile(self._lock_path()))
        self.assertFalse(os.path.exists(self._lock_path()))

    # -- PL-03 -----------------------------------------------------------
    def test_live_holder_blocks_and_names_owner(self):
        self._write_lock(pid=os.getpid(), owner="pipeline:t4_promote_and_deliver",
                         started_at="2026-11-21T15:00:00+0800",
                         started_at_epoch=time.time())
        with self.assertRaises(deliver.PublishLocked) as ctx:
            deliver.acquire_publish_lock(self.pdir)
        msg = str(ctx.exception)
        self.assertIn(str(os.getpid()), msg)
        self.assertIn("t4_promote_and_deliver", msg)
        self.assertIn(".release-staging", msg)

    # -- PL-04 -----------------------------------------------------------
    def test_dead_holder_lock_is_taken_over(self):
        self._write_lock(pid=_dead_pid(), owner="ghost",
                         started_at_epoch=time.time())
        path = deliver.acquire_publish_lock(self.pdir, "me")
        try:
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
            self.assertEqual(doc["pid"], os.getpid())
            self.assertEqual(doc["owner"], "me")
        finally:
            deliver.release_publish_lock(path)

    # -- PL-05 -----------------------------------------------------------
    def test_expired_ttl_lock_is_taken_over(self):
        old_started = time.time() - deliver.PUBLISH_LOCK_TTL_SECONDS - 60
        self._write_lock(pid=os.getpid(), owner="old",
                         started_at_epoch=old_started)
        path = deliver.acquire_publish_lock(self.pdir, "me")
        try:
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
            # 过期接管 = 换持有者 + 刷新计时起点（否则下一轮仍判过期）
            self.assertEqual(doc["pid"], os.getpid())
            self.assertEqual(doc["owner"], "me")
            self.assertGreater(float(doc["started_at_epoch"]), old_started)
        finally:
            deliver.release_publish_lock(path)

    # -- PL-06 -----------------------------------------------------------
    def test_corrupt_lock_is_taken_over(self):
        path = self._lock_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("{ not json")
        got = deliver.acquire_publish_lock(self.pdir, "me")
        try:
            with open(got, encoding="utf-8") as f:
                doc = json.load(f)   # 必须已被覆写成合法 JSON
            self.assertEqual(doc["owner"], "me")
            self.assertEqual(doc["pid"], os.getpid())
        finally:
            deliver.release_publish_lock(got)

    # -- PL-07 -----------------------------------------------------------
    def test_atomic_release_holds_lock_and_cleans_up(self):
        manifest = {"schema_version": 2, "status": "pass", "issues": []}
        rel = deliver.atomic_release(self.pdir, manifest, fmt="pdf",
                                     html_smoke=False)
        self.assertTrue(os.path.isdir(rel))
        self.assertFalse(os.path.exists(self._lock_path()),
                         "发布结束后锁文件必须清掉")

    # -- PL-08 -----------------------------------------------------------
    def test_atomic_release_refuses_when_locked(self):
        rel, staging, _backup = deliver.release_paths(self.pdir)
        os.makedirs(rel)
        with open(os.path.join(rel, "old.txt"), "w", encoding="utf-8") as f:
            f.write("旧版本")
        self._write_lock(pid=os.getpid(), owner="pipeline:t4_promote_and_deliver",
                         started_at_epoch=time.time())
        with self.assertRaises(deliver.PublishLocked):
            deliver.atomic_release(self.pdir, {"schema_version": 2}, fmt="pdf",
                                   html_smoke=False)
        # 既有 release 一个字节都没动
        self.assertTrue(os.path.isfile(os.path.join(rel, "old.txt")))
        self.assertFalse(os.path.exists(staging))
        shutil.rmtree(rel, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
