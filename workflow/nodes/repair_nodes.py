"""repair_nodes.py — Targeted repair dispatch and verification loop.
Dispatches specific repair instructions to the problematic section,
and halts if no artifact changes are made.

卡 06（DATA-CONTRACTS C3）：内容返修有**持久**上限与无进展熔断——
计数 / 前次 issue 指纹 / 前次产物摘要全部写进 checkpoint 状态（见
``workflow/repair_budget.py``）；dispatch 返回 ok **不清零**，只有相关门禁真正
PASS 才解除“本次未解决”标记；全局累计永不重置。
"""

import json
import os
from typing import Dict, Any, List, Optional, Tuple
from ..state import ShrinkCoursewareState
from .. import repair_budget
from .. import recovery
from .. import issues as issues_mod
from ..adapters.script_runner import ScriptRunner
from .agent_nodes import (build_request, write_request_file, run_dispatch,
                          snapshot, _dispatch_target_sec)


def _halt_repair(state: ShrinkCoursewareState, history: List[str], plan: Dict[str, Any],
                 reason: str) -> Dict[str, Any]:
    """无进展 / 预算耗尽 → HALT，并附未解决 issue、最后产物、attempt 来源。"""
    history.append(f"Repair: {plan['detail']}，熔断停止 [{plan['halt_reason']}]")
    cause = ("budget_exhausted" if str(plan.get("halt_reason") or "") ==
             "repair_budget_exhausted" else "no_progress")
    return {
        "stage": "HALTED",
        "routing_action": "HALT",
        "error_message": f"{plan['detail']}: {reason}",
        "repair_halt": plan["halt"],
        # RC-3：不再只给一句 error_message——给出闭集恢复动作与真人批准入口，
        # 免得下一个人现写 sqlite 手术脚本。
        "halt_payload": recovery.build_halt_payload(
            cause=cause, reason=f"{plan['detail']}: {reason}",
            gate="repair", target=state.get("repair_target"),
            dispatch_id=state.get("pending_dispatch"),
            budget={"per_scope": (state.get("repair_attempts_by_scope") or {}),
                    "total": state.get("repair_attempts_total"),
                    "halt": plan.get("halt")}),
        "history": history,
    }


def _failure_cause(state: ShrinkCoursewareState) -> str:
    """RC-4：判定这次返修属于哪类失败，决定是否消耗内容返修额度。

    优先级：显式 ``repair_failure_cause``（节点自己已经知道原因）> issue 的
    ``repair_kind``（路由表给的分类）> 返修理由里的契约特征词 > content。

    额度只给 content——契约漂移/缺资产/环境缺口不是写作者的过错，让它们吃掉
    额度，真实内容问题就无额度可用了（本次 run 的 sec2 2/2 就是这样没的）。
    """
    explicit = state.get("repair_failure_cause")
    if explicit:
        return repair_budget.normalize_cause(explicit)
    for issue in (state.get("repair_issues") or []):
        if not isinstance(issue, dict):
            continue
        kind = str(issue.get("repair_kind") or "")
        if kind in ("asset", "environment", "deterministic"):
            return kind
        if kind == "human":
            return "infrastructure"
    reason = str(state.get("repair_reason") or "")
    for marker in ("当前状态为", "输入摘要已变化", "没有当前 attempt",
                   "缺少冻结的", "不能 submit", "作废（stale）"):
        if marker in reason:
            return "contract"
    return "content"


# ---------------------------------------------------------------------------
# WP-13（no-change 自纠路由，fix-plan-20261119）：失败门禁报告 → 返修单
# context.report_issues；报告可定位目标与被派发目标对不上 → 误路由。
# ---------------------------------------------------------------------------

