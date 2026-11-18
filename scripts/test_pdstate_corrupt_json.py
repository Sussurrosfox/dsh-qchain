# -*- coding: utf-8 -*-
"""pdstate 损坏 JSON 守卫回归测试（报告② 低9）。

旧实现三处裸 json.load（load_run / cmd_submit 的 task.json /
result.json）：文件损坏时直接抛 JSONDecodeError 原始 traceback，
进程退出码不稳定（traceback=1，与"业务失败"不可区分）；更危险的是
损坏的 run.json 在 init 路径与"文件不存在"无法区分——若被当成
缺失处理会被重建覆盖，运行契约数据静默丢失。

本测试锁定的契约：
* load_run 对损坏 run.json 抛 RunJsonError（与缺失返回 None 严格区分）；
* CLI status/init 对损坏 run.json 干净退出 rc=2、无 traceback、不覆盖文件；
* submit 对损坏 task.json 拒 rc=1（冲突类——attempt 目录不完整）；
* submit 对损坏 result.json 拒 rc=2（写作者须提交合法 result.json）；
* progress.progress_snapshot（只读工具）遇损坏 run.json 降级为无运行数据。
"""

import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pdstate  # noqa: E402
import progress  # noqa: E402

PDSTATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdstate.py")

CORRUPT = "{ this is not json"


def _cli(pdir, *args):
    """跑 pdstate.py 子进程，返回 (rc, stdout+stderr)。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run(
        [sys.executable, "-X", "utf8", PDSTATE, str(pdir)] + list(args),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _project(tmp_path):
    """最小工程：main.tex 引一个 sec1 切片。"""
    pdir = str(tmp_path / "self")
    os.makedirs(pdir, exist_ok=True)
    with open(os.path.join(pdir, "main.tex"), "w", encoding="utf-8") as f:
        f.write("\\documentclass{article}\\begin{document}"
                "\\input{sec1}\\end{document}\n")
    return pdir


def test_load_run_corrupt_raises_and_differs_from_missing(tmp_path):
    pdir = _project(tmp_path)
    os.makedirs(os.path.join(pdir, ".pd"), exist_ok=True)
    run_path = os.path.join(pdir, ".pd", "run.json")

    # 缺失：返回 (None, path)
    assert pdstate.load_run(pdir) == (None, run_path)
    # 损坏：抛 RunJsonError（绝不返回 None——那会让 init 走重建覆盖）
    with open(run_path, "w", encoding="utf-8") as f:
        f.write(CORRUPT)
    with pytest.raises(pdstate.RunJsonError):
        pdstate.load_run(pdir)


def test_cli_status_on_corrupt_run_json_clean_exit(tmp_path):
    pdir = _project(tmp_path)
    os.makedirs(os.path.join(pdir, ".pd"), exist_ok=True)
    run_path = os.path.join(pdir, ".pd", "run.json")
    with open(run_path, "w", encoding="utf-8") as f:
        f.write(CORRUPT)

    rc, out = _cli(pdir, "status")
    assert rc == 2, out
    assert "Traceback" not in out, "损坏 JSON 不得以原始 traceback 暴露"
    assert "损坏" in out


def test_cli_init_on_corrupt_run_json_refuses_overwrite(tmp_path):
    pdir = _project(tmp_path)
    os.makedirs(os.path.join(pdir, ".pd"), exist_ok=True)
    run_path = os.path.join(pdir, ".pd", "run.json")
    with open(run_path, "w", encoding="utf-8") as f:
        f.write(CORRUPT)

    rc, out = _cli(pdir, "init")
    assert rc == 2, out
    assert "Traceback" not in out
    assert "损坏" in out
    # 损坏文件原样保留：init 不得把损坏当成缺失走重建覆盖
    with open(run_path, encoding="utf-8") as f:
        assert f.read() == CORRUPT


def test_submit_rejects_corrupt_result_json(tmp_path):
    pdir = _project(tmp_path)
    assert _cli(pdir, "init")[0] == 0
    assert _cli(pdir, "mark", "sec1", "ready")[0] == 0
    assert _cli(pdir, "start", "sec1")[0] == 0

    run = pdstate.load_run(pdir)[0]
    aid = run["tasks"]["sec1"]["current_attempt"]
    rj = os.path.join(pdir, ".pd", "candidates", "sec1",
                      "attempt-%04d" % aid, "result.json")
    assert os.path.isfile(os.path.join(os.path.dirname(rj), "task.json"))
    with open(rj, "w", encoding="utf-8") as f:
        f.write(CORRUPT)

    rc, out = _cli(pdir, "submit", "sec1")
    assert rc == 2, out
    assert "result.json 损坏" in out
    assert "Traceback" not in out
    # 损坏结果不得推进任务状态
    assert pdstate.load_run(pdir)[0]["tasks"]["sec1"]["status"] == "running"


def test_submit_rejects_corrupt_task_json(tmp_path):
    pdir = _project(tmp_path)
    assert _cli(pdir, "init")[0] == 0
    assert _cli(pdir, "mark", "sec1", "ready")[0] == 0
    assert _cli(pdir, "start", "sec1")[0] == 0

    run = pdstate.load_run(pdir)[0]
    aid = run["tasks"]["sec1"]["current_attempt"]
    tj = os.path.join(pdir, ".pd", "candidates", "sec1",
                      "attempt-%04d" % aid, "task.json")
    with open(tj, "w", encoding="utf-8") as f:
        f.write(CORRUPT)

    rc, out = _cli(pdir, "submit", "sec1")
    assert rc == 1, out
    assert "损坏" in out
    assert "Traceback" not in out


def test_progress_snapshot_degrades_on_corrupt_run_json(tmp_path):
    pdir = _project(tmp_path)
    os.makedirs(os.path.join(pdir, ".pd"), exist_ok=True)
    with open(os.path.join(pdir, ".pd", "run.json"), "w",
              encoding="utf-8") as f:
        f.write(CORRUPT)

    # 只读快照工具不得因 run.json 损坏崩溃：降级为无运行数据
    snap = progress.progress_snapshot(pdir)
    assert isinstance(snap, dict)
