# -*- coding: utf-8 -*-
r"""human_review_nodes.py — t4 人工复核断点（WP-11，Wave-3 Agent F）。

背景（fix-plan-20261119 复盘）：验收 DoD 要求 3 张冒烟 PNG「真人目视复核」，
而验收路由（glm-5.3）无图像输入 → NEEDS_EVIDENCE 结构性必然；现场靠
present + ask_user_question 手工流程 + 熔断恢复，无 Phase-0 式断点承载。

本模块给流水线补上这一断点：node_t4_human_review 检查
self/.pd/review/smoke/human-review.json（schema qchain-smoke-human-review/1，
现场版为蓝本）——

  - 齐备（smoke-manifest 清单内每张 PNG 都有真人 judgment=="pass" 且带
    evidence、smoke_status=="pass"）→ 返回推进 patch（stage
    T4_HUMAN_REVIEWED，routing_action PROCEED）。
  - 缺失/不齐 → interrupt() 挂起（结构化 HALT：error_message 指名缺哪张/
    缺什么字段；payload 带 3 张 PNG 路径 + 四类检查单 + 建议宿主动作：
    present 图片 → ask_user_question 逐张记录判定 → 由宿主/运维写
    human-review.json → resume）。resume 后重读盘复校验（不采信 resume
    响应，磁盘为准），仍不齐 → 自环重挂（T4_HUMAN_REVIEW_PENDING）。
  - 幂等：state["smoke_human_review_passed"] 置位后重复进入直接放行。
  - HTML-only 交付无 PDF 冒烟图 → 断点跳过（smoke_human_review_skipped）。

台账：每次断点/通过写 self/.pd/human-reviews/<ts>.json（schema
qchain-smoke-human-review-log/1，尽力而为——落盘失败不阻断主流程）。

视觉能力优先（2026-12-02 修，用户投诉「deepseek 系列有视觉能力却总让人工看图」）：
断点先解析**审查方是否具备图像输入能力**（workflow/review_capability.py：

  1. config.yaml ``agent_dispatch.model_map.T4.vision|image_input|
     input_modalities`` 或扁平 ``agent_dispatch.vision`` 的显式声明；
  2. ``<self>/.pd/host-capabilities.json``（宿主 index.js 探测模型目录落盘）；
  3. 保守模型族启发式（只判「确定纯文本」）；
  4. 否则能力未知。）

  - 能力 True/None 且 ``machine-check.json`` overall.status=="pass" + 清单
    内每张 PNG 的像素复核 judgment=="pass" + 清单条目在盘 → **机器/视觉
    复核放行**（``smoke_machine_review_passed``，台账事件 ``machine-pass``），
    不再要求真人逐张看图；history 写明能力来源与路由，绝不谎称「真人看过」。
  - 能力 True 但机器证据不足 → **可修复断点**（``T4_MACHINE_REVIEW_REPAIR``：
    重跑 render_smoke.py / 让验收 Agent 自己 read_image 逐张判定），而不是
    盲问真人；resume 后重读盘复核，仍不足则自环重挂。
  - 能力 False（真人显式声明纯文本路由）→ 既有 human-review.json 路径
    **逐字节不变**；能力未知且机器证据不足同样退回该真人兜底路径。
  - 已存在的真人记录若判「未通过」（smoke_status/images 非 pass），一律
    优先采信真人的否决，不得用机器指标盖过去。

红线：Agent 严禁代填 human-review.json——真人判定才能满足过目 DoD；
machine-check.json（render_smoke.py v1.2 确定性像素指标）仅作复核参考，
不能替代真人判定。**有视觉能力时改由审查方自己看图 + 像素指标佐证**，
这是「换人判定」，不是「免判定」。

图布线（Lead 统一完成，期望接线说明见 WP-11 报告）：
  stage 字面量 T4_HUMAN_REVIEW_PENDING / T4_HUMAN_REVIEWED 需加入
  state.py 的 Stage Literal；节点挂入 t4_verify_acceptance 通过后的
  放行路径（promote_and_deliver 之前），HALT 自环边回本节点。
"""