#: repair_reason 文本片段 → (state 门禁通道, 门禁名, 报告兜底相对路径)。
#: 先匹配者胜；reason 未命中 / 通道无报告 / 磁盘报告也缺失 → report_issues
#: 为空（run_dispatch 对空 report_issues 维持原 no-change HALT，绝不误判）。
_REASON_GATE_MAP: List[Tuple[str, str, str, str]] = [
    ("渲染质量门禁未通过", "render_gate", "check_render", ".pd/reports/check_render.json"),
    ("构建排版未通过", "build_gate", "build", ".pd/reports/build.json"),
    ("对话层结构或泄露检查未通过", "dialogue_gate", "check_dialogue", ".pd/reports/check_dialogue.json"),
    ("编号结构检查未通过", "check_numbering_gate", "check_numbering", ".pd/reports/check_numbering.json"),
    ("教学语义与自足性门禁未通过", "pedagogy_gate", "check_pedagogy", ".pd/reports/check_pedagogy.json"),
    ("来源忠实性门禁未通过", "fidelity_gate", "check_fidelity", ".pd/reports/check_fidelity.json"),
    ("语义审读门禁未通过", "semantic_gate", "check_semantic", ".pd/reports/check_semantic.json"),
    # WP-6 之后 semantic_nodes 新产两类 reason，此前不在表内 → report_issues 恒空，
    # 返修专员拿不到定位信息（2026-11-22 审计）。
    ("语义审读未通过", "semantic_gate", "check_semantic", ".pd/reports/check_semantic.json"),
    ("对话层预检未通过", "dialogue_gate", "check_dialogue", ".pd/reports/check_dialogue.json"),
    ("产物血缘链断裂", "provenance_gate", "check_provenance", ".pd/reports/check_provenance.json"),
    ("教学预算或题量规划不合规", "budget_gate", "check_budget", ".pd/reports/check_budget.json"),
    ("教学预算检查未通过", "budget_gate", "check_budget", ".pd/reports/check_budget.json"),
    ("双版防泄露检查未通过", "compare_gate", "compare_versions", ".pd/reports/compare.json"),
    ("compare 存在疑似泄露项", "compare_gate", "compare_versions", ".pd/reports/compare.json"),
    ("选择题选项随机打乱未通过", "shuffle_gate", "check_shuffle", ".pd/reports/shuffle_options.json"),
    ("教学验收未通过", "acceptance_gate", "check_acceptance", ""),
]

#: report_issues 截断上限（渲染类报告的条目数可能远超定位所需）。
_REPORT_ISSUES_CAP = 50


def _resolve_gate_report(state: ShrinkCoursewareState, reason: str, self_dir: str
                          ) -> Tuple[Optional[Dict[str, Any]], str]:
    """repair_reason → (失败门禁报告 dict or None, gate 名)。

    报告路径解析路线（WP-13）：
      1. reason 命中映射表 → 优先取 state 门禁通道里的 GateReport
         （门禁失败路由返修时，_routed_failure 已把整份报告写进对应通道）；
      2. 通道缺失/为空 → 读磁盘报告 ``.pd/reports/<report>.json`` 兜底，
         包装成 ``{"raw_report": ...}`` 交给 issues.normalize_report 统一解析。
    """
    for marker, channel, gate_name, fallback_rel in _REASON_GATE_MAP:
        if not marker or marker not in reason:
            continue
        report = state.get(channel)
        if isinstance(report, dict) and (
                report.get("raw_report") is not None or report.get("issues")):
            return report, gate_name
        if fallback_rel:
            path = os.path.join(self_dir, *fallback_rel.replace("\\", "/").split("/"))
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8-sig") as f:
                        raw = json.load(f)
                except (OSError, ValueError):
                    raw = None
                if isinstance(raw, dict):
                    return {"raw_report": raw}, gate_name
        return None, gate_name
    return None, ""


def _issue_section(issue: Dict[str, Any]) -> Optional[str]:
    """尽力判定一条 C2 issue 归属的切片（scope / repair_target / 证据定位）。"""
    for key in ("repair_target", "scope"):
        val = str(issue.get(key) or "").strip()
        if val and val.startswith("sec"):
            return val
    loc = str(issue.get("artifact") or "")
    if loc.startswith("sec") and loc.endswith(".tex"):
        return loc[:-len(".tex")]
    try:
        return issues_mod.locate_section(issue)
    except Exception:
        return None


def _issue_raw_layers(issue: Dict[str, Any]) -> List[Dict[str, Any]]:
    """取出 issue 上所有可能带定位字段的原始层（外层在前，嵌套在后）。

    现实里有两种装法：门禁把 line/hint 直接写在 issue 条目顶层（C2 原样保留
    在 `evidence.raw`），或者条目自己又套一层 `evidence.raw`。只认一种就
    会把定位信息丢掉——A28 的教训正是「定位信息全丢，子 Agent 只能猜」。
    """
    layers: List[Dict[str, Any]] = []
    evidence = issue.get("evidence")
    if isinstance(evidence, dict) and isinstance(evidence.get("raw"), dict):
        outer = evidence["raw"]
        layers.append(outer)
        nested = outer.get("evidence")
        if isinstance(nested, dict) and isinstance(nested.get("raw"), dict):
            layers.append(nested["raw"])
    return layers


