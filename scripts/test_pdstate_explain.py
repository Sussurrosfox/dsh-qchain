# -*- coding: utf-8 -*-
"""WP-12：pdstate.py explain 只读现场观测回归测试。

生产事故背景：LangGraph 检查点是 channel-delta 存储，latest 快照常见
stage=null 假象（branch:to:* 不可解码 msgpack、通道值是标量非嵌套、
later-wins 按 rowid）——每次 HALT 都要精读 8 个模块 + 手写 dump_halt.py
才知道「停在哪、为什么、怎么办」。explain 把它泛化为一条只读命令。
本测试在合成最小检查点库（同 SqliteSaver SCHEMA 列）上锁定：

* 多 checkpoint 通道差分 later-wins 合并（同 channel 后写覆盖前写）；
* HALT 现场：stage/routing_action/error_message + repair_halt 预算
  （charged vs 限额 + limits_source）+ 挂起派发单 id（dict 形态）；
* branch:to:* 子图分支通道被忽略，不污染主线合并；
* --json 落 .pd/state-explain.json 且字段齐（与文本同一份摘要）；
* DB 缺失 → 明确报错 + 退出码 2，且对现场零写入；
* msgpack/json/null/bytes/pickle 各解码路径各归其位；
* ops-override / 最近恢复台账 / 占位废件连败台账的在场解释；
* CLI 注册（main 分流在 run.json 装载前：无 run.json 也能 explain）。
"""

import argparse
import itertools
import json
import os
import sqlite3
import sys

import msgpack
import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pdstate  # noqa: E402


def _pack(value):
    return msgpack.packb(value, use_bin_type=True)


def _mk_proj(tmp_path, with_db=True, name="proj"):
    """合成工作区：<name>/self/.pd（+ 可选 <name>/.langgraph 检查点库）。"""
    proj = tmp_path / name
    self_dir = proj / "self"
    os.makedirs(str(self_dir / ".pd"), exist_ok=True)
    db_path = None
    if with_db:
        db_path = proj / ".langgraph" / "courseware_checkpoints.sqlite"
        os.makedirs(str(db_path.parent), exist_ok=True)
    return str(proj), str(self_dir), (str(db_path) if db_path else None)


def _open_db(db_path):
    """开库并按 SqliteSaver SCHEMA 建 writes 表；返回 (conn, add)。"""
    conn = sqlite3.connect(str(db_path))
    conn.execute("DROP TABLE IF EXISTS writes")  # 夹具语义：每次都全新库
    conn.execute(
        "CREATE TABLE writes ("
        "thread_id TEXT, checkpoint_ns TEXT, checkpoint_id TEXT, task_id TEXT,"
        " idx INTEGER, channel TEXT, value_type TEXT, value BLOB, task_path TEXT,"
        " PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx))")
    seq = itertools.count(1)

    def add(channel, value, vtype="msgpack", blob=None, checkpoint="cp1"):
        conn.execute(
            "INSERT INTO writes VALUES (?,?,?,?,?,?,?,?,?)",
            ("qchain_session", "", checkpoint, "t", next(seq), channel, vtype,
             blob if blob is not None else _pack(value), ""))

    return conn, add


def _tree_snapshot(root):
    """整棵目录树的文件相对路径集合（零写入断言用）。"""
    out = set()
    for base, _dirs, files in os.walk(str(root)):
        for name in files:
            out.add(os.path.relpath(os.path.join(base, name), str(root)))
    return out


# ---- HALT 现场合成数据（结构复刻 repair_budget.plan_repair 的 halt_ctx） ----

_HALT_CTX = {
    "scope": "sec2", "profile": "faithful_fast",
    "limits_source": "ops_override",
    "scope_attempts": 3, "total_attempts": 8,
    "per_scope_limit": 3, "total_limit": 12,
    "cause": "content", "attempts_by_cause": {"content": 3},
    "unresolved_reason": "t4_verify_acceptance 连续 REJECT，占位废件嫌疑",
    "fingerprint": "sha256:deadbeef",
    "last_artifact": {"path": "self/sec/sec2.tex", "digest": "sha256:cafe"},
    "attempts": 3,
    "attempt_states": {"sec2": {"reserved": 3, "committed": 0, "voided": 3},
                       "all": {"reserved": 8, "committed": 0, "voided": 8}},
    "halt_reason": "repair_budget_exhausted",
}