import json
import os
import secrets
import time
from typing import Any, Dict

from langgraph.types import interrupt

from ..review_capability import resolve_reviewer_capability
from ..state import ShrinkCoursewareState

__all__ = ["node_t4_human_review"]

#: smoke 产物目录（与 render_smoke.py 的 SMOKE_DIR_REL 一致）
SMOKE_DIR_REL = os.path.join(".pd", "review", "smoke")
MANIFEST_NAME = "smoke-manifest.json"
HUMAN_REVIEW_NAME = "human-review.json"
MACHINE_CHECK_NAME = "machine-check.json"

#: human-review.json 契约（现场版蓝本）
REVIEW_SCHEMA = "qchain-smoke-human-review/1"
#: 断点台账契约
LOG_SCHEMA = "qchain-smoke-human-review-log/1"

#: 四类失败检查单（与 prompts/acceptance_prompt.md DoD 一致）
CHECKLIST = (
    "① 缺字形：选项括号内或正文出现整段空白",
    "② 整段空白：页面大片无墨区域（超过约 25% 页高）",
    "③ 宏泄漏：如 \\fillin、\\textbackslash 等 LaTeX 宏字面出现",
    "④ 乱码：方块/问号/错位字符",
)

#: 节点 stage 字面量（state.py Literal 由 Lead 统一登记）
STAGE_PENDING = "T4_HUMAN_REVIEW_PENDING"
STAGE_PASSED = "T4_HUMAN_REVIEWED"


def _read_json(path):
    """读 JSON → (doc_or_None, error_or_None)。missing=文件不存在；corrupt=解析失败。"""
    if not os.path.isfile(path):
        return None, "missing"
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), None
    except (OSError, ValueError) as e:
        return None, "corrupt: %s" % e


def _write_json_atomic(path, doc):
    """原子落盘 JSON（tmp + os.replace，同 human_nodes.py 范式）。"""
    tmp = path + ".tmp-" + secrets.token_hex(4)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


#: 断点台账文件名进程内单调序号（保证同秒多笔的字典序=写入序）
_LEDGER_SEQ = [0]


