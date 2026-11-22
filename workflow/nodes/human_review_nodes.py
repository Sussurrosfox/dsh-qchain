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

红线：Agent 严禁代填 human-review.json——真人判定才能满足过目 DoD；
machine-check.json（render_smoke.py v1.2 确定性像素指标）仅作复核参考，
不能替代真人判定。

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


def _collect_review_state(self_dir, smoke_dir):
    """读盘收集断点判定事实 → (problems, expected_png_names, review_doc)。"""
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
    review, err = _read_json(os.path.join(smoke_dir, HUMAN_REVIEW_NAME))
    if review is None:
        problems.append("human-review.json 不可读（.pd/review/smoke/%s，%s）："
                        "真人目视复核记录缺失" % (HUMAN_REVIEW_NAME, err))
    elif not isinstance(review, dict):
        problems.append("human-review.json 不是 JSON 对象")
    else:
        problems.extend(_validate_review(review, expected, smoke_dir))
    return problems, expected, review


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


def node_t4_human_review(state):
    # type: (ShrinkCoursewareState) -> Dict[str, Any]
    """t4 人工复核断点：Phase-0 同款人机断点承载冒烟过目 DoD（WP-11）。

    通过条件见模块 docstring。幂等：smoke_human_review_passed 置位后重复
    进入直接放行；HTML-only 交付跳过断点。每次断点/通过写
    .pd/human-reviews/<ts>.json 台账。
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
