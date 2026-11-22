"""repair_budget.py — 有限返修与无进展熔断的公共计数器（修复卡 06，DATA-CONTRACTS C3）。

区分三个互不相干的计数：

* 模型调用 attempt（运输重试，由 dispatcher/宿主管，``request["attempt"]``）；
* 内容修复轮 repair（本模块）：*每次安排一次内容返修就 +1*，且 **dispatch 返回 ok
  不清零**——只有相关门禁真正 PASS 才解除“本次未解决”标记，全局累计永不重置；
* 覆盖重规划 replan（``replan_count``，各 REPLAN 路径自管，本模块不碰）。

全部计数、前次 issue 指纹、前次产物摘要都放在 LangGraph checkpoint 状态里
（纯 dict/list/str/int，JSON 可序列化），中断恢复/进程重启后原样保留。

判定顺序（先无进展、后额度）::

    fingerprint = SHA256(sorted(code, scope, qid, normalized_evidence))
    if input_digest == last_digest[scope] and fingerprint == last_fp[scope]:
        HALT(no_progress)
    elif scope_attempts >= per_scope_limit or total_attempts >= total_limit:
        HALT(repair_budget_exhausted)
    else:
        计数 + 指纹 + 输入摘要随派发单**同一次**状态更新持久化（先落盘后派发）

WP-9（fix-plan-20261119，返修预算事务化）：上一步“计数 + 1”语义细化为
**预留**（reserve）——预留仍计入限额口径（committed + active reserved，
防止刷单绕限）；派发成功由 repair_await 调 ``commit_repair`` 确认提交
（log 标 committed）；误派（misrouted）/ 真空置（no_change_true）/ 恢复
动作丢单（dropped_by_recovery）三类注定不消费的预留由 ``void_repair``
作废退款：释放限额占用、log 条目标 voided + 原因（不物理删除，审计轨迹
完整保留）。NO_PROGRESS 指纹与输入摘要标记不因退款清除——无进展熔断
语义与退款互不相干。

上限：legacy（缺省/旧检查点）每 scope 3 次、无全局上限（保留旧约定）；
``execution_profile == "faithful_fast"``（任务10/15 才接入）每 scope 2 次、全 run 6 次。
也可经 ``state["repair_per_scope_limit"]`` / ``state["repair_total_limit"]`` 显式覆盖。
旧 state 缺任何新键都不会抛异常（全部 ``.get`` 默认）。
"""

import hashlib
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

NO_PROGRESS = "no_progress"
BUDGET_EXHAUSTED = "repair_budget_exhausted"

FAST_PROFILE = "faithful_fast"
LEGACY_PER_SCOPE_LIMIT = 3
LEGACY_TOTAL_LIMIT: Optional[int] = None  # legacy 无全局上限（沿用旧约定）
FAST_PER_SCOPE_LIMIT = 2
FAST_TOTAL_LIMIT = 6

#: 返修失败的**原因**闭集（RC-4）。额度只为 ``CHARGED_CAUSES`` 里的原因记账：
#: 返修额度是给「写作者需要再改一次内容」准备的资源，被契约漂移、缺资产、
#: 环境缺口这些与 sec*.tex 无关的失败吃掉，是本次 run 里 sec2 的 2/2 被
#: 非内容问题耗尽、真实内容问题反而无额度可用的直接原因。
CAUSES = ("content", "contract", "asset", "environment",
          "deterministic", "infrastructure")
CHARGED_CAUSES = ("content",)

#: WP-9（fix-plan-20261119）：返修预留的生命周期三态（reserve-commit-void）。
#: 旧日志条目无 status 字段 → 一律按 committed 视同（兼容 shim：旧单都是
#: “创建即扣费”的已消费单，计数口径不变）。
ATTEMPT_RESERVED = "reserved"
ATTEMPT_COMMITTED = "committed"
ATTEMPT_VOIDED = "void"