def _write_ledger(self_dir, event, payload):
    """断点台账：self/.pd/human-reviews/<ts>.<seq>.json。返回写入路径或 None。

    尽力而为——落盘失败不阻断断点/放行主流程。
    """
    try:
        log_dir = os.path.join(self_dir, ".pd", "human-reviews")
        os.makedirs(log_dir, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        seq = _LEDGER_SEQ[0]
        _LEDGER_SEQ[0] += 1
        path = os.path.join(log_dir, "%s.%04d.json" % (stamp, seq))
        n = 1
        while os.path.exists(path):
            path = os.path.join(log_dir, "%s.%04d-%d.json" % (stamp, seq, n))
            n += 1
        doc = dict(payload)
        doc["schema"] = LOG_SCHEMA
        doc["event"] = event
        doc["at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        doc["self_dir"] = self_dir
        _write_json_atomic(path, doc)
        return path
    except OSError:
        return None


def _validate_review(review, expected, smoke_dir=""):
    """校验 human-review.json 完备性 → problems 列表（精确指名缺哪张/缺什么）。

    2026-11-21 修：旧实现只校验 smoke-manifest 里那几张（清单外的条目被
    **静默忽略**）。于是真人额外补看的页面记录毫无约束力——写了 fail 也照样
    放行，写错文件名也无人提示。现在的口径：
      · 清单内条目：必须存在判定且 judgment=pass、evidence 非空（原口径）；
      · 清单外条目：同样按判定/依据校验，且图片必须在盘上（补证不是「写一句
        就过」）；judgment 非 pass 一律阻断（真人说不过就是不过）。
    """
    problems = []
    if review.get("schema") != REVIEW_SCHEMA:
        problems.append("human-review.json schema 不符：期望 %s，实际 %r"
                        % (REVIEW_SCHEMA, review.get("schema")))
    for field in ("reviewer", "reviewed_at"):
        if not review.get(field):
            problems.append("human-review.json 缺字段 %s" % field)
    if review.get("smoke_status") != "pass":
        problems.append("human-review.json smoke_status=%r（期望 pass）"
                        % review.get("smoke_status"))
    images = review.get("images")
    if not isinstance(images, list):
        problems.append("human-review.json 缺 images 数组")
        return problems
    judged = {}
    for it in images:
        if isinstance(it, dict) and it.get("file"):
            judged[os.path.basename(str(it["file"]).replace("\\", "/"))] = it
    for name in expected:
        it = judged.get(name)
        if it is None:
            problems.append("human-review.json 缺 %s 的判定记录" % name)
            continue
        if it.get("judgment") != "pass":
            problems.append("%s 判定为 %r（未通过真人目视）"
                            % (name, it.get("judgment")))
        if not str(it.get("evidence") or "").strip():
            problems.append("%s 缺 evidence（复核依据说明）" % name)
    # 清单外条目：不再静默忽略
    for name, it in judged.items():
        if name in expected:
            continue
        if it.get("judgment") != "pass":
            problems.append("清单外条目 %s 判定为 %r（真人目视未通过，不得放行；"
                            "确属误记请从 human-review.json 删除该条）"
                            % (name, it.get("judgment")))
        if not str(it.get("evidence") or "").strip():
            problems.append("清单外条目 %s 缺 evidence（补证必须写明看了什么）" % name)
        if smoke_dir and not os.path.exists(os.path.join(smoke_dir, name)):
            problems.append("清单外条目 %s 在冒烟目录中不存在（%s）："
                            "补证记录必须对应真实渲染出的页面"
                            % (name, smoke_dir))
    return problems


def _manifest_names(smoke_dir):
    """校验 smoke-manifest.json → (problems, expected_png_names)。

    人工路径与机器路径共用这一段（清单是两条通道共同的取证基线：清单条目
    不在盘，无论机器指标说什么，「这页被看过」都无从核对）。
    """
    problems = []
    expected = []
    manifest, err = _read_json(os.path.join(smoke_dir, MANIFEST_NAME))
    if manifest is None:
        problems.append(
            "smoke-manifest.json 不可读（.pd/review/smoke/%s，%s）："
            "请先运行 scripts/render_smoke.py 生成冒烟截图清单"
            % (MANIFEST_NAME, err))
    else:
        for it in (manifest.get("items") or []):
            name = os.path.basename(str((it or {}).get("png") or ""))
            if name and name not in expected:
                expected.append(name)
        if not expected:
            problems.append("smoke-manifest.json 无 PNG 条目：冒烟截图清单为空，"
                            "请先运行 scripts/render_smoke.py")
        # 清单条目必须在盘：清单与产物不一致时，「真人看过这页」无从核对。
        for name in expected:
            if not os.path.exists(os.path.join(smoke_dir, name)):
                problems.append("冒烟截图 %s 不在盘（%s）：清单与产物不一致，"
                                "请重跑 scripts/render_smoke.py 生成后再复核"
                                % (name, smoke_dir))
    return problems, expected


def _collect_review_state(self_dir, smoke_dir):
    """读盘收集断点判定事实 → (problems, expected_png_names, review_doc)。"""
    problems, expected = _manifest_names(smoke_dir)
    review, err = _read_json(os.path.join(smoke_dir, HUMAN_REVIEW_NAME))
    if review is None:
        problems.append("human-review.json 不可读（.pd/review/smoke/%s，%s）："
                        "真人目视复核记录缺失" % (HUMAN_REVIEW_NAME, err))
    elif not isinstance(review, dict):
        problems.append("human-review.json 不是 JSON 对象")
    else:
        problems.extend(_validate_review(review, expected, smoke_dir))
    return problems, expected, review


def _resolve_capability(self_dir, state):
    """解析审查方视觉能力 → review_capability.resolve_reviewer_capability 结果。

    config.yaml 由节点自己读（派发单构建侧另有一份归一化 cfg，此处不共用是
    为了让本节点可独立测试）；任何异常都退化为「能力未知」，绝不阻断断点。
    """
    cfg = {}
    try:
        from ..dispatch_policy import read_dispatch_inputs

        cfg = read_dispatch_inputs(self_dir, str(state.get("run_scope") or ""))
    except Exception:  # noqa: BLE001 - 配置读不到就交给宿主证据
        cfg = {}
    try:
        return resolve_reviewer_capability(self_dir, cfg=cfg, state=state)
    except Exception as exc:  # noqa: BLE001 - 能力未知 ≠ 停止
        return {"capable": None, "source": "unknown", "provider": None,
                "model": None, "input_modalities": None, "record_rel": None,
                "notes": ["能力解析失败（已忽略）：%s" % exc], "declared": False}


def _collect_machine_state(smoke_dir):
    """读盘收集机器/视觉复核证据 → (problems, expected_png_names, doc)。

    放行口径（与 render_smoke.py build_machine_check 契约对齐）：
      · smoke-manifest.json 可读、非空、每张 PNG 在盘；
      · machine-check.json 可读、overall.status=="pass"；
      · 清单内每张 PNG 都有 judgment=="pass" 的像素复核记录。
    任何一条不满足都不得放行——机器指标不能「缺了就默认没问题」。
    """
    problems, expected = _manifest_names(smoke_dir)
    doc, err = _read_json(os.path.join(smoke_dir, MACHINE_CHECK_NAME))
    if doc is None:
        problems.append(
            "machine-check.json 不可读（.pd/review/smoke/%s，%s）：缺少确定性"
            "像素复核证据，请重跑 scripts/render_smoke.py" % (MACHINE_CHECK_NAME, err))
        return problems, expected, None
    if not isinstance(doc, dict):
        problems.append("machine-check.json 不是 JSON 对象")
        return problems, expected, None
    overall = doc.get("overall") if isinstance(doc.get("overall"), dict) else {}
    status = str(overall.get("status") or "").strip().lower()
    images = doc.get("images") if isinstance(doc.get("images"), dict) else {}
    # 键按 basename 归一（render_smoke 写 basename；手改文件可能带相对路径）
    judged = {}
    for key, item in images.items():
        if isinstance(item, dict):
            judged[os.path.basename(str(key).replace("\\", "/"))] = item
    for name in expected:
        item = judged.get(name)
        if not isinstance(item, dict):
            problems.append(
                "machine-check.json 缺 %s 的像素复核记录（清单与机器指标不对应，"
                "请重跑 scripts/render_smoke.py）" % name)
            continue
        judgment = str(item.get("judgment") or "").strip().lower()
        if judgment != "pass":
            problems.append("%s 机器复核 judgment=%r（期望 pass）"
                            % (name, item.get("judgment")))
    if status != "pass":
        problems.append(
            "machine-check.json overall.status=%r（期望 pass：pass=%r suspect=%r "
            "error=%r）— 渲染疑似坍缩/整段空白/网格缺失，请修版面后重渲染"
            % (status, overall.get("pass"), overall.get("suspect"),
               overall.get("error")))
    return problems, expected, doc


def _human_veto(smoke_dir):
    """已存在的真人记录若判「未通过」→ 返回否决问题（真人否决优先于机器指标）。"""
    review, _err = _read_json(os.path.join(smoke_dir, HUMAN_REVIEW_NAME))
    if not isinstance(review, dict):
        return []
    problems = []
    status = review.get("smoke_status")
    if status not in (None, "", "pass"):
        problems.append("真人已在 human-review.json 记录 smoke_status=%r"
                        % (status,))
    for it in (review.get("images") or []):
        if not isinstance(it, dict):
            continue
        judgment = it.get("judgment")
        if judgment not in (None, "", "pass"):
            problems.append("真人已在 human-review.json 判定 %s 为 %r"
                            % (os.path.basename(str(it.get("file") or "")),
                               judgment))
    return problems


def _pass_patch(self_dir, smoke_dir, review, expected, history):
    """齐备 → 推进 patch（幂等旗标 + 摘要入 state）。"""
    rel = (os.path.relpath(os.path.join(smoke_dir, HUMAN_REVIEW_NAME), self_dir)
           .replace(os.sep, "/"))
    # 判定摘要要涵盖**全部**记录（含清单外补证），否则「真人补看了什么」在
    # 台账里不可见（2026-11-21）。
    judged = {}
    for it in (review.get("images") or []) if isinstance(review, dict) else []:
        if isinstance(it, dict) and it.get("file"):
            judged[os.path.basename(str(it["file"]).replace("\\", "/"))] = it.get("judgment")
    for name in expected:
        judged.setdefault(name, "pass")
    extra = [n for n in judged if n not in expected]
    history.append("t4 人工复核：human-review.json 判定齐备（%s%s），过目 DoD 满足。"
                   % ("、".join(expected) or "无冒烟条目",
                      ("；另含清单外补证 %d 张" % len(extra)) if extra else ""))
    _write_ledger(self_dir, "pass", {
        "expected_pngs": expected,
        "extra_pngs": sorted(extra),
        "reviewer": review.get("reviewer") if isinstance(review, dict) else None,
        "reviewed_at": review.get("reviewed_at") if isinstance(review, dict) else None,
        "judgments": judged,
    })
    return {
        "smoke_human_review_passed": True,
        "stage": STAGE_PASSED,
        "routing_action": "PROCEED",
        "human_review_path": rel,
        "human_review": {
            "schema": review.get("schema"),
            "reviewer": review.get("reviewer"),
            "reviewed_at": review.get("reviewed_at"),
            "smoke_status": review.get("smoke_status"),
            "images": [
                {"file": it.get("file"), "judgment": it.get("judgment")}
                for it in (review.get("images") or []) if isinstance(it, dict)
            ],
            "source_path": rel,
        },
        "history": history,
    }


def _interrupt_payload(self_dir, smoke_dir, problems, expected):
    """结构化 HALT 载荷：缺什么 + 3 张 PNG 路径 + 检查单 + 宿主动作建议。"""
    smoke_rel = os.path.relpath(smoke_dir, self_dir).replace(os.sep, "/")
    return {
        "type": "T4_HUMAN_REVIEW",
        "description": ("冒烟截图真人目视复核断点：human-review.json 缺失或不齐，"
                        "等待真人逐张判定后由宿主落盘，再 resume 流水线。"),
        "error_message": "；".join(problems),
        "smoke_dir": smoke_rel,
        "expected_pngs": ["%s/%s" % (smoke_rel, name) for name in expected],
        "checklist": list(CHECKLIST),
        "human_review_path": "%s/%s" % (smoke_rel, HUMAN_REVIEW_NAME),
        "human_review_template": {
            "schema": REVIEW_SCHEMA,
            "description": "真人目视复核记录（Agent/验收者不得代填或编造）",
            "reviewer": None,
            "reviewer_role": "材料所有人/真人",
            "reviewed_at": None,
            "review_method": "逐张目视（present 后人工过目）",
            "smoke_status": None,
            "images": [
                {"file": name, "page": None, "judgment": None, "evidence": None}
                for name in expected
            ],
            "conclusion": None,
        },
        "machine_check": {
            "path": "%s/%s" % (smoke_rel, MACHINE_CHECK_NAME),
            "present": os.path.isfile(
                os.path.join(smoke_dir, MACHINE_CHECK_NAME)),
        },
        "host_actions": [
            "present 冒烟 PNG 给真人（目录 %s）" % smoke_rel,
            "ask_user_question 逐张记录判定（四类检查单：" + "/".join(CHECKLIST) + "）",
            "由宿主/运维按 human_review_template 写 human-review.json（Agent 严禁代填）",
            "resume 流水线：节点重读盘复核，齐备即放行",
        ],
        "instructions": ("Agent 严禁代填 human-review.json——真人判定才能满足"
                         "过目 DoD；machine-check.json（确定性像素指标）仅作复核"
                         "参考，不能替代真人判定。"),
    }


def _machine_pass_patch(self_dir, smoke_dir, capability, machine_doc, expected,
                        history):
    """机器/视觉复核齐备 → 推进 patch（不谎称「真人看过」）。"""
    smoke_rel = os.path.relpath(smoke_dir, self_dir).replace(os.sep, "/")
    rel = "%s/%s" % (smoke_rel, MACHINE_CHECK_NAME)
    overall = machine_doc.get("overall") if isinstance(
        machine_doc.get("overall"), dict) else {}
    source = capability.get("source") or "unknown"
    provider = capability.get("provider")
    model = capability.get("model")
    route_bits = "，".join([bit for bit in (
        ("provider=%s" % provider) if provider else "",
        ("model=%s" % model) if model else "") if bit])
    history.append(
        "t4 冒烟复核：审查方具备图像输入能力（来源 %s%s），按机器/视觉复核放行"
        "——%s 共 %d 张 PNG 的确定性像素指标全部 pass，不再要求真人逐张目视。"
        % (source, ("（%s）" % route_bits) if route_bits else "",
           "、".join(expected) or "无冒烟条目", len(expected)))
    _write_ledger(self_dir, "machine-pass", {
        "expected_pngs": expected,
        "capability": {
            "capable": capability.get("capable"),
            "source": source,
            "provider": provider,
            "model": model,
            "declared": bool(capability.get("declared")),
            "record_rel": capability.get("record_rel"),
        },
        "machine_check": {
            "path": rel,
            "overall": overall,
        },
    })
    patch = {
        "smoke_machine_review_passed": True,
        "stage": STAGE_PASSED,
        "routing_action": "PROCEED",
        "smoke_machine_check_path": rel,
        "reviewer_vision_source": source,
        "reviewer_vision_provider": provider,
        "reviewer_vision_model": model,
        "machine_review": {
            "path": rel,
            "judged_pngs": list(expected),
            "overall": overall,
            "capability_source": source,
            "capability_declared": bool(capability.get("declared")),
            "capability_notes": list(capability.get("notes") or []),
        },
        "history": history,
    }
    # reviewer_vision_capable 只在**已知**为 True 时置位：能力未知（None）时
    # 写 False 会被下游误读成「路由无图像输入」——那正是老的 bug 形状。
    if capability.get("capable") is True:
        patch["reviewer_vision_capable"] = True
    return patch


def _machine_repair_payload(self_dir, smoke_dir, capability, problems, expected):
    """可修复断点载荷：证据不足就修证据（重渲染 / 自己读图），不盲问真人。"""
    smoke_rel = os.path.relpath(smoke_dir, self_dir).replace(os.sep, "/")
    return {
        "type": "T4_MACHINE_REVIEW_REPAIR",
        "description": ("冒烟复核断点（可修复）：审查方具备图像输入能力，但确定性"
                        "像素证据不足以放行。请先修证据（重渲染冒烟 / 让验收 Agent"
                        " 自己 read_image 逐张判定），不要把 PNG 直接甩给真人。"),
        "error_message": "；".join(problems),
        "smoke_dir": smoke_rel,
        "expected_pngs": ["%s/%s" % (smoke_rel, name) for name in expected],
        "checklist": list(CHECKLIST),
        "reviewer_capability": {
            "capable": capability.get("capable"),
            "source": capability.get("source"),
            "provider": capability.get("provider"),
            "model": capability.get("model"),
            "input_modalities": capability.get("input_modalities"),
            "declared": bool(capability.get("declared")),
            "record_rel": capability.get("record_rel"),
            "notes": list(capability.get("notes") or []),
        },
        "machine_check_path": "%s/%s" % (smoke_rel, MACHINE_CHECK_NAME),
        "host_actions": [
            ("重渲染冒烟：python -X utf8 scripts\\render_smoke.py --self %s"
             "（重建 PNG + smoke-manifest.json + machine-check.json）" % self_dir),
            ("让验收 Agent 自己读图：read_image file_path=<smoke_dir>/<png>，"
             "逐张判定 " + "/".join(CHECKLIST) + "，并把实际看到的内容写进验收记录"),
            "resume 流水线：本节点重读盘复核，machine-check.json "
            "overall.status==pass 即放行",
            ("最后手段：仅当 read_image 实际报 does not declare image input 时，"
             "才由真人按 %s/%s 兜底（Agent 严禁代填）"
             % (smoke_rel, HUMAN_REVIEW_NAME)),
        ],
        "human_review_fallback": {
            "path": "%s/%s" % (smoke_rel, HUMAN_REVIEW_NAME),
            "when": "仅当读图能力实际不可用（read_image 报 does not declare "
                    "image input）时；有视觉能力时不得退回人肉看图",
        },
        "instructions": ("Agent 严禁代填 human-review.json；本断点优先修复机器证据"
                         "（重渲染 + 审查方自己读图），不要把 PNG 直接甩给真人。"),
    }


def _machine_repair_halt(self_dir, smoke_dir, capability, problems, expected,
                         history):
    """挂起可修复断点 → resume 后重读盘；仍不足则自环重挂。"""
    payload = _machine_repair_payload(self_dir, smoke_dir, capability, problems,
                                      expected)
    _write_ledger(self_dir, "machine-repair", {
        "expected_pngs": expected,
        "error_message": "；".join(problems),
        "capability_source": capability.get("source"),
    })
    history.append("t4 冒烟复核：审查方可读图但机器证据不足，挂起待修复"
                   "（不盲问真人）——%s" % "；".join(problems))
    # 真实运行时 interrupt() 在此抛 GraphInterrupt；resume 后重入本节点，
    # interrupt() 返回 resume 值（本节点不采信 resume 响应，磁盘为准）。
    interrupt(payload)

    problems2, expected2, doc2 = _collect_machine_state(smoke_dir)
    problems2 = problems2 + _human_veto(smoke_dir)
    if problems2:
        history.append("t4 冒烟复核：resume 后机器证据仍不足，自环重挂修复断点。")
        return {
            "smoke_machine_review_passed": False,
            "stage": STAGE_PENDING,
            "routing_action": "PROCEED",  # 自环边回本节点重新挂起
            "error_message": "；".join(problems2),
            "machine_review_halt": payload,
            "history": history,
        }
    return _machine_pass_patch(self_dir, smoke_dir, capability, doc2, expected2,
                               history)


def node_t4_human_review(state):
    # type: (ShrinkCoursewareState) -> Dict[str, Any]
    """t4 冒烟复核断点：承载渲染冒烟过目 DoD（WP-11；2026-12-02 视觉能力优先）。

    决策顺序（每一步都只看盘上证据）：
      (0) HTML-only 交付 → 跳过（smoke_human_review_skipped）；
      (1) smoke_human_review_passed → 幂等放行；
      (1.5) smoke_machine_review_passed → 幂等放行；
      (2) 审查方能力 True/None → 机器/视觉复核：machine-check.json 每图 pass +
          overall pass + 清单条目在盘 + 无真人否决 ⇒ 放行（machine-pass）；
          能力 True 但证据不足 ⇒ 可修复断点（重渲染 / 自己读图），不盲问真人；
      (3) capable=False（或能力未知且证据不足）→ 既有 human-review.json 断点
          （payload 与旧版逐字节一致）。

    幂等：smoke_human_review_passed / smoke_machine_review_passed 置位后重复
    进入直接放行。每次断点/通过写 .pd/human-reviews/<ts>.json 台账。
    """
    history = list(state.get("history") or [])
    project_root = state.get("project_root") or "."
    self_dir = state.get("self_dir") or os.path.join(project_root, "self")
    smoke_dir = os.path.join(self_dir, SMOKE_DIR_REL)

    # (0) HTML-only 交付无 PDF 冒烟图：断点跳过。
    # 与 build_nodes/delivery_nodes/t4_review_batch_nodes 用同一表达式：
    # 只读 state["output_format"] 会漏掉 user_spec 里写死 html 的交付
    # （那种情况下 PDF 根本不会生成，断点却要人等一张不存在的图）。
    output_format = (state.get("output_format")
                     or (state.get("user_spec") or {}).get("output_format")
                     or "both")
    if output_format == "html":
        history.append("t4 人工复核：HTML-only 交付无 PDF 冒烟，跳过目视断点。")
        return {
            "stage": STAGE_PASSED,
            "routing_action": "PROCEED",
            "smoke_human_review_skipped": True,
            "history": history,
        }

    # (1) 幂等：已通过直接放行（重复进入不重挂断点）。
    if state.get("smoke_human_review_passed"):
        history.append("t4 人工复核：已通过（幂等放行）。")
        return {
            "stage": STAGE_PASSED,
            "routing_action": "PROCEED",
            "smoke_human_review_passed": True,
            "history": history,
        }

    # (1.5) 幂等：机器/视觉复核已通过（同样不重挂）。
    if state.get("smoke_machine_review_passed"):
        history.append("t4 冒烟复核：机器/视觉复核已通过（幂等放行）。")
        return {
            "stage": STAGE_PASSED,
            "routing_action": "PROCEED",
            "smoke_machine_review_passed": True,
            "history": history,
        }

    # (2) 视觉能力优先（2026-12-02 修）：审查方能读图就不该让人逐张看 PNG。
    # 放在两个幂等分支之后：已通过的 run（含旧检查点）照旧幂等放行，不会
    # 因为「盘上 machine-check 缺失」被回退成一次新的断点。
    capability = _resolve_capability(self_dir, state)
    if capability.get("capable") is not False:
        m_problems, m_expected, m_doc = _collect_machine_state(smoke_dir)
        veto = _human_veto(smoke_dir)
        if not m_problems and not veto:
            return _machine_pass_patch(self_dir, smoke_dir, capability, m_doc,
                                       m_expected, history)
        if capability.get("capable") is True:
            return _machine_repair_halt(self_dir, smoke_dir, capability,
                                        m_problems + veto, m_expected, history)
        # 能力未知且机器证据不足：退回既有真人兜底断点（不降低取证要求）。
        history.append("t4 冒烟复核：审查方读图能力未知且确定性像素证据不足，"
                       "退回真人兜底断点。%s" % "；".join(m_problems + veto))

    # (3) 既有真人复核路径（capable=False 时行为逐字节不变）。
    problems, expected, review = _collect_review_state(self_dir, smoke_dir)
    if not problems:
        return _pass_patch(self_dir, smoke_dir, review, expected, history)

    # 缺失/不齐 → 结构化 HALT（人机断点）+ 台账。
    payload = _interrupt_payload(self_dir, smoke_dir, problems, expected)
    _write_ledger(self_dir, "interrupt", {
        "expected_pngs": expected,
        "error_message": "；".join(problems),
    })
    history.append("t4 人工复核：挂起待真人目视复核——%s" % "；".join(problems))
    # 真实运行时 interrupt() 在此抛 GraphInterrupt；resume 后本节点重入，
    # interrupt() 调用处返回 resume 值（本节点不采信 resume 响应，磁盘为准）。
    interrupt(payload)

    # resume 后：重读盘复校验。
    problems2, expected2, review2 = _collect_review_state(self_dir, smoke_dir)
    if problems2:
        history.append("t4 人工复核：resume 后复核仍不齐，自环重挂断点。")
        return {
            "smoke_human_review_passed": False,
            "stage": STAGE_PENDING,
            "routing_action": "PROCEED",  # 自环边回本节点重新挂起
            "error_message": "；".join(problems2),
            "human_review_halt": payload,
            "history": history,
        }
    return _pass_patch(self_dir, smoke_dir, review2, expected2, history)
