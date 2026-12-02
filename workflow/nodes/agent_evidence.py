"""agent_evidence.py — 多 Agent 证据链（q_audit.md 审计根因治理）。

审计发现：一次 qchain 运行中 T1 映射 / T2 切片 / T4 验收全部由主 Agent 单会话
直写磁盘，宿主无任何 subagent 调用记录——状态机只验文件哈希变化，不验证
「谁写了产物」。本模块把写入者身份变成可对账的磁盘证据：

    证据台账  <self_dir>/.pd/agent-calls/<dispatch_id>.json
    写入方    qchain_dispatch（index.js，宿主 subagent 工具派发子 Agent）
              run_dispatch（进程内认知 worker 路径，worker="llm-worker:<注册名>"）
    校验方    _verify_requests_from_disk / run_dispatch（磁盘重推导对账）
              scripts/check_agent_audit.py（交付门禁全量对账）
              T4 验收节点（INV-2 创审分离：验收者 ≠ 写作者）

证据 schema（schema_version=1，字段全集）：
    dispatch_id        派发单 ID（须与 .pd/agent-requests/<dispatch_id>.json 一致）
    batch_id           批次 ID
    worker             写入者身份："subagent:<平台子代理 ID>" 或 "llm-worker:<注册名>"
    provider / model   子 Agent 路由（可空串）
    started_at / finished_at / duration_ms
    artifacts_written  实际写入的产物相对路径列表
    output_digests     {rel: sha256hex}（写盘后立即计算）
    status             "ok"（其余值一律视为未完成派发）

check_request_attested 状态码（调用方按 allow_unattested 逃生阀判级）：
    ok                 证据在案且与磁盘变化产物逐项吻合
    ok_unattested      产物有变化但无证据文件（主线程直写嫌疑）
    attested_mismatch  证据在案但不吻合（摘要不符 / 状态非 ok / dispatch_id 不符），
                       一律失败无逃生阀
    missing_artifacts  产物缺失
    no_change          产物全部未变化

A34（引擎补丁链背书）：``attested_mismatch`` 的「无逃生阀」是抗伪造设计，
但把「引擎确定性补丁」也一并判死——CA.11.2 里 Lead 用 ``patch_artifact.py``
修掉 coverage-map 的竖线后，该产物的派发证据立刻过期，resume 必 HALT，唯一
出路是手工改写派发单重派。既然 ``check_agent_audit`` 早已把
``.pd/repairs/*.result.json`` 认作合法引擎写者（CAS + 自检 + 事务落盘），
证据侧也应认同一条链：**若证据摘要能沿台账里已落盘的 (before→after) 跳数
逐跳走到磁盘摘要，则视为「子 Agent 产物 + 引擎补丁」仍然成立**（每一跳都
在台账里，且台账由确定性修补器写出，任意手工改写仍会 HALT）。
"""

import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

from ..digest_tolerance import digest_match, load_shuffle_edges

#: 证据台账目录（相对 self_dir）
AGENT_CALLS_REL = os.path.join(".pd", "agent-calls")

#: A34：引擎确定性补丁台账目录（patch_artifact.py --json 落盘位置）
REPAIRS_LEDGER_REL = os.path.join(".pd", "repairs")

#: A34：证据摘要 → 磁盘摘要 的补丁链最大跳数（防止异常台账把 BFS 拖长）
ENGINE_PATCH_MAX_HOPS = 8

#: 证据 schema 版本
EVIDENCE_SCHEMA_VERSION = 1

#: 证据中代表「派发成功完成」的 status 值
EVIDENCE_STATUS_OK = "ok"

# ---------------------------------------------------------------------------
# 中断载荷派发协议（agent_nodes / section_batch_nodes / t4_review_batch_nodes 共用）
# ---------------------------------------------------------------------------

#: 派发协议标识：载荷顶层必须携带，恢复侧据此识别「是否经 qchain_dispatch 派发」
DISPATCH_PROTOCOL = "host-subagent-v1"

#: 唯一合法派发工具名
REQUIRED_DISPATCH_TOOL = "qchain_dispatch"

#: 载荷顶层 forbidden 清单（提示主 Agent 的禁止事项）
FORBIDDEN_DIRECT_WRITES = ["主 Agent 直写 artifacts", "同会话自行撰写产物内容"]

#: 恢复侧协议白名单：None 表示旧 checkpoint（不拦截，向后兼容）
ALLOWED_DISPATCH_PROTOCOLS = (None, DISPATCH_PROTOCOL)

# ---------------------------------------------------------------------------
# 批次索引（C12.2）：.pd/dispatch-batches/<batch_id>.json
#   计划生产节点（T2_WRITE / T2_CHECK / T4）落盘后写索引；qchain_dispatch
#   的 batch_id 解析优先读索引，从而一次取全同批请求、且可核对 run/stage/
#   请求集合/计划摘要，避免「按文件名扫描全部历史 pending」的漏读与串批。
# ---------------------------------------------------------------------------

#: 批次索引目录（相对 self_dir）
DISPATCH_BATCHES_REL = os.path.join(".pd", "dispatch-batches")

#: 批次索引 schema 版本
BATCH_INDEX_SCHEMA_VERSION = 1


def _iso_now() -> str:
    """ISO8601 UTC 时间戳（带时区）。"""
    return datetime.now(timezone.utc).isoformat()


