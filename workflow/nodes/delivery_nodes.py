"""delivery_nodes.py — T4 Review pack, pedagogical acceptance, and final delivery.
Executes make_review_pack.py, dispatches independent acceptance, and runs deliver.py
to atomically publish to release/.
"""

import json
import os
import sys
from typing import Dict, Any, List
from ..state import ShrinkCoursewareState, GateReport
from ..adapters.script_runner import ScriptRunner
from .. import repair_budget

_SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "scripts"))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import evidence

# WP-5：占位废件瞬态重试通道（事故背景见 scripts/evidence.py 的 WP-5 节：
# 验收子 Agent 曾把记录写成 5 字节 "{...}"、16 字节 "   <content>\n   "、
# 10 字节 "{...md...}"，派发台账照样 status=ok，废件却把 acceptance_rounds
# 熔断轮次白烧光）。废件是子 Agent 瞬态失败（类似空输出 content_error），
# 走独立瞬态重试计数，不烧验收轮次；连续达上限才 HALT，真实记录一出现
# 即连败清零。
JUNK_RETRY_CAP = 3
_JUNK_LEDGER_NAME = "acceptance-junk-retries.json"


def _junk_ledger_path(self_dir: str) -> str:
    """占位废件连败台账（磁盘持久化：state schema 不动，断点恢复也存活）。"""
    return os.path.join(self_dir, ".pd", _JUNK_LEDGER_NAME)


