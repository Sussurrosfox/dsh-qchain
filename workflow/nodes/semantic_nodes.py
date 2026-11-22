"""semantic_nodes.py — §6 语义审读轮（Writer → Checker → Gate）。

审计 §6：build 之前必须增加 Writer -> Checker -> Gate。语义审读员
（semantic-checker）与写作者严格分离——审读员只读一个小节候选并返回
结构化问题 JSON（`.pd/semantic/<sec>.json`），**绝不修改候选**。

硬前置（audit §6）：审读结果是串行提交（submit）的硬闸门——
  * 有 blocking issue（conclusion=REVISE）→ 不得提交，只重派该 scope
    的写作者返修，并记录 parent_dispatch_id；
  * 缺审读结果 / digest 过期 / schema 非法 → 不得提交，主控补派审读
    （semantic_repair_target），严禁用旧文件静默替代；
  * NEEDS_EVIDENCE → 同样阻塞提交（证据不足不得放行）。

三个节点（与 T2 写作轮同构的 fan-out/fan-in）：
    t2_plan_check → t2_dispatch_check → t2_join_check → submit

派发计划写在独立的 `.pd/dispatch-plan-semantic.json`（`--plan` 传给
check_dispatch 门禁），不覆盖写作轮计划，保留两轮审计轨迹。
"""

import json
import os
import uuid
from typing import Any, Dict, List, Optional, Tuple

from langgraph.types import interrupt

from ..state import ShrinkCoursewareState
from ..adapters.script_runner import ScriptRunner
from .agent_nodes import (
    REQUEST_DIR_REL,
    _write_worker_files,
    build_request,
    sha256_file,
    write_request_file,
)
from . import agent_evidence
from .section_batch_nodes import (
    _disk_metrics,
    _disk_plan,
    _get_pool,
    _join_timeout,
    _live_pool,
    _load_dispatch_config,
    _parallelism_check,
    _plan_allow_unattested,
    _pool_metrics_attribution,
    _result_field,
    _shrink_output,
    _write_json_atomic,
    dispatch_run_rel,
)

#: 语义审读结果目录（每 scope 一个 JSON，worker 唯一可写路径）
CHECK_DIR_REL = ".pd/semantic"
#: 语义审读轮派发计划（独立于写作轮 .pd/dispatch-plan.json）
CHECK_PLAN_REL = ".pd/dispatch-plan-semantic.json"
#: 语义审读轮门禁报告
CHECK_REPORT_REL = ".pd/reports/check_semantic.json"
#: 写作轮派发计划（只读引用，用于解析 parent_dispatch_id）
AUTHOR_PLAN_REL = ".pd/dispatch-plan.json"

SEMANTIC_PROMPT_FILE = "semantic_check_prompt.md"
SEMANTIC_SCHEMA_VERSION = 1
SEMANTIC_CONCLUSIONS = ("PASS", "REVISE", "NEEDS_EVIDENCE")
#: 语义审读轮累计上限（manual 模式缺结果时防无限 interrupt 熔断）
MAX_SEMANTIC_ROUNDS = 3
#: 判为「必须重派该 scope 写作者返修」的失败态
REVISE_STATUSES = ("revise",)

#: 审读失败态 → 后续路由：
#   missing_result / invalid_result / stale_digest → 补派审读（semantic_repair_target）
#   revise / needs_evidence                   → 重派写作者返修（author repair）
REDISPATCH_CHECK_STATUSES = ("missing_result", "invalid_result", "stale_digest")

#: WP-6 对话层预检失败态：语义审读本身已通过，但作用域对话预检
#: （check_dialogue --sections secN，确定性、秒级）发现问题。不在
#: REDISPATCH_CHECK_STATUSES 之内 → 图路由与 revise 同路：
#: REPAIR_SECTION 不带 semantic_repair_target，返修单发给本节写作者，
#: 对话问题（带行号）并入同一张返修单——不新增预算类型/熔断。
DIALOGUE_FAIL_STATUS = "dialogue_fail"
#: 单节并入返修单的对话问题上限（防爆单；超出部分提示用全量命令自查）
DIALOGUE_REASON_CAP = 8


def _semantic_path(self_dir: str, sec: str) -> str:
    return os.path.join(self_dir, CHECK_DIR_REL, f"{sec}.json")


def _section_digest(self_dir: str, sec: str) -> Optional[str]:
    """候选切片 sha256（审读绑定的对象；缺失返回 None）。"""
    import hashlib

    path = os.path.join(self_dir, f"{sec}.tex")
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _checker_role(sec: str) -> str:
    if sec == "sec0":
        return "开篇引入语义审读专员"
    return f"{sec} 语义审读专员"


def _section_text(self_dir: str, sec: str, limit: int = 6000) -> str:
    """任务包内联的候选切片摘要（audit §12.7：prompt 只发本 scope 摘要）。"""
    path = os.path.join(self_dir, f"{sec}.tex")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return ""
    if len(text) > limit:
        return text[:limit] + "\n% …（候选过长，已截断；审读以磁盘全文为准）"
    return text


def load_checker_result(self_dir: str, sec: str) -> Optional[Dict[str, Any]]:
    path = _semantic_path(self_dir, sec)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


#: scripts 目录（用于复用 check_semantic.py 的打乱血缘台账口径）
_SCRIPTS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "scripts")