def _issue_detail(issue: Dict[str, Any]) -> str:
    """从 evidence.raw 里提炼位置/提示（报告字段名各门禁不统一，尽力而为）。"""
    layers = _issue_raw_layers(issue)
    bits: List[str] = []
    for key in ("line", "lineno", "loc", "where", "anchor"):
        for raw in layers:
            val = raw.get(key)
            if val not in (None, "", []):
                bits.append(f"{key}={val}")
                break
        if bits:
            break
    for key in ("hint", "fix", "suggestion", "advice", "evidence"):
        found = None
        for raw in layers:
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                found = val.strip()[:160]
                break
        if found:
            bits.append(f"{key}: {found}")
            break
    if not bits and str(issue.get("qid") or ""):
        bits.append(f"qid={issue['qid']}")
    return "；".join(bits)


def _collect_report_issues(state: ShrinkCoursewareState, reason: str,
                           self_dir: str,
                           target_scope: Optional[str] = None
                           ) -> List[Dict[str, Any]]:
    """失败门禁报告 → 返修单 context.report_issues（≤50 条，best-effort）。

    条目形状 ``{code, message, qid?, scope?, severity?, detail?}``——与
    issues.normalize_report 的 C2 issue 对齐，只留定位/复核所需字段。报告缺失/
    解析失败一律返回 []：上下文增强绝不能阻断返修派发本身（空表在 run_dispatch
    维持原 HALT）。

    A28（2026-11-27 修复）：旧实现只搬 code/message 两字段，且**不按目标切片
    过滤**，于是给 sec2 的返修单里塞了 4 条属于 sec1（早已 fixed）的条目、
    定位信息全丢——子 Agent 只能靠猜。事故：CA_11.2 运行里 sec2 返修单必须
    由 Lead 手工重写指令才能用（2729 字符）。现在：① 剔除**已关闭/已修复**
    的条目（status ∈ fixed/resolved/closed/…，与切片无关——按切片整类剔除会
    毁掉 WP-13 的误路由自纠线索，见 test_w13_e/f/g）；② 带上 severity /
    artifact / evidence 提炼出的位置与提示，让返修指令可执行。
    """
    try:
        report, gate_name = _resolve_gate_report(state, reason, self_dir)
        if not report:
            return []
        c2 = issues_mod.normalize_report(report, gate_name)
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for issue in c2:
        if not isinstance(issue, dict):
            continue
        if _issue_status(issue) in _CLOSED_ISSUE_STATUSES:
            # 已修复/已关闭条目不该跟着新返修单走（CA.11.2 事故：给 sec2 的
            # 返修单里塞了 4 条 sec1 早已 fixed 的验收条目）。
            # 注意：**不能**改��按「切片不同」整类剔除——WP-13 的误路由自纠
            # （test_w13_e/f/g）正是靠「报告点名了别的切片」这条线索，剔掉就等于
            # 把误路由检测废了。这里只按**状态**判定是否还活着。
            continue
        entry: Dict[str, Any] = {
            "code": str(issue.get("code") or ""),
            "message": str(issue.get("message") or ""),
        }
        if issue.get("qid"):
            entry["qid"] = str(issue["qid"])
        if issue.get("scope"):
            entry["scope"] = str(issue["scope"])
        elif _issue_section(issue):
            # 报告没写 scope 但能从 artifact/repair_target 反推 → 补上，便于
            # 子 Agent 判断这条是否与自己有关（target_scope 只做兜底标注，
            # 不再用于整类剔除，见 A28 的二次校准）。
            entry["scope"] = str(_issue_section(issue))
        if issue.get("severity"):
            entry["severity"] = str(issue["severity"])
        if issue.get("artifact"):
            entry["artifact"] = str(issue["artifact"])
        detail = _issue_detail(issue)
        if detail:
            entry["detail"] = detail
        out.append(entry)
        if len(out) >= _REPORT_ISSUES_CAP:
            break
    return out


#: 已经关闭/已修复的 issue 状态词（大小写无关）。这类条目不该再进返修单。
_CLOSED_ISSUE_STATUSES = frozenset(
    ("fixed", "resolved", "closed", "verified", "done", "superseded",
     "ignored", "wontfix"))


def _issue_status(issue: Dict[str, Any]) -> str:
    """issue 的当前状态（小写）；取不到返回空串（= 视作还活着）。"""
    for raw in _issue_raw_layers(issue):
        val = raw.get("status")
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    val = issue.get("status")
    if isinstance(val, str) and val.strip():
        return val.strip().lower()
    return ""


#: 返修指令里逐条展开的问题上限（再多也不利于子 Agent 执行；其余以
#: 「另有 N 条，见 .pd/agent-requests/<id>.json 的 report_issues」收口）。
_INSTRUCTION_ISSUES = 20


