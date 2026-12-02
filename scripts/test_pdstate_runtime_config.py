# -*- coding: utf-8 -*-
"""config.yaml 双语义解耦回归测试（D3 / B1 / B2）。

pdstate 把 config.yaml 计入冻结输入摘要（TASK_INPUT_FILES），而
agent_dispatch 子系统又按官方注释把它当**运行时可调**——同一文件两套语义
导致「改一行派发参数」作废所有在途候选。本测试锁定修复后的语义：

* B1 运行时键（agent_dispatch / 并发 / 预算 …）变化 → 输入摘要**不变**；
* B2 内容键（main_title / delivery_profile …）变化 → 摘要**变**；
* D3 归一化口径是可重入的：再剥一次（键已删）不应再变；
* overrides 只换内容口径、不增删条目，路径缺失时一律记 None。

WP-14 追加：``pdstate.py contract`` 只读子命令——在合成 checkpoint 库上
断言能解析出冻结 execution_config 与 limits_source，且对 self/.pd 零写入。
"""

import os
import sys


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pdstate  # noqa: E402


def _snapshot(tmp_path, cfg_text, **extra_sources):
    """落盘 config.yaml + 其余基线来源，返回 (pdir, task_id, paths)。"""
    pdir = str(tmp_path / "self")
    os.makedirs(pdir, exist_ok=True)
    with open(os.path.join(pdir, "config.yaml"), "w", encoding="utf-8") as f:
        f.write(cfg_text)
    written = {"config.yaml"}
    for name, text in extra_sources.items():
        with open(os.path.join(pdir, name), "w", encoding="utf-8") as f:
            f.write(text)
        written.add(name)
    paths = [os.path.join(pdir, n) for n in sorted(written)]
    return pdir, paths


def test_runtime_keys_excluded_from_digest(tmp_path):
    """B1：只改运行时键 → 输入摘要不变（不再误标 stale）。"""
    base_cfg = (
        "main_title: 对称群\n"
        "delivery_profile: self_study\n"
        "agent_dispatch:\n"
        "  model_map:\n"
        "    T2: {provider: scnet, model: SCNet-Max}\n"
        "agent_max_concurrency: 0\n"
    )
    other_cfg = (
        "main_title: 对称群\n"
        "delivery_profile: self_study\n"
        "agent_dispatch:\n"
        "  model_map:\n"
        "    T4: {provider: our-free-model, model: combo:recommended-free}\n"
        "agent_max_concurrency: 8\n"
        "repair_per_scope_limit: 12\n"
        "agent_timeout_seconds: 900\n"
    )
    pdir1, paths1 = _snapshot(tmp_path / "a", base_cfg, source_map="# map\n")
    pdir2, paths2 = _snapshot(tmp_path / "b", other_cfg, source_map="# map\n")

    d1 = pdstate.digest_task_inputs(paths1)[0]
    d2 = pdstate.digest_task_inputs(paths2)[0]
    assert d1 == d2, "运行时键不得影响冻结输入摘要"


def test_content_keys_change_digest(tmp_path):
    """B2：内容键变化 → 摘要必须变化（受审输入未被静默冻结）。"""
    cfg_a = "main_title: 对称群\nagent_max_concurrency: 0\n"
    cfg_b = "main_title: 交错群\nagent_max_concurrency: 0\n"
    pdir1, paths1 = _snapshot(tmp_path / "a", cfg_a)
    pdir2, paths2 = _snapshot(tmp_path / "b", cfg_b)

    assert (pdstate.digest_task_inputs(paths1)[0]
            != pdstate.digest_task_inputs(paths2)[0])


def test_runtime_agnostic_bytes_is_idempotent_and_prefixed(tmp_path):
    """D3：剥离后字节再剥离不变；带前缀与正常序列化。"""
    cfg = (
        "agent_dispatch: {model_map: {T2: {provider: scnet}}}\n"
        "repair_per_scope_limit: 4\n"
        "max_student_pages: 6\n"
        "main_title: 对称群\n"
    )
    pdir = tmp_path / "self"
    os.makedirs(pdir, exist_ok=True)
    cfg_path = pdir / "config.yaml"
    cfg_path.write_text(cfg, encoding="utf-8")

    first = pdstate.config_runtime_agnostic_bytes(str(cfg_path))
    assert first.startswith(b"config.yaml#runtime-agnostic\n")
    assert b"agent_dispatch" not in first
    assert b"repair_per_scope_limit" not in first
    assert b"main_title" in first

    # 再剥一次（键已被删）：归一化口径稳定（JSON 是合法 YAML）
    prefix = b"config.yaml#runtime-agnostic\n"
    stripped = pdir / "stripped.yaml"
    stripped.write_text(first[len(prefix):].decode("utf-8"), encoding="utf-8")
    assert pdstate.config_runtime_agnostic_bytes(str(stripped)) == first