_PENDING = {
    "dispatch_id": "dsp-20261119-165500-t4_verify_acceptance",
    "stage": "T4_VERIFY_ACCEPTANCE", "role": "acceptance",
    "batch_id": "batch-3",
    "request_ref": ".pd/agent-requests/dsp-20261119-165500.json",
}

_PEDAGOGY_GATE = {
    "gate_name": "pedagogy", "status": "REJECT", "passed": False,
    "exit_code": 1, "report_path": ".pd/gates/pedagogy.json",
    "issues": [{"category": "pedagogy", "severity": "HIGH_RISK",
                "message": "对话层缺失", "hash": "h1",
                "file": "sec/sec2.tex", "line": 42}],
}

_BUDGET_GATE = {"gate_name": "budget", "status": "PASS", "passed": True,
                "exit_code": 0, "report_path": ".pd/gates/budget.json",
                "issues": []}


def _add_halt_rows(add):
    """写入一个保真 HALT 现场的通道差分（全部 msgpack）。"""
    add("stage", "HALTED")
    add("routing_action", "HALT")
    add("error_message", "t4_verify_acceptance 验收 REJECT：sec2 对话层缺失")
    add("repair_halt", dict(_HALT_CTX))
    add("pending_dispatch", dict(_PENDING))
    add("acceptance_rounds", 4)
    add("pedagogy_gate", dict(_PEDAGOGY_GATE))
    add("budget_gate", dict(_BUDGET_GATE))


def _run_explain(proj, db=None, as_json=False):
    return pdstate.cmd_explain(
        proj, argparse.Namespace(db=db, thread_id="qchain_session",
                                 json=as_json))