def _repair_instruction(tex_filename: str, target_sec: str, reason: str,
                        report_issues: Optional[List[Dict[str, Any]]] = None
                        ) -> str:
    """返修派发单的可执行指令（A28：从一句话升级为逐条 + 硬约束 + 自检）。

    设计取舍：指令里只放**门禁已经证明存在**的问题，不给返修者自由发挥空间；
    约束项固定为本次运行踩过的坑（忠实性、`\\ansspace` 独占一行、`\\fillin`
    三参互斥、环境配平、qid 不重排、产物摘要必须变化）。
    """
    issues = [i for i in (report_issues or []) if isinstance(i, dict)]
    head = [
        f"【定点返修】目标文件：{tex_filename}（只改这一个文件，别动其它产物）",
        f"目标切片：{target_sec}",
        f"失败门禁原因：{reason or '门禁未通过'}",
    ]
    body: List[str] = []
    if issues:
        body.append(f"需要逐条修复的 {len(issues)} 条问题（门禁报告原文）：")
        for idx, issue in enumerate(issues[:_INSTRUCTION_ISSUES], 1):
            tag = issue.get("code") or "ISSUE"
            qid = f" {issue['qid']}" if issue.get("qid") else ""
            msg = str(issue.get("message") or "").strip() or \
                f"（报告未给出 message，请按 {tag} 的语义自查该文件）"
            body.append(f"{idx}. [{tag}]{qid} {msg[:400]}")
            if issue.get("detail"):
                body.append(f"   定位/提示：{issue['detail']}")
        extra = len(issues) - _INSTRUCTION_ISSUES
        if extra > 0:
            body.append(f"（另有 {extra} 条同类问题未展开，见派发单 context.report_issues）")
    else:
        body.append(
            "门禁未给出结构化问题清单：请按失败门禁的类别逐项自查该文件，"
            "只修正实质内容，不要为了“看起来变了”而改写措辞或标点。")
    body.extend([
        "硬约束（违反任何一条都算没修好）：",
        "1. 只改目标文件；题号锚点 `% qid:` 一律保持原序、不增不删（本切片题目数固定）。",
        "2. 忠实性：不得引入原稿没有的知识点/公式/例题；内容缺口只能回原稿补。",
        "3. 答题留白用 `\\ansspace{<高度>}` **独占一行**（不要尾随 `\\\\`）；"
        "填空用 `\\fillin[答案]{宽度}[干扰1/干扰2/干扰3]`，答案必须是选项之一。",
        "4. solution / teacherNote / microknowledge / probchain 等环境必须成对闭合。",
        "5. 修完必须有实质字节变化（不改文件会被判 no-change 并直接熔断这条回路）。",
        "完工回报：逐条说明「问题 → 你改了哪一行 → 为什么这算修好」，并给出自查命令输出。",
    ])
    return "\n".join(head + [""] + body)


def _misroute_inheritance(state: ShrinkCoursewareState,
                          target_sec: str) -> Optional[Dict[str, Any]]:
    """WP-13 回环封口：目标曾被 no-change 误路由自纠改派过 → 新单继承标记。

    run_dispatch 自纠改派时会在 dispatch_results 里给原派发单打
    ``misrouted_targets`` 标记；之后 repair_section 若又为同一目标建新单
    （典型：定位器再次误选该目标），新单 context 直接继承
    auto_corrected_from / misrouted——该目标再次 no-change 即 [MISROUTE]
    HALT，绝不二次自动改派（设计：单次自纠封顶）。
    """
    results = state.get("dispatch_results")
    if not isinstance(results, dict):
        return None
    for old_id in reversed(list(results.keys())):
        entry = results[old_id]
        if not isinstance(entry, dict):
            continue
        targets = entry.get("misrouted_targets")
        if not isinstance(targets, list):
            continue
        if any(str(t) == str(target_sec) for t in targets):
            misrouted = [str(t) for t in targets if str(t)]
            if str(target_sec) not in misrouted:
                misrouted.append(str(target_sec))
            return {"auto_corrected_from": str(old_id), "misrouted": misrouted}
    return None


