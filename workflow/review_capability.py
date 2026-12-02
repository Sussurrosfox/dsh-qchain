# -*- coding: utf-8 -*-
r"""review_capability.py — 审查方（T4 验收）视觉能力解析。

背景（用户 2026-12-02 投诉）：插件总因为「模型无视觉能力」去让人逐张看冒烟
PNG（写 ``.pd/review/smoke/human-review.json``），而当前 deepseek 系列模型
本身就能读图——有视觉能力时不该再要人工检查。

旧实现的问题：能力判定只读 config.yaml 的
``agent_dispatch.model_map.T4.vision|image_input``，而模板里那段整段是注释掉
的，于是永远 False。现在改为「按证据解析」，证据来源与优先级（高 → 低）：

  1. **config.yaml 显式声明** —— ``agent_dispatch.model_map.T4`` 的
     ``vision`` / ``image_input`` / ``input_modalities``，或扁平
     ``agent_dispatch.vision``。人对本次路由的显式声明优先于任何推断。
  2. **``<self>/.pd/host-capabilities.json``**（宿主 index.js 探测落盘，
     schema ``qchain-host-capabilities/1``）：先看 ``reviewer`` 条目，再看
     ``session`` 条目（继承推断，notes 里标注）。有模态列表就按列表判
     （含 ``image`` ⇒ True；有模态但纯文本 ⇒ False）；只有 ``vision`` 布尔
     时按布尔；两者都没有 ⇒ 不猜（None）。reviewer 条目
     ``route_source == "session-inherited"`` 表示「只是继承会话路由的推断」，
     不是声明，故 ``declared=False``。
  3. **保守模型族启发式** —— 仅对「确定纯文本」的模型名返回 False
     （见 ``_TEXT_ONLY_MODELS``），其余一律 None（绝不因为「没写 vision」
     就判无视觉能力，那正是旧 bug 的形状）。
  4. 否则 ``None``：能力未知 ⇒ 先试机器/视觉复核，读图工具真报
     ``does not declare image input`` 时再走人工兜底。

返回 dict（纯数据，可安全写入 state / 台账 / 派发单上下文）::

    {
      "capable": True | False | None,
      "source": "config-declared" | "host-catalog" | "model-heuristic" | "unknown",
      "provider": str | None,
      "model": str | None,
      "input_modalities": list[str] | None,
      "record_rel": str | None,      # 证据文件相对 self 的路径（config 来源为 None）
      "notes": list[str],            # 判定理由（确定性，无时间戳）
      "declared": bool,              # 是否「人/宿主明确声明」而非推断
    }

纯标准库、无第三方依赖、无 langgraph 依赖：workflow/ 与 scripts/ 两侧均可
直接 import（scripts 侧已把插件根目录塞进 sys.path）。
"""

import json
import os
from typing import Any, Dict, List, Optional

__all__ = [
    "HOST_CAPABILITIES_REL",
    "HOST_CAPABILITIES_SCHEMA",
    "resolve_reviewer_capability",
]

#: 宿主能力证据文件（index.js 的 recordHostCapabilities 写入）
HOST_CAPABILITIES_REL = ".pd/host-capabilities.json"
#: 证据文件契约（index.js 写在 schema_version 上，容忍 schema 键名变体）
HOST_CAPABILITIES_SCHEMA = "qchain-host-capabilities/1"

SOURCE_CONFIG = "config-declared"
SOURCE_HOST = "host-catalog"
SOURCE_HEURISTIC = "model-heuristic"
SOURCE_UNKNOWN = "unknown"

#: 保守的「确定纯文本」模型族（只用于把能力判成 False 的**最后**一道依据）。
#: 刻意写得很窄：写错方向（把有视觉的模型判成纯文本）会退回到「逼人看图」的
#: 老毛病，比判 None 更糟。因此不收录有视觉变体的家族（如 glm-4 有 glm-4v）。
_TEXT_ONLY_MODELS = (
    "deepseek-chat",
    "deepseek-reasoner",
    "deepseek-coder",
    "deepseek-v2",
    "deepseek-v3",
    "deepseek-r1",
    "text-embedding",
    "text-davinci",
    "gpt-3.5",
)