def _load_junk_ledger(self_dir: str) -> Dict[str, int]:
    """读台账；缺失/损坏/结构不对一律按空台账处理（容错优先）。"""
    try:
        with open(_junk_ledger_path(self_dir), "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: Dict[str, int] = {}
    for k, v in data.items():
        if (isinstance(k, str) and k and isinstance(v, int)
                and not isinstance(v, bool) and v > 0):
            out[k] = v
    return out


def _save_junk_ledger(self_dir: str, ledger: Dict[str, int]) -> bool:
    """原子落盘（tmp + os.replace）；写失败返回 False，瞬态重试照常派发。"""
    try:
        path = _junk_ledger_path(self_dir)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(ledger, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def _reset_junk_streaks(self_dir: str, scopes, history: List[str]) -> None:
    """给定 scope 出现真实（非废件）记录：占位废件连败计数清零并落盘。"""
    ledger = _load_junk_ledger(self_dir)
    stale = [s for s in scopes if s in ledger]
    if not stale:
        return
    for s in stale:
        ledger.pop(s, None)
    if ledger:
        _save_junk_ledger(self_dir, ledger)
    else:
        try:
            os.remove(_junk_ledger_path(self_dir))
        except OSError:
            pass
    history.append(
        "T4: %s 验收记录真实产出，占位废件连败清零" % "、".join(sorted(stale))
    )


def node_t4_make_review_pack(state: ShrinkCoursewareState) -> Dict[str, Any]:
    """T4: Generate student review pack for controlled acceptance and populate classroom-plan.md."""
    self_dir = state.get("self_dir") or state.get("project_root", ".")
    runner = ScriptRunner(self_dir)
    history = list(state.get("history", []))

    # 1. 自动装配/更新翻转课堂教案 (classroom-plan.md，N1/N2)
    cov_path = os.path.join(self_dir, "coverage-map.md")
    if os.path.isfile(cov_path):
        code_plan, out_plan, err_plan = runner.run_script("gen_classroom_plan.py", [self_dir])
        if code_plan == 0:
            history.append("T4: gen_classroom_plan.py 已自动装配翻转课堂计划卡 (classroom-plan.md)")
        else:
            history.append(f"T4: gen_classroom_plan 提示 (exit {code_plan}): {(err_plan or out_plan).strip()}")

    # 2. 生成学生审读包
    code, out, err = runner.run_script("make_review_pack.py", [self_dir])
    if code != 0:
        history.append(f"T4: make_review_pack 提示 (exit {code}): {(err or out).strip()}")
    else:
        history.append("T4: make_review_pack.py 已生成学生审读包 (.pd/review/)")

    return {
        "review_pack_ready": (code == 0),
        "stage": "T4_ACCEPTANCE_PENDING",
        "routing_action": "PROCEED",
        "history": history
    }


def _pass_scope_fingerprint(self_dir: str, expected_scopes: List[str]) -> frozenset:
    r"""本轮验收里「已 PASS 的切片集合」——验收轮次计数的进展基准。

    事故复盘（3.1.1 学案 acceptance_rounds 9 > 8 熔断）：轮次计数只增不减，
    于是「四节里三节已修成 PASS、只剩一节反复返修」也会被总量上限按死，
    而每一轮确实是**有进展**的（sec0 从 REVISE 修到 PASS 就花了 5 轮）。
    这里把「已 PASS 的切片集合」当作进展指纹：只要较上一轮严格变大，
    就说明验收确实向前推进，轮次计数归零，上限只约束「连续无进展」的循环。
    """
    passed = set()
    for sec in expected_scopes or []:
        if not isinstance(sec, str) or not sec:
            continue
        path = os.path.join(self_dir, ".pd", "acceptance", sec + ".json")
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        conclusion = str((data or {}).get("conclusion")
                         or (data or {}).get("status") or "").upper()
        if conclusion == "PASS":
            passed.add(sec)
    return frozenset(passed)


def node_t4_verify_acceptance(state: ShrinkCoursewareState) -> Dict[str, Any]:
    """T4: Verify pedagogical acceptance report status with evidence binding (B4)."""
    self_dir = state.get("self_dir") or state.get("project_root", ".")
    history = list(state.get("history", []))
    report_path = os.path.join(self_dir, ".pd", "acceptance", "chapter.json")

    # 验收轮次上限（原实现写死 3）：显式放行通道见
    # workflow/repair_budget.resolve_acceptance_round_limit ——
    # 一轮内容返修必然走 repair → T2 审读 → T4 复审，切片级联返修时 3 轮不够用。
    round_limit, round_limit_source = repair_budget.resolve_acceptance_round_limit(
        dict(state, self_dir=self_dir),
        repair_budget.load_repair_overrides(self_dir),
    )

    # 进展感知的轮次基准：已 PASS 的切片集合严格变大 = 验收确有推进，
    # 轮次计数归零。上限只用来掐「原地打转」的循环，不再把级联返修按死。
    expected_for_progress = [s for s in (state.get("expected_sections") or [])
                             if isinstance(s, str) and s]
    progress_now = _pass_scope_fingerprint(self_dir, expected_for_progress)
    progress_prev = frozenset(str(s) for s in (state.get("acceptance_progress") or []))
    base_rounds = state.get("acceptance_rounds", 0)
    if progress_now - progress_prev:
        advanced = "、".join(sorted(progress_now - progress_prev))
        history.append(
            f"T4: 验收取得进展（新增 PASS 切片: {advanced}），验收轮次计数归零"
            f"（原 {base_rounds} 轮，上限 {round_limit}，来源 {round_limit_source}）"
        )
        base_rounds = 0

    # 当前证据基线：内容摘要 + 按 output_format 对应存在的学生版产物哈希
    fmt = state.get("output_format") or (state.get("user_spec") or {}).get("output_format") or "both"
    current_digest = evidence.content_digest(evidence.collect_inputs(self_dir))
    student_pdf_sha = (
        evidence.sha256_file(os.path.join(self_dir, "student.pdf"))
        if fmt in ("pdf", "both") else None
    )
    student_html_sha = (
        evidence.sha256_file(os.path.join(self_dir, "student.html"))
        if fmt in ("html", "both") else None
    )
    # A24：学生版 HTML 的**内容**身份。字节哈希每次构建都因
    # render_html.py:356 的 GENERATED_AT 时间戳而变，验收若只认字节就会
    # 每次重渲染都整体过期；内容身份一致时只记账，不判 REVISE。
    student_html_content_sha = (
        evidence.html_student_content_digest(
            os.path.join(self_dir, "student.html"))
        if fmt in ("html", "both") else None
    )
    a24_warnings: List[str] = []

    passed = False
    status = "REVISE"
    issues = []
    conclusion = "MISSING"
    data = None
    chapter_raw = None

    if os.path.isfile(report_path):
        try:
            with open(report_path, "r", encoding="utf-8-sig") as f:
                # WP-5：先留原文再解析——解析失败时把原文交给占位废件判定，
                # 与"真实内容写坏格式"（格式坏）区分。
                chapter_raw = f.read()
            data = json.loads(chapter_raw)
            status_val = str(data.get("conclusion") or data.get("status") or "").upper()
            conclusion = status_val or "UNKNOWN"
            issues = data.get("issues", [])
        except Exception as e:
            issues = [{"category": "PARSE_ERROR", "message": str(e)}]
            conclusion = "PARSE_ERROR"
    # 注意：缺失 / 无法解析验收记录一律不得视为通过（BUG #3a）。
    # 旧实现在文件缺失时直接置 PASS，使独立教学验收层可被整体绕过。

    # B4: 验收证据强校验 —— chapter.json 必须通过全部字段校验、结论为 PASS、
    # content_digest 绑定当前 evidence.content_digest、学生版产物哈希绑定当前构建。
    binding_problems: List[str] = []
    if data is not None and conclusion != "PARSE_ERROR":
        binding_problems = evidence.validate_acceptance_json(
            data,
            current_digest=current_digest,
            student_pdf_sha=student_pdf_sha,
            student_html_sha=student_html_sha,
            student_html_content_sha=student_html_content_sha,
            warnings=a24_warnings
        )
        if binding_problems:
            history.append(f"T4: 验收证据绑定校验未通过（{len(binding_problems)} 项）")
    for w in a24_warnings:
        history.append(f"T4: {w}")

    if not binding_problems and conclusion == "PASS":
        passed = True
        status = "PASS"

    # WP-5：占位废件扫描（仅未通过时）。fan-in 汇总的 chapter.json 本身
    # 永远是机器合法形态（哪怕其 NEEDS_EVIDENCE 正是废件记录造成的），
    # 所以必须连同各 scope 记录与 chapter.json 原文一起扫，才能把失败
    # 归因到"子 Agent 输出了占位垃圾"而不是烧验收轮次。
    junk_map: Dict[str, List[Dict[str, Any]]] = {}
    if not passed:
        expected_scopes = [s for s in (state.get("expected_sections") or [])
                           if isinstance(s, str) and s]
        clean_scopes = set()
        try:
            junk_map, clean_scopes = evidence.scan_acceptance_junk(
                self_dir, expected_scopes, chapter_source=chapter_raw)
        except Exception as exc:
            # 扫描自身故障按「无法判定」处理：回落原语义，绝不因扫描
            # 失败而多烧或漏烧轮次。
            history.append(f"T4: 占位废件扫描失败（按原语义处理）: {exc}")
        if junk_map:
            issues = list(issues) + [
                {"category": "PARSE_JUNK",
                 "message": "%s（%s）: %s" % (ent.get("file", "?"),
                                              ent.get("code", "?"),
                                              ent.get("detail", ""))}
                for ents in junk_map.values() for ent in ents
            ]
        if clean_scopes:
            # 真实记录出现：该 scope 的占位废件连败清零。
            _reset_junk_streaks(self_dir, clean_scopes, history)

    gate = GateReport(
        gate_name="pedagogical_acceptance",
        status=status,
        passed=passed,
        issues=issues,
        report_path=report_path,
        exit_code=0 if passed else 1
    )

    def _redispatch(reason_label: str) -> Dict[str, Any]:
        """重新派发独立教学验收（带轮次熔断，防死循环）。"""
        rounds = base_rounds + 1
        if rounds > round_limit:
            history.append(
                f"T4: 验收证据{reason_label}，重新派发轮次超限（{rounds} > {round_limit}，"
                f"上限来源 {round_limit_source}），熔断停止"
            )
            return {
                "acceptance_gate": gate,
                "acceptance_rounds": rounds,
                "acceptance_progress": sorted(progress_now),
                "stage": "HALTED",
                "routing_action": "HALT",
                "error_message": (
                    f"独立教学验收证据{reason_label}且重新派发超限"
                    f"（上限 {round_limit}，来源 {round_limit_source}）"
                ),
                "history": history
            }
        history.append(
            f"T4: 验收证据{reason_label}，重新派发独立教学验收（第 {rounds} 轮，缺证据不得放行）"
        )
        return {
            "acceptance_gate": gate,
            "acceptance_rounds": rounds,
            "acceptance_progress": sorted(progress_now),
            "stage": "T4_ACCEPTANCE_PENDING",
            "routing_action": "REDISPATCH_ACCEPTANCE",
            "history": history
        }

    def _junk_redispatch() -> Dict[str, Any]:
        """占位废件 → 瞬态重试（不烧 acceptance_rounds；连续超限才熔断）。

        废件是子 Agent 瞬态失败（字面 "{...}"/"<content>" 模板垃圾），
        不属于验收结论语义：不消耗验收轮次熔断计数，改记 per-scope
        独立瞬态重试台账（.pd/acceptance-junk-retries.json，磁盘持久化）。
        连续达 JUNK_RETRY_CAP 才 HALT；任一轮真实记录出现即连败清零
        （_reset_junk_streaks）。
        """
        ledger = _load_junk_ledger(self_dir)
        for s in junk_map:
            ledger[s] = int(ledger.get(s, 0)) + 1
        if not _save_junk_ledger(self_dir, ledger):
            history.append(
                "T4: 占位废件重试计数未能落盘（.pd 不可写），若废件持续请人工介入"
            )
        summary = "；".join(
            "%s: %s" % (s, "；".join(
                str(ent.get("detail") or ent.get("code")) for ent in ents))
            for s, ents in sorted(junk_map.items())
        )
        over = [(s, n) for s, n in sorted(ledger.items())
                if n >= JUNK_RETRY_CAP]
        if over:
            over_text = "、".join("%s 连续 %d 次" % (s, n) for s, n in over)
            history.append(
                "T4: 验收派发产物持续为占位废件（%s），占位废件连续超限，"
                "熔断停止（瞬态重试上限 %d）" % (over_text, JUNK_RETRY_CAP)
            )
            return {
                "acceptance_gate": gate,
                # 熔断责任在废件，不在验收轮次：acceptance_rounds 保持不变。
                "acceptance_rounds": base_rounds,
                "acceptance_progress": sorted(progress_now),
                "stage": "HALTED",
                "routing_action": "HALT",
                "error_message": (
                    "独立教学验收派发产物连续为占位废件（占位废件连续超限："
                    "%s，瞬态重试上限 %d）；子 Agent 未能写出真实验收记录，"
                    "请重派独立验收或人工核查" % (over_text, JUNK_RETRY_CAP)
                ),
                "history": history
            }
        counts_text = "、".join(
            "%s 第 %d 次" % (s, ledger[s]) for s in sorted(junk_map))
        history.append(
            "T4: 验收派发产物为占位废件（%s），按瞬态失败重派独立教学验收"
            "（%s，不烧验收轮次）" % (summary, counts_text)
        )
        return {
            "acceptance_gate": gate,
            "acceptance_rounds": base_rounds,
            "acceptance_progress": sorted(progress_now),
            "stage": "T4_ACCEPTANCE_PENDING",
            "routing_action": "REDISPATCH_ACCEPTANCE",
            "history": history
        }

    if junk_map:
        # 占位废件（PARSE_JUNK）：子 Agent 瞬态失败，走独立瞬态重试通道，
        # 不烧 acceptance_rounds 熔断轮次；正常 REVISE / NEEDS_EVIDENCE
        # （含绑定校验失败、记录缺失、格式坏）语义一律不变。
        return _junk_redispatch()

    if not passed and conclusion in ("MISSING", "PARSE_ERROR", "UNKNOWN"):
        # 缺证据/坏记录：重新派发独立教学验收
        return _redispatch(conclusion)

    if not passed and (binding_problems or conclusion == "NEEDS_EVIDENCE"):
        # 记录可解析但字段/摘要/哈希绑定不满足：旧证据不得冒充当前结果
        return _redispatch("绑定校验失败" if binding_problems else conclusion)

    if not passed:
        # REVISE：验收专员要求修改 —— 同样消耗验收轮次（修复 REVISE 无限循环）
        rounds = base_rounds + 1
        if rounds > round_limit:
            history.append(
                f"T4: 验收结论持续为 {conclusion}，轮次超限（{rounds} > {round_limit}，"
                f"上限来源 {round_limit_source}），熔断停止"
            )
            return {
                "acceptance_gate": gate,
                "acceptance_rounds": rounds,
                "acceptance_progress": sorted(progress_now),
                "stage": "HALTED",
                "routing_action": "HALT",
                "error_message": (
                    f"独立教学验收结论持续为 {conclusion} 且轮次超限"
                    f"（上限 {round_limit}，来源 {round_limit_source}）"
                ),
                "history": history
            }
        target_sec = None
        # 状态缺 expected_sections 时不得拿 ["sec1","sec2","sec3"] 之类的
        # 硬编码兜底盲猜返修目标——修错切片会把 3 轮熔断白烧在无关内容上。
        # T4 规划节点对同一缺失的契约就是 HALT（test_t02），这里保持一致。
        expected = [s for s in (state.get("expected_sections") or [])
                    if isinstance(s, str) and s]
        if not expected:
            history.append("T4: 教学验收 REVISE 但状态缺 expected_sections，HALT")
            return {
                "acceptance_gate": gate,
                "acceptance_rounds": rounds,
                "acceptance_progress": sorted(progress_now),
                "stage": "HALTED",
                "routing_action": "HALT",
                "error_message": (
                    "教学验收结论为 REVISE 但状态缺 expected_sections，无法定位"
                    "返修目标切片（请核对 .pd/dispatch-plan.json 的 "
                    "expected_sections 字段，或用 pdstate recover 修态）"),
                "history": history
            }
        for iss in issues:
            if str(iss.get("status") or "").lower() == "fixed":
                continue
            q = str(iss.get("qid") or "")
            for s in expected:
                if q.startswith(s + "-") or q == s:
                    target_sec = s
                    break
            if target_sec:
                break
        if not target_sec:
            # 验收问题 qid 未映射到任何 expected_sections：回退第一节属盲猜，
            # 记进 history 让人可审计（qid 契约见 t4 派发单 expected_qids）。
            target_sec = expected[0]
            history.append(
                "T4: 验收问题未映射到任何 expected_sections（qid 无节前缀），"
                "回退返修 %s（盲猜，请核查验收记录 qid）" % target_sec)

        return {
            "acceptance_gate": gate,
            "acceptance_rounds": rounds,
            "acceptance_progress": sorted(progress_now),
            "stage": "REPAIR_LOOP",
            "routing_action": "REPAIR_SECTION",
            "repair_target": target_sec,
            "repair_reason": f"教学验收未通过: {status}",
            "history": history
        }

    history.append("T4: 教学验收核准通过")
    # 整章通过 = 记录真实有效：占位废件连败台账清零（下一轮验收从零起算）。
    passed_scopes = [s for s in (state.get("expected_sections") or [])
                     if isinstance(s, str) and s] + ["chapter"]
    _reset_junk_streaks(self_dir, passed_scopes, history)
    return {
        "acceptance_gate": gate,
        "acceptance_rounds": base_rounds,
        "acceptance_progress": sorted(progress_now),
        "stage": "T4_ACCEPTED",
        "routing_action": "PROCEED",
        "history": history
    }


def node_t4_promote_and_deliver(state: ShrinkCoursewareState) -> Dict[str, Any]:
    """T4: Execute deliver.py for final gate synthesis and atomic release."""
    self_dir = state.get("self_dir") or state.get("project_root", ".")
    runner = ScriptRunner(self_dir)
    history = list(state.get("history", []))

    fmt = state.get("output_format") or (state.get("user_spec") or {}).get("output_format") or "both"
    # Run deliver.py
    # 沙箱/无浏览器环境放行：Playwright 经命名管道与 Chrome 通信，受限沙箱下
    # named pipe 打开被拒（EPERM）→ html_smoke 探测起不来（实测：launch 不报错
    # 只是挂死 >24 分钟零输出，现由 html_smoke.probe_browser 的子进程+超时兜住）。
    # 处置分两档，语义严格分开：
    #   ① auto 模式（流水线默认）：浏览器不可用时自动降级——
    #      manifest.html_smoke.status=blocked_env_degraded 后继续交付，留痕可查；
    #      HTML 内容缺陷仍照旧中止。html_smoke 现在能自己识别"起不来"，不再
    #      依赖人工放环境变量/落标记文件。
    #   ② 显式跳过（更强）：工作区有标记文件 .pd/allow-skip-html-smoke（内容=
    #      跳过原因，落盘即留痕）时透传 --skip-html-smoke。这是人工决定"这一版
    #      不验收"，优先级高于自动降级。
    # 旧实现在本节点无条件写 os.environ["QCHAIN_ALLOW_SKIP_HTML_SMOKE"]="1"，
    # 该进程级污染会让同进程后续工作区（无标记文件）也被一并跳过，已删除。
    deliver_args = [self_dir, "--format", fmt]
    if fmt in ("html", "both"):
        deliver_args.append("--html-smoke-mode=auto")
    skip_marker = os.path.join(self_dir, ".pd", "allow-skip-html-smoke")
    marker_reason = ""
    if os.path.isfile(skip_marker):
        try:
            with open(skip_marker, "r", encoding="utf-8") as fh:
                marker_reason = fh.read().strip()
        except OSError:
            marker_reason = ""
    # 本节点是否动过该环境变量（只在动过时才在 finally 里还原——
    # 不得 pop 掉用户/宿主进程预置的值，那是别人的配置不是我们的现场）。
    _env_set_by_node = False
    _prev_skip_env = None
    if os.environ.get("QCHAIN_ALLOW_SKIP_HTML_SMOKE") == "1" or os.path.isfile(skip_marker):
        deliver_args.append("--skip-html-smoke")
        # deliver.py 的 resolve_html_smoke_skip 要求环境变量显式确认才放行，
        # 标记文件路径同样视为显式确认（原因已落盘），此处同步注入环境变量。
        # 进程级变量用后即还原：同一进程内的后续工作区（无标记文件）不得
        # 因前一个工作区的显式跳过而被一并放过（E1/A12 的进程污染）。
        _prev_skip_env = os.environ.get("QCHAIN_ALLOW_SKIP_HTML_SMOKE")
        os.environ["QCHAIN_ALLOW_SKIP_HTML_SMOKE"] = "1"
        _env_set_by_node = True
        if marker_reason:
            history.append(f"T4: HTML 侧浏览器验收按标记文件跳过，原因: {marker_reason[:200]}")
    else:
        history.append("T4: HTML 侧浏览器验收按 auto 模式执行（浏览器不可用则降级为 blocked_env_degraded）")
    try:
        # deliver.py 实测在 both 格式下约 12 分钟（13 道门禁 + HTML 离线包
        # 真实浏览器验收）；300s 默认值会让正常交付被误判为超时熔断。
        # 提供 env 覆盖以便极端环境继续收紧。
        try:
            _deliver_to = int(os.environ.get("QCHAIN_DELIVER_TIMEOUT") or 2400)
        except ValueError:
            _deliver_to = 2400
        code, out, err = runner.run_script("deliver.py", deliver_args,
                                           timeout=_deliver_to)
    finally:
        if _env_set_by_node:
            if _prev_skip_env is None:
                os.environ.pop("QCHAIN_ALLOW_SKIP_HTML_SMOKE", None)
            else:
                os.environ["QCHAIN_ALLOW_SKIP_HTML_SMOKE"] = _prev_skip_env
    # 定位口径修正（问题 7，2026-11-20 事故）：旧实现在这里只把输出的**头部**
    # 200 字符写进 history，而 deliver.py 的阻断结论永远印在**尾部**（先打
    # 一串门禁进度，最后才说哪一项拦下了交付）。结果 HALT 现场只剩
    # "[deliver] [记录] --html-smoke-mode=auto：…" 这种开场白，真因彻底丢失，
    # 同一节点反复 resume 也看不出区别。改为：完整 stdout/stderr 落盘
    # .pd/reports/deliver-last.log（留证可查），history 与 error_message 记尾部。
    _tail = ((out or "") + (("\n[stderr]\n" + err) if err else "")).strip()
    _log_rel = os.path.join(".pd", "reports", "deliver-last.log")
    _log_abs = os.path.join(self_dir, _log_rel)
    try:
        os.makedirs(os.path.dirname(_log_abs), exist_ok=True)
        with open(_log_abs, "w", encoding="utf-8") as fh:
            fh.write(_tail)
    except OSError:
        _log_rel = ""
    _tail_short = _tail[-600:] if _tail else ""
    history.append(
        "T4: deliver.py 汇总门禁执行 (退出 %d): %s"
        % (code, _tail_short.replace("\n", " ⏎ ") if _tail_short else "（无输出）"))
    if _log_rel:
        history.append("T4: deliver.py 完整输出已落盘 %s" % _log_rel.replace(os.sep, "/"))

    manifest_path = os.path.join(self_dir, "release", "manifest.json")
    manifest_data = None
    if os.path.isfile(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8-sig") as f:
                manifest_data = json.load(f)
        except Exception:
            pass

    promoted = (code == 0) and (manifest_data is not None)

    deliver_gate = GateReport(
        gate_name="deliver",
        status="PASS" if promoted else "REJECT",
        passed=promoted,
        exit_code=code,
        report_path=manifest_path,
        raw_report=manifest_data or {}
    )

    if not promoted:
        return {
            "deliver_gate": deliver_gate,
            "promoted": False,
            "stage": "HALTED",
            "routing_action": "HALT",
            "error_message": ("最终交付门禁未通过 (退出 %d): %s"
                              % (code, (_tail_short or "（deliver.py 无输出，"
                                         "详见 .pd/reports/deliver-last.log）")[-400:])),
            "history": history
        }

    history.append(f"T4: 恭喜！学案已完成原子发布至 {os.path.join(self_dir, 'release')}")

    return {
        "deliver_gate": deliver_gate,
        "delivery_manifest": manifest_data,
        "promoted": True,
        "stage": "T4_DELIVERED",
        "routing_action": "PROCEED",
        "history": history
    }