def _void_stale_inline_reservations(merged_state, target_sec, self_dir,
                                    new_dispatch_id):
    """Wave-3 遗留 B：退掉该 scope 已自纠但从未派发的内联纠偏预留。

    事故形态：``_no_change_misroute`` 的内联纠偏单只随 patch 落 state、
    **从不写** ``.pd/agent-requests/``（写了会留孤儿单触发
    EVIDENCE_MISSING）。当图随后走到 ``node_repair_section`` 重建同 scope
    正式返修单时，那张内联单永远不会再被派发，它的 reserved 预留却仍占着
    ``by_scope`` 计数——1 轮误路由修烧 2 份额度。

    识别口径（全部满足才退）：
      1. 条目 scope == 本次 target_sec；
      2. ``status == reserved`` 且未 void（committed/voided 一律不动）；
      3. 派发单**从未落盘**（``.pd/agent-requests/<id>.json`` 不存在——
         落过盘的是正式单，它的预留是活的）；
      4. 已自纠来源：存在 ``dispatch_results[*]["misroute_corrected_to"]
         == 条目 dispatch_id``（内联单的出生印记）。

    退款原因固定 ``misrouted``（闭集成员；与 _no_change_misroute 对旧误派
    单的 void 同款）。返回 ``{"patch": 合并后的退款 patch, "history": 追加
    行}``；无可退 → ``{}``。幂等：重复调用对已 void 条目 noop。
    """
    results = merged_state.get("dispatch_results") or {}
    corrected_ids = set()
    for res in results.values():
        if isinstance(res, dict):
            cid = str(res.get("misroute_corrected_to") or "")
            if cid:
                corrected_ids.add(cid)
    if not corrected_ids:
        return {}
    patch = {}
    history = []
    for entry in (merged_state.get("repair_attempt_log") or []):
        if not isinstance(entry, dict):
            continue
        did = str(entry.get("dispatch_id") or "")
        if (not did or did == new_dispatch_id
                or str(entry.get("scope") or "") != str(target_sec)
                or entry.get("status") != repair_budget.ATTEMPT_RESERVED
                or entry.get("voided")):
            continue
        if did not in corrected_ids:
            continue
        req_path = os.path.join(self_dir, ".pd", "agent-requests", did + ".json")
        if os.path.isfile(req_path):
            continue  # 落过盘 → 正式单，预留是活的，不退
        info = repair_budget.void_repair(
            merged_state, did, repair_budget.VOID_MISROUTED)
        if info.get("action") == "voided":
            merged_state = {**merged_state, **(info.get("patch") or {})}
            patch.update(info.get("patch") or {})
            history.append(
                f"Repair: 退掉 {target_sec} 已自纠未派发的内联预留 {did}"
                f"（misrouted；避免 1 轮误路由修烧 2 份额度）")
    return {"patch": patch, "history": history} if patch else {}