def _shuffle_lineage_ok(self_dir: str, record_digest: str,
                        current_digest: str) -> bool:
    """打乱血缘豁免（与 check_semantic.py 同口径）。

    shuffle_options.py 的选项随机重排是语义中性确定性变换；审读记录
    绑定打乱前候选摘要，`.pd/shuffle-map.json` 血缘台账证明当前切片
    是"被审读候选 + 唯一打乱"，此时不得判 stale（否则每次 shuffle
    之后都会全量重派审读员）。
    """
    if not record_digest or not current_digest:
        return False
    try:
        import sys
        if _SCRIPTS_DIR not in sys.path:
            sys.path.insert(0, _SCRIPTS_DIR)
        import check_semantic
        edges = check_semantic.load_shuffle_transitions(self_dir)
        return check_semantic.shuffle_bound(record_digest, current_digest, edges)
    except Exception:
        return False


def dialogue_preflight(self_dir: str, sec: str) -> Tuple[List[str], Optional[str]]:
    """WP-6 对话层预检：作用域限定跑 check_dialogue（确定性、秒级、进程内）。

    语义审读收尾后逐节调用：对话层问题（结构/末句悬置/冲突词/禁宏/
    防泄露，带行号）随语义问题并入同一张返修单，一次派发同时修两者。
    返回 (problems, error)：error 非 None 表示预检本身不可用（导入或
    运行异常），调用方留痕后跳过——对话层终检 t3 全量门禁仍兜底，
    不新增熔断。
    """
    try:
        import sys
        if _SCRIPTS_DIR not in sys.path:
            sys.path.insert(0, _SCRIPTS_DIR)
        import check_dialogue
    except Exception as exc:  # 导入失败 ≠ 对话没问题：fail-open，留痕跳过
        return [], f"check_dialogue 导入失败: {exc}"
    try:
        problems, _warnings, _evidence = check_dialogue.check(self_dir, [sec])
    except Exception as exc:
        return [], f"check_dialogue 作用域检查异常: {exc}"
    return list(problems), None


def _dialogue_preflight_merge(
    self_dir: str,
    scopes: List[str],
    failures: Dict[str, str],
    history: List[str],
) -> Dict[str, List[str]]:
    """WP-6：对本轮已求值的 scope 逐节跑对话预检，返回 {sec: [问题…]}。

    只预检有求值基础的 scope：语义 ok（对话问题独立触发返修）与
    revise/needs_evidence/派发失败态（对话问题并入同一张返修单）。
    REDISPATCH_CHECK_STATUSES 失败态本轮跳过——补派审读后内容不变，
    下一轮求值落地后自然补上；预检异常 fail-open 记 history 后跳过。
    """
    out: Dict[str, List[str]] = {}
    for sec in scopes:
        if not sec:
            continue
        if failures.get(sec) in REDISPATCH_CHECK_STATUSES:
            continue  # 补派优先：本轮无求值基础，对话问题留给补派轮
        problems, error = dialogue_preflight(self_dir, sec)
        if error is not None:
            history.append(f"T2 Check: {sec} 对话预检不可用，本轮跳过（{error}）")
            continue
        if problems:
            out[sec] = problems
    return out


def _dialogue_note(sec: str, problems: List[str]) -> str:
    """对话问题并入返修单的展示文本（WP-6，两处共用）。

    截断至 DIALOGUE_REASON_CAP 防爆单；超出部分提示返修专员用
    作用域命令自查，保证信息不丢失。
    """
    shown = problems[:DIALOGUE_REASON_CAP]
    note = "；".join(shown)
    if len(problems) > len(shown):
        note += (f"；另 {len(problems) - len(shown)} 项见 "
                 f"check_dialogue --sections {sec}")
    return note