def test_malformed_config_falls_back_to_raw_bytes(tmp_path):
    """非映射 / 坏 YAML / 不可读 → 返回 None（退回整文件口径，宁可误 stale）。"""
    pdir = tmp_path / "self"
    os.makedirs(pdir, exist_ok=True)
    bad = pdir / "config.yaml"
    bad.write_text("- just\n- a\n- list\n", encoding="utf-8")
    assert pdstate.config_runtime_agnostic_bytes(str(bad)) is None
    assert pdstate.config_runtime_agnostic_bytes(str(pdir / "missing.yaml")) is None


def test_overrides_do_not_change_entry_count_or_paths(tmp_path):
    """overrides 只换单文件内容口径：条目集合与路径不变。"""
    import evidence  # noqa: E402

    pdir, paths = _snapshot(tmp_path, "main_title: x\n", source_map="# map\n")
    base_digest, base_entries = evidence.digest_paths(paths)
    cfg_path = os.path.join(pdir, "config.yaml")
    over_digest, over_entries = evidence.digest_paths(
        paths, {cfg_path: b"replaced content"})
    assert base_digest != over_digest
    assert [e["path"] for e in base_entries] == [e["path"] for e in over_entries]
    cfg_entry = [e for e in over_entries if e["path"].endswith("config.yaml")][0]
    assert cfg_entry["sha256"] == evidence.sha256_bytes(b"replaced content")

    # 缺失路径带 override 也不放行：仍记 None
    missing = os.path.join(pdir, "nope.yaml")
    _, entries = evidence.digest_paths([missing], {missing: b"x"})
    assert entries[0]["sha256"] is None


def test_runtime_agnostic_bytes_survives_missing_yaml(tmp_path, monkeypatch):
    """PyYAML 不可用时不得崩：退回整文件口径（None）。"""
    import builtins  # noqa: E402

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("no yaml here")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "yaml", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    pdir = tmp_path / "self"
    os.makedirs(pdir, exist_ok=True)
    cfg = pdir / "config.yaml"
    cfg.write_text("main_title: x\n", encoding="utf-8")
    assert pdstate.config_runtime_agnostic_bytes(str(cfg)) is None


# ---------------------------------------------------------------------------
# WP-14：contract 只读子命令（冻结契约 + 生效限额 + ops-override 可观测）
# ---------------------------------------------------------------------------

_EC = {
    "pedagogy_policy": "advisory", "budget_policy": "advisory",
    # 旧检查点冻结的执行契约里还留着已废弃的 require_classroom_plan（3.5.0
    # 删除课堂教案组件）；读回时按"冻结键过滤"忽略，这里刻意保留以覆盖该路径。
    "require_classroom_plan": False, "writer_batch_max_sections": 2,
    "writer_batch_max_source_chars": 16000, "agent_prompt_max_chars": 32000,
    "repair_max_per_scope": 2, "repair_max_total": 6,
}
_DIGEST = "sha256:" + "ab" * 32
_FROZEN_AT = "2026-11-18T23:33:53+00:00"


def _pack(value):
    """与 SqliteSaver 同语义编码（msgpack → ormsgpack 兜底）。"""
    try:
        import msgpack
        return msgpack.packb(value, use_bin_type=True)
    except ImportError:
        import ormsgpack
        return ormsgpack.packb(value)


def _tree_snapshot(root):
    """整棵目录树的文件相对路径集合（零写入断言用）。"""
    out = set()
    for base, _dirs, files in os.walk(str(root)):
        for name in files:
            out.add(os.path.relpath(os.path.join(base, name), str(root)))
    return out