def node_repair_section(state: ShrinkCoursewareState) -> Dict[str, Any]:
    """Dispatch targeted repair request for a specific section or LaTeX macro."""
    self_dir = state.get("self_dir") or state.get("project_root", ".")
    expected_sections = state.get("expected_sections") or []
    # 返修目标解析：显式 repair_target > 当前在写切片 > 首个计划切片。
    # 旧实现缺失时硬编码 "sec1"，会把构建/比对等全局失败误派给第一节。
    target_sec = (
        state.get("repair_target")
        or state.get("active_section")
        or (expected_sections[0] if expected_sections else None)
        or "sec1"
    )
    reason = state.get("repair_reason", "需要修复门禁未通过项")
    history = list(state.get("history", []))

    if any(target_sec.endswith(ext) for ext in (".md", ".tex", ".json", ".yaml")):
        tex_filename = target_sec
    else:
        tex_filename = f"{target_sec}.tex"

    # C3：先判无进展/额度，再安排返修。输入摘要 = 返修前该产物的 sha256。
    input_digest = snapshot(self_dir, [tex_filename]).get(tex_filename)
    # RC-4：失败原因决定是否消耗内容返修额度（额度是给写作者的）。
    cause = _failure_cause(state)
    # A5：返修上限的运维覆盖走 config.yaml（扁平键或 agent_dispatch 子块），
    # 不再需要拿 msgpack 二进制改 checkpoint 的 repair_per_scope_limit。
    repair_cfg = repair_budget.load_repair_overrides(self_dir)
    plan = repair_budget.plan_repair(
        state, target_sec, reason, input_digest,
        issues=state.get("repair_issues"), artifact=tex_filename,
        config=repair_cfg, cause=cause)
    if plan["action"] == "HALT":
        return _halt_repair(state, history, plan, reason)

    # retry_count 保留为 legacy 展示字段（本回路累计安排的返修次数）；
    # 熔断判定已改由持久计数承担，dispatch ok 不再把它清零。
    retry_count = state.get("retry_count", 0) + 1
    # WP-13：失败门禁的 issue 摘要随单携带（run_dispatch 的 no-change 分歧器
    # 据此判「误路由 vs 真没修好」）；报告缺失/解析失败 → 空表 → 原 HALT 语义不变。
    req_context: Dict[str, Any] = {"repair_reason": reason, "target_section": target_sec}
    report_issues = _collect_report_issues(state, reason, self_dir,
                                           target_scope=target_sec)
    if report_issues:
        req_context["report_issues"] = report_issues
    # WP-13 回环封口：同目标曾被自纠改派过 → 新单继承单次自纠标记。
    inherited = _misroute_inheritance(state, target_sec)
    if inherited:
        req_context.update(inherited)
    req = build_request(
        state,
        stage="REPAIR",
        role=f"{target_sec} 返修专员",
        prompt_file="subagent_prompt.md",
        artifacts=[tex_filename],
        # A28：一句话指令 → 逐条问题 + 硬约束 + 自检要求。旧指令只写
        # 「请修改 X.tex 并修复违规项」，子 Agent 必须自己翻 .pd 报告猜问题，
        # 实际运行中每次都要 Lead 手工重写指令才能派出去。
        instruction=_repair_instruction(tex_filename, target_sec, reason,
                                        report_issues),
        command=f"python scripts/pdstate.py self/ submit {target_sec}",
        context=req_context,
        scope=target_sec
    )
    req_ref = write_request_file(self_dir, req)
    charged = cause in repair_budget.CHARGED_CAUSES
    history.append(
        f"Repair: 已派发 {target_sec} 返修任务 (第 {plan['attempt_no']} 次/本 scope，"
        f"全局第 {plan['patch']['repair_attempts_total']} 次，原因 {cause}"
        f"{'' if charged else '（不占内容额度）'}，派发单: {req_ref})")
    if inherited:
        history.append(
            f"Repair: {target_sec} 此前曾被 no-change 误路由自纠改派过，"
            f"本单继承单次自纠标记（再次 no-change 即 [MISROUTE] HALT）")

    # 计数 + 指纹 + 输入摘要与派发单在**同一次**状态更新里落盘（先持久化后派发）。
    budget_patch = plan["patch"]
    budget_patch["repair_attempt_log"] = list(budget_patch["repair_attempt_log"]) + [
        repair_budget.attempt_log_entry(
            target_sec, plan["attempt_no"], budget_patch["repair_attempts_total"],
            req["dispatch_id"], plan["fingerprint"], input_digest, reason,
            cause=cause)
    ]
    # Wave-3 遗留 B：正式单重建前，退掉同 scope 已自纠（auto_corrected_from
    # 链）但从未落盘派发的内联纠偏预留——它永远不会被派发，却占着 by_scope
    # 计数（1 轮误路由修烧 2 份额度）。对新单自身幂等（刚写盘的正式单跳过）。
    inline_void = _void_stale_inline_reservations(
        {**state, **budget_patch}, target_sec, self_dir, req["dispatch_id"])
    if inline_void:
        budget_patch.update(inline_void["patch"])
        history.extend(inline_void["history"])
    return {
        **budget_patch,
        "repair_halt": None,
        "pending_dispatch": req,
        "retry_count": retry_count,
        "active_section": target_sec,
        "repair_target": target_sec,
        "stage": "REPAIR_LOOP",
        "history": history
    }


def _plan_rel(target: str) -> str:
    """确定性修复计划的规范位置（按产物名分组，便于人写、便于审计）。"""
    stem = (target or "artifact").replace("\\", "/").strip("/").replace("/", "__")
    if stem.lower().endswith(".tex"):
        stem = stem[:-4]
    return f".pd/repairs/{stem}.plan.json"


_PLAN_TEMPLATE = {
    "schema_version": 1,
    "reason": "",
    "_说明": [
        "这是确定性修复计划的空模板。每个 op 都必须带 expect_before_sha256（CAS），",
        "命中数不符或摘要不符时整批放弃、不落盘（见 scripts/patch_artifact.py）。",
        "可用 op：replace_literal / append_section / ensure_table_row / copy_asset。",
        "填好删掉本 _说明 键，再 resume 流水线即可由引擎执行（不派 Agent）。",
    ],
    "ops": [
        {
            "op": "replace_literal",
            "path": "coverage-map.md",
            "expect_before_sha256": "<sha256 of coverage-map.md>",
            "old": "<待替换的原文片段>",
            "new": "<替换后的文本>",
            "expect_count": 1,
        }
    ],
}


