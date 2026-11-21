#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DR：干跑不得污染编译产物（--dry-run 只该看结论）。

事故（2026-11-21）：交付完成后为了「体检」跑了一次
`python scripts\\deliver.py <self> --dry-run`，结果 build.py 属于门禁之一、
重跑即重编 PDF；XeLaTeX 产物含 CreationDate，逐字节摘要必然改变 →
t4 的六份验收记录绑定的 student_pdf_sha256 全部失效，一纸体检把证据链弄脏。

修复：干跑前把既有编译产物快照到临时目录，进程退出时（含中途 return 1/2）
原样还原。本用例锁住三条：
  * 快照只收存在的产物，缺失不报错；
  * 还原后字节摘要与快照前一致；
  * atexit 注册路径真的会还原（用子进程模拟异常退出）。
"""

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
for p in (PLUGIN, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import deliver  # noqa: E402


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class DryRunGuardTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="qcdryguard")
        self.addCleanup(lambda: shutil.rmtree(self.dir, True))
        for name, body in (("student.pdf", b"%PDF-1.5 student"),
                           ("teacher.pdf", b"%PDF-1.5 teacher"),
                           ("cards.json", b"[]")):
            with open(os.path.join(self.dir, name), "wb") as f:
                f.write(body)

    def test_snapshot_collects_existing_outputs(self):
        snap = deliver._snapshot_build_outputs(self.dir)
        self.assertIn("student.pdf", snap)
        self.assertIn("teacher.pdf", snap)
        self.assertIn("cards.json", snap)
        # student.html 不存在：不得进入快照，也不得报错
        self.assertNotIn("student.html", snap)
        deliver._restore_build_outputs(snap)

    def test_restore_recovers_original_bytes(self):
        before = {n: sha(os.path.join(self.dir, n))
                  for n in ("student.pdf", "teacher.pdf", "cards.json")}
        snap = deliver._snapshot_build_outputs(self.dir)
        # 模拟 build.py 重编：内容整份换掉（真实场景是 CreationDate 变化）
        for name in before:
            with open(os.path.join(self.dir, name), "wb") as f:
                f.write(b"%PDF-1.5 rebuilt " + name.encode())
        self.assertNotEqual(sha(os.path.join(self.dir, "student.pdf")),
                            before["student.pdf"])
        deliver._restore_build_outputs(snap)
        after = {n: sha(os.path.join(self.dir, n)) for n in before}
        self.assertEqual(after, before)

    def test_empty_snapshot_is_harmless(self):
        empty = tempfile.mkdtemp(prefix="qcdryempty")
        self.addCleanup(lambda: shutil.rmtree(empty, True))
        self.assertEqual(deliver._snapshot_build_outputs(empty), {})
        deliver._restore_build_outputs({})  # 不得抛
        deliver._restore_build_outputs(None)

    def test_atexit_restores_after_abnormal_exit(self):
        """子进程里注册 atexit 后 sys.exit(3) —— 产物仍要被还原。"""
        before = sha(os.path.join(self.dir, "student.pdf"))
        code = (
            "import sys, os\n"
            "sys.path.insert(0, %r)\n"
            "import deliver, atexit\n"
            "p = %r\n"
            "snap = deliver._snapshot_build_outputs(p)\n"
            "atexit.register(deliver._restore_build_outputs, snap)\n"
            "open(os.path.join(p, 'student.pdf'), 'wb').write(b'%%PDF broke')\n"
            "sys.exit(3)\n" % (HERE, self.dir)
        )
        proc = subprocess.run([sys.executable, "-c", code],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertEqual(sha(os.path.join(self.dir, "student.pdf")), before,
                         "异常退出后必须还原，否则验收绑定被打成失效")


if __name__ == "__main__":
    unittest.main(verbosity=2)