def _artifact_list(request: Dict[str, Any]) -> List[str]:
    return [a for a in ((request or {}).get("artifacts") or []) if isinstance(a, str)]


def agent_calls_dir(self_dir: str) -> str:
    """证据台账目录（<self_dir>/.pd/agent-calls）。"""
    return os.path.join(self_dir or ".", AGENT_CALLS_REL)


def evidence_path(self_dir: str, dispatch_id: str) -> str:
    """证据文件路径；dispatch_id 含路径分隔符或是 . / .. 时返回 ""（防穿越）。"""
    did = str(dispatch_id or "").strip()
    if not did:
        return ""
    if os.sep in did or (os.altsep and os.altsep in did) or did in (".", ".."):
        return ""
    return os.path.join(agent_calls_dir(self_dir), did + ".json")


def load_evidence(self_dir: str, dispatch_id: str) -> Optional[Dict[str, Any]]:
    """读取单条证据。

    JSON 解析失败 / 文件不存在 / 根非对象 / 缺 dispatch_id /
    内容 dispatch_id 与请求不一致 → None（张冠李戴防伪造）。
    """
    path = evidence_path(self_dir, dispatch_id)
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if str(data.get("dispatch_id") or "") != str(dispatch_id or "").strip():
        return None
    return data


def load_engine_patch_edges(self_dir: str) -> Dict[str, List[Tuple[str, str]]]:
    """A34：读引擎确定性补丁台账，返回 {rel: [(before_sha256, after_sha256)]}。

    来源 ``<self_dir>/.pd/repairs/*.result.json``（``patch_artifact.py --json``
    的台账，与 ``check_agent_audit`` 认的引擎写者是同一批文件）。坏 JSON /
    ``ok: false`` 的台账整份跳过；缺 ``before_sha256`` 的旧条目也跳过（无法
    构成一跳）。rel 统一成正斜杠形态，与 ``before``/``output_digests`` 同口径。
    """
    out: Dict[str, List[Tuple[str, str]]] = {}
    directory = os.path.join(self_dir or ".", REPAIRS_LEDGER_REL)
    if not os.path.isdir(directory):
        return out
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return out
    for name in names:
        if not name.endswith(".result.json"):
            continue
        try:
            with open(os.path.join(directory, name), "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("ok") is False:
            continue
        written = data.get("written")
        if not isinstance(written, list):
            continue
        for item in written:
            if not isinstance(item, dict):
                continue
            rel = str(item.get("path") or "").replace("\\", "/")
            before = str(item.get("before_sha256") or "")
            after = str(item.get("after_sha256") or "")
            if not rel or not before or not after or before == after:
                continue
            bucket = out.setdefault(rel, [])
            if (before, after) not in bucket:
                bucket.append((before, after))
    return out


def engine_patch_attests(
    edges: Dict[str, List[Tuple[str, str]]],
    rel: str,
    evidence_digest: Any,
    disk_digest: Any,
) -> bool:
    """A34：证据摘要能否**逐跳**沿引擎补丁台账走到磁盘摘要。

    只认同一条产物的连续补丁链（``rel`` 相同、每一跳的 before 等于上一跳的
    after），跳数上限 ``ENGINE_PATCH_MAX_HOPS``。任一环缺失即 False——手工
    改写、别处覆写、台账与盘面脱节都不会被放行。
    """
    start = str(evidence_digest or "")
    target = str(disk_digest or "")
    if not start or not target or start == target:
        return False
    bucket = (edges or {}).get(rel) or []
    if not bucket:
        return False
    seen = {start}
    frontier = [start]
    for _ in range(ENGINE_PATCH_MAX_HOPS):
        nxt: List[str] = []
        for before, after in bucket:
            if before not in frontier or after in seen:
                continue
            if after == target:
                return True
            seen.add(after)
            nxt.append(after)
        if not nxt:
            return False
        frontier = nxt
    return False


def evidence_matches(evidence: Any, request: Dict[str, Any],
                     disk_digests: Dict[str, Optional[str]],
                     self_dir: str = "") -> bool:
    """证据与「磁盘现状 + 派发单」三方对账。

    条件：dispatch_id 一致 + status=="ok" + output_digests 在全部「相对 before
    发生变化的产物」上逐项等于磁盘 sha256。无变化产物时返回 False（no_change
    由调用方先行判掉，此处无可对账对象）。

    「等于」走 workflow/digest_tolerance.py 的统一容差：选项打乱血缘与 T4
    验收记录的主控盖章都是确定性、语义中性的变换，交付门禁（check_agent_audit）
    放行它们，这里必须同口径——否则门禁 PASS、run_dispatch 却判
    attested_mismatch 直接 HALT（无逃生阀），resume 场景必死。

    A34：容差仍不吻合时，再看引擎确定性补丁链（``.pd/repairs/*.result.json``
    的 before→after 逐跳可达）。这条通道只给「确定性修补器改过」的情况开，
    手工改写/别处覆写照旧 HALT。
    """
    if not isinstance(evidence, dict) or not isinstance(request, dict):
        return False
    if str(evidence.get("dispatch_id") or "") != str(request.get("dispatch_id") or ""):
        return False
    if str(evidence.get("status") or "") != EVIDENCE_STATUS_OK:
        return False
    digests = evidence.get("output_digests")
    if not isinstance(digests, dict):
        return False
    before = dict(request.get("before") or {})
    changed = [
        rel for rel in _artifact_list(request)
        if disk_digests.get(rel) is not None and disk_digests.get(rel) != before.get(rel)
    ]
    if not changed:
        return False
    edges = load_shuffle_edges(self_dir) if self_dir else {}
    engine_edges: Optional[Dict[str, List[Tuple[str, str]]]] = None
    for rel in changed:
        if digest_match(digests.get(rel), disk_digests.get(rel), rel,
                        self_dir, shuffle_edges=edges):
            continue
        if engine_edges is None:
            engine_edges = load_engine_patch_edges(self_dir) if self_dir else {}
        if engine_patch_attests(engine_edges, rel, digests.get(rel),
                                disk_digests.get(rel)):
            continue
        return False
    return True


def check_request_attested(self_dir: str, request: Dict[str, Any],
                           disk_digests: Dict[str, Optional[str]],
                           allow_unattested: bool = False
                           ) -> Tuple[str, Optional[Dict[str, Any]]]:
    """对账单条派发请求的「产物-证据」一致性，返回 (status, evidence|None)。

    allow_unattested 为调用方放行口径透传：无证据文件时无论取值都稳定返回
    ok_unattested（失败码可断言）；仅在「证据在案但 worker 字段缺失」这种
    半伪造场景下区分放行（ok_unattested）与失败（attested_mismatch）。
    """
    request = request or {}
    artifacts = _artifact_list(request)
    if not artifacts:
        return "missing_artifacts", None
    missing = [rel for rel in artifacts if not disk_digests.get(rel)]
    if missing:
        return "missing_artifacts", None
    before = dict(request.get("before") or {})
    changed = [
        rel for rel in artifacts
        if disk_digests.get(rel) is not None and disk_digests.get(rel) != before.get(rel)
    ]
    if not changed:
        return "no_change", None
    evidence = load_evidence(self_dir, request.get("dispatch_id"))
    if evidence is None:
        return "ok_unattested", None
    if evidence_matches(evidence, request, disk_digests, self_dir=self_dir):
        if not str(evidence.get("worker") or "").strip():
            # 证据在案但无写入者身份：半伪造场景，按 allow_unattested 分流
            return ("ok_unattested" if allow_unattested else "attested_mismatch"), evidence
        return "ok", evidence
    return "attested_mismatch", evidence


def no_change_is_attested(self_dir: str, request: Dict[str, Any],
                          disk_digests: Dict[str, Optional[str]]
                          ) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """A16：判断「产物全部未变化」是否是一次**已认证的空转**。

    背景（bug.md A16）：``run_dispatch`` 把 ``after == before`` 一律判
    ``no_change`` → HALTED。可 dependency replan 这类阶段，子 Agent 逐字重写
    同一份 ``dependency-map.md`` 是**正确结果**（依赖图本来就没变），却会被
    这道闸门判死；而 resume 从 HALTED 出来是 no-op，只能删 checkpoint 链。

    空转有两种，必须分开：

    1. 真的没人干活——磁盘产物是上一轮留下的陈旧件，本次派发什么都没发生；
    2. 子 Agent 跑了、也写了盘，只是写出来的内容和原来逐字节相同。

    判别式只能是证据台账：``qchain_dispatch`` 在派发成功时会把
    ``artifacts_written`` + ``output_digests``（写盘后立即算的 sha256）落进
    ``.pd/agent-calls/<dispatch_id>.json``。因此当且仅当：

    * 证据在案、``status == "ok"``、``worker`` 非空（半伪造不放行）；
    * 本次请求的**每一个**产物都出现在 ``artifacts_written`` 或
      ``output_digests`` 里（覆盖，不是部分）；
    * 每个产物的证据摘要等于磁盘当前摘要；

    才能说「无变化」是本次派发的真实结果。其余一切（无证据、证据状态非 ok、
    覆盖不全、摘要不符）都仍然按空转失败处理——安全方向不变。
    """
    request = request or {}
    artifacts = _artifact_list(request)
    if not artifacts:
        return False, None
    if any(disk_digests.get(rel) is None for rel in artifacts):
        return False, None
    evidence = load_evidence(self_dir, request.get("dispatch_id"))
    if not isinstance(evidence, dict):
        return False, None
    if str(evidence.get("status") or "") != EVIDENCE_STATUS_OK:
        return False, None
    if not str(evidence.get("worker") or "").strip():
        return False, None
    digests = evidence.get("output_digests")
    digests = digests if isinstance(digests, dict) else {}
    written = evidence.get("artifacts_written")
    written = [str(a) for a in written] if isinstance(written, list) else []
    covered = set(written) | {str(k) for k in digests.keys()}
    if not set(artifacts) <= covered:
        return False, None
    for rel in artifacts:
        if digests.get(rel) != disk_digests.get(rel):
            return False, None
    return True, evidence


def write_evidence(self_dir: str, *, dispatch_id: str, batch_id: Any = None,
                   worker: str, provider: str = "", model: str = "",
                   started_at: Optional[str] = None, finished_at: Optional[str] = None,
                   duration_ms: Optional[int] = None,
                   artifacts_written: Optional[List[str]] = None,
                   output_digests: Optional[Dict[str, str]] = None,
                   status: str = EVIDENCE_STATUS_OK) -> str:
    """原子写入证据台账（tmp + os.replace）。返回证据文件路径，失败返回 ""。"""
    path = evidence_path(self_dir, dispatch_id)
    if not path:
        return ""
    payload = {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "dispatch_id": str(dispatch_id),
        "batch_id": batch_id,
        "worker": str(worker or ""),
        "provider": str(provider or ""),
        "model": str(model or ""),
        "started_at": started_at or _iso_now(),
        "finished_at": finished_at or _iso_now(),
        "duration_ms": int(duration_ms or 0),
        "artifacts_written": [str(a) for a in (artifacts_written or [])],
        "output_digests": {
            str(k): str(v) for k, v in (output_digests or {}).items() if v
        },
        "status": str(status or EVIDENCE_STATUS_OK),
    }
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "%s.tmp-%s" % (path, uuid4().hex[:8])
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except OSError:
        return ""
    return path


def scan_evidence(self_dir: str) -> List[Dict[str, Any]]:
    """全量扫描证据台账（跳过坏 JSON / dispatch_id 与文件名不符的条目）。"""
    directory = agent_calls_dir(self_dir)
    out: List[Dict[str, Any]] = []
    if not os.path.isdir(directory):
        return out
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(directory, name), "r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        did = str(data.get("dispatch_id") or "")
        if not did or did + ".json" != name:
            continue
        out.append(data)
    return out


def writing_workers(self_dir: str) -> set:
    """全部证据台账中出现的写入者身份集合（INV-2 创审分离用）。"""
    workers = set()
    for ev in scan_evidence(self_dir):
        worker = str(ev.get("worker") or "").strip()
        if worker:
            workers.add(worker)
    return workers


def load_dispatch_policy(self_dir: str) -> Dict[str, Any]:
    """派发策略（allow_unattested / model_map）。

    惰性委托 section_batch_nodes._load_dispatch_config，避免模块级循环导入
    （section_batch_nodes 在模块级导入本模块的上游 agent_nodes）。任何失败都
    回落保守默认：不放行、空路由表。
    """
    try:
        from .section_batch_nodes import _load_dispatch_config

        cfg = _load_dispatch_config(self_dir or ".")
    except Exception:
        cfg = {}
    allow = cfg.get("allow_unattested")
    model_map = cfg.get("model_map")
    return {
        "allow_unattested": bool(allow) if isinstance(allow, bool) else False,
        "model_map": dict(model_map) if isinstance(model_map, dict) else {},
    }


def batch_index_path(self_dir: str, batch_id: str) -> str:
    """批次索引绝对路径：<self_dir>/.pd/dispatch-batches/<batch_id>.json。"""
    return os.path.join(self_dir or ".", DISPATCH_BATCHES_REL, "%s.json" % batch_id)


def batch_plan_snapshot_path(self_dir: str, batch_id: str) -> str:
    """批次计划快照绝对路径：<self_dir>/.pd/dispatch-batches/<batch_id>.plan.json。

    为什么要快照（2026-11-20 事故）：索引里的 plan_rel 历史上指向**共享可变**
    的 .pd/dispatch-plan.json，而每个新批次都会重写这同一个文件 →
    一旦再有新批次落盘，旧索引的 plan_digest 与盘上计划必然失配，工具侧
    qchain_dispatch 报 STALE_OR_AMBIGUOUS_BATCH，旧批次从此不可派发
    （产物齐全却派不出去，只能退化成逐单 request_ref）。
    改成写批次时把计划内容**复制一份**到按批次命名的快照文件，索引只指向
    自己的快照：批次一旦写下，其计划就不可被后续批次改写。
    """
    return os.path.join(self_dir or ".", DISPATCH_BATCHES_REL, "%s.plan.json" % batch_id)


def _file_digest(path: str) -> str:
    """sha256 of file bytes（与 index.js 的 qdSha256File 同口径）。"""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot_plan(self_dir: str, batch_id: str, plan_rel: str) -> Tuple[str, str]:
    """把 plan_rel 指向的计划冻结成按批次命名的快照 → (plan_rel, plan_digest)。

    plan_rel 为空 / 文件不存在 / 读取失败时原样返回（索引仍能写，工具侧会走
    「快照缺失 → 降级派发」路径，不因快照写不出来而阻断规划）。
    """
    rel = str(plan_rel or "").replace("\\", "/")
    if not rel:
        return "", ""
    src = os.path.join(self_dir, rel)
    try:
        if not os.path.isfile(src):
            return rel, ""
        snap_abs = batch_plan_snapshot_path(self_dir, batch_id)
        os.makedirs(os.path.dirname(snap_abs), exist_ok=True)
        shutil.copyfile(src, snap_abs)
        snap_rel = os.path.join(DISPATCH_BATCHES_REL, "%s.plan.json" % batch_id).replace("\\", "/")
        return snap_rel, _file_digest(snap_abs)
    except OSError:
        return rel, ""


def write_batch_index(
    self_dir: str,
    *,
    batch_id: str,
    run_id: str,
    stage: str,
    request_ids: List[str],
    plan_rel: str,
    plan_digest: Optional[str] = None,
    sections: Optional[List[str]] = None,
    required_scope_count: Optional[int] = None,
    dispatch_contract_version: Optional[int] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> str:
    """原子写批次索引文件，返回相对 self_dir 的路径（POSIX 分隔）。

    索引把「批次 ID → run/stage/请求集合/计划摘要」冻结为不可混用的单一事实，
    供 index.js 的 batch_id 解析器核对归属与完整性。输入非法（空批次号、
    空请求集合、重复请求 ID）直接抛 ValueError，绝不静默写出残缺索引。
    """
    if not batch_id or not str(batch_id).strip():
        raise ValueError("batch_id 不能为空")
    rid = [str(x) for x in (request_ids or [])]
    if not rid:
        raise ValueError("request_ids 不能为空")
    if len(set(rid)) != len(rid):
        raise ValueError("request_ids 含重复项: %r" % (rid,))
    # 计划冻结（见 batch_plan_snapshot_path 注释）：优先指向按批次命名的快照，
    # 摘要按快照实物计算，索引从此不再受共享计划文件被后续批次改写的影响。
    plan_source_rel = str(plan_rel or "").replace("\\", "/")
    plan_rel_out, plan_digest_out = _snapshot_plan(self_dir, str(batch_id), plan_source_rel)
    if plan_rel_out and not plan_digest_out:
        plan_digest_out = str(plan_digest or "")
    elif not plan_rel_out:
        plan_digest_out = str(plan_digest or "")
    payload: Dict[str, Any] = {
        "schema_version": BATCH_INDEX_SCHEMA_VERSION,
        "batch_id": str(batch_id),
        "run_id": str(run_id or ""),
        "stage": str(stage or ""),
        "created_at": _iso_now(),
        "plan_rel": plan_rel_out,
        "plan_digest": plan_digest_out,
        "plan_source_rel": plan_source_rel,
        "request_ids": rid,
        "request_refs": [os.path.join(".pd", "agent-requests", "%s.json" % x).replace("\\", "/")
                         for x in rid],
        "sections": [str(s) for s in (sections or [])],
        "required_scope_count": required_scope_count,
        "dispatch_contract_version": dispatch_contract_version,
    }
    if extra:
        for key, val in extra.items():
            payload.setdefault(key, val)
    abs_path = batch_index_path(self_dir, batch_id)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    tmp = "%s.tmp-%s" % (abs_path, uuid4().hex)
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, abs_path)
    return os.path.join(DISPATCH_BATCHES_REL, "%s.json" % batch_id).replace("\\", "/")


def load_batch_index(self_dir: str, batch_id: str) -> Optional[Dict[str, Any]]:
    """读取批次索引；缺失或非法 JSON 返回 None（绝不抛异常污染图状态）。"""
    if not batch_id:
        return None
    path = batch_index_path(self_dir, batch_id)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# 批次内容钉死（WP-10）：resume 重规划时复用「内容一致」的未派发批次
#
# 事故背景：规划节点在未派发的派发边界上每次 resume 都重建批次——
# batch_id 换新 uuid、请求文件重写、旧索引 plan_digest 与重写后的计划
# 失配 → 工具侧 qchain_dispatch 报 STALE_OR_AMBIGUOUS_BATCH，旧批次的
# 请求文件孤儿化（status=pending 永远停在盘上误导排障）。内容钉死：
# 规划节点写新批次前先扫描 .pd/dispatch-batches/ 的未派发批次，按内容
# 签名（stage + 逐请求实质字段，忽略纯时间戳）对账——一致 → 复用既有
# batch_id 与盘上请求文件（不换 id 不重写文件名），并按证据台账刷新请求
# status；不一致（输入摘要真变了）→ 返回 None，调用方照旧重建。工具侧
# STALE_OR_AMBIGUOUS_BATCH 摘要校验保留为最终防线（钉死路径重写计划后
# 会同步重写批次索引的 plan_digest，使工具校验在钉死场景恒可通过）。
# ---------------------------------------------------------------------------

#: 钉死复用时按证据台账写入请求的 status（真实完成痕迹）
PIN_STATUS_COMPLETED = "completed"
#: 内容一致的历史重复批次被取代时写入其请求的 status（防孤儿 pending 误导）
PIN_STATUS_SUPERSEDED = "superseded"

#: 参与内容签名的请求实质字段（status / attempt / before / 纯时间戳不参与：
#: before 是磁盘快照而非请求内容，完成派发后必然变化；status 按 token 侧
#: qdRequestFingerprint 口径同样不参与请求身份）。
_PIN_REQUEST_FIELDS = (
    "stage", "role", "scope", "scopes", "review_scopes", "prompt_file",
    "artifacts", "instruction", "command", "context", "input_digest",
    "timeout_seconds", "max_retries", "retry_class",
    "scope_input_digests", "reviewer_role_kind", "success_stage",
)

#: 请求文件目录（相对 self_dir；与 write_batch_index 的 request_refs 同口径）
_REQUESTS_REL = os.path.join(".pd", "agent-requests")


def request_scope_key(request: Dict[str, Any]) -> str:
    """请求的 scope 键（多 scope 请求按声明顺序拼接；单 scope 原样返回）。"""
    req = request if isinstance(request, dict) else {}
    scopes = req.get("scopes")
    if isinstance(scopes, list) and scopes:
        return "+".join(str(s) for s in scopes if str(s))
    review_scopes = req.get("review_scopes")
    if isinstance(review_scopes, list) and review_scopes:
        return "+".join(str(s) for s in review_scopes if str(s))
    return str(req.get("scope") or "")


def batch_content_signature(requests: Any) -> Optional[str]:
    """批次内容签名：对逐请求实质字段做 sha256（忽略纯时间戳/status）。

    请求集合非法（空 / 非对象 / scope 键缺失或重复）→ None，调用方一律按
    「不钉死」处理。签名按 scope 键排序后摘要，与请求顺序无关。
    """
    entries: List[List[Any]] = []
    seen: set = set()
    for req in (requests or []):
        if not isinstance(req, dict):
            return None
        key = request_scope_key(req)
        if not key or key in seen:
            return None
        seen.add(key)
        row: List[Any] = [key]
        for field in _PIN_REQUEST_FIELDS:
            row.append(req.get(field))
        entries.append(row)
    if not entries:
        return None
    entries.sort(key=lambda row: row[0])
    try:
        blob = json.dumps(entries, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def scan_batch_indexes(self_dir: str,
                       stage: Optional[str] = None) -> List[Dict[str, Any]]:
    """列出 .pd/dispatch-batches/ 全部合法批次索引（可按 stage 过滤）。

    跳过坏 JSON / 根非对象 / batch_id 与文件名不符的条目；返回按 created_at
    降序（新批次优先，无时间戳的排最后）。
    """
    directory = os.path.join(self_dir or ".", DISPATCH_BATCHES_REL)
    out: List[Dict[str, Any]] = []
    if not os.path.isdir(directory):
        return out
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json") or name.startswith("."):
            continue
        try:
            with open(os.path.join(directory, name), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("batch_id") or "") + ".json" != name:
            continue
        if stage is not None and str(data.get("stage") or "") != str(stage):
            continue
        out.append(data)
    out.sort(key=lambda idx: (str(idx.get("created_at") or ""),
                              str(idx.get("batch_id") or "")),
             reverse=True)
    return out


def _request_file_path(self_dir: str, dispatch_id: Any) -> str:
    """请求文件路径；dispatch_id 含路径分隔符或是 . / .. 时返回 ""（防穿越）。"""
    did = str(dispatch_id or "").strip()
    if not did:
        return ""
    if os.sep in did or (os.altsep and os.altsep in did) or did in (".", ".."):
        return ""
    return os.path.join(self_dir or ".", _REQUESTS_REL, did + ".json")


def _rewrite_request_file(self_dir: str, request: Dict[str, Any]) -> bool:
    """原子重写盘上请求文件（tmp + os.replace）。失败返回 False。"""
    path = _request_file_path(self_dir, (request or {}).get("dispatch_id"))
    if not path:
        return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "%s.tmp-%s" % (path, uuid4().hex[:8])
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(request, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except OSError:
        return False
    return True


def load_batch_request_files(
        self_dir: str, index: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """按索引 request_ids 顺序载入本批全部请求文件。

    任一文件缺失 / 非法 JSON / 根非对象 / batch_id 串批 → None（候选作废，
    绝不拼半批请求去钉死）。
    """
    if not isinstance(index, dict):
        return None
    batch_id = str(index.get("batch_id") or "")
    if not batch_id:
        return None
    out: List[Dict[str, Any]] = []
    for rid in (index.get("request_ids") or []):
        did = str(rid or "")
        if not did:
            return None
        path = _request_file_path(self_dir, did)
        if not path or not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                req = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(req, dict):
            return None
        if str(req.get("batch_id") or "") != batch_id:
            return None
        out.append(req)
    return out or None


def _evidence_completed(self_dir: str,
                        dispatch_id: Any) -> Optional[Dict[str, Any]]:
    """该派发单是否已有「真实完成」证据（status==ok 且 worker 非空）。"""
    ev = load_evidence(self_dir, dispatch_id)
    if (isinstance(ev, dict)
            and str(ev.get("status") or "") == EVIDENCE_STATUS_OK
            and str(ev.get("worker") or "").strip()):
        return ev
    return None


def refresh_request_status_from_evidence(
        self_dir: str, request: Dict[str, Any],
        *, write: bool = True) -> Tuple[Dict[str, Any], bool]:
    """按证据台账刷新单条请求的 status；返回 (请求, 是否发生写盘)。

    证据 ok 且 worker 非空 → status=completed + status_evidence 完成痕迹；
    否则维持/回退 pending（无证据支持的陈旧 completed 不得冒充完成）。
    status 不参与工具侧请求指纹（qdRequestFingerprint 不含 status/before），
    刷新不影响已完成派发的 claim 复用。
    """
    req = dict(request or {})
    ev = _evidence_completed(self_dir, req.get("dispatch_id"))
    if ev is not None:
        req["status"] = PIN_STATUS_COMPLETED
        req["status_evidence"] = {
            "evidence_ref": os.path.join(
                ".pd", "agent-calls",
                "%s.json" % req.get("dispatch_id")).replace("\\", "/"),
            "worker": str(ev.get("worker") or ""),
            "finished_at": ev.get("finished_at"),
        }
    else:
        req["status"] = "pending"
        req.pop("status_evidence", None)
    changed = (req.get("status") != (request or {}).get("status")
               or req.get("status_evidence") != (request or {}).get("status_evidence"))
    wrote = False
    if changed and write:
        wrote = _rewrite_request_file(self_dir, req)
    return req, wrote


def split_pending_requests(self_dir: str,
                            requests: Any) -> Tuple[List[Dict[str, Any]], List[str]]:
    """把批次请求分成 (待提交, 已完成跳过)。

    已完成（证据 ok 且 worker 非空）的派发单不必再提交给子 Agent：

    * 产物未变时，工具侧只会复用收据 —— 白烧一次子 Agent 调用；
    * 产物已被后续返修改写过时，重放该单会拿「旧证据 vs 新产物」对账，
      直接判 attested_mismatch HALT（2026-11-22 审计第 2 组 #4：三处
      dispatch 循环都是 `for req in requests: pool.submit(req)` 全量提交）。

    跳过项的 ok 证据仍在盘上，join/校验层照旧按盘面核对，判定口径不变。
    """
    pending: List[Dict[str, Any]] = []
    skipped: List[str] = []
    for req in requests or []:
        if not isinstance(req, dict):
            continue
        if _evidence_completed(self_dir, req.get("dispatch_id")) is not None:
            skipped.append(str(req.get("dispatch_id") or ""))
        else:
            pending.append(req)
    return pending, skipped


def _pin_requests_match(
        probe: List[Dict[str, Any]],
        stored: List[Dict[str, Any]],
        self_dir: str) -> Optional[List[Dict[str, Any]]]:
    """逐请求对账：新探针与既有批次请求的实质字段逐项相等才算钉死。

    返回按 stored 顺序的请求列表；失配返回 None。对**无 ok 证据**的请求
    额外要求 before 磁盘快照一致——无完成证据却磁盘真变过 → 不钉死（重建，
    让新派发单绑定当前磁盘）。已有 ok 证据的请求其产物本就应已写盘，跳过
    before 比对。
    """
    if not isinstance(probe, list) or not isinstance(stored, list):
        return None
    if not probe or len(probe) != len(stored):
        return None
    by_key: Dict[str, Dict[str, Any]] = {}
    for pr in probe:
        if not isinstance(pr, dict):
            return None
        key = request_scope_key(pr)
        if not key or key in by_key:
            return None
        by_key[key] = pr
    aligned: List[Dict[str, Any]] = []
    for st in stored:
        if not isinstance(st, dict):
            return None
        pr = by_key.get(request_scope_key(st))
        if pr is None:
            return None
        for field in _PIN_REQUEST_FIELDS:
            if pr.get(field) != st.get(field):
                return None
        ev_ok = _evidence_completed(self_dir, st.get("dispatch_id")) is not None
        if not ev_ok and (pr.get("before") or {}) != (st.get("before") or {}):
            return None
        aligned.append(st)
    return aligned


def _mark_batch_superseded(self_dir: str, index: Dict[str, Any],
                           superseded_by: str) -> None:
    """在批次索引上登记 superseded_by（保留历史件，仅停止再当钉死候选）。"""
    payload = dict(index or {})
    payload["superseded_by"] = str(superseded_by or "")
    payload["superseded_at"] = _iso_now()
    path = batch_index_path(self_dir, str(payload.get("batch_id") or ""))
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "%s.tmp-%s" % (path, uuid4().hex[:8])
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except OSError:
        pass


def pin_batch(
    self_dir: str,
    *,
    stage: str,
    run_id: str = "",
    probe_build: Callable[[str], List[Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    """内容钉死入口：寻找与「即将重建的新批次」内容一致的未派发既有批次。

    probe_build(batch_id) 由调用方提供：以给定 batch_id **纯构建**本批派发单
    （不写盘、无 pdstate 等副作用），供与候选批次逐请求对账。T4 合并审读
    等派发单 artifact 路径内嵌 batch_id 的轮次，只有按候选批次号重建探针
    才能得到可比的 input_digest——这是探针签名带 batch_id 参数的原因。

    命中 → 返回 dict：
        batch_id     复用的既有批次号（不换新）
        requests     盘上请求文件载入并按证据台账刷新 status 后的请求列表
        index        命中的批次索引
        signature    命中批次的内容签名
        refreshed    发生 status 刷新（写盘）的 dispatch_id 列表
        superseded   被标记取代的同内容历史批次号列表
    未命中（无候选 / 签名不一致 / 探针失败）→ None，调用方照旧重建。

    候选口径：同 stage + 同 run（双方 run_id 均非空时必须相等）+ 未被
    superseded + 请求文件完整可载 + 至少一份请求无 ok 证据（= 存在未派发
    部分）。命中优先级：已完成派发数多者优先（保住已跑完的成果），同数
    取 created_at 最新。
    """
    if not callable(probe_build) or not str(stage or "").strip():
        return None
    current_run = str(run_id or "")
    candidates = scan_batch_indexes(self_dir, stage=str(stage))
    if not candidates:
        return None
    evaluated: List[Tuple[int, str, Dict[str, Any], List[Dict[str, Any]]]] = []
    for index in candidates:
        if str(index.get("superseded_by") or ""):
            continue  # 已被同内容批次取代的历史重复件
        idx_run = str(index.get("run_id") or "")
        if current_run and idx_run and idx_run != current_run:
            continue  # 跨 run 不钉死（请求 run_id 语义必须保真）
        stored = load_batch_request_files(self_dir, index)
        if stored is None:
            continue
        done = sum(1 for req in stored
                   if _evidence_completed(self_dir, req.get("dispatch_id"))
                   is not None)
        if done >= len(stored):
            continue  # 全部已派发完成：不属于「未派发批次」
        evaluated.append(
            (done, str(index.get("created_at") or ""), index, stored))
    if not evaluated:
        return None
    # 已完成派发数多者优先（复用已跑完的成果），同数取最新批次
    evaluated.sort(key=lambda row: (row[0], row[1]), reverse=True)
    for done, _created, index, stored in evaluated:
        try:
            probe = probe_build(str(index.get("batch_id") or ""))
        except Exception:
            # 探针失败（如作者合批预算溢出）：不吞错，交给重建路径正常报错
            continue
        if not isinstance(probe, list):
            continue
        if batch_content_signature(probe) is None:
            continue
        aligned = _pin_requests_match(probe, stored, self_dir)
        if aligned is None:
            continue
        # 命中：复用 batch_id + 盘上请求文件，status 按证据台账刷新
        batch_id = str(index.get("batch_id") or "")
        requests: List[Dict[str, Any]] = []
        refreshed: List[str] = []
        for req in aligned:
            new_req, wrote = refresh_request_status_from_evidence(self_dir, req)
            requests.append(new_req)
            if wrote:
                refreshed.append(str(new_req.get("dispatch_id") or ""))
        signature = batch_content_signature(requests)
        # 同 stage 同内容的其余候选标记取代关系：孤儿请求文件不再以
        # status=pending 误导排障（已完成派发的请求保留完成痕迹）。
        superseded: List[str] = []
        for _other_done, _c, other_index, other_stored in evaluated:
            if other_index is index:
                continue
            if batch_content_signature(other_stored) != signature:
                continue
            for other_req in other_stored:
                if _evidence_completed(
                        self_dir, other_req.get("dispatch_id")) is not None:
                    continue
                marked = dict(other_req)
                marked["status"] = PIN_STATUS_SUPERSEDED
                marked["superseded_by"] = batch_id
                _rewrite_request_file(self_dir, marked)
            _mark_batch_superseded(self_dir, other_index, batch_id)
            superseded.append(str(other_index.get("batch_id") or ""))
        return {
            "batch_id": batch_id,
            "requests": requests,
            "index": index,
            "signature": signature,
            "refreshed": refreshed,
            "superseded": superseded,
        }
    return None


def dispatch_protocol_block(
    batch_id: Optional[str] = None,
    self_dir: Optional[str] = None,
    request_ref: Optional[str] = None,
) -> Dict[str, Any]:
    """中断载荷顶层的派发协议三件套（收到 AGENT_DISPATCH 必须调 qchain_dispatch）。

    向后兼容：不传任何参数时只返回旧的三键（dispatch_protocol /
    required_tool / forbidden）。传入 batch_id（批次入口）时追加可直接执行的
    批次调用参数 ``dispatch_args={self_dir, batch_id}``，并给出一句「整批一次
    调用」的协作指令；传入 request_ref（单请求返修入口）时给出单请求参数。
    """
    block: Dict[str, Any] = {
        "dispatch_protocol": DISPATCH_PROTOCOL,
        "required_tool": REQUIRED_DISPATCH_TOOL,
        "forbidden": list(FORBIDDEN_DIRECT_WRITES),
    }
    if batch_id:
        args: Dict[str, Any] = {}
        if self_dir:
            args["self_dir"] = str(self_dir)
        args["batch_id"] = str(batch_id)
        block["dispatch_args"] = args
        block["dispatch_batch_mode"] = "single-call-per-batch"
        block["dispatch_instructions"] = (
            "本批为同一批次的多份独立产物：请在一次 qchain_dispatch 调用中带上 "
            "batch_id=%s（并给 self_dir=%s）一次取全部派发单，切勿逐条按 "
            "request_ref 单独调用；宿主并发池会按批内请求并行执行。"
            % (batch_id, self_dir or "<self_dir>")
        )
    elif request_ref:
        args = {}
        if self_dir:
            args["self_dir"] = str(self_dir)
        args["request_ref"] = str(request_ref)
        block["dispatch_args"] = args
        block["dispatch_batch_mode"] = "single-request"
        block["dispatch_instructions"] = (
            "本派发单为单请求（局部返修）：请调用 qchain_dispatch 时带上 "
            "request_ref=%s（并给 self_dir=%s）只派发这一份。" % (request_ref, self_dir or "<self_dir>")
        )
    return block


def dispatch_protocol_violation(response: Any) -> Optional[str]:
    """恢复侧防伪造校验。

    中断响应声明的 dispatch_protocol 必须为 None（旧 checkpoint，不拦截）或
    host-subagent-v1；否则返回错误详情（调用方丢弃 files 并 HALT）。
    """
    if not isinstance(response, dict):
        return None
    protocol = response.get("dispatch_protocol")
    if protocol in ALLOWED_DISPATCH_PROTOCOLS:
        return None
    return ("派发协议校验失败 [BAD_DISPATCH_PROTOCOL]: 中断响应声明 %r，"
            "应为 %r（须经 qchain_dispatch 派发宿主子 Agent）"
            % (protocol, DISPATCH_PROTOCOL))