#: WP-9 作废退款原因闭集：三类“注定不该烧额度”的路径（本次 run 的真实事故：
#: 渲染定位器误路由到 sec0，sec0 被派 2 次返修却根本没有问题可修，预算被
#: 白白烧光触发 repair_budget_exhausted 停机）。限额口径恒为
#: committed + active reserved（voided 单释放占用、不再计数）。
VOID_MISROUTED = "misrouted"             # 误路由自纠成功：被纠错的旧单退款
VOID_NO_CHANGE_TRUE = "no_change_true"   # 真空置（无问题可修）：该单退款
VOID_DROPPED_BY_RECOVERY = "dropped_by_recovery"  # 恢复动作丢弃挂起单：退款
VOID_REASONS = (VOID_MISROUTED, VOID_NO_CHANGE_TRUE, VOID_DROPPED_BY_RECOVERY)


def normalize_cause(cause: Any) -> str:
    """未知原因一律按 ``content`` 计（宁可少占便宜，不可漏记额度）。"""
    c = str(cause or "").strip().lower()
    return c if c in CAUSES else "content"

#: 归一化 evidence 时丢弃的非语义字段名（时间/耗时/运行标识）。公式、qid 不在其内。
_VOLATILE_KEYS = frozenset({
    "timestamp", "time", "ts", "created_at", "updated_at", "started_at",
    "finished_at", "generated_at", "at", "elapsed", "elapsed_ms", "duration",
    "run_id", "dispatch_id", "attempt_id", "batch_id", "uuid",
})

