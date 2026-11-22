"""hook_register_nodes.py — T2 末段 dialogue-hook 承接记录自动登记节点（WP-7）。

期望接线位置（由 Lead 在 graph.py 统一布线，本文件只交付节点函数）::

    t2_assemble_main → t2_register_hooks → t2_shuffle_options

即 t2_assemble_main 之后、t2_shuffle_options 之前——所有切片与 main.tex
装配完成后、选项打乱/T3 门禁前，此时对话标题已最终成型（hook 记录行须含
**实际对话标题**，只有对话写出来才存在）。

节点职责与门禁分工
------------------
* 本节点调 scripts/register_dialogue_hooks.py（引擎写者），幂等确保
  coverage-map.md 存在「## dialogue-hook 承接记录」小节及每节一行——
  coverage-map.md 是 T1 产物、T2 返修单白名单写不了它，旧流程靠人工
  RC-2 plan 破局（hook 死锁）。
* check_dialogue 门禁**保留校验职责**：若 hook 已登记但 .tex 后改了标题，
  register 原位更新该行（幂等替换），check_dialogue 校验通过——登记器
  不越权判断对话内容质量，只保证登记行与 .tex 现状一致。

stage 约定
----------
成功时 stage 维持上游 ``T2_ASSEMBLED`` / routing_action ``PROCEED``——本
节点对路由完全透明（接线前后下游行为不变，Lead 只需在 graph.py 把
t2_assemble_main→t2_shuffle_options 边换成两段）。失败（脚本级故障属
infrastructure cause）→ HALT 结构化信息，人工经 pdstate recover 处置。
"""

import json
import os
from typing import Any, Dict

from ..state import ShrinkCoursewareState
from .. import recovery
from ..adapters.script_runner import ScriptRunner

#: 登记结果台账（引擎写者，check_agent_audit 的 attested 写者来源之一）。
HOOK_LEDGER_REL = ".pd/repairs/dialogue-hooks.result.json"

REGISTER_SCRIPT = "register_dialogue_hooks.py"


def _last_detail(*chunks: str) -> str:
    """取脚本输出/错误流的最后一行非空文本（截断 300 字符）作 detail。"""
    for chunk in chunks:
        for ln in reversed((chunk or "").splitlines()):
            if ln.strip():
                return ln.strip()[:300]
    return ""


def _ledger_rel_posix() -> str:
    return HOOK_LEDGER_REL.replace("\\", "/")


def node_t2_register_hooks(state: ShrinkCoursewareState) -> Dict[str, Any]:
    """T2: 装配后自动登记 dialogue-hook 承接记录（幂等，引擎写者）。"""
    self_dir = state.get("self_dir") or state.get("project_root", ".")
    history = list(state.get("history", []))

    ledger_abs = os.path.join(self_dir, *_ledger_rel_posix().split("/"))
    runner = ScriptRunner(self_dir)
    code, out, err = runner.run_script(
        REGISTER_SCRIPT, [self_dir, "--json", ledger_abs])

    detail = _last_detail(err, out)
    if code != 0:
        history.append(
            "T2: dialogue-hook 承接记录登记失败 (exit %s): %s" % (code, detail))
        return {
            "stage": "HALTED",
            "routing_action": "HALT",
            "dialogue_hooks": {
                "worker": "engine",
                "ledger": _ledger_rel_posix(),
                "status": "failed",
                "exit_code": code,
                "detail": detail,
            },
            "halt_payload": recovery.build_halt_payload(
                cause="infrastructure",
                reason="dialogue-hook 承接记录登记失败: %s" % detail,
                gate=REGISTER_SCRIPT),
            "error_message": "%s 失败 (exit %s): %s"
                             % (REGISTER_SCRIPT, code, detail),
            "history": history,
        }

    # 读回台账汇总（缺文件/坏 JSON 不视为失败——exit 0 已保证登记成功，
    # 汇总数仅用于 history 叙事与状态可观测）。
    registered = updated = skipped = 0
    try:
        with open(ledger_abs, "r", encoding="utf-8-sig") as f:
            rec = json.load(f)
        registered = int(rec.get("registered") or 0)
        updated = int(rec.get("updated") or 0)
        skipped = int(rec.get("skipped") or 0)
    except (OSError, ValueError, TypeError):
        rec = {}
    history.append(
        "T2: dialogue-hook 承接记录登记完成（新增 %s、更新 %s、幂等跳过 %s，"
        "台账 %s）" % (registered, updated, skipped, _ledger_rel_posix()))
    return {
        "stage": "T2_ASSEMBLED",
        "routing_action": "PROCEED",
        "dialogue_hooks": {
            "worker": "engine",
            "ledger": _ledger_rel_posix(),
            "status": "registered",
            "registered": registered,
            "updated": updated,
            "skipped": skipped,
            "coverage_map_created": bool(
                rec.get("coverage_map_created")) if rec else False,
        },
        "history": history,
    }