def _contract_fixture(tmp_path, *, ops=None, intent_contract=True):
    """合成最小但保真（同 SqliteSaver SCHEMA 列）的 checkpoint 库 + self 工作区。

    布局复刻真实工作区：proj/self/.pd/（+ 可选 ops-override）、
    proj/.langgraph/courseware_checkpoints.sqlite。不依赖 langgraph——
    只按 writes 表的真实列与 value_type 语义直插行。
    """
    import json
    import sqlite3

    proj = tmp_path / "proj"
    self_dir = proj / "self"
    os.makedirs(str(self_dir / ".pd"), exist_ok=True)
    db_path = proj / ".langgraph" / "courseware_checkpoints.sqlite"
    os.makedirs(str(db_path.parent), exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE writes ("
        "thread_id TEXT, checkpoint_ns TEXT, checkpoint_id TEXT, task_id TEXT,"
        " idx INTEGER, channel TEXT, value_type TEXT, value BLOB, task_path TEXT,"
        " PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx))")

    def add(channel, value, vtype="msgpack", blob=None):
        add.i += 1
        conn.execute(
            "INSERT INTO writes VALUES (?,?,?,?,?,?,?,?,?)",
            ("qchain_session", "", "cp1", "t", add.i, channel, vtype,
             blob if blob is not None else _pack(value), ""))
    add.i = 0

    if intent_contract:
        add("intent_contract", {
            "schema_version": 2, "title": "LA 合成工坊",
            "frozen_at": _FROZEN_AT, "digest": _DIGEST,
            "execution_config": dict(_EC),
        })
    # 顶层 execution_config 先写 1/1（旧差分）再写冻结值 2/6：
    # later-wins 合并必须取最后写入的 2/6
    add("execution_config", dict(_EC, repair_max_per_scope=1,
                                 repair_max_total=1))
    add("execution_config", dict(_EC))
    add("execution_profile", "legacy")
    add("self_dir", str(self_dir))
    add("repair_per_scope_limit", None, vtype="null", blob=b"")
    add("repair_total_limit", None, vtype="null", blob=b"")
    # 子图分支通道：SQL 必须忽略，不得污染主线合并
    add("branch:to:fake", {"intent_contract": "毒值"})
    # pickle 姿态（未知 value_type）：解码器拒绝 → 计入跳过行
    add("poison", "x", vtype="pickle", blob=b"\x80\x03junk")
    conn.commit()
    conn.close()

    if ops is not None:
        (self_dir / ".pd" / "repair-ops-override.json").write_text(
            json.dumps(ops, ensure_ascii=False), encoding="utf-8")
    return str(proj), str(self_dir), str(db_path)


def _run_contract(proj):
    import argparse

    return pdstate.cmd_contract(
        proj, argparse.Namespace(db=None, thread_id="qchain_session",
                                 show=True))


def test_contract_reads_frozen_contract_and_ops_override(tmp_path, capsys):
    """contract：合并通道还原冻结契约；ops-override 在场 → 生效 3/12。"""
    proj, self_dir, db_path = _contract_fixture(
        tmp_path, ops={"repair_per_scope_limit": 3, "repair_total_limit": 12,
                       "approved_by": "老师", "reason": "教学需要",
                       "applied_at": "2026-11-19T11:58:30+08:00"})
    before = _tree_snapshot(proj)
    code = _run_contract(proj)
    out = capsys.readouterr().out
    assert code == 0
    # ops_override 在场即覆盖一切下层（含冻结的 2/6）
    assert "limits_source=ops_override" in out
    assert "per_scope=3, total=12" in out
    assert "repair_per_scope_limit=3, repair_total_limit=12" in out
    # ① 冻结契约展示：digest / frozen_at / execution_config 全量
    assert _DIGEST in out
    assert _FROZEN_AT in out
    assert '"repair_max_per_scope": 2' in out
    assert '"repair_max_total": 6' in out
    # 未知类型（pickle 姿态）单行跳过且计数可观测；分支通道被 SQL 过滤
    assert "跳过 1 行" in out
    assert "毒值" not in out
    # 纯只读：整棵目录树文件集合不变（含 .pd 与 .langgraph）
    assert _tree_snapshot(proj) == before


def test_contract_limits_fall_back_to_frozen_without_ops(tmp_path, capsys):
    """无 ops-override → limits_source=frozen，later-wins 取最后写入的 2/6。"""
    proj, self_dir, db_path = _contract_fixture(tmp_path, ops=None)
    before = _tree_snapshot(proj)
    code = _run_contract(proj)
    out = capsys.readouterr().out
    assert code == 0
    assert "limits_source=frozen" in out
    # execution_config 通道先写 1/1、后写 2/6：生效必须是 2/6（不是 1/1）
    assert "per_scope=2, total=6" in out
    assert "不在场" in out
    assert _tree_snapshot(proj) == before


def test_contract_without_contract_channel_or_run_json(tmp_path, capsys):
    """无 intent_contract 通道、无 run.json：仍退出 0（contract 不读 run.json）。"""
    proj, self_dir, db_path = _contract_fixture(
        tmp_path, ops=None, intent_contract=False)
    assert not os.path.exists(os.path.join(self_dir, ".pd", "run.json"))
    before = _tree_snapshot(proj)
    code = _run_contract(proj)
    out = capsys.readouterr().out
    assert code == 0
    assert "未冻结" in out
    # 顶层 execution_config 仍在 → 限额按冻结块解释
    assert "limits_source=frozen" in out
    assert _tree_snapshot(proj) == before


def test_contract_subcommand_cli_wiring(tmp_path, capsys, monkeypatch):
    """argparse 注册与分流：`pdstate.py <proj> contract --show` 全链路可直达。"""
    proj, self_dir, db_path = _contract_fixture(tmp_path, ops=None)
    before = _tree_snapshot(proj)
    monkeypatch.setattr(sys, "argv", ["pdstate.py", proj, "contract", "--show"])
    code = pdstate.main()
    out = capsys.readouterr().out
    assert code == 0
    assert "limits_source=frozen" in out
    # CLI 全链路同样零写入
    assert _tree_snapshot(proj) == before