def _write_ops(self_dir, per=3, total=12):
    payload = {"repair_per_scope_limit": per, "repair_total_limit": total,
               "approved_by": "老师", "reason": "教学需要",
               "applied_at": "2026-11-19T11:58:30+08:00"}
    path = os.path.join(str(self_dir), ".pd", "repair-ops-override.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    return path


def _write_recoveries(self_dir):
    rec_dir = os.path.join(str(self_dir), ".pd", "recoveries")
    os.makedirs(rec_dir, exist_ok=True)
    old = {"action": "relax_budget", "approved_by": "老师",
           "applied": True}
    with open(os.path.join(rec_dir, "20261119-120000-relax_budget.json"),
              "w", encoding="utf-8") as fh:
        json.dump(old, fh, ensure_ascii=False)
    latest = {"action": "reroute_to", "approved_by": "老师",
              "reason": "验收卡死，重路由",
              "before_stage": "HALTED", "as_node": "t2_dispatch_check",
              "applied": True, "dry_run": False,
              "next": "t2_dispatch_check"}
    with open(os.path.join(rec_dir, "20261119-165559-reroute_to.json"),
              "w", encoding="utf-8") as fh:
        json.dump(latest, fh, ensure_ascii=False)
    return rec_dir


# ---------------------------------------------------------------------------
# ① 正常快照合并：多 checkpoint 通道差分，同 channel later-wins
# ---------------------------------------------------------------------------

def test_explain_merges_channel_deltas_later_wins(tmp_path, capsys):
    """同一 channel 跨 checkpoint 后写覆盖前写；旧值不得出现在摘要。"""
    proj, _self, db_path = _mk_proj(tmp_path)
    conn, add = _open_db(db_path)
    add("stage", "T1_MAPPED", checkpoint="cp1")
    add("error_message", "sec1 旧错误", checkpoint="cp1")
    add("stage", "T3_CHECKS_PENDING", checkpoint="cp2")
    add("error_message", "sec2 结构门禁 REJECT", checkpoint="cp2")
    add("routing_action", "GOTO_T3_CHECKS", checkpoint="cp2")
    conn.commit()
    conn.close()

    before = _tree_snapshot(tmp_path)
    rc = _run_explain(proj)
    out = capsys.readouterr().out
    assert rc == 0
    assert "[pdstate] stage=T3_CHECKS_PENDING" in out
    assert "routing_action=GOTO_T3_CHECKS" in out
    assert "error_message: sec2 结构门禁 REJECT" in out
    assert "按写入顺序合并 5 行通道写入" in out
    # 前写值必须被 later-wins 覆盖，不得泄露进摘要
    assert "T1_MAPPED" not in out
    assert "旧错误" not in out
    # 未熔断、无门禁：对应小节给出明确「无」而不是缺行
    assert "无（未熔断或该 thread 未写 repair_halt 通道）" in out
    assert "无任何 *_gate 通道写入" in out
    assert _tree_snapshot(tmp_path) == before  # 零写入


# ---------------------------------------------------------------------------
# ② HALT 现场：预算 charged vs 限额 + 熔断原因 + 挂起派发单
# ---------------------------------------------------------------------------

def test_explain_halt_scene_budget_and_cause(tmp_path, capsys):
    """stage=HALTED + repair_halt：预算/limits_source/原因/派发单全打印。"""
    proj, self_dir, db_path = _mk_proj(tmp_path)
    conn, add = _open_db(db_path)
    _add_halt_rows(add)
    conn.commit()
    conn.close()

    rc = _run_explain(proj)
    out = capsys.readouterr().out
    assert rc == 0
    assert "[pdstate] stage=HALTED  routing_action=HALT" in out
    assert "error_message: t4_verify_acceptance 验收 REJECT" in out
    assert "halt_reason=repair_budget_exhausted（scope=sec2, cause=content）" in out
    assert "预算: scope 3/3, 全局 8/12（limits_source=ops_override, " \
           "profile=faithful_fast）" in out
    assert "unresolved_reason: t4_verify_acceptance 连续 REJECT" in out
    assert "fingerprint: sha256:deadbeef" in out
    # 挂起派发单：dict 形态 → id + 关键字段
    assert "dsp-20261119-165500-t4_verify_acceptance（dict 形态，" \
           "stage=T4_VERIFY_ACCEPTANCE" in out
    assert "request_ref=.pd/agent-requests/dsp-20261119-165500.json" in out
    assert "③ acceptance_rounds: 4" in out
    # 门禁：状态 + 首条错误（severity + message）
    assert "pedagogy_gate: REJECT（首条: HIGH_RISK 对话层缺失）" in out
    assert "budget_gate: PASS" in out

    # total_limit=None（legacy 无上限）的显示分支
    conn, add = _open_db(db_path)
    _add_halt_rows(add)
    add("repair_halt", dict(_HALT_CTX, total_limit=None), checkpoint="cp2")
    conn.commit()
    conn.close()
    rc = _run_explain(proj)
    out = capsys.readouterr().out
    assert rc == 0
    assert "全局 8/无上限" in out


# ---------------------------------------------------------------------------
# ③ branch:to:* 忽略：子图分支通道不污染主线合并
# ---------------------------------------------------------------------------

def test_explain_ignores_branch_to_channels(tmp_path, capsys):
    """branch:to:* 通道被 SQL 过滤：毒值不出现、行数不计入。"""
    proj, _self, db_path = _mk_proj(tmp_path)
    conn, add = _open_db(db_path)
    add("stage", "HALTED", checkpoint="cp1")
    add("branch:to:repair_await", {"stage": "毒值占位"}, checkpoint="cp2")
    add("branch:to:t2_plan_dispatch", "HALTED 毒值", checkpoint="cp2")
    add("branch:to:fake", "毒值", vtype="json",
        blob=json.dumps("毒值").encode("utf-8"), checkpoint="cp3")
    conn.commit()
    conn.close()

    rc = _run_explain(proj)
    out = capsys.readouterr().out
    assert rc == 0
    assert "[pdstate] stage=HALTED" in out
    assert "毒值" not in out  # 三种 value_type 的 branch 通道全部不可见
    # 分支行不计入合并行数（只统计非 branch 通道）
    assert "按写入顺序合并 1 行通道写入" in out


# ---------------------------------------------------------------------------
# ④ --json 落盘且字段齐（与文本同一份摘要）
# ---------------------------------------------------------------------------

def test_explain_json_snapshot_fields(tmp_path, capsys):
    """--json → .pd/state-explain.json；字段齐、值正确、只多这一个文件。"""
    proj, self_dir, db_path = _mk_proj(tmp_path)
    conn, add = _open_db(db_path)
    _add_halt_rows(add)
    conn.commit()
    conn.close()
    _write_ops(self_dir)
    _write_recoveries(self_dir)
    junk_path = os.path.join(str(self_dir), ".pd",
                             "acceptance-junk-retries.json")
    with open(junk_path, "w", encoding="utf-8") as fh:
        json.dump({"sec5": 2}, fh, ensure_ascii=False)

    before = _tree_snapshot(tmp_path)
    rc = _run_explain(proj, as_json=True)
    out = capsys.readouterr().out
    assert rc == 0
    snap_rel = os.path.join("proj", "self", ".pd", "state-explain.json")
    assert _tree_snapshot(tmp_path) - before == {snap_rel}  # 只多快照文件
    assert "观测快照已落盘" in out

    with open(os.path.join(str(tmp_path), snap_rel), encoding="utf-8") as fh:
        info = json.load(fh)
    for key in ("schema_version", "generated_at", "self_dir", "db_path",
                "thread_id", "merge", "stage", "routing_action",
                "error_message", "repair_halt", "pending_dispatch",
                "acceptance_rounds", "gates", "ops_override",
                "latest_recovery", "acceptance_junk_streaks"):
        assert key in info, "快照缺字段: %s" % key
    assert info["stage"] == "HALTED"
    assert info["routing_action"] == "HALT"
    assert info["thread_id"] == "qchain_session"
    assert info["merge"] == {"rows": 8, "skipped": 0}
    assert info["repair_halt"]["halt_reason"] == "repair_budget_exhausted"
    assert info["repair_halt"]["scope_attempts"] == 3
    assert info["repair_halt"]["per_scope_limit"] == 3
    assert info["pending_dispatch"]["form"] == "dict"
    assert info["pending_dispatch"]["id"] == \
        "dsp-20261119-165500-t4_verify_acceptance"
    assert info["acceptance_rounds"] == 4
    assert set(info["gates"]) == {"pedagogy_gate", "budget_gate"}
    assert info["gates"]["pedagogy_gate"]["status"] == "REJECT"
    assert info["gates"]["pedagogy_gate"]["first_issue"]["message"] == \
        "对话层缺失"
    assert info["gates"]["budget_gate"]["first_issue"] is None
    assert info["ops_override"]["present"] is True
    assert info["ops_override"]["values"]["repair_total_limit"] == 12
    assert info["latest_recovery"]["file"] == "20261119-165559-reroute_to.json"
    assert info["latest_recovery"]["record"]["action"] == "reroute_to"
    assert info["acceptance_junk_streaks"]["streaks"] == {"sec5": 2}


# ---------------------------------------------------------------------------
# ⑤ DB 缺失：明确报错 + 退出码 2，零写入
# ---------------------------------------------------------------------------

def test_explain_db_missing_exit_code(tmp_path, capsys, monkeypatch):
    """无检查点库 → 报「不存在；已查找」+ rc=2；不落任何文件。"""
    proj, _self, _db = _mk_proj(tmp_path, with_db=False)
    monkeypatch.chdir(str(tmp_path))  # 隔离 cwd 候选，保证可复现

    before = _tree_snapshot(tmp_path)
    monkeypatch.setattr(sys, "argv",
                        ["pdstate.py", proj, "explain"])
    rc = pdstate.main()
    out = capsys.readouterr().out
    assert rc == 2
    assert "[explain] 检查点数据库不存在" in out
    assert "已查找" in out
    assert "courseware_checkpoints.sqlite" in out
    assert _tree_snapshot(tmp_path) == before  # 零写入


# ---------------------------------------------------------------------------
# ⑥ 解码路径：msgpack / json / null / bytes / 未知类型各归其位
# ---------------------------------------------------------------------------

def test_explain_msgpack_json_null_decode_paths(tmp_path, capsys):
    """msgpack 解码 + 跨 value_type later-wins + null→None + 未知→跳过。"""
    proj, _self, db_path = _mk_proj(tmp_path)
    conn, add = _open_db(db_path)
    add("stage", "A")  # msgpack 路径
    add("stage", "B", vtype="json",
        blob=json.dumps("B").encode("utf-8"))  # json 路径 + later-wins
    add("routing_action", "AWAIT_HUMAN")
    add("pending_dispatch", None, vtype="null", blob=b"")  # null → None
    add("repair_halt", b"\x00\x01", vtype="bytes")  # bytes → 非 dict 降级
    add("poison", "x", vtype="pickle",
        blob=b"\x80\x03junk")  # 未知类型 → 跳过行
    conn.commit()
    conn.close()

    rc = _run_explain(proj)
    out = capsys.readouterr().out
    assert rc == 0
    assert "[pdstate] stage=B" in out  # json 后写覆盖 msgpack 前写
    assert "stage=A" not in out
    assert "routing_action=AWAIT_HUMAN" in out
    assert "无（该 thread 无挂起派发单）" in out  # null 写入 → None
    assert "在场但非 dict 形态（bytes），不入摘要" in out
    assert "跳过 1 行" in out  # pickle 行计入跳过而非毁掉整份


# ---------------------------------------------------------------------------
# ⑤/⑥ 分节：ops-override 与最近恢复台账
# ---------------------------------------------------------------------------

def test_explain_ops_override_and_recovery_ledger(tmp_path, capsys):
    """ops-override 在场解释 + recoveries 取字典序最新一条。"""
    proj, self_dir, db_path = _mk_proj(tmp_path)
    conn, add = _open_db(db_path)
    _add_halt_rows(add)
    conn.commit()
    conn.close()
    _write_ops(self_dir)
    _write_recoveries(self_dir)

    rc = _run_explain(proj)
    out = capsys.readouterr().out
    assert rc == 0
    assert "⑤ ops-override 文件:" in out
    assert "在场 → per_scope=3, total=12（批准人 老师" \
           " @ 2026-11-19T11:58:30+08:00）" in out
    assert "⑥ 最近恢复台账:" in out
    assert "20261119-165559-reroute_to.json（action=reroute_to, " \
           "批准人=老师, before_stage=HALTED, " \
           "as_node=t2_dispatch_check，已应用）" in out
    assert "next: t2_dispatch_check" in out
    assert "20261119-120000" not in out  # 旧台账不得顶替最新
    # 快照缺省时（无 ops/recoveries）的小节回退文案
    proj2, _self2, db2 = _mk_proj(tmp_path, name="proj2")
    conn, add = _open_db(db2)
    add("stage", "T2_DISPATCH")
    conn.commit()
    conn.close()
    rc = _run_explain(proj2)
    out = capsys.readouterr().out
    assert rc == 0
    assert "不在场（" in out  # ⑤：ops-override 缺席给出路径
    assert "无（.pd/recoveries 不存在或为空）" in out


# ---------------------------------------------------------------------------
# ⑦ 验收占位废件连败台账（在场/损坏/空）
# ---------------------------------------------------------------------------

def test_explain_junk_streaks_ledger(tmp_path, capsys):
    """junk 台账在场 → 逐 scope 连败 N/3；损坏/空 → 明确提示不炸。"""
    cases = [
        ('{"sec5": 2}', "sec5: 连败 2/3"),
        ("{not json", "在场但不可解析"),
        ("{}", "在场（空台账：无占位废件连败记录）"),
    ]
    for i, (payload, expect) in enumerate(cases):
        proj, self_dir, db_path = _mk_proj(tmp_path, name="proj%d" % i)
        conn, add = _open_db(db_path)
        add("stage", "HALTED")
        conn.commit()
        conn.close()
        junk_path = os.path.join(str(self_dir), ".pd",
                                 "acceptance-junk-retries.json")
        with open(junk_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
        rc = _run_explain(proj)
        out = capsys.readouterr().out
        assert rc == 0
        assert "⑦ 验收占位废件连败（熔断阈值 3）:" in out
        assert expect in out

    # 台账缺省（真实工作区当前形态）：不在场文案
    proj, _self, db_path = _mk_proj(tmp_path, name="proj_missing")
    conn, add = _open_db(db_path)
    add("stage", "HALTED")
    conn.commit()
    conn.close()
    rc = _run_explain(proj)
    out = capsys.readouterr().out
    assert rc == 0
    assert "不在场（无 acceptance-junk-retries.json 台账）" in out


# ---------------------------------------------------------------------------
# CLI 注册与 run.json 装载前分流
# ---------------------------------------------------------------------------

def test_explain_cli_wiring_zero_write_no_run_json(tmp_path, capsys,
                                                   monkeypatch):
    """main() 注册 explain 并在 run.json 装载前分流：无 run.json 也能跑。"""
    proj, _self, db_path = _mk_proj(tmp_path)
    conn, add = _open_db(db_path)
    _add_halt_rows(add)
    conn.commit()
    conn.close()
    assert not os.path.exists(os.path.join(proj, ".pd", "run.json"))
    assert not os.path.exists(os.path.join(proj, "self", ".pd",
                                           "run.json"))

    before = _tree_snapshot(tmp_path)
    monkeypatch.setattr(sys, "argv", ["pdstate.py", proj, "explain"])
    rc = pdstate.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "[pdstate] explain — 只读现场观测（不写状态、不要求 HALT）" in out
    assert "[pdstate] stage=HALTED" in out
    assert _tree_snapshot(tmp_path) == before  # 零写入（也不创建 run.json）

    # --help 注册可见：子命令与 --json 选项都在 usage 里
    monkeypatch.setattr(sys, "argv",
                        ["pdstate.py", proj, "explain", "--help"])
    with pytest.raises(SystemExit) as excinfo:
        pdstate.main()
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "explain" in out
    assert "--json" in out
    assert "--thread-id" in out


# ---------------------------------------------------------------------------
# recovery 缺席的本地兜底定位 + 显式 --db
# ---------------------------------------------------------------------------

def test_explain_local_locate_fallback_and_explicit_db(tmp_path, capsys,
                                                       monkeypatch):
    """recovery=None（无 langgraph 环境）本地等价定位；显式 --db 正/误路径。"""
    proj, _self, db_path = _mk_proj(tmp_path)
    conn, add = _open_db(db_path)
    _add_halt_rows(add)
    conn.commit()
    conn.close()

    monkeypatch.setattr(pdstate, "recovery", None)
    rc = _run_explain(proj)
    out = capsys.readouterr().out
    assert rc == 0
    assert "[pdstate] stage=HALTED" in out  # 本地兜底定位到 proj/.langgraph

    rc = _run_explain(proj, db=db_path)  # 显式 --db 指到真实库
    out = capsys.readouterr().out
    assert rc == 0
    assert "[pdstate] stage=HALTED" in out, "显式 --db 必须真的读到 HALT 现场"
    assert "HALT" in out

    rc = _run_explain(proj, db=str(tmp_path / "nope.sqlite"))
    out = capsys.readouterr().out
    assert rc == 2
    assert "[explain] 检查点数据库不存在" in out
    assert "nope.sqlite" in out