def _projection_problems(self_dir: str, data: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """语义投影认证（卡 14）：投影必须能回到父审读产物与真实回执复算。

    投影文件是**宿主确定性生成**的派生物，不是独立证据。只要记录里带
    ``derived_from``，就必须重新核对父产物摘要、派发回执、worker 身份，
    并重算投影内容；任何不符一律判为不可认证（不得「文件在就算过」）。
    """
    try:
        import review_projection
    except Exception as exc:                      # pragma: no cover - 防御性
        return False, [f"review_projection 不可用: {exc}"]
    try:
        problems = review_projection.verify_projection(self_dir, data, "semantic")
    except Exception as exc:                      # pragma: no cover - 防御性
        return False, [f"语义投影认证异常: {exc}"]
    return (not problems), list(problems)


def evaluate_checker_result(
    self_dir: str,
    sec: str,
    expected_digest: Optional[str],
) -> Tuple[str, str]:
    """审读结果求值 → (status, detail)。

    status:
      ok              通过（无 blocking issue）
      revise          有 blocking issue → 重派写作者返修
      needs_evidence  证据不足 → 阻塞提交
      missing_result  结果文件缺失
      invalid_result  schema/scope 非法
      stale_digest     绑定的 section_digest 与当前候选不一致
    """
    data = load_checker_result(self_dir, sec)
    if data is None:
        return "missing_result", "语义审读结果缺失或不是合法 JSON"
    if int(data.get("schema_version") or 0) != SEMANTIC_SCHEMA_VERSION:
        return "invalid_result", (
            f"语义审读结果 schema_version={data.get('schema_version')}，"
            f"期望 {SEMANTIC_SCHEMA_VERSION}")
    if str(data.get("scope") or "") != sec:
        return "invalid_result", (
            f"语义审读结果 scope={data.get('scope')!r} 与本节 {sec!r} 不符")
    lineage_bound = False
    if expected_digest and str(data.get("section_digest") or "") != expected_digest:
        # 打乱血缘豁免：候选经确定性选项重排后摘要必变，血缘台账证明
        # 当前切片源自被审读候选（shuffle 是语义中性变换）。
        # 血缘只豁免“摘要不一致”这一项；审读结论 / blocking issue / schema
        # 仍须逐项判定（卡 05：不得早退 ok，否则 REVISE/NEEDS_EVIDENCE 被吞）。
        if _shuffle_lineage_ok(self_dir, str(data.get("section_digest") or ""),
                               expected_digest):
            lineage_bound = True
        else:
            return "stale_digest", (
                "语义审读绑定的候选摘要与当前切片不一致"
                "（候选已变更，旧审读结果不得复用）")
    conclusion = str(data.get("conclusion") or "")
    if conclusion not in SEMANTIC_CONCLUSIONS:
        return "invalid_result", f"语义审读结论 {conclusion!r} 不在合法集合内"
    issues = data.get("issues")
    if issues is not None and not isinstance(issues, list):
        return "invalid_result", "语义审读 issues 必须是列表"
    if isinstance(data.get("derived_from"), dict):
        # 卡 14：合并终审投影必须先复算认证，再谈结论。投影不是独立证据，
        # 缺父产物 / 父产物被篡改 / 无真实派发回执 / 创审同体 一律非法。
        ok, reasons = _projection_problems(self_dir, data)
        if not ok:
            return "invalid_result", (
                "合并终审投影不可认证: " + "; ".join(reasons[:3]))
    blocking = [
        i for i in (issues or [])
        if isinstance(i, dict) and str(i.get("severity") or "") == "blocking"
    ]
    if conclusion == "REVISE" or blocking:
        detail = "; ".join(
            f"{i.get('code')}: {str(i.get('claim') or '')[:60]}"
            for i in blocking) or "审读结论为 REVISE"
        return "revise", detail
    if conclusion == "NEEDS_EVIDENCE":
        return "needs_evidence", "审读员判定证据不足（NEEDS_EVIDENCE）"
    if lineage_bound:
        return "ok", "打乱血缘有效（候选经确定性选项重排）"
    return "ok", ""


def needs_check(self_dir: str, sec: str) -> bool:
    """该 scope 是否需要（重新）派发审读员。"""
    digest = _section_digest(self_dir, sec)
    if digest is None:
        return True
    status, _ = evaluate_checker_result(self_dir, sec, digest)
    return status != "ok"


def semantic_gate_verdict(
    self_dir: str,
    sec: str,
) -> Tuple[str, str]:
    """submit 硬闸门（audit §6）：返回 (verdict, reason)。

    verdict: PASS / REVISE / BLOCK——BLOCK 表示缺结果/摘要过期/schema
    非法，主控必须补派审读而非放行。

    WP-6：语义 PASS 后追加作用域对话预检（check_dialogue --sections，
    确定性、秒级）。对话违规 → REVISE，返修单 reason 携带对话问题+行号
    （section_nodes 侧 REVISE 一律路由写作者返修，无需改动）。多节批次
    中 join 层只修首个失败节，其余节的对话问题在此逐节收口——每节提交
    前必过本闸。预检自身不可用时 fail-open 放行（t3 全量对话门禁兜底，
    不新增熔断）。
    """
    digest = _section_digest(self_dir, sec)
    if digest is None:
        return "BLOCK", f"切片 {sec}.tex 缺失，无法进行语义审读绑定"
    status, detail = evaluate_checker_result(self_dir, sec, digest)
    if status == "ok":
        problems, error = dialogue_preflight(self_dir, sec)
        if error is not None:
            # 预检不可用 ≠ 对话没问题：fail-open 放行，t3 对话门禁兜底。
            return "PASS", ""
        if problems:
            return ("REVISE",
                    "对话层预检未通过（check_dialogue --sections，"
                    "规则同 t3 对话门禁）: 对话预检未通过: "
                    + _dialogue_note(sec, problems))
        return "PASS", ""
    if status in REDISPATCH_CHECK_STATUSES:
        return "BLOCK", f"语义审读硬前置未满足（{status}）: {detail}"
    return "REVISE", f"语义审读未通过（{status}）: {detail}"


# ---------------------------------------------------------------------------
# 节点 1：规划审读批次
# ---------------------------------------------------------------------------

def _parent_dispatch_ids(state: ShrinkCoursewareState) -> Dict[str, str]:
    """从写作轮结果解析每个 scope 的写作者 dispatch_id（REVISE 时记录父子链）。"""
    out: Dict[str, str] = {}
    for entry in (state.get("dispatch_results") or {}).values():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status") or "") != "ok":
            continue
        scope = str(entry.get("scope") or "")
        did = str(entry.get("dispatch_id") or "")
        if scope and did:
            out[scope] = did
    return out


def _build_check_requests(
    state: ShrinkCoursewareState,
    self_dir: str,
    batch: List[str],
    batch_id: str,
    cfg: Dict[str, Any],
    *,
    dry_run: bool = False,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    parents = _parent_dispatch_ids(state)
    requests: List[Dict[str, Any]] = []
    lines: List[str] = []
    for sec in batch:
        digest = _section_digest(self_dir, sec)
        instruction = (
            f"【语义审读·只读】请审读候选切片 {sec}.tex（sha256={digest}）。"
            f"严格按 prompts/semantic_check_prompt.md 的 schema 输出审读结果 JSON，"
            f"只写 .pd/semantic/{sec}.json，不得修改候选切片或其他任何文件。"
            f"审读绑定：section_digest 必须原样回填 {digest}。"
            f"配套检查说明：审读收尾时本节还会运行确定性对话层预检"
            f"（check_dialogue --sections {sec}：结构、末句悬置、冲突词、"
            f"禁用宏、防泄露，规则同 t3 对话门禁），其结果不占你的审读范围。"
        )
        req = build_request(
            state,
            stage=f"T2_CHECK_{sec.upper()}",
            role=_checker_role(sec),
            prompt_file=SEMANTIC_PROMPT_FILE,
            artifacts=[f"{CHECK_DIR_REL}/{sec}.json"],
            instruction=instruction,
            command=f"python scripts/check_semantic.py {self_dir} --scope {sec}",
            context={
                "section_id": sec,
                "section_digest": digest,
                "section_text": _section_text(self_dir, sec),
                "parent_dispatch_id": parents.get(sec, ""),
                "user_spec": state.get("user_spec", {}),
                # WP-6：返修产物复检同样会跑作用域对话预检；审读员据此
                # 知晓检查范围（对话规则详见 subagent_prompt.md 对话层硬规则）。
                "dialogue_preflight": f"check_dialogue --sections {sec}",
            },
            scope=sec,
            batch_id=batch_id,
            # 2026-11-15：缺省 900s → 3600s（真实任务 20-50 分钟，见
            # scripts/dispatch_attempts.mjs DEFAULT_TIMEOUT_SECONDS 注释）。
            timeout_seconds=int(cfg.get("timeout_seconds") or 3600),
            max_retries=int(cfg.get("max_retries") or 2),
            retry_class="transient",
        )
        if dry_run:
            # WP-10 探针：只构建不落盘（供 pin_batch 与既有批次逐请求对账）
            requests.append(req)
            continue
        req_ref = write_request_file(self_dir, req)
        lines.append(f"T2 Check: 派发 {sec} 语义审读单 (派发单: {req_ref})")
        requests.append(req)
    return requests, lines


def node_t2_plan_check(state: ShrinkCoursewareState) -> Dict[str, Any]:
    """语义审读轮主控：为缺少有效审读结果的 staged scope 规划审读批次。

    - 无待审 scope（全部已有与当前候选摘要匹配的 PASS 审读）→ 直接放行
      到串行提交（stage=T2_SECTIONS_STAGED，零派发不烧 LLM，对应 audit
      §14「无改动重跑不调 LLM」）；
    - `semantic_repair_target`（submit 硬闸门要求补派）强制纳入本批，
      即使已存在审读结果也重派；
    - 派发计划写独立文件并过 check_dispatch 门禁（契约违规硬停止）。
    """
    self_dir = state.get("self_dir") or state.get("project_root", ".")
    expected_sections = list(state.get("expected_sections") or [])
    statuses = dict(state.get("section_statuses", {}))
    history = list(state.get("history", []))
    repair_target = state.get("semantic_repair_target")

    batch: List[str] = []
    for sec in expected_sections:
        # 仅补派缺结果/过期/schema 非法的 scope（needs_check 已覆盖全部
        # 需派发情形）；staged 状态本身不构成派发理由——已有匹配 PASS 审读
        # 的切片零派发放行（audit §14「无改动重跑不调 LLM」）。
        #
        # sec8 缺失自愈补丁（2026-11-10）：作者批窗口（max_concurrency ×
        # batch_window）未覆盖全部节时，legacy 图没有回作者环，未写成的节
        # 没有候选切片（_section_digest 为 None）——审读单拿不到靶
        # （REVIEW_TARGET_MISSING），补派只会空转到 MAX_SEMANTIC_ROUNDS
        # 熔断。此类节跳过审读批，留给作者环（t2_plan_dispatch /
        # repair_section）先补写；补写后 needs_check 自然将其重新纳入。
        if _section_digest(self_dir, sec) is None:
            continue
        if sec == repair_target or needs_check(self_dir, sec):
            batch.append(sec)
    if (repair_target and repair_target in expected_sections
            and repair_target not in batch
            and _section_digest(self_dir, repair_target) is not None):
        batch.insert(0, repair_target)
    for sec in batch:
        statuses[sec] = "staged"

    if not batch:
        active = next(
            (sec for sec in expected_sections if statuses.get(sec) == "staged"),
            None)
        history.append(
            "T2 Check: 全部暂存切片均已有与当前候选匹配的语义审读结果，零派发放行")
        return {
            "stage": "T2_SECTIONS_STAGED",
            "routing_action": "PROCEED",
            "active_section": active,
            "semantic_repair_target": None,
            "history": history,
        }

    rounds = int(state.get("semantic_check_rounds") or 0) + 1
    if rounds > MAX_SEMANTIC_ROUNDS:
        history.append(
            "T2 Check: 语义审读轮次超限（%d > %d），熔断停止"
            % (rounds, MAX_SEMANTIC_ROUNDS))
        return {
            "stage": "HALTED",
            "routing_action": "HALT",
            "error_message": (
                "语义审读轮次超限（%d > %d）：审读结果持续缺失或未通过，"
                "请人工介入（不得静默放行提交）"
                % (rounds, MAX_SEMANTIC_ROUNDS)),
            "semantic_repair_target": None,
            "history": history,
        }

    cfg = _load_dispatch_config(self_dir, state.get("run_scope") or "")

    # WP-10 内容钉死：审读批重建前先探既有未派发批次，内容签名一致 → 复用
    # 既有 batch_id 与盘上派发单；签名不一致（候选摘要真变了）→ 照旧重建。
    pin = agent_evidence.pin_batch(
        self_dir,
        stage="T2_CHECK",
        run_id=str(state.get("run_id") or ""),
        probe_build=lambda bid: _build_check_requests(
            state, self_dir, batch, bid, cfg, dry_run=True)[0],
    )
    if pin is not None:
        batch_id = str(pin["batch_id"])
    else:
        batch_id = f"bat-t2-check-{uuid.uuid4().hex[:8]}"

    # 建池先于计划落盘：min_parallelism 按真实并行度承诺（任务8）
    _pool = _get_pool(
        batch_id, cfg["max_concurrency"], cfg["timeout_seconds"], cfg["max_retries"])
    _effective_limit = _pool.effective_concurrency if _pool is not None else None
    _worker_caps = _pool.worker_capabilities if _pool is not None else {}

    if pin is not None:
        requests = list(pin["requests"])
        build_lines = [
            "T2 Check: 审读批内容未变，钉死复用既有批次 %s（%d 份派发单"
            "沿用盘上文件，不重建）" % (batch_id, len(requests))]
        if pin.get("refreshed"):
            build_lines.append(
                "T2 Check: 钉死复用按证据台账刷新 %d 份派发单 status"
                % len(pin["refreshed"]))
        if pin.get("superseded"):
            build_lines.append(
                "T2 Check: 同内容历史批次 %s 已标记取代" % ",".join(pin["superseded"]))
    else:
        requests, build_lines = _build_check_requests(
            state, self_dir, batch, batch_id, cfg)
    history.extend(build_lines)

    plan_disk = _disk_plan(
        batch_id, batch, requests, cfg["max_concurrency"],
        effective_limit=_effective_limit, worker_capabilities=_worker_caps)
    plan_disk["round"] = "semantic"
    plan_disk["stage"] = "T2_CHECK"
    plan_disk["parent_dispatch_ids"] = _parent_dispatch_ids(state)
    _write_json_atomic(os.path.join(self_dir, CHECK_PLAN_REL), plan_disk)

    runner = ScriptRunner(self_dir)
    report = runner.run_gate_script(
        gate_name="check_dispatch",
        script_name="check_dispatch.py",
        args=[self_dir, "--plan", CHECK_PLAN_REL],
        report_rel_path=".pd/reports/check_dispatch_semantic.json",
        run_id=state.get("run_id", ""),
    )
    history.append(
        "T2 Check: check_dispatch 门禁状态 %s（退出 %s，报告 %s）"
        % (report.get("status"), report.get("exit_code"), report.get("report_path")))
    if report.get("status") != "PASS":
        return {
            "stage": "HALTED",
            "routing_action": "HALT",
            "error_message": f"语义审读派发门禁未通过: {report.get('status')}",
            "history": history,
        }

    # 卡20（C12.2）：语义审读批次同样写批次索引，否则 index.js 的 batch_id
    # 解析漏读 .pd/dispatch-plan-semantic.json，同批独立 section 无法一次取全。
    try:
        agent_evidence.write_batch_index(
            self_dir,
            batch_id=batch_id,
            run_id=state.get("run_id", ""),
            stage="T2_CHECK",
            request_ids=[req.get("dispatch_id") for req in requests],
            plan_rel=CHECK_PLAN_REL.replace("\\", "/"),
            plan_digest=sha256_file(os.path.join(self_dir, CHECK_PLAN_REL)),
            sections=list(batch),
            required_scope_count=plan_disk.get("required_scope_count"),
            dispatch_contract_version=plan_disk.get("dispatch_contract_version"),
            # WP-10：计划重写后同步刷新索引 plan_digest；内容签名留档供审计。
            extra={"content_signature": agent_evidence.batch_content_signature(
                requests)},
        )
        history.append(f"T2 Check: 已写批次索引（batch_id={batch_id}）")
    except ValueError as exc:
        return {
            "stage": "HALTED",
            "routing_action": "HALT",
            "error_message": f"批次索引写入失败: {exc}",
            "history": history,
        }

    dispatch_history = list(state.get("dispatch_history") or [])
    previous_plan = state.get("dispatch_plan") or {}
    if previous_plan.get("batch_id"):
        dispatch_history.append({
            "batch_id": previous_plan.get("batch_id"),
            "sections": list(previous_plan.get("sections") or []),
            "metrics": dict(state.get("dispatch_metrics") or {}),
        })

    state_plan = dict(plan_disk)
    state_plan["requests_full"] = requests
    state_plan["dispatch_config"] = cfg

    history.append(
        "T2 Check: 规划语义审读批次 %s（%d 个 scope，档位 %s 并发 %d）"
        % (batch_id, len(batch), cfg["profile"], cfg["max_concurrency"]))

    return {
        "section_statuses": statuses,
        "dispatch_plan": state_plan,
        "batch_id": batch_id,
        "pending_dispatch": None,
        "active_section": None,
        "semantic_repair_target": None,
        "semantic_check_rounds": rounds,
        "stage": "T2_CHECK_PENDING",
        "routing_action": "PROCEED",
        "dispatch_metrics": {
            "submitted": len(batch),
            "completed": 0,
            "ok": 0,
            "failed": 0,
            "retried": 0,
            "max_in_flight": 0,
            "deferred": 0,
            "reused": 0,
        },
        "dispatch_history": dispatch_history,
        "agent_dispatch_profile": cfg["profile"],
        "history": history,
    }


# ---------------------------------------------------------------------------
# 节点 2：批量派发（只提交，不 join）
# ---------------------------------------------------------------------------

def node_t2_dispatch_check(state: ShrinkCoursewareState) -> Dict[str, Any]:
    """语义审读轮派发节点：整批提交到进程级 WorkerPool，绝不在此 join。

    任务4：join 是 join 节点的专属职责（每 batch 只允许一次）；dispatch
    节点只做校验/提交/记录，deferred 在 submit 时即确定，无需等待。
    """
    self_dir = state.get("self_dir") or state.get("project_root", ".")
    plan = state.get("dispatch_plan") or {}
    batch_id = state.get("batch_id")
    history = list(state.get("history", []))

    if not plan or plan.get("batch_id") != batch_id \
            or plan.get("round") != "semantic":
        return {
            "stage": "HALTED",
            "routing_action": "HALT",
            "error_message": "语义审读计划与当前批次不符（stale plan）",
            "history": history,
        }

    requests = list(plan.get("requests_full") or [])
    if not requests:
        return {
            "stage": "HALTED",
            "routing_action": "HALT",
            "error_message": "语义审读计划缺少完整派发单（requests_full 为空）",
            "history": history,
        }

    cfg = plan.get("dispatch_config") or _load_dispatch_config(self_dir)
    pool = _get_pool(
        batch_id, cfg["max_concurrency"], cfg["timeout_seconds"], cfg["max_retries"])
    pending, skipped = agent_evidence.split_pending_requests(self_dir, requests)
    if skipped:
        history.append(
            "T2 Check: 跳过 %d 个已完成语义审读单（证据在案）：%s"
            % (len(skipped), ", ".join(skipped)))
    for req in pending:
        pool.submit(req)

    stats = pool.stats()
    deferred = int(stats.get("deferred", 0))
    mode = "manual" if deferred > 0 else "parallel"
    history.append(
        "T2 Check: 批次 %s 已提交 %d 个审读请求（模式 %s，deferred=%d）"
        % (batch_id, len(requests), mode, deferred))

    return {
        "stage": "T2_CHECK_RUNNING",
        "dispatch_mode": mode,
        "dispatch_metrics": stats,
        "history": history,
    }


# ---------------------------------------------------------------------------
# 节点 3：汇总回归（审读结论求值 + 硬门禁）
# ---------------------------------------------------------------------------

def _check_interrupt_payload(
    state: ShrinkCoursewareState,
    plan: Dict[str, Any],
    requests: List[Dict[str, Any]],
    batch_id: str,
) -> Dict[str, Any]:
    artifacts: List[str] = []
    before_digests: Dict[str, Optional[str]] = {}
    for req in requests:
        for art in (req.get("artifacts") or []):
            if art not in artifacts:
                artifacts.append(art)
        for rel, digest in (req.get("before") or {}).items():
            before_digests[rel] = digest
    sections = [str(req.get("scope") or "") for req in requests]
    return {
        "type": "AGENT_DISPATCH",
        "batch_id": batch_id,
        "dispatch_id": batch_id,
        "stage": plan.get("stage") or "T2_CHECK",
        "role": "T2 语义审读批派发（semantic-checker × N）",
        "description": (
            f"T2 语义审读批派发：一批 {len(requests)} 个小节审读"
            f"（{', '.join(s for s in sections if s)}）。审读员只读候选切片并"
            f"按 semantic_check_prompt.md 输出结构化 JSON，不得修改候选；"
            f"完成后恢复执行。"
        ),
        "artifacts": artifacts,
        "instruction": "\n\n".join(
            f"[{req.get('scope')}] {req.get('instruction')}" for req in requests),
        "command": " && ".join(
            str(req.get("command") or "") for req in requests if req.get("command")),
        "prompt_file": f"prompts/{SEMANTIC_PROMPT_FILE}",
        "request_refs": [
            f"{REQUEST_DIR_REL}/{req.get('dispatch_id')}.json" for req in requests
        ],
        "before_digests": before_digests,
        "context": {"sections": sections, "user_spec": state.get("user_spec", {})},
        # 卡20（C12.2）：批次入口附可直接执行的 dispatch_args（一次取全批）。
        **agent_evidence.dispatch_protocol_block(
            batch_id=batch_id, self_dir=state.get("self_dir") or "",
        ),
        "max_concurrency": plan.get("max_concurrency"),
        "min_parallelism": plan.get("min_parallelism"),
        "requests": [
            {
                "dispatch_id": req.get("dispatch_id"),
                "scope": req.get("scope"),
                "role": req.get("role"),
                "artifacts": list(req.get("artifacts") or []),
                "instruction": req.get("instruction"),
                "command": req.get("command"),
                "prompt_file": f"prompts/{req.get('prompt_file')}",
                "request_ref": f"{REQUEST_DIR_REL}/{req.get('dispatch_id')}.json",
                "before_digests": req.get("before") or {},
                "input_digest": req.get("input_digest"),
                "timeout_seconds": req.get("timeout_seconds"),
                "parent_dispatch_id": (req.get("context") or {}).get(
                    "parent_dispatch_id", ""),
            }
            for req in requests
        ],
    }


def node_t2_join_check(state: ShrinkCoursewareState) -> Dict[str, Any]:
    """语义审读轮汇总节点：并行结果 / manual 中断恢复 / 磁盘重推导。

    求值后：
      - 全部 ok → 放行串行提交（stage=T2_SECTIONS_STAGED，PROCEED）；
      - revise / needs_evidence → REPAIR_SECTION（重派写作者返修，
        repair_reason 带 parent_dispatch_id 与检查码）；
      - missing/invalid/stale → REPAIR_SECTION + semantic_repair_target
        （图路由改走 t2_plan_check 补派审读，不重派写作者）。
    """
    self_dir = state.get("self_dir") or state.get("project_root", ".")
    expected_sections = list(state.get("expected_sections") or [])
    statuses = dict(state.get("section_statuses", {}))
    history = list(state.get("history", []))
    plan = state.get("dispatch_plan") or {}
    batch_id = state.get("batch_id")
    requests = list(plan.get("requests_full") or [])

    if not plan or plan.get("batch_id") != batch_id \
            or plan.get("round") != "semantic":
        return {
            "stage": "HALTED",
            "routing_action": "HALT",
            "error_message": "语义审读计划与当前批次不符（stale plan）",
            "history": history,
        }
    if not requests:
        return {
            "stage": "HALTED",
            "routing_action": "HALT",
            "error_message": "语义审读计划缺少完整派发单（requests_full 为空）",
            "history": history,
        }

    pool = _live_pool(batch_id)
    join_timeout = _join_timeout(requests)
    raw_results: Dict[str, Any] = {}
    stats: Dict[str, int] = {}
    if pool is not None:
        raw_results = pool.join(timeout=join_timeout)
        stats = pool.stats()
        deferred = int(stats.get("deferred", 0))
        has_all = len(raw_results) >= len(requests)
    else:
        deferred = 1
        has_all = False

    parallel_mode = pool is not None and deferred == 0 and has_all
    ok_scopes: List[str] = []
    failures: Dict[str, str] = {}
    details: Dict[str, str] = {}
    results = dict(state.get("dispatch_results") or {})

    def _record(dispatch_id: str, scope: str, status: str, detail: str,
                attempts: int = 0, output: Any = None) -> None:
        entry: Dict[str, Any] = {
            "dispatch_id": dispatch_id,
            "batch_id": batch_id,
            "scope": scope,
            "status": status,
            "attempts": attempts,
            "error": detail,
            "round": "semantic",
        }
        if output is not None:
            entry["output"] = output
        results[dispatch_id] = entry

    if parallel_mode:
        # ---- 1) PARALLEL：活池真实结果 → 磁盘审读 JSON 求值 ---------------
        for req in requests:
            dispatch_id = str(req.get("dispatch_id") or "")
            scope = str(req.get("scope") or "")
            res = raw_results.get(dispatch_id)
            if res is None:
                failures[scope] = "missing_result"
                details[scope] = "派发池未返回该审读请求的结果"
                _record(dispatch_id, scope, "missing_result", details[scope])
                continue
            status = str(_result_field(res, "status", "unknown") or "unknown")
            if status != "ok":
                failures[scope] = status
                details[scope] = str(_result_field(res, "error") or "审读派发失败")
                _record(dispatch_id, scope, status, details[scope],
                        _result_field(res, "attempts", 0))
                continue
            verdict, detail = evaluate_checker_result(
                self_dir, scope, _section_digest(self_dir, scope))
            _record(dispatch_id, scope, verdict, detail,
                    _result_field(res, "attempts", 0),
                    _shrink_output(_result_field(res, "output")))
            if verdict == "ok":
                ok_scopes.append(scope)
            else:
                failures[scope] = verdict
                details[scope] = detail
        history.append(
            "T2 Check: 批次 %s 并行收尾（通过=%d，未通过=%d）"
            % (batch_id, len(ok_scopes), len(failures)))
    else:
        # ---- 2)/3) MANUAL：中断一次 → 磁盘重推导 -------------------------
        if (state.get("manual_interrupted_batch") == batch_id
                or state.get("dispatch_mode") == "parallel"):
            history.append(
                f"T2 Check: 批次 {batch_id} 已派发过（人工中断恢复或进程重启），"
                f"从磁盘重推导审读结果（不重复 interrupt）")
            allow_unattested = _plan_allow_unattested(plan, self_dir)
            for req in requests:
                dispatch_id = str(req.get("dispatch_id") or "")
                scope = str(req.get("scope") or "")
                verdict, detail = evaluate_checker_result(
                    self_dir, scope, _section_digest(self_dir, scope))
                if verdict in ("missing_result", "invalid_result") \
                        and not allow_unattested:
                    failures[scope] = verdict
                    details[scope] = detail
                    _record(dispatch_id, scope, verdict, detail)
                    continue
                _record(dispatch_id, scope, verdict, detail)
                if verdict == "ok":
                    ok_scopes.append(scope)
                else:
                    failures[scope] = verdict
                    details[scope] = detail
        else:
            payload = _check_interrupt_payload(state, plan, requests, batch_id)
            history.append(
                f"Agent[T2-Check]: 挂起等待人工 / Antigravity 整批语义审读 "
                f"{', '.join(str(r.get('scope')) for r in requests)}")
            response = interrupt(payload)
            if not isinstance(response, dict):
                response = {}
            violation = agent_evidence.dispatch_protocol_violation(response)
            if violation:
                history.append(f"Agent[T2-Check]: {violation}")
                return {
                    "stage": "HALTED",
                    "routing_action": "HALT",
                    "error_message": violation,
                    "dispatch_results": results,
                    "history": history,
                }
            files = response.get("files") or {}
            written: List[str] = []
            for req in requests:
                written.extend(_write_worker_files(self_dir, req, files))
            if written:
                history.append(
                    f"Agent[T2-Check]: 已从中断响应落盘审读结果 "
                    f"{', '.join(sorted(set(written)))}")
            return {
                "manual_interrupted_batch": batch_id,
                "dispatch_mode": "manual",
                "stage": "T2_CHECK_RUNNING",
                "dispatch_results": results,
                "history": history,
            }

    # ---- 度量：并行路径取活池观测；manual 路径只认本批真实批摘要 --------
    # 任务21（C12.4）：manual/恢复路径没有活池，峰值只能来自
    # .pd/dispatch-runs/<batch_id>.json；读不到就是 unknown(None) + 诊断来源，
    # 绝不写死 0 冒充实测。
    if parallel_mode:
        metrics = _pool_metrics_attribution(
            stats, requests, plan,
            reused=int((state.get("dispatch_metrics") or {}).get("reused", 0) or 0))
    else:
        metrics = _disk_metrics(
            requests, ok_scopes, failures,
            reused=int((state.get("dispatch_metrics") or {}).get("reused", 0) or 0),
            self_dir=self_dir, batch_id=batch_id)
        if metrics.get("max_in_flight") is None:
            history.append(
                "T2 Check: 本批并发峰值 unknown（%s，来源 %s；批摘要 %s），"
                "不据未知判定「伪装完成」，也不返修正文"
                % (metrics.get("diagnostics") or "no_run_record",
                   metrics.get("max_in_flight_source"),
                   metrics.get("batch_run_rel") or dispatch_run_rel(batch_id)))
        else:
            history.append(
                "T2 Check: 本批并发观测 峰值=%d（口径 %s，来源 %s，原因 %s/%s）"
                % (int(metrics["max_in_flight"]), metrics.get("observed_scope"),
                   metrics.get("max_in_flight_source"),
                   metrics.get("serial_reason_code"),
                   metrics.get("serial_reason_source")))

    # ---- 并发门禁（任务21 / C12.4）：越界才阻断，低峰值只记原因 ---------
    parallelism = _parallelism_check(plan, metrics, batch_id or "")
    if parallelism["halt"]:
        history.append("T2 Check: 批次 %s %s" % (batch_id, parallelism["halt"]))
        return {
            "stage": "HALTED",
            "routing_action": "HALT",
            "error_message": parallelism["halt"],
            "dispatch_results": results,
            "dispatch_metrics": metrics,
            "history": history,
        }
    if parallelism["warning"]:
        warning = parallelism["warning"]
        metrics = dict(metrics or {})
        metrics["parallelism_warning"] = warning
        history.append(
            "T2 Check: 批次 %s 并发告警 %s（声明 %d，实测 %s，原因 %s/%s）："
            "仅记录原因，不返修正文"
            % (batch_id, warning["code"], warning["declared"], warning["observed"],
               warning["serial_reason_code"], warning["serial_reason_source"]))

    # ---- WP-6：对话层确定性预检（语义收尾后逐节，check_dialogue --sections）
    # 只读、秒级；对话问题（带行号）并入本节同一张返修单，语义+对话一次修完。
    # 度量与并发判定已在上方完成，本段不改变 dispatch_metrics 口径。
    # 补派优先：本批存在缺结果/过期审读时跳过本轮预检（补派轮求值落地后
    # 自然补上），避免「写作者返修 + 补派审读」混合补丁的既有路由歧义。
    dlg_scopes = [str(req.get("scope") or "") for req in requests]
    dlg_problems: Dict[str, List[str]] = {}
    if any(status in REDISPATCH_CHECK_STATUSES
           for status in failures.values()):
        history.append(
            f"T2 Check: 批次 {batch_id} 存在缺结果/过期审读（补派优先），"
            f"本轮跳过对话预检；补派轮求值落地后自然补上")
    else:
        dlg_problems = _dialogue_preflight_merge(
            self_dir, dlg_scopes, failures, history)
    for sec, problems in dlg_problems.items():
        note = _dialogue_note(sec, problems)
        if sec in ok_scopes:
            ok_scopes.remove(sec)
            failures[sec] = DIALOGUE_FAIL_STATUS
            details[sec] = f"对话预检未通过: {note}"
        else:
            details[sec] = f"{details.get(sec, '')}；对话预检未通过: {note}"
        history.append(
            f"T2 Check: {sec} 对话预检发现 {len(problems)} 个问题"
            f"（check_dialogue --sections {sec}，已并入返修单）")

    if failures:
        repair_target = next(
            (sec for sec in expected_sections if sec in failures), None)
        detail = "; ".join(
            f"{scope}={status}({details.get(scope, '')})"
            for scope, status in failures.items())
        parents = _parent_dispatch_ids(state)
        parent_note = ", ".join(
            f"{sec}→{parents.get(sec, 'unknown')}"
            for sec in expected_sections if sec in failures)
        redispatch = [
            sec for sec in expected_sections
            if failures.get(sec) in REDISPATCH_CHECK_STATUSES]
        history.append(
            f"T2 Check: 批次 {batch_id} 存在未通过审读（{detail}），转入返修"
            + (f"（父子链 {parent_note}）" if parent_note else ""))
        # WP-6：纯对话失败（语义审读全部通过）不得伪装成「语义审读未通过」
        # ——返修专员据此对准「修什么」；混合批次沿用语义前缀，
        # 对话问题已通过 details[sec] 并入同一张返修单。
        semantic_fail = any(
            status != DIALOGUE_FAIL_STATUS for status in failures.values())
        reason_head = (
            "语义审读未通过" if semantic_fail
            else "对话层预检未通过（check_dialogue --sections，规则同 t3 对话门禁）")
        patch: Dict[str, Any] = {
            "routing_action": "REPAIR_SECTION",
            "repair_target": repair_target,
            "repair_reason": (
                f"{reason_head}: {detail}"
                + (f"；父子链 {parent_note}" if parent_note else "")),
            "stage": "REPAIR_LOOP",
            "dispatch_results": results,
            "dispatch_metrics": metrics,
            "history": history,
        }
        if redispatch:
            # 缺结果/摘要过期/schema 非法 → 补派审读（不是写作者的错）
            patch["semantic_repair_target"] = redispatch[0]
        return patch

    active_section = next(
        (sec for sec in expected_sections if statuses.get(sec) == "staged"), None)
    history.append(
        f"T2 Check: 批次 {batch_id} 全部审读通过，{len(ok_scopes)} 个切片获得提交资格")
    return {
        "active_section": active_section,
        "routing_action": "PROCEED",
        "stage": "T2_SECTIONS_STAGED",
        "dispatch_results": results,
        "dispatch_metrics": metrics,
        "semantic_repair_target": None,
        "history": history,
    }
