#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""recovery.py — RC-3：HALT 的官方恢复原语（受支持通道，不用二进制手术）。

问题背景
--------
旧实现里流水线一旦 HALT 就是死路：``agent_nodes.py`` 自己写着「HALTED 后
resume 是 no-op，只能删 checkpoint」。于是本次 run 里凡是「误派单 / 预算被非
内容问题吃光 / 想改道」都要人工现写 sqlite 手术脚本（3 个），既不安全也不可
复用，且没有任何台账。

本模块把这类恢复收敛成**四个闭集动作 + 真人批准 + 备份 + 台账**：

  abandon_dispatch   撤销当前挂起的派发单（误派单），回到该门禁重跑
  reroute_to         改道到指定节点（如 t3_checks / t2_submit_and_check_sections）
  relax_budget       放宽返修预算上限后继续（数值写入冻结执行契约）
  retry_gate         重跑当前门禁（不改内容、不改预算）

硬约束
------
* 每个动作都必须给 ``approved_by``（真人署名）——Agent 不得自我豁免。
* 动 checkpoint 之前先备份整个 sqlite 文件（``.bak-recover-<ts>``）。
* 台账逐条落 ``.pd/recoveries/<ts>-<action>.json``（动作、批准人、理由、
  新旧 checkpoint id、patch 内容），可审计、可事后追责。
* 只经 ``langgraph`` 公开 API（``update_state``）改状态，不解析 msgpack。
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

# WP-1：契约同步只依赖纯 stdlib 的 contracts（无 langgraph，延迟导入风格不受
# 影响）；镜像写复用 _atomic_write_json 保证与 Phase 0 冻结时字节级同一格式。
from .contracts import CONTRACT_REL, _atomic_write_json, canonical_digest

# WP-9：丢弃挂起派发单时对返修预留作废退款。repair_budget 只依赖 stdlib
# （无 langgraph），无循环导入风险。
from . import repair_budget

HALT_ACTIONS: Tuple[str, ...] = (
    "abandon_dispatch",
    "reroute_to",
    "relax_budget",
    "retry_gate",
)

# 每个动作允许改道到的节点（闭集；不猜、不自由跳）
REROUTE_TARGETS: Tuple[str, ...] = (
    "t1_request_source_audit",
    "t2_submit_and_check_sections",
    "t3_checks",
    "t3_build",
    "t4_make_review_pack",
    "repair_deterministic",
)

# 交付后勘误的重开通道（问题 6，2026-11-20 事故）：
# 图跑到 T4_DELIVERED 后不再自行推进，而任何一次交付后内容修正都会让
# check_semantic / check_agent_audit / check_provenance 判「证据与盘面不符」
# （设计如此：旧审读不得因文件存在而复用）。此时 recover 原本一律要求
# stage == HALTED，导致合法勘误被彻底堵死——只剩「人工绕过门禁」一条烂路。
# 因此对终态开放**唯一的** retry_gate 重跑门禁：不改内容、不改预算，
# 只把图拨回 T3_CHECKS_PENDING 让门禁重新取证（promoted 同步归零，
# 交付节点才会重新发布而不是幂等跳过）。其余动作仍要求 HALTED。
REOPEN_STAGES: Tuple[str, ...] = ("T4_DELIVERED",)

# 悬空返修单期间的丢弃通道（A29，2026-11-27 事故）：
# ``repair_section`` 一落盘 stage 就是 REPAIR_LOOP（还没执行），此刻若判定这
# 张单根本不该派（假阳性门禁 / 误路由 / 问题已另行修好），旧门禁一律要求
# stage == HALTED，于是唯一出路是「先 resume 让子 Agent 白跑一次（真烧一个
# 子 Agent、一次超时等待、一格返修额度），撞 no-change 熔断，最后才能
# retry_gate」——CA_11.2 里这一轮连撞两次，每次白烧 5-10 分钟。
# 对 REPAIR_LOOP 开放**丢弃类**动作（abandon_dispatch / reroute_to）：它们
# 本来就要清空 pending_dispatch 并作废预留退款，语义上正是「撤掉这张单」，
# 不涉及内容与预算，且 patch 会把图拨回门禁决策点，不会凭空造进度。
# 前提红线：调用者必须确认没有别的进程正在跑同一 thread（否则本 patch 会被
# 运行中的图覆盖）；台账记录 before_next 供事后核对。
PENDING_STAGES: Tuple[str, ...] = ("REPAIR_LOOP",)
PENDING_ACTIONS: Tuple[str, ...] = ("abandon_dispatch", "reroute_to")


