# -*- coding: utf-8 -*-
"""P8 缺陷 B：pdstate.py status 的参数缺省与友好提示回归测试。

生产事故背景：``python scripts/pdstate.py <self> status --thread-id qchain_session``
在旧实现上直接 argparse 崩掉——``status`` 子命令没有声明 ``--thread-id``/
``--db``，而文档、recover/contract/explain 一律以 ``qchain_session`` 为缺省，
用户按文档写就撞「unrecognized arguments」，只能靠读源码自救；反过来，检查点
thread 不存在时又不能把 traceback 甩给用户。

本测试锁定的契约：
* ``status`` 吃下 ``--thread-id``/``--db``（与 contract/explain 同缺省）；
* thread 存在 → 报行数；不存在 → 报「未找到 thread=<x> 的检查点；现有
  thread：…（用 --thread-id 指定）」；库定位不到/不可读 → 说明原因后仍然
  返回 run.json 摘要（rc=0，绝不 traceback）；
* 仍然只读：整棵目录树的文件集合在 status 前后完全一致；
* 参数校验不放松：未知选项照样 rc=2（argparse 语义不变）。
"""

import os
import sqlite3
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PDSTATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdstate.py")


def _cli(pdir, *args):
    """跑 pdstate.py 子进程，返回 (rc, stdout+stderr)。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run(
        [sys.executable, "-X", "utf8", PDSTATE, str(pdir)] + list(args),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _project(tmp_path, with_db=False, threads=None):
    """最小工程：<tmp>/proj/self 带 main.tex（init 据此切出 sec1 任务）。

    with_db=True 时另在 <tmp>/proj/self/.langgraph/ 造合成检查点库
    （同 SqliteSaver 的 writes 表列；本测试不解码 value，故不 pack msgpack）。
    """
    proj = tmp_path / "proj"
    self_dir = proj / "self"
    os.makedirs(str(self_dir / ".pd"), exist_ok=True)
    with open(str(self_dir / "main.tex"), "w", encoding="utf-8") as fh:
        fh.write("\\documentclass{article}\\begin{document}"
                 "\\input{sec1}\\end{document}\n")
    db_path = None
    if with_db:
        db_path = self_dir / ".langgraph" / "courseware_checkpoints.sqlite"
        os.makedirs(str(db_path.parent), exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "CREATE TABLE writes ("
                "thread_id TEXT, checkpoint_ns TEXT, checkpoint_id TEXT,"
                " task_id TEXT, idx INTEGER, channel TEXT, value_type TEXT,"
                " value BLOB, task_path TEXT,"
                " PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id,"
                " task_id, idx))")
            for tid, n in (threads or {}).items():
                for i in range(n):
                    conn.execute(
                        "INSERT INTO writes VALUES (?,?,?,?,?,?,?,?,?)",
                        (tid, "", "cp1", "t", i, "stage", "json",
                         b'"RUNNING"', ""))
            conn.commit()
        finally:
            conn.close()
    return str(proj), str(self_dir), (str(db_path) if db_path else None)


def _inited(tmp_path, **kw):
    """建工程并跑一次 init，返回 (pdir, db_path, out)。"""
    proj, self_dir, db_path = _project(tmp_path, **kw)
    rc, out = _cli(self_dir, "init")
    assert rc == 0, out
    assert os.path.isfile(os.path.join(self_dir, ".pd", "run.json")), out
    return self_dir, db_path, out


def _snapshot(root):
    """整棵目录树的文件相对路径集合（零写入断言用）。"""
    out = set()
    for base, _dirs, files in os.walk(str(root)):
        for name in files:
            out.add(os.path.relpath(os.path.join(base, name), str(root)))
    return out


# ---------------------------------------------------------------------------
# ① 参数缺省：--thread-id/--db 不再 argparse 崩
# ---------------------------------------------------------------------------

def test_status_accepts_thread_id_and_db_flags(tmp_path):
    pdir, db_path, _ = _inited(tmp_path, with_db=True,
                               threads={"qchain_session": 2})
    rc, out = _cli(pdir, "status", "--thread-id", "qchain_session",
                   "--db", db_path)
    assert rc == 0, out
    assert "unrecognized arguments" not in out, "status 必须吃下 --thread-id/--db"
    assert "Traceback" not in out
    assert "[pdstate] run_id=" in out
    assert "[pdstate] 状态计数:" in out


def test_status_default_thread_is_qchain_session(tmp_path):
    """不传 --thread-id 时按 qchain_session 口径查（与 recover/contract 同缺省）。"""
    pdir, db_path, _ = _inited(tmp_path, with_db=True,
                               threads={"qchain_session": 3})
    rc, out = _cli(pdir, "status", "--db", db_path)
    assert rc == 0, out
    assert "thread=qchain_session" in out, out
    assert "3 行通道写入" in out, out
    assert "未找到" not in out


def test_status_help_lists_flags(tmp_path):
    proj, self_dir, _db = _project(tmp_path)
    rc, out = _cli(self_dir, "status", "--help")
    assert rc == 0, out
    assert "--thread-id" in out
    assert "--db" in out


def test_status_still_rejects_unknown_option(tmp_path):
    """参数兼容不等于放松校验：未知选项照样 argparse rc=2。"""
    proj, self_dir, _db = _project(tmp_path)
    rc, out = _cli(self_dir, "status", "--no-such-flag")
    assert rc == 2, out
    assert "no-such-flag" in out


# ---------------------------------------------------------------------------
# ② thread 不存在 / 库不存在 / 库不可读：人话提示，绝不 traceback
# ---------------------------------------------------------------------------

def test_status_missing_thread_lists_existing_threads(tmp_path):
    pdir, db_path, _ = _inited(tmp_path, with_db=True,
                               threads={"legacy_thread": 2})
    rc, out = _cli(pdir, "status", "--thread-id", "ghost_thread",
                   "--db", db_path)
    assert rc == 0, out
    assert "Traceback" not in out, out
    assert "未找到 thread=ghost_thread 的检查点" in out, out
    assert "现有 thread：" in out, out
    assert "legacy_thread" in out, out
    assert "（用 --thread-id 指定）" in out, out
    # run.json 摘要不因检查点缺席而消失
    assert "[pdstate] 状态计数:" in out, out


def test_status_missing_db_is_friendly_not_traceback(tmp_path):
    pdir, _db, _ = _inited(tmp_path)  # 故意不造检查点库
    rc, out = _cli(pdir, "status")
    assert rc == 0, out
    assert "Traceback" not in out, out
    assert "未定位到检查点库" in out, out
    assert "仅显示 run.json 摘要" in out, out
    assert "--db" in out
    assert "[pdstate] 状态计数:" in out, out


def test_status_explicit_missing_db_is_friendly(tmp_path):
    pdir, _db, _ = _inited(tmp_path)
    bogus = os.path.join(str(tmp_path), "nope.sqlite")
    rc, out = _cli(pdir, "status", "--db", bogus)
    assert rc == 0, out
    assert "Traceback" not in out, out
    assert "未定位到检查点库" in out, out
    assert "检查点数据库不存在" in out, out


def test_status_db_without_writes_table_is_friendly(tmp_path):
    """空库/异种库：报「读检查点库失败」，不把 sqlite 异常抛成 traceback。"""
    pdir, _db, _ = _inited(tmp_path)
    empty_db = os.path.join(str(tmp_path), "empty.sqlite")
    conn = sqlite3.connect(empty_db)
    conn.execute("CREATE TABLE unrelated (x INTEGER)")
    conn.commit()
    conn.close()

    rc, out = _cli(pdir, "status", "--db", empty_db)
    assert rc == 0, out
    assert "Traceback" not in out, out
    assert "读检查点库失败" in out, out
    assert "[pdstate] 状态计数:" in out, out


# ---------------------------------------------------------------------------
# ③ 仍然只读：status 前后文件集合完全一致（含检查点库不多出 -wal/-shm）
# ---------------------------------------------------------------------------

def test_status_is_read_only(tmp_path):
    pdir, db_path, _ = _inited(tmp_path, with_db=True,
                               threads={"qchain_session": 1})
    before = _snapshot(tmp_path)
    rc, out = _cli(pdir, "status", "--db", db_path)
    assert rc == 0, out
    assert "1 行通道写入" in out, out
    assert _snapshot(tmp_path) == before, "status 必须零写入（不建 -wal/-shm/快照文件）"