#: state 里可以「钉住」正向结论的键（只采信正钉：缺键/False 不等于纯文本）
_STATE_PIN_KEY = "reviewer_vision_capable"

_IMAGE_MODALITY = "image"


def _read_json(path):
    """读 JSON → (doc_or_None, error_or_None)。缺文件=missing，解析失败=corrupt。"""
    if not os.path.isfile(path):
        return None, "missing"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle), None
    except (OSError, ValueError) as exc:
        return None, "corrupt: %s" % exc


def _as_bool(value):
    """宽松布尔 → True/False/None（无法判定时 None，不猜）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "1", "on"):
            return True
        if lowered in ("false", "no", "0", "off"):
            return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _normalize_modalities(value):
    """list / 逗号串 / 单串 → 小写模态列表；无法解析 → None。"""
    if value is None:
        return None
    items = []
    if isinstance(value, str):
        items = [part for part in value.replace("|", ",").split(",")]
    elif isinstance(value, (list, tuple, set)):
        items = [str(part) for part in value]
    else:
        return None
    cleaned = [str(part).strip().lower() for part in items]
    cleaned = [part for part in cleaned if part]
    return cleaned or None


def _capable_from(modalities, vision_flag):
    """模态列表 + vision 布尔 → True/False/None（模态列表优先：它是原始证据）。"""
    mods = _normalize_modalities(modalities)
    flag = _as_bool(vision_flag)
    if mods is not None:
        return _IMAGE_MODALITY in mods
    if flag is not None:
        return flag
    return None


def _config_route(cfg):
    """从 cfg 取 T4 路由 dict + 扁平 agent_dispatch dict。

    兼容三种入参：``workflow/dispatch_policy.read_dispatch_inputs`` 归一化后的
    ``{"model_map": {"T4": {...}}, "config": <config.yaml 原文>}``、原始 config
    文档 ``{"agent_dispatch": {"model_map": {"T4": {...}}}}``、以及两者混排。
    扁平 ``agent_dispatch.vision`` 只有拿到原始文档才看得见，故必须穿透
    ``cfg["config"]``。
    """
    if not isinstance(cfg, dict):
        return {}, {}
    raw = cfg.get("config") if isinstance(cfg.get("config"), dict) else {}
    dispatch = raw.get("agent_dispatch")
    if not isinstance(dispatch, dict):
        dispatch = cfg.get("agent_dispatch")
    if not isinstance(dispatch, dict):
        dispatch = {}
    model_map = cfg.get("model_map")
    if not isinstance(model_map, dict) or not model_map:
        nested = dispatch.get("model_map")
        if not isinstance(nested, dict):
            nested = raw.get("model_map")
        model_map = nested if isinstance(nested, dict) else {}
    route = None
    for key, value in (model_map or {}).items():
        if str(key).strip().upper() == "T4" and isinstance(value, dict):
            route = value
            break
    return (route or {}), dispatch


def _declaration_from(route, dispatch):
    """从 config 段取显式能力声明 → (capable|None, modalities|None, notes, provider, model)。"""
    notes: List[str] = []
    capable = None
    modalities = None
    provider = None
    model = None
    if isinstance(route, dict) and route:
        provider = str(route.get("provider") or "").strip() or None
        model = str(route.get("model") or "").strip() or None
        # model_map.T4 的 input_modalities 是原始证据，优先于 vision 布尔
        mods = _normalize_modalities(route.get("input_modalities"))
        flag = route.get("vision")
        if flag is None:
            flag = route.get("image_input")
        capable = _capable_from(mods, flag)
        modalities = mods
        if capable is not None:
            notes.append(
                "config.yaml agent_dispatch.model_map.T4 显式声明%s"
                % ("（input_modalities=%s）" % ",".join(mods) if mods
                   else " vision=%r" % (flag,)))
    if capable is None:
        # 扁平 key（agent_dispatch.vision / image_input）：人对「本路由」的声明
        mods = _normalize_modalities(dispatch.get("input_modalities"))
        flag = dispatch.get("vision")
        if flag is None:
            flag = dispatch.get("image_input")
        flat = _capable_from(mods, flag)
        if flat is not None:
            capable = flat
            modalities = mods
            provider = provider or (str(dispatch.get("provider") or "").strip() or None)
            model = model or (str(dispatch.get("model") or "").strip() or None)
            notes.append(
                "config.yaml 扁平 agent_dispatch 显式声明%s"
                % ("（input_modalities=%s）" % ",".join(mods) if mods
                   else " vision=%r" % (flag,)))
    if capable is not None:
        notes.append("人类写入的配置声明优先于宿主探测与模型族推断")
    return capable, modalities, notes, provider, model


def _entry_view(entry):
    """host-capabilities 的单个条目 → (capable|None, modalities, provider, model, route_source)。"""
    if not isinstance(entry, dict):
        return None, None, None, None, None
    mods = _normalize_modalities(entry.get("input_modalities"))
    capable = _capable_from(mods, entry.get("vision"))
    provider = str(entry.get("provider") or "").strip() or None
    model = str(entry.get("model") or "").strip() or None
    route_source = str(entry.get("route_source") or "").strip() or None
    return capable, mods, provider, model, route_source


def _host_record(self_dir):
    """读宿主能力记录 → (doc, error, rel)。"""
    if not self_dir:
        return None, "missing", HOST_CAPABILITIES_REL
    path = os.path.join(self_dir, *HOST_CAPABILITIES_REL.split("/"))
    doc, err = _read_json(path)
    return doc, err, HOST_CAPABILITIES_REL


def _model_text_only(model):
    """模型名是否属于「确定纯文本」家族 → 命中的家族名或 None。"""
    name = str(model or "").strip().lower()
    if not name:
        return None
    for family in _TEXT_ONLY_MODELS:
        if name == family or name.startswith(family + "-") or name.startswith(family + "."):
            return family
    return None


def resolve_reviewer_capability(self_dir, cfg=None, state=None):
    # type: (Optional[str], Optional[Dict[str, Any]], Optional[Dict[str, Any]]) -> Dict[str, Any]
    """解析审查方（T4 验收子 Agent）是否具备图像输入能力。

    优先顺序见模块 docstring（config 显式 > 宿主记录 > 模型族启发式 > 未知）。
    任何异常都退化为 ``capable=None``（未知 ⇒ 先试机器复核），绝不抛异常——
    能力解析失败不该让流水线失败，只该让它「先别逼人看图」。
    """
    notes: List[str] = []
    result = {
        "capable": None,
        "source": SOURCE_UNKNOWN,
        "provider": None,
        "model": None,
        "input_modalities": None,
        "record_rel": None,
        "notes": notes,
        "declared": False,
    }

    # (0) state 里的正向钉住：只在明确 True 时采信（缺键/False 不等于纯文本）。
    try:
        if isinstance(state, dict) and state.get(_STATE_PIN_KEY) is True:
            result["capable"] = True
            result["source"] = "state-pinned"
            notes.append(
                "state.%s=True（本次 run 已按有视觉能力推进）" % _STATE_PIN_KEY)
            return result
    except Exception:  # noqa: BLE001 - 纯防御
        pass

    # (1) config.yaml 显式声明
    try:
        route, dispatch = _config_route(cfg)
        capable, modalities, cnotes, provider, model = _declaration_from(
            route, dispatch)
        if capable is not None:
            result.update({
                "capable": capable,
                "source": SOURCE_CONFIG,
                "provider": provider,
                "model": model,
                "input_modalities": modalities,
                "declared": True,
            })
            notes.extend(cnotes)
            return result
    except Exception as exc:  # noqa: BLE001 - 坏配置不阻断
        notes.append("config 解析失败（已忽略）：%s" % exc)

    # (2) 宿主能力记录
    try:
        doc, err, rel = _host_record(self_dir)
        if doc is None:
            notes.append("宿主能力记录不可读（%s，%s）" % (rel, err))
        elif not isinstance(doc, dict):
            notes.append("宿主能力记录不是 JSON 对象（%s）" % rel)
        else:
            schema = str(doc.get("schema_version") or doc.get("schema") or "").strip()
            if schema and schema != HOST_CAPABILITIES_SCHEMA:
                notes.append("宿主能力记录 schema=%r（期望 %s），仍按同构读取"
                             % (schema, HOST_CAPABILITIES_SCHEMA))
            reviewer = doc.get("reviewer")
            session = doc.get("session")
            r_capable, r_mods, r_provider, r_model, r_source = _entry_view(reviewer)
            s_capable, s_mods, s_provider, s_model, s_source = _entry_view(session)
            chosen = None
            if r_capable is not None:
                chosen = (r_capable, r_mods, r_provider, r_model, r_source, "reviewer")
            elif s_capable is not None:
                chosen = (s_capable, s_mods, s_provider, s_model, s_source, "session")
            if chosen is None:
                notes.append("宿主能力记录存在但未声明模态/vision（%s）：不猜" % rel)
            else:
                capable, mods, provider, model, route_source, entry = chosen
                declared = route_source not in (None, "", "session-inherited")
                result.update({
                    "capable": capable,
                    "source": SOURCE_HOST,
                    "provider": provider,
                    "model": model,
                    "input_modalities": mods,
                    "record_rel": rel,
                    "declared": declared,
                })
                notes.append(
                    "宿主模型目录 %s 条目（provider=%s model=%s input_modalities=%s）"
                    % (entry, provider or "?", model or "?",
                       ",".join(mods) if mods else "?"))
                if entry == "session":
                    notes.append("reviewer 条目无能力信息，按 session 路由推断")
                if route_source == "session-inherited":
                    notes.append(
                        "route_source=session-inherited：审查方只是继承会话路由的"
                        "推断（非声明），派发若显式换了路由需以实际路由为准")
                return result
    except Exception as exc:  # noqa: BLE001 - 坏记录不阻断
        notes.append("宿主能力记录解析失败（已忽略）：%s" % exc)

    # (3) 保守模型族启发式（只判「确定纯文本」）
    model_hint = result.get("model")
    if not model_hint:
        try:
            doc, _err, _rel = _host_record(self_dir)
            if isinstance(doc, dict):
                for key in ("reviewer", "session"):
                    entry = doc.get(key)
                    if isinstance(entry, dict) and str(entry.get("model") or "").strip():
                        model_hint = str(entry["model"]).strip()
                        break
        except Exception:  # noqa: BLE001
            model_hint = None
    try:
        family = _model_text_only(model_hint)
        if family:
            result.update({
                "capable": False,
                "source": SOURCE_HEURISTIC,
                "model": model_hint,
                "declared": False,
            })
            notes.append("模型名 %r 属确定纯文本家族 %r（仅在无任何声明时作为依据）"
                         % (model_hint, family))
            return result
    except Exception as exc:  # noqa: BLE001
        notes.append("模型族启发式失败（已忽略）：%s" % exc)

    # (4) 未知：先试机器/视觉复核，读图真失败再兜底
    notes.append("能力未知：按「先试机器/视觉复核」处理（非纯文本）")
    return result


def _main(argv=None):
    """调试入口：python -X utf8 -m workflow.review_capability <self_dir>。"""
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    self_dir = args[0] if args else "."
    print(json.dumps(resolve_reviewer_capability(self_dir),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