def node_repair_deterministic(state: ShrinkCoursewareState) -> Dict[str, Any]:
    """RC-2：执行确定性修复（不派 Agent）。

    查找 ``.pd/repairs/<target>.plan.json``：

      * 存在 → 调 ``scripts/patch_artifact.py`` 执行（白名单 op + CAS + 自检）。
        成功则回到门禁重跑；失败（CAS 不符/命中数不符）→ HALT，绝不半改。
      * 不存在 → 写出**空模板**并 HALT，error_message 指名模板路径。
        这是"先暴露后补表"的收敛兜底：不猜、不盲改、不派 Agent。

    审计口径：本节点把执行者记为 ``engine``（与 agent 并列的合法执行者），
    产物仍必须落盘并能被门禁复核——证据链不变。
    """
    self_dir = state.get("self_dir") or state.get("project_root", ".")
    history = list(state.get("history", []))
    target = (state.get("repair_target") or state.get("det_repair_target")
              or "artifact")
    plan_rel = state.get("det_repair_plan") or _plan_rel(target)
    plan_abs = os.path.join(self_dir, *plan_rel.split("/"))

    if not os.path.isfile(plan_abs):
        os.makedirs(os.path.dirname(plan_abs), exist_ok=True)
        try:
            with open(plan_abs, "w", encoding="utf-8") as f:
                json.dump(_PLAN_TEMPLATE, f, ensure_ascii=False, indent=2)
        except OSError as exc:
            history.append(f"Repair(det): 模板写入失败: {exc}")
        history.append(
            f"Repair(det): 缺确定性修复计划 {plan_rel}，已写出空模板，停机待补")
        return {
            "stage": "HALTED",
            "routing_action": "HALT",
            "repair_kind": "deterministic",
            "engine_repair": {"worker": "engine", "plan": plan_rel,
                              "status": "plan_missing"},
            "error_message": (
                f"确定性修复（{target}）缺计划：请填写 {plan_rel} 后 resume 重跑；"
                f"本轮不派 Agent、不盲改产物"),
            "history": history,
        }

    history.append(f"Repair(det): 执行确定性修复计划 {plan_rel}")
    runner = ScriptRunner(self_dir)
    ledger_rel = f".pd/repairs/{os.path.basename(plan_rel)}.result.json"
    ledger_abs = os.path.join(self_dir, *ledger_rel.split("/"))
    code, out, err = runner.run_script(
        "patch_artifact.py", [self_dir, plan_abs, "--json", ledger_abs])
    detail = ((err or out or "").strip().splitlines() or [""])[-1][:300]
    if code != 0:
        history.append(f"Repair(det): 计划未通过（exit {code}）: {detail}")
        return {
            "stage": "HALTED",
            "routing_action": "HALT",
            "repair_kind": "deterministic",
            "engine_repair": {"worker": "engine", "plan": plan_rel,
                              "status": "failed", "detail": detail},
            "error_message": (
                f"确定性修复未通过（{target}）: {detail}；"
                f"计划 {plan_rel} 未被应用（整批放弃，产物未被改动）"),
            "history": history,
        }
    history.append(f"Repair(det): 计划已应用（engine）: {detail}")
    return {
        "stage": "T3_CHECKS_PENDING",
        "routing_action": "PROCEED",
        "repair_kind": "deterministic",
        "engine_repair": {"worker": "engine", "plan": plan_rel,
                          "status": "applied", "ledger": ledger_rel},
        "repair_target": None,
        "repair_reason": "",
        "history": history,
    }