class RecoveryError(RuntimeError):
    """恢复请求本身非法或被拒绝（未动任何状态）。"""


def _now() -> str:
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S")


# 备份前的磁盘余量系数：压缩快照需要约等于「活数据」大小的临时空间，
# 整份 copy2 需要约等于「文件体积」的空间——两者取较大者再留 10% 余量。
BACKUP_SPACE_MARGIN = 1.1


def _human_bytes(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.2f%s" % (n, unit)
        n /= 1024.0
    return "%.2fGB" % n


def _compact_snapshot(db_path: str, bak: str) -> bool:
    """用 SQLite 的 VACUUM INTO 写一份**紧凑**快照（只含活数据）。

    成功返回 True。老版本 SQLite（< 3.27）不支持 VACUUM INTO 时返回 False，
    由调用方回退到逐页 backup。
    """
    conn = sqlite3.connect(db_path, timeout=60)
    try:
        if os.path.exists(bak):
            os.remove(bak)
        conn.execute("VACUUM INTO ?", (bak,))
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def _page_backup(db_path: str, bak: str) -> None:
    """逐页在线备份（sqlite3 backup API）：不加锁读、不经过 shutil。"""
    src = sqlite3.connect(db_path, timeout=60)
    try:
        dst = sqlite3.connect(bak)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def backup_checkpoint_db(db_path: str, bak: str) -> Dict[str, Any]:
    """改状态前备份检查点库 → 返回台账片段（体积/磁盘余量/使用的策略）。

    事故背景：历史实现直接 ``shutil.copy2`` 整份库；检查点库曾膨胀到
    27.7GB（history 无界 + blobs 累积），恢复动作因此在磁盘余量不足时抛
    ``WinError 112 磁盘空间不足``，把「改外部条件后重跑门禁」这条唯一的
    合法通道堵死。这里改为：先按活数据体积预检磁盘余量，优先写紧凑快照，
    失败才回退整份拷贝；预检不足时给出可直接执行的自救命令。
    """
    info: Dict[str, Any] = {"backup": bak}
    size = os.path.getsize(db_path) if os.path.isfile(db_path) else 0
    free = shutil.disk_usage(os.path.dirname(db_path) or ".").free
    info["db_size"] = size
    info["free_before"] = free

    # 活数据体积（page_count - freelist）比文件体积小得多时，紧凑快照更省空间
    live = size
    try:
        conn = sqlite3.connect(db_path, timeout=60)
        try:
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            page_count = conn.execute("PRAGMA page_count").fetchone()[0]
            free_pages = conn.execute("PRAGMA freelist_count").fetchone()[0]
            live = max(0, (page_count - free_pages)) * page_size
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        live = size

    # 两条路都可行的最低要求：max(整份拷贝, 紧凑快照)
    need = max(size, live) * BACKUP_SPACE_MARGIN
    if free < need:
        raise RecoveryError(
            "备份检查点库空间不足：库 %s（活数据 %s），磁盘可用 %s，"
            "至少需要 %s。请先执行 "
            "`python scripts/prune_checkpoints.py %s --keep 3 --vacuum` "
            "瘦身检查点库后再恢复。"
            % (_human_bytes(size), _human_bytes(live), _human_bytes(free),
               _human_bytes(need), db_path))
    info["live_bytes"] = live

    strategy = "vacuum_into"
    if not _compact_snapshot(db_path, bak):
        strategy = "sqlite_backup"
        _page_backup(db_path, bak)
    info["strategy"] = strategy
    info["backup_size"] = os.path.getsize(bak) if os.path.isfile(bak) else 0
    info["free_after"] = shutil.disk_usage(os.path.dirname(db_path) or ".").free
    return info


def build_halt_payload(*, cause: str, reason: str, gate: str = "",
                       target: Optional[str] = None,
                       dispatch_id: Optional[str] = None,
                       budget: Optional[Dict[str, Any]] = None,
                       extra: Optional[Dict[str, Any]] = None
                       ) -> Dict[str, Any]:
    """构造结构化 HALT 载荷（节点把 payload 放进 state['halt_payload']）。

    ``cause`` 是**闭集**：dispatch_missing / no_change / budget_exhausted /
    infrastructure / unclassified / route_gap / contract / gate_reject。
    """
    cause = str(cause or "unclassified")
    actions: List[Dict[str, Any]] = []
    if dispatch_id:
        actions.append({"action": "abandon_dispatch",
                        "why": "当前派发单是误派/无法完成时撤销它，回到门禁重跑",
                        "dispatch_id": dispatch_id})
    actions.append({"action": "retry_gate",
                    "why": "改了外部条件（补资产/装字库/清缓存）后重跑同一门禁"})
    for tgt in ("t3_checks", "t2_submit_and_check_sections"):
        actions.append({"action": "reroute_to", "target": tgt,
                        "why": "确定该走另一条路径时改道（需说明理由）"})
    if budget is not None:
        actions.append({"action": "relax_budget",
                        "why": "返修额度被非内容问题吃光时抬限额",
                        "current": budget})
    payload: Dict[str, Any] = {
        "schema_version": 1,
        "cause": cause,
        "gate": gate,
        "target": target,
        "dispatch_id": dispatch_id,
        "reason": reason,
        "actions": actions,
        "how": ("python scripts/pdstate.py <self_dir> recover "
                "--action <动作> --approved-by <真人> "
                "[--target <节点>] [--reason <理由>] [--dispatch-id <id>]"),
    }
    if extra:
        payload.update(extra)
    return payload


# ---------------------------------------------------------------------------
# 动作 → update_state 补丁（纯函数，便于测试）
# ---------------------------------------------------------------------------

def _pending_dispatch_id(pending: Any) -> str:
    """归一挂起派发单的 id（WP-2）。

    state 里的挂起单有两种历史形态：旧检查点是请求文件路径字符串
    （``.pd/agent-requests/dsp-x.json``），现在是 build_request 生成的
    **字典**（``{dispatch_id, stage, role, artifacts, ...}``）。统一归一成
    裸 id 再精确比对——直接 ``str()`` 整个字典会让比对永远不等，撤单入口
    形同虚设。

    * dict → ``dispatch_id``（兼容历史热修的 id / path 兜底，均缺则 ""）；
    * str → basename（剥掉目录；.json 后缀由比对侧兼容）；
    * None → ""。
    """
    if isinstance(pending, dict):
        return str(pending.get("dispatch_id") or pending.get("id")
                   or pending.get("path") or "")
    return os.path.basename(str(pending or ""))


def _void_pending_reservation(halt_state: Dict[str, Any],
                              dispatch_id: Optional[str] = None
                              ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """WP-9：恢复动作即将丢弃挂起派发单 → 对该单的返修预留作废退款。

    返回 ``(patch, info)``：patch 只含 ``void_repair`` 的持久键（挂起单无
    返修预留 / 旧日志无 status → 空 dict，纯 noop）；info 带 action/scope
    供台账记录 ``refunded``。

    * 优先取挂起单自身的 id（dict / 路径串两形态统一经
      ``_pending_dispatch_id`` 归一）；挂起单已不在 state 时回退用调用方
      显式指定的 ``dispatch_id``（abandon 的 want 与 cur 同源，幂等）。
    * 原因固定 ``dropped_by_recovery``：恢复动作丢单退款（闭集成员），
      log 条目标 voided + 原因、不物理删除——审计轨迹保留。
    """
    pending_id = _pending_dispatch_id(halt_state.get("pending_dispatch")) \
        or str(dispatch_id or "")
    # 旧检查点挂起单是请求文件路径（basename 带 .json 后缀），而返修台账
    # 条目存的是裸 dispatch_id——剥后缀再查，否则旧形态挂起单永远查不中。
    if pending_id.endswith(".json"):
        pending_id = pending_id[:-len(".json")]
    if not pending_id:
        return {}, {"action": "noop", "why": "no_pending_dispatch",
                    "scope": None}
    info = repair_budget.void_repair(
        halt_state, pending_id, repair_budget.VOID_DROPPED_BY_RECOVERY)
    return info.get("patch") or {}, info


def _patch_for(action: str, *, self_dir: str, target: Optional[str],
               dispatch_id: Optional[str], budgets: Dict[str, int],
               reason: str, halt_state: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """返回 (as_node, patch)。as_node 决定从哪个节点之后续跑。"""
    if action not in HALT_ACTIONS:
        raise RecoveryError("未知恢复动作 %r（可用: %s）"
                            % (action, " / ".join(HALT_ACTIONS)))

    clear = {"error_message": None, "halt_payload": None,
             "routing_action": "PROCEED"}

    if action == "abandon_dispatch":
        # 挂起单的两种历史形态（路径串 / 字典）统一经 _pending_dispatch_id
        # 归一成裸 id 后再精确比对——直接 str() 整个字典会让比对永远不等，
        # 合法撤销也被判"不一致（拒绝撤销别的单）"，撤单入口事实上失效。
        cur = _pending_dispatch_id(halt_state.get("pending_dispatch"))
        want = str(dispatch_id or "")
        # 精确比对派发单 id（basename 可能带 .json 后缀）。
        # 子串包含会把 want="dsp-1" 误认成挂起的 "dsp-12.json"——防误撤变成误放行。
        if want and cur:
            if cur not in (want, want + ".json"):
                raise RecoveryError(
                    "要求的派发单 %s 与当前挂起 %s 不一致（拒绝撤销别的单）"
                    % (want, cur))
        if not cur and not want:
            raise RecoveryError("abandon_dispatch 需要说明要撤销的派发单")
        # 撤销后回到「该做什么就做什么」的门禁决策点
        patch = dict(clear)
        patch.update({"stage": "T3_CHECKS_PENDING",
                      "pending_dispatch": None,
                      "repair_target": None,
                      "semantic_repair_target": None})
        # WP-9（fix-plan-20261119，恢复丢单退款）：撤销动作丢弃挂起单 →
        # 该单的返修预留按 dropped_by_recovery 作废退款（预留计数释放回
        # 限额口径；非返修单 / 旧日志无 status → 纯 noop，patch 不变）。
        void_patch, _void_info = _void_pending_reservation(halt_state, dispatch_id)
        patch.update(void_patch)
        return "repair_section", patch

    if action == "reroute_to":
        if not target:
            raise RecoveryError("reroute_to 需要 --target")
        if target not in REROUTE_TARGETS:
            raise RecoveryError(
                "--target %r 不在闭集内（可用: %s）"
                % (target, " / ".join(REROUTE_TARGETS)))
        patch = dict(clear)
        patch.update({"stage": "ROUTED", "pending_dispatch": None,
                      "repair_target": None, "reroute_target": target})
        # Wave-3 遗留 A（与 abandon_dispatch/retry_gate 同款退款）：reroute_to
        # 同样丢弃挂起派发单 → 该单的返修预留按 dropped_by_recovery 作废退款，
        # 否则这张永远不会跑的单永久占用 by_scope 计数（HALT 动作里只有它漏了
        # _void_pending_reservation 接线）。非返修单 → 纯 noop，patch 不变。
        void_patch, _void_info = _void_pending_reservation(halt_state)
        patch.update(void_patch)
        return "t2_shuffle_options", patch

    if action == "relax_budget":
        per = int(budgets.get("per_scope") or 0)
        total = int(budgets.get("total") or 0)
        if per <= 0 and total <= 0:
            raise RecoveryError(
                "relax_budget 需要给出新的上限（per_scope/total 至少一个 > 0）")
        cfg = dict(halt_state.get("execution_config") or {})
        if per > 0:
            cfg["repair_max_per_scope"] = max(
                per, int(cfg.get("repair_max_per_scope") or 0))
        if total > 0:
            cfg["repair_max_total"] = max(
                total, int(cfg.get("repair_max_total") or 0))
        patch = dict(clear)
        patch.update({"stage": "T3_CHECKS_PENDING", "execution_config": cfg,
                      "repair_halt": None, "pending_dispatch": None})
        # WP-1（2026-11-19 事故）：resume 侧（execution_policy.resolve_resume）
        # 逐键比对检查点顶层与 intent_contract 通道的 execution_config——只
        # patch 前者、漏掉后者，下一次 resume 必然 [EXECUTION_CONTRACT_CONFLICT]
        # （实测：relax 3/12 成功、checkpoint 已变 3/12，resume 仍被拒）。
        # 契约同步写入与 state 同一组的**生效后**上限（max 只抬不降的终值，
        # 而非命令行原始值——只给 per 不给 total 时，写原始 tot=0 会把契约
        # total 降到 0、state 却保 max()，等于重造同一类冲突）；digest 按
        # 冻结时同一口径重算（canonical_digest，排除 digest/frozen_at 两键，
        # frozen_at 保持历史不动）；policy_digest 等其余执行字段原样保留。
        # 旧检查点没有契约通道、或旧契约没有执行块（contracts.C1 之前的
        # 形状）时跳过同步、不抛错——恢复通道绝不能因兼容问题把人卡得更死。
        contract = halt_state.get("intent_contract")
        if isinstance(contract, dict) and isinstance(
                contract.get("execution_config"), dict):
            contract_cfg = dict(contract["execution_config"])
            if per > 0:
                contract_cfg["repair_max_per_scope"] = cfg["repair_max_per_scope"]
            if total > 0:
                contract_cfg["repair_max_total"] = cfg["repair_max_total"]
            new_contract = dict(contract)
            new_contract["execution_config"] = contract_cfg
            new_contract["digest"] = canonical_digest(
                {k: v for k, v in new_contract.items()
                 if k not in ("digest", "frozen_at")})
            patch["intent_contract"] = new_contract
        return "repair_await", patch

    # retry_gate
    patch = dict(clear)
    patch.update({"stage": "T3_CHECKS_PENDING", "pending_dispatch": None})
    # 交付后勘误重开（问题 6）：终态没有 halt_payload，也没有待撤派发单，
    # 唯一必须归零的是 promoted——交付节点靠它判「已发布」而幂等跳过，
    # 不归零就会拿着旧 release 直接结束，勘误根本进不了产物。
    before_stage = str(halt_state.get("stage") or "")
    if before_stage in REOPEN_STAGES:
        patch.update({
            "promoted": False,
            "deliver_error": None,
            "history": list(halt_state.get("history") or []) + [
                "Recovery: 交付后勘误重开（%s → T3_CHECKS_PENDING，"
                "promoted 归零，须重新过门禁与交付）" % before_stage,
            ],
        })
    # WP-9（fix-plan-20261119，恢复丢单退款）：retry_gate 同样会清空挂起
    # 单——丢弃的派发单若带返修预留，按 dropped_by_recovery 作废退款。
    void_patch, _void_info = _void_pending_reservation(halt_state)
    patch.update(void_patch)
    return "repair_await", patch


def _locate(start: str, db_path: Optional[str]) -> tuple:
    """把「项目根 / self 工作区」归一成 (self_dir, db_path)，两者都认。

    * ``.pd`` 目录在哪，哪里就是 self 工作区（本插件所有台账都在 self/.pd）；
    * 检查点库优先用调用方显式给的路径，否则在
      ``<self>/.langgraph``、``<self>/../.langgraph``、``cwd/.langgraph`` 里找。

    找不到时抛 RecoveryError 并列出**所有**找过的位置——恢复失败时最怕的是
    "目录在哪"这种二次摸索。
    """
    base = os.path.abspath(start)
    candidates_self = [base] + ([os.path.join(base, "self")]
                                if os.path.isdir(os.path.join(base, "self")) else [])
    self_dir = next((d for d in candidates_self
                     if os.path.isdir(os.path.join(d, ".pd"))), candidates_self[-1])

    if db_path:
        resolved = os.path.abspath(db_path)
        if not os.path.isfile(resolved):
            raise RecoveryError("检查点数据库不存在: %s" % resolved)
        return self_dir, resolved

    looked = []
    for cand in (os.path.join(self_dir, ".langgraph",
                              "courseware_checkpoints.sqlite"),
                 os.path.join(os.path.dirname(self_dir), ".langgraph",
                              "courseware_checkpoints.sqlite"),
                 os.path.join(os.getcwd(), ".langgraph",
                              "courseware_checkpoints.sqlite")):
        if cand in looked:
            continue
        looked.append(cand)
        if os.path.isfile(cand):
            return self_dir, cand
    raise RecoveryError("检查点数据库不存在；已查找：%s" % "、".join(looked))


def recover(self_dir: str, *, action: str, approved_by: str,
            thread_id: str = "qchain_session",
            db_path: Optional[str] = None, target: Optional[str] = None,
            dispatch_id: Optional[str] = None,
            budgets: Optional[Dict[str, int]] = None, reason: str = "",
            dry_run: bool = False) -> Dict[str, Any]:
    """执行一次受支持的 HALT 恢复；返回台账 dict（同时落盘）。

    非 HALTED 现场的两个例外通道（都是「现场没坏、只是图停在别的 stage」）：
    * stage ∈ REOPEN_STAGES（T4_DELIVERED）→ 只开放 retry_gate（交付后勘误）。
    * stage ∈ PENDING_STAGES（REPAIR_LOOP，返修单已写盘未执行）→ 只开放
      丢弃类动作 abandon_dispatch / reroute_to（A29：不必先让子 Agent 白跑
      一次再熔断）。dry_run 不受 stage 门限制。
    """
    approved_by = (approved_by or "").strip()
    if not approved_by:
        raise RecoveryError("恢复必须由真人批准：缺 --approved-by（Agent 不得自我豁免）")
    self_dir = os.path.abspath(self_dir)
    if not os.path.isdir(self_dir):
        raise RecoveryError("工作区不存在: %s" % self_dir)
    # 位置归一：调用方可能给「项目根」也可能给「self 工作区」——.pd 与
    # .langgraph 在两者下的相对位置不同（本插件 .pd 在 self/、检查点库在项目根），
    # 故两个都认，而不是让操作者去猜。
    self_dir, db_path = _locate(self_dir, db_path)
    if not os.path.isfile(db_path):
        raise RecoveryError("检查点数据库不存在: %s" % db_path)

    # 延迟导入：脚本上下文才需要 langgraph
    from .checkpoints import SqliteSaver
    from .runner import read_frozen_execution
    from . import execution_policy as ep
    from .graph import create_graph_for_version

    # 冻结图版本：优先按契约解析；契约漂移/缺失时退回 legacy（恢复本身
    # 常常正是因为契约与现场不一致，此处不能反过来把恢复卡死）。
    graph_version = None
    try:
        frozen = read_frozen_execution(db_path, thread_id=thread_id) or {}
        policy = ep.resolve_resume(frozen, frozen.get("intent_contract"))
        graph_version = policy.get("graph_version")
    except Exception as exc:
        ledger_warn = "执行契约解析失败（按 legacy 图恢复）: %s" % exc
    else:
        ledger_warn = None

    saver = SqliteSaver(db_path)
    app = create_graph_for_version(graph_version, checkpointer=saver)
    cfg = {"configurable": {"thread_id": thread_id}}
    snap = app.get_state(cfg)
    if not snap or not snap.values:
        raise RecoveryError("读不到 thread %s 的检查点状态" % thread_id)
    state = dict(snap.values)
    stage_now = str(state.get("stage") or "")
    reopened_from_terminal = False
    reopened_from_pending = False
    if stage_now != "HALTED" and not dry_run:
        # 终态重开（问题 6）：只对 retry_gate 开放，且仅限交付完成后的阶段。
        if action == "retry_gate" and stage_now in REOPEN_STAGES:
            reopened_from_terminal = True
        elif action in PENDING_ACTIONS and stage_now in PENDING_STAGES:
            # A29（2026-11-27）：返修单已写盘、尚未执行的 REPAIR_LOOP 阶段
            # 开放丢弃类动作——撤单本就是这两个动作的全部语义，patch 会把
            # 图拨回门禁决策点（不会凭空造进度）。
            reopened_from_pending = True
        else:
            raise RecoveryError(
                "当前 stage=%s 不是 HALTED，拒绝恢复（避免动运行中的图；"
                "交付后勘误请用 --action retry_gate；"
                "悬空返修单请用 --action abandon_dispatch / reroute_to）"
                % stage_now)

    as_node, patch = _patch_for(
        action, self_dir=self_dir, target=target, dispatch_id=dispatch_id,
        budgets=budgets or {}, reason=reason, halt_state=state)

    ledger: Dict[str, Any] = {
        "schema_version": 1,
        "action": action,
        "approved_by": approved_by,
        "reason": reason,
        "self_dir": self_dir,
        "thread_id": thread_id,
        "db_path": db_path,
        "before_checkpoint_id": snap.config["configurable"].get("checkpoint_id"),
        "before_stage": state.get("stage"),
        "before_next": list(snap.next or ()),
        "reopened_from_terminal": reopened_from_terminal,
        "reopened_from_pending": reopened_from_pending,
        "as_node": as_node,
        "patch": patch,
        "dry_run": bool(dry_run),
        "graph_version": graph_version,
    }
    if ledger_warn:
        ledger["contract_warning"] = ledger_warn
    # WP-2 审计：retry_gate 会清空挂起单——被丢弃的派发 id 必须可追责
    # （dict 形取 dispatch_id；取不到则 None）。现状只记 reason，丢单不可审计。
    # A29：abandon_dispatch / reroute_to 同样是「丢单」动作，一并记账
    # （弃的是哪张单，事后复盘能直接对上返修限额的退款条目）。
    if action in ("retry_gate", "abandon_dispatch", "reroute_to"):
        # 旧检查点挂起单存的是请求文件路径（basename 带 .json），台账与返修
        # 台账条目都用裸 dispatch_id —— 剥后缀，否则两条记录对不上。
        _dropped = _pending_dispatch_id(state.get("pending_dispatch")) or None
        if _dropped and _dropped.endswith(".json"):
            _dropped = _dropped[:-len(".json")]
        ledger["dropped_dispatch_id"] = _dropped
    # WP-1 审计：新旧上限进台账（事故复盘时 per_scope/total 漂移可直接核对）。
    if action == "relax_budget":
        old_cfg = state.get("execution_config") or {}
        new_cfg = patch.get("execution_config") or {}
        ledger["relax_budget"] = {
            "per_scope": [old_cfg.get("repair_max_per_scope"),
                          new_cfg.get("repair_max_per_scope")],
            "total": [old_cfg.get("repair_max_total"),
                      new_cfg.get("repair_max_total")],
        }
    # WP-9 审计：丢弃挂起单的动作（abandon_dispatch / retry_gate /
    # reroute_to——Wave-3 遗留 A 补入）→ 被丢弃单的返修预留是否已作废退款。
    # void_repair 是纯函数，_patch_for 内已把退款键合入 patch；这里再算一次
    # 只为把结果记进台账（幂等、不重复退）。
    if action in ("abandon_dispatch", "retry_gate", "reroute_to"):
        _void_patch, void_info = _void_pending_reservation(state, dispatch_id)
        if void_info.get("action") == "voided":
            ledger["refunded"] = True
            ledger["refunded_scope"] = void_info.get("scope")
            ledger["refunded_reason"] = repair_budget.VOID_DROPPED_BY_RECOVERY
        else:
            # 挂起单无返修预留（普通派发单 / 旧日志无 status / 已终态）→
            # 如实记 false，不虚报退款。
            ledger["refunded"] = False
    if dry_run:
        ledger["applied"] = False
        return ledger

    # 备份 → 改状态 → 记账
    ts = _now()
    bak = "%s.bak-recover-%s" % (db_path, ts)
    backup_info = backup_checkpoint_db(db_path, bak)
    ledger["backup"] = bak
    ledger["backup_strategy"] = backup_info.get("strategy")
    ledger["backup_bytes"] = backup_info.get("backup_size")
    ledger["db_size_bytes"] = backup_info.get("db_size")
    ledger["free_before_bytes"] = backup_info.get("free_before")
    ledger["free_after_bytes"] = backup_info.get("free_after")

    new_cfg = app.update_state(cfg, patch, as_node=as_node)
    ledger["after_checkpoint_id"] = new_cfg["configurable"].get("checkpoint_id")
    ledger["next"] = list(app.get_state(new_cfg).next or [])
    ledger["applied"] = True

    # WP-1：磁盘镜像同步重写（Phase 0 冻结时的同一原子写与序列化格式）。
    # 放在 checkpoint 已生效之后，保持既有"先备份后生效"的顺序语义；镜像
    # 缺失不凭空物化（契约可能只存在于检查点通道——Phase 0 未落盘的窗口），
    # 写失败只记台账——恢复本身已成功，不能让镜像 IO 把已生效的恢复变成
    # 无台账的半途异常。
    new_contract = patch.get("intent_contract")
    if isinstance(new_contract, dict):
        mirror = os.path.join(self_dir, CONTRACT_REL)
        try:
            if os.path.isfile(mirror):
                _atomic_write_json(mirror, new_contract)
                ledger["contract_mirror"] = mirror
            else:
                ledger["contract_mirror"] = (
                    "missing（%s 不存在，跳过镜像同步）" % CONTRACT_REL)
        except OSError as exc:
            ledger["contract_mirror_error"] = "镜像同步失败: %s" % exc

    out_dir = os.path.join(self_dir, ".pd", "recoveries")
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, "%s-%s.json" % (ts, action))
    with open(out, "w", encoding="utf-8") as f:
        json.dump(ledger, f, ensure_ascii=False, indent=2)
    ledger["ledger"] = out
    return ledger