_TS_PATTERNS = (
    # ISO 8601 / 带空格的日期时间（可含毫秒与时区）
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<ts>"),
    (re.compile(r"\b\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b"), "<ts>"),
    # 派发单 / 批次 id（agent_nodes.build_request 的 dsp-…-<10hex>、bat-…-<8hex>）
    (re.compile(r"\bdsp-[a-z0-9_-]*?-?[0-9a-f]{10}\b"), "<dsp>"),
    (re.compile(r"\bbat-[a-z0-9_-]*?-?[0-9a-f]{8}\b"), "<bat>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "<uuid>"),
    # 13 位毫秒 epoch
    (re.compile(r"\b1[5-9]\d{11}\b"), "<ts>"),
    # “第 N 次”的轮次提示（随计数变化，非语义）
    (re.compile(r"第\s*\d+\s*次"), "第N次"),
)


def normalize_evidence(text: Any) -> str:
    """去掉时间戳 / 派发 id / 轮次等非语义噪声，保留公式与 qid。"""
    s = text if isinstance(text, str) else json.dumps(
        _strip_volatile(text), ensure_ascii=False, sort_keys=True)
    for pat, repl in _TS_PATTERNS:
        s = pat.sub(repl, s)
    return re.sub(r"\s+", " ", s).strip()


def _strip_volatile(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_volatile(v) for k, v in obj.items()
                if str(k).lower() not in _VOLATILE_KEYS}
    if isinstance(obj, (list, tuple)):
        return [_strip_volatile(v) for v in obj]
    return obj


def issue_fingerprint(scope: str, issues: Optional[List[Dict[str, Any]]] = None,
                      reason: str = "") -> str:
    """SHA256(sorted([code, scope, qid, normalized_evidence]))。

    ``issues`` 为 C2 统一 issue 列表（code/scope/qid/evidence/message）；缺省时用
    ``reason`` 整串作单条 evidence（旧回路 state 只有 repair_reason）。
    """
    items: List[List[str]] = []
    for it in (issues or []):
        if not isinstance(it, dict):
            continue
        ev = it.get("evidence")
        if ev in (None, "", {}, []):
            ev = it.get("message", "")
        items.append([
            str(it.get("code") or ""),
            str(it.get("scope") or scope or ""),
            str(it.get("qid") or ""),
            normalize_evidence(ev),
        ])
    if not items:
        items.append(["", str(scope or ""), "", normalize_evidence(reason or "")])
    items.sort()
    payload = json.dumps(items, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def resolve_limits(state: Dict[str, Any],
                   config: Optional[Dict[str, Any]] = None
                   ) -> Tuple[int, Optional[int], str]:
    """(per_scope_limit, total_limit|None, profile)。

    F4（冻结优先）：Phase 0 把 ``repair_max_per_scope`` / ``repair_max_total``
    冻结进 ``state["execution_config"]``，但旧实现只读 profile 默认值与顶层
    ``repair_per_scope_limit``/``repair_total_limit``——冻结的 1/1 被读成 2/6，
    预算上限形同虚设。优先级：
      冻结 execution_config > 显式 state 覆盖 > config.yaml > profile 默认。

    A5：新增 ``config`` 一层。此前想放宽上限只有一条路——拿 msgpack 二进制改
    checkpoint 里的 ``repair_per_scope_limit``（写 ASCII 会损坏状态、填 str 会崩
    ``apply_writes``），等于把运维动作降级成逆向工程。现在 ``self/config.yaml``
    的扁平键 ``repair_per_scope_limit`` / ``repair_total_limit`` 就是正式通道，
    返修节点每轮现读现用（运行中改一行 YAML 下一轮即生效，不必动 checkpoint）。
    """
    profile = "fast" if state.get("execution_profile") == FAST_PROFILE else "legacy"
    per_scope = FAST_PER_SCOPE_LIMIT if profile == "fast" else LEGACY_PER_SCOPE_LIMIT
    total: Optional[int] = FAST_TOTAL_LIMIT if profile == "fast" else LEGACY_TOTAL_LIMIT
    frozen = state.get("execution_config")
    frozen = frozen if isinstance(frozen, dict) else {}
    cfg = config if isinstance(config, dict) else {}

    def _limit(key: str) -> Optional[int]:
        value = frozen.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        return None

    def _as_int(value: Any) -> Optional[int]:
        """config.yaml 的取值可能是 int 或字符串；非法/负数一律视为未设置。"""
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value >= 0 else None
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            n = int(value.strip())
            return n if n >= 0 else None
        return None

    frozen_scope = _limit("repair_max_per_scope")
    frozen_total = _limit("repair_max_total")
    if frozen_scope is not None:
        per_scope = frozen_scope
    if frozen_total is not None:
        total = frozen_total
    # 顶层显式覆盖只在没有冻结值时才生效（旧检查点 / 无执行契约的工程）。
    # 「覆盖生效」用同一个布尔判定（合法非负 int）：无效覆盖值（负数/bool/
    # 杂类型）不得静默压住合法的 config.yaml 通道值——否则坏值比好值
    # 优先级更高，与下方声明的优先级链 state > config > profile 相悖。
    ov_scope = state.get("repair_per_scope_limit")
    ov_scope_ok = isinstance(ov_scope, int) and not isinstance(ov_scope, bool) \
        and ov_scope >= 0
    if frozen_scope is None and ov_scope_ok:
        per_scope = ov_scope
    ov_total = state.get("repair_total_limit")
    ov_total_ok = isinstance(ov_total, int) and not isinstance(ov_total, bool) \
        and ov_total >= 0
    if frozen_total is None and ov_total_ok:
        total = ov_total
    # A5：config.yaml 通道（弱于 state 显式覆盖、强于 profile 默认）
    cfg_scope = _as_int(cfg.get("repair_per_scope_limit"))
    if frozen_scope is None and not ov_scope_ok and cfg_scope is not None:
        per_scope = cfg_scope
    cfg_total = _as_int(cfg.get("repair_total_limit"))
    if frozen_total is None and not ov_total_ok and cfg_total is not None:
        total = cfg_total
    # 运维覆盖（ops_override）：冻结执行契约之上的唯一显式放宽通道（见
    # ``load_ops_override``）。优先级：ops_override > frozen > state > config > profile。
    ops = load_ops_override(state.get("self_dir") or state.get("project_root"))
    if "repair_per_scope_limit" in ops:
        per_scope = ops["repair_per_scope_limit"]
    if "repair_total_limit" in ops:
        total = ops["repair_total_limit"]  # None = 显式解除全局上限（合法取值）
    return per_scope, total, profile


def limits_source(state: Dict[str, Any],
                  config: Optional[Dict[str, Any]] = None) -> str:
    """返修上限的生效来源：ops_override / frozen / state / config / profile（排障用，进 HALT 证据）。"""
    ops = load_ops_override(state.get("self_dir") or state.get("project_root"))
    if ops:
        return "ops_override"
    frozen = state.get("execution_config")
    frozen = frozen if isinstance(frozen, dict) else {}
    for key in ("repair_max_per_scope", "repair_max_total"):
        value = frozen.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return "frozen"
    for key in ("repair_per_scope_limit", "repair_total_limit"):
        value = state.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return "state"
    cfg = config if isinstance(config, dict) else {}
    for key in ("repair_per_scope_limit", "repair_total_limit"):
        value = cfg.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value >= 0:
            return "config"
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return "config"
    return "profile"


DEFAULT_ACCEPTANCE_ROUND_LIMIT = 3
"""独立教学验收（T4）的最大轮次，缺省 3。

原实现把 ``rounds > 3`` 写死在 delivery_nodes 里：验收结论只要还没 PASS，
每轮 REVISE 就吃掉一轮，而一轮内容返修必然走 repair → T2 审读 → T4 复审，
四个切片级联返修时 3 轮根本不够用（真实运行：sec0 单独就要修 5 次，等它 PASS
时 sec2/sec4 的额度已经烧光，流水线在「结论持续 REVISE」处熔断）。
轮次上限是执行策略问题、不是内容问题，必须具备显式放行通道：

    优先级 ops_override > frozen execution_config > state > config.yaml > 默认 3
    键名统一为 acceptance_max_rounds（ops 文件里叫 acceptance_round_limit）
"""


def resolve_acceptance_round_limit(state: Dict[str, Any],
                                   config: Optional[Dict[str, Any]] = None
                                   ) -> Tuple[int, str]:
    """(验收轮次上限, 生效来源)。来源串进 HALT 证据，便于排障时不靠猜。

    合法值域：整数且 >= 1。0 或负数无意义（等于禁止验收），一律视为未设置；
    字符串数字按 int 解析（config.yaml 手写常见），bool 一律忽略（``True``
    不能悄悄变成 1）。
    """
    frozen = state.get("execution_config")
    frozen = frozen if isinstance(frozen, dict) else {}
    cfg = config if isinstance(config, dict) else {}

    def _as_limit(value: Any) -> Optional[int]:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value >= 1 else None
        if isinstance(value, str) and value.strip().isdigit():
            n = int(value.strip())
            return n if n >= 1 else None
        return None

    limit = DEFAULT_ACCEPTANCE_ROUND_LIMIT
    source = "default"
    for value, label in ((frozen.get("acceptance_max_rounds"), "frozen"),
                         (state.get("acceptance_max_rounds"), "state"),
                         (cfg.get("acceptance_max_rounds"), "config")):
        parsed = _as_limit(value)
        if parsed is not None:
            limit, source = parsed, label
            break
    ops = load_ops_override(state.get("self_dir") or state.get("project_root"))
    ops_limit = _as_limit(ops.get("acceptance_round_limit"))
    if ops_limit is not None:
        limit, source = ops_limit, "ops_override"
    return limit, source


def load_repair_overrides(self_dir: Optional[str]) -> Dict[str, Any]:
    """A5：从 ``self/config.yaml`` 读返修上限的运维覆盖（正式通道）。

    认两种写法（扁平优先，其次 ``agent_dispatch`` 子块）::

        repair_per_scope_limit: 12
        repair_total_limit: 40
        # 或
        agent_dispatch:
          repair_per_scope_limit: 12

    读不到 / 文件不存在 / YAML 损坏一律返回 ``{}``（按 profile 默认），绝不抛错
    ——返修回路不能因为一行配置写错就整体崩掉。非法取值（负数/非数字）同样视为
    未设置，由 ``resolve_limits`` 统一解释。
    """
    out: Dict[str, Any] = {}
    if not self_dir:
        return out
    cfg_path = os.path.join(self_dir, "config.yaml")
    if not os.path.isfile(cfg_path):
        return out
    try:
        with open(cfg_path, encoding="utf-8-sig") as f:
            text = f.read()
    except OSError:
        return out
    data: Any = None
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(text)
    except Exception:
        data = None
    if not isinstance(data, dict):
        # 无 PyYAML 或 YAML 损坏：退回扁平 `key: value` 行解析
        data = {}
        for line in text.splitlines():
            if line[:1] in (" ", "\t", "#"):
                continue
            if ":" not in line:
                continue
            key, _, value = line.partition(":")
            data[key.strip()] = value.strip()
    for key in ("repair_per_scope_limit", "repair_total_limit", "acceptance_max_rounds"):
        raw = data.get(key)
        if raw is None:
            nested = data.get("agent_dispatch")
            if isinstance(nested, dict):
                raw = nested.get(key)
        if raw is not None:
            out[key] = raw
    return out


def load_ops_override(self_dir: Optional[str]) -> Dict[str, Any]:
    """工作区级运维覆盖：``self/.pd/repair-ops-override.json``。

    Phase 0 冻结的返修额度是**会话级执行契约**，``config.yaml`` 无法覆盖已冻结
    值（F4）。当冻结额度在运行中被正当耗尽、但仍需安排已规划的内容返修
    （例：T2 阶段的语义返修用满预算后，T3 本地门禁又发现对话悬置原则违规），
    运维人员可在本文件显式放宽——这是 frozen 之上的唯一例外通道，**由人落盘、
    当场生效、逐工作区隔离、不进 checkpoint**::

        {
          "repair_per_scope_limit": 12,
          "repair_total_limit": null,      // null = 显式解除全局上限
          "approved_by": "<真人>",
          "reason": "...",
          "applied_at": "..."
        }

    ``approved_by`` / ``reason`` 仅作审计记录、不参与判定；非法取值 / 文件缺失 /
    JSON 损坏一律视为未设置（返回 ``{}``），绝不抛错。
    """
    out: Dict[str, Any] = {}
    if not self_dir:
        return out
    path = os.path.join(self_dir, ".pd", "repair-ops-override.json")
    if not os.path.isfile(path):
        return out
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return out
    if not isinstance(data, dict):
        return out
    for key in ("repair_per_scope_limit", "repair_total_limit", "acceptance_round_limit"):
        raw = data.get(key)
        if key == "repair_total_limit" and raw is None and key in data:
            out[key] = None  # 显式 null = 解除全局上限
            continue
        if isinstance(raw, bool):
            continue
        if isinstance(raw, int) and raw >= 0:
            out[key] = raw
        elif isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
            n = int(raw.strip())
            if n >= 0:
                out[key] = n
    return out


# ---------------------------------------------------------------------------
# WP-9（fix-plan-20261119）：reserve-commit-void 事务化记账 API。
# 事故背景：plan_repair 曾在返修单创建时即永久扣费——渲染定位器误路由到
# sec0 后，sec0 被派 2 次返修却根本没有问题可修，预算白白烧光触发
# repair_budget_exhausted 停机；恢复动作丢弃挂起单、误路由自纠也都不退款。
# 现约定：创建即【预留】（计数照加、计入限额口径）；成功派发确认提交；
# 三类注定不消费的预留作废退款（原因闭集 VOID_REASONS）。
# ---------------------------------------------------------------------------

def _status_counts(log: List[Dict[str, Any]], scope: Optional[str] = None
                   ) -> Dict[str, int]:
    """统计 log 中 reserved / committed / voided 分解。

    旧条目无 status 字段 → 一律按 committed 视同（兼容 shim：旧单都是
    “创建即扣费”的已消费单，计数口径与旧版完全一致）。
    """
    sel = ([e for e in log if isinstance(e, dict) and e.get("scope") == scope]
           if scope else [e for e in log if isinstance(e, dict)])
    counts = {"reserved": 0, "committed": 0, "voided": 0}
    for e in sel:
        status = e.get("status")
        if status == ATTEMPT_RESERVED:
            counts["reserved"] += 1
        elif status == ATTEMPT_VOIDED or e.get("voided"):
            counts["voided"] += 1
        else:
            counts["committed"] += 1
    return counts


def _log_entry_index(log: List[Dict[str, Any]], dispatch_id: str) -> int:
    """按 dispatch_id 找最近一条返修台账条目下标（找不到 → -1）。"""
    want = str(dispatch_id or "")
    for idx in range(len(log) - 1, -1, -1):
        entry = log[idx]
        if isinstance(entry, dict) and str(entry.get("dispatch_id") or "") == want:
            return idx
    return -1


def commit_repair(state: Dict[str, Any], dispatch_id: str) -> Dict[str, Any]:
    """WP-9 确认提交：派发成功（产物 sha 变化 / A16 认证空转）→ 预留钉死为 committed。

    只改 ``repair_attempt_log`` 条目的状态字段——预留计数在 plan_repair
    时已落账，提交不重复计费、不动物理计数（by_scope / total / by_cause）。
    幂等：条目已 committed / 已 voided / 旧日志条目（无 status 字段 → 视同
    committed 的兼容 shim）/ 找不到条目 → 一律 noop。
    """
    log = list(state.get("repair_attempt_log") or [])
    idx = _log_entry_index(log, dispatch_id)
    if idx < 0:
        return {"action": "noop", "why": "no_log_entry", "patch": {}}
    entry = log[idx]
    if entry.get("status") != ATTEMPT_RESERVED or entry.get("voided"):
        # 旧条目无 status（=committed shim）或已终态 → 不重复改写
        return {"action": "noop",
                "why": f"status={entry.get('status')!r}", "patch": {}}
    log[idx] = {**entry, "status": ATTEMPT_COMMITTED}
    return {"action": "committed", "patch": {"repair_attempt_log": log}}


def void_repair(state: Dict[str, Any], dispatch_id: str, reason: str
                ) -> Dict[str, Any]:
    """WP-9 作废退款：预留单注定不消费（误派 / 真空置 / 恢复丢单）→ 释放限额占用。

    * 仅对 ``status == "reserved"`` 的未作废条目生效：条目改标
      ``status="void" + voided=True + void_reason``（不物理删除，审计轨迹
      完整保留）；
    * 该次预留从限额口径中释放：cause ∈ CHARGED_CAUSES 时
      ``repair_attempts_by_scope[scope]`` 与 ``repair_attempts_total`` 减回
      （口径恒为 committed + active reserved；voided 不再计数）；
    * ``repair_attempts_by_cause`` 不动（派发原因审计照旧）；NO_PROGRESS
      指纹与输入摘要**仅在确由本次被作废预留写下时清除**（该单从未消费，
      留着会把退款后的重试立刻判成「无进展」）——见函数内注释；
    * 幂等：重复 void / void committed / 找不到条目 → noop（防重复退款）；
    * ``reason`` 必须在 VOID_REASONS 闭集内，未知原因抛 ValueError。
    """
    if reason not in VOID_REASONS:
        raise ValueError(
            "未知作废原因 %r（闭集: %s）" % (reason, " / ".join(VOID_REASONS)))
    log = list(state.get("repair_attempt_log") or [])
    idx = _log_entry_index(log, dispatch_id)
    if idx < 0:
        return {"action": "noop", "why": "no_log_entry", "scope": None, "patch": {}}
    entry = log[idx]
    if entry.get("status") != ATTEMPT_RESERVED or entry.get("voided"):
        return {"action": "noop",
                "why": f"status={entry.get('status')!r}",
                "scope": str(entry.get("scope") or "") or None, "patch": {}}
    log[idx] = {**entry, "status": ATTEMPT_VOIDED, "voided": True,
                "void_reason": reason}
    patch: Dict[str, Any] = {"repair_attempt_log": log}
    scope = str(entry.get("scope") or "")
    # NO_PROGRESS 指纹/摘要：**只清除由本次被作废的预留写下的那一份**。
    # 该预留从未真正消费（误派 / 真空置 / 恢复丢单），把它的指纹留在案上
    # 等于宣称「上次返修毫无进展」：退款腾出的额度会立刻被 plan_repair 的
    # 无进展熔断吃掉（同 scope 同 digest 同指纹 → HALT「已修 0 次」），
    # recover 的 retry_gate 于是永远用不出退款额度（死锁）。
    # 比对指纹与输入摘要，避免误清「更新的、别的预留」写下的记录。
    last_fp = dict(state.get("repair_last_fingerprint_by_scope") or {})
    last_digest = dict(state.get("repair_last_digest_by_scope") or {})
    entry_fp = str(entry.get("fingerprint") or "")
    if scope and entry_fp and last_fp.get(scope) == entry_fp \
            and last_digest.get(scope) == entry.get("input_digest"):
        last_fp.pop(scope, None)
        last_digest.pop(scope, None)
        patch["repair_last_fingerprint_by_scope"] = last_fp
        patch["repair_last_digest_by_scope"] = last_digest
    if scope and normalize_cause(entry.get("cause")) in CHARGED_CAUSES:
        by_scope = dict(state.get("repair_attempts_by_scope") or {})
        cur = int(by_scope.get(scope) or 0) - 1
        if cur > 0:
            by_scope[scope] = cur
        else:
            by_scope.pop(scope, None)  # 退回 0 时维持“0 不入键”的旧约定
        patch["repair_attempts_by_scope"] = by_scope
        patch["repair_attempts_total"] = max(
            0, int(state.get("repair_attempts_total") or 0) - 1)
    return {"action": "voided", "why": reason, "scope": scope or None,
            "fingerprint_cleared": bool(
                "repair_last_fingerprint_by_scope" in patch),
            "patch": patch}


def plan_repair(state: Dict[str, Any], scope: str, reason: str, input_digest: Optional[str],
                *, issues: Optional[List[Dict[str, Any]]] = None,
                artifact: Optional[str] = None,
                config: Optional[Dict[str, Any]] = None,
                cause: str = "content") -> Dict[str, Any]:
    """决定“安排下一次内容返修”还是 HALT；纯函数，不读写磁盘。

    ``cause``（RC-4）区分失败原因：只有 ``CHARGED_CAUSES``（content）消耗额度，
    其余原因（契约漂移 / 缺资产 / 环境缺口 / 确定性可修）照常派发、照常审计，
    但**不烧内容返修额度**——额度是给写作者的，不是给基础设施的。

    返回::

        {"action": "SCHEDULE", "attempt_no": n, "fingerprint": fp, "patch": {...}}
        {"action": "HALT", "halt_reason": NO_PROGRESS|BUDGET_EXHAUSTED,
         "detail": str, "halt": {...可审计证据...}, "fingerprint": fp}

    ``patch`` 是须随派发单同一次 checkpoint 写入的全部持久字段（完整新 dict，
    不依赖 reducer）。HALT 不增加任何计数。

    WP-9 事务化：SCHEDULE 即【预留】——计数照加并计入限额口径
    （committed + active reserved，防刷单绕限）；调用方追加的 log 条目带
    ``status="reserved"``，成功派发后由 ``commit_repair`` 钉死为 committed，
    误派 / 真空置 / 恢复丢单由 ``void_repair`` 作废退款。
    """
    cause = normalize_cause(cause)
    charged = cause in CHARGED_CAUSES
    per_scope, total_limit, profile = resolve_limits(state, config)
    by_scope = dict(state.get("repair_attempts_by_scope") or {})
    total = int(state.get("repair_attempts_total") or 0)
    by_cause = dict(state.get("repair_attempts_by_cause") or {})
    last_fp = dict(state.get("repair_last_fingerprint_by_scope") or {})
    last_digest = dict(state.get("repair_last_digest_by_scope") or {})
    log = list(state.get("repair_attempt_log") or [])
    scope_attempts = int(by_scope.get(scope) or 0)
    fp = issue_fingerprint(scope, issues, reason)

    halt_ctx = {
        "scope": scope,
        "profile": profile,
        "limits_source": limits_source(state, config),
        "scope_attempts": scope_attempts,
        "total_attempts": total,
        "per_scope_limit": per_scope,
        "total_limit": total_limit,
        "cause": cause,
        "attempts_by_cause": by_cause,
        "unresolved_reason": reason,
        "fingerprint": fp,
        "last_artifact": {"path": artifact, "digest": input_digest},
        # attempt 来源：此前每次返修派发的 dispatch_id/指纹/输入摘要
        "attempts": [e for e in log if e.get("scope") == scope] or list(log[-6:]),
        # WP-9：committed/voided 分解（旧条目无 status → 视同 committed）。
        # 排障时可直接看出限额被多少“已提交 / 在途预留 / 已作废退款”单占用。
        "attempt_states": {
            "scope": _status_counts(log, scope),
            "all": _status_counts(log),
        },
    }

    if scope in last_fp and scope in last_digest \
            and last_digest[scope] == input_digest and last_fp[scope] == fp:
        return {
            "action": "HALT", "halt_reason": NO_PROGRESS, "fingerprint": fp,
            "detail": (f"返修无进展: {scope} 上次返修后产物摘要与问题指纹均未变化 "
                       f"（已修 {scope_attempts} 次）"),
            "halt": {**halt_ctx, "halt_reason": NO_PROGRESS},
        }
    if charged and (scope_attempts >= per_scope
                    or (total_limit is not None and total >= total_limit)):
        which = (f"scope {scope} 已达 {scope_attempts}/{per_scope}"
                 if scope_attempts >= per_scope
                 else f"全局累计已达 {total}/{total_limit}")
        return {
            "action": "HALT", "halt_reason": BUDGET_EXHAUSTED, "fingerprint": fp,
            "detail": f"返修预算耗尽: {which}",
            "halt": {**halt_ctx, "halt_reason": BUDGET_EXHAUSTED},
        }

    by_cause[cause] = int(by_cause.get(cause) or 0) + 1
    last_fp[scope] = fp
    last_digest[scope] = input_digest
    if charged:
        by_scope[scope] = scope_attempts + 1
        attempt_no = by_scope[scope]
        total_after = total + 1
    else:
        # 非内容原因：不动额度计数，但它仍是一次真实派发（审计要看得见）
        attempt_no = scope_attempts
        total_after = total
    return {
        "action": "SCHEDULE", "attempt_no": attempt_no, "fingerprint": fp,
        "cause": cause,
        "patch": {
            "repair_attempts_by_scope": by_scope,
            "repair_attempts_total": total_after,
            "repair_attempts_by_cause": by_cause,
            "repair_last_fingerprint_by_scope": last_fp,
            "repair_last_digest_by_scope": last_digest,
            "repair_attempt_log": log,  # 调用方追加本次 dispatch_id 后再写回
        },
    }


def attempt_log_entry(scope: str, attempt_no: int, total_no: int, dispatch_id: str,
                      fingerprint: str, input_digest: Optional[str], reason: str,
                      cause: str = "content", status: str = ATTEMPT_RESERVED
                      ) -> Dict[str, Any]:
    return {
        "scope": scope, "attempt": attempt_no, "total": total_no,
        "dispatch_id": dispatch_id, "fingerprint": fingerprint,
        "cause": normalize_cause(cause),
        "input_digest": input_digest, "reason": normalize_evidence(reason)[:300],
        # WP-9：预留即记账（reserved）；提交 / 作废退款只改此状态字段，
        # 条目永不物理删除（审计轨迹完整保留）。
        "status": status,
    }


def resolved_patch(state: Dict[str, Any], scopes: Optional[List[str]] = None
                   ) -> Dict[str, Any]:
    """相关门禁真正 PASS：只解除“本次未解决”标记（前次指纹/摘要）。

    **计数（by_scope / total / log）永不在此重置。** ``scopes=None`` 表示全部
    scope（如 t3_checks 全 PASS）。没有任何未解决标记时返回 {}（不制造空写）。
    """
    last_fp = dict(state.get("repair_last_fingerprint_by_scope") or {})
    last_digest = dict(state.get("repair_last_digest_by_scope") or {})
    targets = list(last_fp) if scopes is None else [s for s in scopes if s in last_fp]
    if not targets and not (scopes is None and last_digest):
        return {}
    for s in targets:
        last_fp.pop(s, None)
        last_digest.pop(s, None)
    if scopes is None:
        last_digest = {}
    return {
        "repair_last_fingerprint_by_scope": last_fp,
        "repair_last_digest_by_scope": last_digest,
    }