def node_repair_await(state: ShrinkCoursewareState) -> Dict[str, Any]:
    """Wait for repaired artifacts to be produced and modified.

    本节点**只**执行一次 run_dispatch：内容失败（缺产物/无变更/无证据）由派发层
    直接返回 HALTED，不在同一 prompt 上重试；也不动任何返修计数——
    成功派发不清零 retry_count / repair_*，门禁 PASS 才解除未解决标记。
    """
    # F2（defense in depth）：上游 repair_section 熔断时 state 已是 HALTED，
    # 这里绝不能把 stage 改写成 T2_SECTIONS_STAGED/PROCEED——那会把"预算耗尽"
    # 变成"返修成功"，让流水线带着未修的问题继续往交付走。原样传回 HALT。
    if state.get("stage") == "HALTED" or state.get("routing_action") == "HALT":
        history = list(state.get("history", []))
        history.append("Repair: 上游已熔断（stage=HALTED），repair_await 不再改写状态")
        return {
            "stage": "HALTED",
            "routing_action": "HALT",
            "error_message": state.get("error_message") or "返修回路已熔断",
            "repair_halt": state.get("repair_halt"),
            # 原样带出上游 halt_payload（恢复入口不因经过一个节点而丢失）
            "halt_payload": state.get("halt_payload"),
            "history": history,
        }
    req = state.get("pending_dispatch")
    expected_sections = state.get("expected_sections") or []
    target_sec = state.get("repair_target") or state.get("active_section") or "sec1"
    if not req:
        return {"stage": "T2_SECTIONS_STAGED", "active_section": target_sec, "routing_action": "PROCEED"}

    res = run_dispatch(
        state,
        req,
        success_stage="T2_SECTIONS_STAGED",
        success_history=f"Repair: 产物 {target_sec} 已完成定点修改"
    )
    if res.get("stage") != "HALTED":
        # WP-13：no-change 误路由自纠单原样放行——res 内的 repair_target /
        # active_section / pending_dispatch 已指向新目标。这里若按旧
        # target_sec 改写 active_section / 清 repair_target，会把纠正单打回
        # 旧目标，自纠即失效。（旧误派单的退款由 agent_nodes._no_change_misroute
        # 成功改派时按 misrouted 作废；本分支不重复处理。）
        _pending = res.get("pending_dispatch")
        _reroute_ctx = _pending.get("context") if isinstance(_pending, dict) else None
        if (res.get("stage") == "REPAIR_LOOP" and isinstance(_reroute_ctx, dict)
                and _reroute_ctx.get("auto_corrected_from")):
            return res
        # 卡 06：不再 res["retry_count"] = 0（dispatch ok ≠ 问题已解决）。
        if target_sec in expected_sections:
            res["active_section"] = target_sec
            res["semantic_check_rounds"] = 0
        else:
            res["active_section"] = None
            res["repair_target"] = None
            res["stage"] = "T3_CHECKS_PENDING"
        # WP-9（fix-plan-20261119）：派发成功 → 预留确认提交（committed）。
        # 这里只改 repair_attempt_log 的状态字段，绝不碰任何计数键——计数在
        # plan_repair 预留时已 +1，提交不重复计费；REPAIR03 的“await 节点不得
        # 改写预算键”不变量因此保持成立（log 键不在其禁改清单内）。
        # 产物 sha 变化与 A16 认证空转都算合法提交：预留状态不允许在成功派发
        # 后无限期挂起（void 原因闭集里没有它的出口，挂起等于永久占用）。
        _commit = repair_budget.commit_repair(state, req["dispatch_id"])
        if _commit["action"] == "committed":
            res.update(_commit["patch"])
            res["history"] = list(res.get("history") or []) + [
                f"Repair: 派发 {req['dispatch_id']} 返修预留已确认提交"
                f"（reserved→committed）"]
    else:
        # WP-9：no-change 真空置退款——派发层已判 no_change 且经 WP-13 分歧器
        # 确认“无问题可修”（镜像 _no_change_misroute 返回 None 的守卫条件）：
        # 该单的预留按 no_change_true 作废退款，不再白扣一次额度（事故：sec0
        # 被误派 2 次返修却根本没问题可修，预算白白烧光）。
        # 误路由 HALT（[MISROUTE]）与 missing_artifacts 等其它 HALT 不在此列。
        _results = res.get("dispatch_results") or {}
        _entry = _results.get(req["dispatch_id"]) if isinstance(_results, dict) else None
        if isinstance(_entry, dict) and _entry.get("status") == "no_change":
            _ctx = req.get("context") if isinstance(req.get("context"), dict) else {}
            _issues = [i for i in (_ctx.get("report_issues") or [])
                       if isinstance(i, dict)]
            _target = _dispatch_target_sec(req)
            _referenced: List[str] = []
            for _issue in _issues:
                _sec = issues_mod.locate_section(_issue)
                if _sec and _sec not in _referenced:
                    _referenced.append(_sec)
            if (not _issues) or (not _target) \
                    or (not _referenced) or (_target in _referenced):
                _void = repair_budget.void_repair(
                    state, req["dispatch_id"], repair_budget.VOID_NO_CHANGE_TRUE)
                if _void["action"] == "voided":
                    res.update(_void["patch"])
                    # A27（2026-11-27 修复）：真空置 + 退款成功 = “没有可修的
                    # 问题”，不是“返修失败”。旧实现在这里仍把 stage 留在
                    # HALTED，逼运维再跑一次 `pdstate.py recover --action
                    # retry_gate` 才能继续（CA_11.2 运行里连撞两次，第二次还
                    # 因为 recover 只认 HALTED 而必须先制造 no-change HALT 才
                    # 能过）。退款已把额度全额还回去，这里直接把图拨回门禁重跑：
                    # 若问题真实存在，门禁会再次 FAIL 并重新走 plan_repair
                    # （带着新证据、新额度），这条捷径绝不会掩盖任何东西。
                    res.update({
                        "stage": "T3_CHECKS_PENDING",
                        "routing_action": "PROCEED",
                        "error_message": None,
                        "halt_payload": None,
                        "pending_dispatch": None,
                        "repair_target": None,
                        "repair_halt": None,
                    })
                    res["history"] = list(res.get("history") or []) + [
                        f"Repair: 派发 {req['dispatch_id']} 判定真空置"
                        f"（无问题可修），返修预留已作废退款"
                        f" void({repair_budget.VOID_NO_CHANGE_TRUE})",
                        "Repair: 真空置已退款 → 直接重跑门禁"
                        "（T3_CHECKS_PENDING），不再要求人工 retry_gate",
                    ]
    return res
