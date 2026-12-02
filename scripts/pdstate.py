#!/usr/bin/env python3
# -*- coding: utf-8 -*-
TOOL_VERSION = "2.0"
r"""
pdstate.py — 运行契约与候选提交（小型运行状态机，无数据库）

管理 <project>/.pd/run.json：
  schema_version、run_id、切片顺序（以 main.tex 为准）、源文件/模板/配置
  摘要（SHA256）与任务表。任务状态机（转换受 TRANSITIONS 限制）：
    planned → ready → running → produced → checked → accepted
  另有 blocked / failed / stale。这些是运行状态，不是教学质量等级；
  章节可交付还需 deliver.py 的跨节验收与技术门禁。

F06 attempt 机制：派发前先 `start` 创建 attempt，候选写在独占目录
  .pd/candidates/<task>/attempt-NNNN/（task.json 冻结身份与输入摘要，
  inputs/ 为本次实际派发输入快照，不原地重写）；写作者提交
  <task>.tex 与 result.json（复述 run_id/task_id/attempt_id/input_digest
  并给出输出文件 SHA256）。submit 依次核对身份、状态、输入新鲜度、
  输出路径与哈希、候选结构，全部通过才原子提升为正式切片。
  旧 run（schema 1）读取时自动迁移：键规范化为不带扩展名的 task_id，
  旧在途任务降级 ready；旧候选目录不升级为当前 attempt，不可直接提交。

子命令（均在 <project> 下操作；task 参数可带 .tex 后缀，自动规范化）：
  init                      建立/重建清单（已有 run.json 时拒绝，先 invalidate）
  status [--thread-id ID] [--db F]
                            打印任务表与各状态计数，并附检查点 thread 摘要
                            （thread 缺省 qchain_session，与 recover/contract/
                            explain 同款；找不到该 thread 时列出库里现有
                            thread，定位不到库时说明原因——不抛 traceback）。
                            只读：不解码通道值、不写任何文件
  start <task> [--input P ...] [--prompt-file F]
                            输入包就绪（ready）后派发：创建 attempt 目录、
                            快照实际输入并冻结 task.json，状态转 running
  mark <task> <status>      主 Agent 推进状态（允许的起始状态见 TRANSITIONS；
                            running 只能由 start 设置，produced 只能由
                            submit 设置，stale 只能由 invalidate 设置）
  submit <task>             校验当前 attempt 候选后原子提升为正式切片；
                            输入已变或身份不符的迟到结果不得覆盖新版本
  invalidate                重新计算输入摘要，受影响任务标 stale（不覆写
                            旧 attempt 的冻结摘要；无变化时幂等）
  record <task> [--tokens-in N] [--tokens-out N] [--retries N] [--model M]
                            记录每任务成本（宿主提供实际 usage 时；缺失即
                            留空，不填写估算调用量）
  contract [--thread-id ID] [--db F]
                            只读打印冻结 intent_contract（execution_config 全量
                            + digest + frozen_at）、生效返修限额与 limits_source
                            （优先级链 ops_override > 冻结契约 > state > config
                            > profile 默认）、ops-override 文件在场性与其
                            per/total 值。纯查询：不写任何文件、不要求
                            stage==HALTED（--show 缺省默认开，仅为可读性保留）
  explain [--thread-id ID] [--db F] [--json]
                            只读解释运行现场（生产 dump_halt.py 的泛化）：
                            stage/routing_action/error_message、repair_halt
                            熔断现场（scope、预算 charged vs 限额、
                            limits_source、halt_reason/unresolved_reason）、
                            挂起派发单 id（dict/str 归一与 recovery 同款）、
                            acceptance_rounds、在场门禁报告状态与首条错误
                            （t3 优先）、ops-override 在场性、最近恢复台账、
                            验收占位废件连败。合并口径同 contract：按写入
                            顺序 later-wins、忽略 branch:to:*；不要求
                            stage==HALTED、不读 run.json、默认零写入，
                            --json 才把同一份摘要落到 .pd/state-explain.json
                            （观测快照，非状态写入）

退出码: 0=成功, 1=契约冲突（stale/状态非法/候选或证据不符）, 2=缺少输入。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import evidence  # noqa: E402

# RC-3：恢复原语在 workflow 包里（需要 langgraph）；只在使用时导入，
# 避免 pdstate 的常规子命令被 langgraph 依赖拖慢/拖崩。
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)
try:
    from workflow import recovery  # noqa: E402
except Exception:  # pragma: no cover - 极端环境缺 langgraph 时降级
    recovery = None

SCHEMA_VERSION = 2
STATUS_FLOW = ("planned", "ready", "running", "produced", "checked",
               "accepted")
STATUS_EXTRA = ("blocked", "failed", "stale")
# mark 允许的状态转换（start/submit/invalidate 专用通道不在此列）
MARK_TRANSITIONS = {
    "ready": {"planned", "stale", "failed", "blocked"},
    "checked": {"produced"},
    "accepted": {"checked"},
    "blocked": {"planned", "ready", "running", "produced", "checked"},
    "failed": {"ready", "running", "produced", "checked"},
}
# invalidate：当前输入改变时，这些状态转为 stale
STALABLE = ("ready", "running", "produced", "checked", "accepted")
# 每个任务的基线输入：模板骨架、版本入口、配置与全局台账
TASK_INPUT_FILES = ("header.tex", "footer.tex", "config.tex",
                    "config-class.tex", "student.tex", "teacher.tex",
                    "config.yaml", "source-map.md", "dependency-map.md",
                    "coverage-map.md")
# config.yaml 中的**运行时调参键**：派发并发/模型路由/超时/重试/证据逃生阀
# 与内容返修预算。这些键只改宿主派发与预算行为，不改变写作者收到的输入内容。
# 旧实现把整个 config.yaml 计入冻结输入摘要，于是「按官方注释运行时改一行
# 派发参数」就会让所有在途任务 stale——pdstate 与 agent_dispatch 对同一个
# 文件持两套语义（一侧运行时可调、一侧冻结基线）。这里把运行键从摘要口径中
# 剥离：改它们不作废候选，改版面/标题/对话层/容量等**内容键**照常作废。
RUNTIME_CONFIG_KEYS = ("agent_dispatch", "agent_max_concurrency",
                       "agent_batch_window", "agent_timeout_seconds",
                       "agent_max_retries", "agent_allow_unattested",
                       "repair_per_scope_limit", "repair_total_limit",
                       "dispatch_contract_version")
INPUT_RE = re.compile(r"\\input\{(sec[^/\\}.]+?)(?:\.tex)?\}")
# 候选切片中禁止出现的内容（切片纯度底线）
CANDIDATE_FORBIDDEN = ("\\documentclass", "\\begin{document}",
                       "\\end{document}")


def norm_task(task):
    """逻辑任务 ID 统一为不带扩展名（sec1.tex → sec1）。"""
    return re.sub(r"\.tex$", "", task)


def output_name(task_id):
    return task_id + ".tex"


class RunJsonError(Exception):
    """run.json 存在但内容损坏（非合法 JSON / 非合法 UTF-8）。

    与「文件不存在」严格区分：损坏时必须人工排查或恢复备份，
    绝不能被当成缺失走重建路径（init 会覆盖写 run.json）。
    """


def load_run(pdir):
    path = os.path.join(pdir, ".pd", "run.json")
    if not os.path.exists(path):
        return None, path
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), path
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise RunJsonError(
            "%s 损坏（%s）：请人工排查/恢复备份后再操作"
            "（不得自动重建覆盖）" % (path, e)) from e


def save_run(path, run):
    # D2：tmp 文件名带 pid+纳秒时间戳，多进程并发写不再共用同一 tmp
    # （旧实现所有进程共用 run.json.tmp，并发 start/submit 会互相截断）。
    tmp = "%s.tmp.%d.%d" % (path, os.getpid(), time.time_ns())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(run, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)  # 原子替换


# D2：跨进程文件锁（O_CREAT|O_EXCL 自旋锁；崩溃残留的 stale 锁超时回收）。
_LOCK_STALE_SECONDS = 120


class _RunLock:
    """run.json 读-改-写临界区：并发 start/submit/mark 不再 lost-update。"""

    def __init__(self, pdir, timeout=15):
        self.lock_path = os.path.join(pdir, ".pd", "run.lock")
        self.timeout = timeout
        self.acquired = False

    def __enter__(self):
        os.makedirs(os.path.dirname(self.lock_path), exist_ok=True)
        deadline = time.time() + self.timeout
        while True:
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                self.acquired = True
                return self
            except FileExistsError:
                # stale 锁回收：持锁进程崩溃后不得永久卡死
                try:
                    if time.time() - os.path.getmtime(self.lock_path) > _LOCK_STALE_SECONDS:
                        os.remove(self.lock_path)
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise TimeoutError(
                        "pdstate 获取 run.lock 超时（%.0fs）：%s"
                        % (self.timeout, self.lock_path))
                time.sleep(0.05)

    def __exit__(self, exc_type, exc, tb):
        if self.acquired:
            try:
                os.remove(self.lock_path)
            except OSError:
                pass
            self.acquired = False
        return False


def migrate_run(run):
    """schema 1 → 2：键规范化为无扩展名 task_id；旧在途（running）任务
    没有 attempt，降级 ready 需重新 start；旧候选目录不升级为当前
    attempt（submit 只认 attempt-NNNN 目录，旧候选天然被拒）。"""
    tasks = {}
    for tid, t in run.get("tasks", {}).items():
        t.setdefault("attempts", [])
        t["current_attempt"] = None
        t["input_sources"] = None
        if t.get("status") == "running":
            t["status"] = "ready"
        tasks[norm_task(tid)] = t
    run["tasks"] = tasks
    run["slices"] = [norm_task(s) for s in run.get("slices", [])]
    run["schema_version"] = SCHEMA_VERSION
    run["migrated_from"] = 1
    return run


def project_slices(pdir):
    main = os.path.join(pdir, "main.tex")
    if not os.path.exists(main):
        return []
    with open(main, encoding="utf-8", errors="replace") as f:
        text = evidence._strip_comments(f.read())
    out = []
    for m in INPUT_RE.finditer(text):
        name = norm_task(m.group(1))
        if name not in out:
            out.append(name)
    return out


def baseline_sources(pdir, task_id):
    """任务基线输入来源（项目相对路径）：骨架 + 配置 + 台账 + 材料包。"""
    files = list(TASK_INPUT_FILES)
    files.append("material-pack-%s.md" % task_id)
    return files


def task_input_digest(pdir, task_id):
    """基线输入摘要（init/旧任务用；start 之后的任务以 input_sources 为准）。"""
    paths = [os.path.join(pdir, n) for n in baseline_sources(pdir, task_id)]
    return digest_task_inputs(paths)[0]


def config_runtime_agnostic_bytes(path):
    """config.yaml 的「内容口径」字节：剥离运行时调参键后确定性序列化。

    PyYAML 缺失 / 解析失败 / 顶层不是映射 / 读文件失败时返回 None——调用方
    随即退回整文件口径。保守方向明确：宁可误标 stale（多跑一次自愈重冻结），
    也不静默放行任何真实变更。
    """
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return None
    try:
        import yaml  # type: ignore
    except Exception:
        return None
    try:
        doc = yaml.safe_load(raw.decode("utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(doc, dict):
        return None
    stripped = {str(k): v for k, v in doc.items()
                if str(k) not in RUNTIME_CONFIG_KEYS}
    blob = json.dumps(stripped, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return b"config.yaml#runtime-agnostic\n" + blob


def digest_task_inputs(paths):
    """任务输入摘要：config.yaml 以运行时无关口径参与，其余来源原样。

    返回 evidence.digest_paths 的 (digest, entries)；entries 里 config.yaml
    的 sha256 即归一化口径摘要，人工可核对「改派发参数不变、改版面参数变」。
    """
    overrides = {}
    for p in paths:
        if os.path.basename(str(p)) != "config.yaml":
            continue
        if not os.path.isfile(p):
            continue  # 缺失来源由 digest_paths 记 None，不在此放行
        data = config_runtime_agnostic_bytes(p)
        if data is not None:
            overrides[p] = data
    return evidence.digest_paths(paths, overrides)


def resolve_sources(pdir, sources):
    """input_sources 记录 → 绝对路径清单（可能不存在，由 digest_paths 标记）。"""
    paths = [os.path.join(pdir, n) for n in sources.get("files", [])]
    paths += list(sources.get("extra", []))
    if sources.get("prompt"):
        paths.append(sources["prompt"])
    return paths


def current_input_digest(pdir, task_id, task):
    """任务当前输入摘要：已 start 的任务按登记的 input_sources 重算。"""
    src = task.get("input_sources")
    if src:
        return digest_task_inputs(resolve_sources(pdir, src))[0]
    return task_input_digest(pdir, task_id)


def attempt_dir(pdir, task_id, attempt_id):
    return os.path.join(pdir, ".pd", "candidates", task_id,
                        "attempt-%04d" % attempt_id)


def next_attempt_id(pdir, task_id, task):
    """attempt 编号递增、不覆盖：取记录与磁盘目录的最大值 +1。"""
    n = len(task.get("attempts", []))
    cdir = os.path.join(pdir, ".pd", "candidates", task_id)
    if os.path.isdir(cdir):
        for name in os.listdir(cdir):
            m = re.fullmatch(r"attempt-(\d+)", name)
            if m:
                n = max(n, int(m.group(1)))
    return n + 1


def cmd_init(pdir, args):
    try:
        run, path = load_run(pdir)
    except RunJsonError as e:
        # 损坏与缺失严格分开：损坏的 run.json 不得被 init 覆盖重建
        print("[pdstate] %s" % e)
        return 2
    if run is not None:
        print("[pdstate] run.json 已存在（run_id=%s）；如需重建请先备份删除，"
              "或用 invalidate 更新摘要。" % run["run_id"])
        return 1
    slices = project_slices(pdir)
    run = {
        "schema_version": SCHEMA_VERSION,
        "run_id": time.strftime("%Y%m%d-%H%M%S") + "-%04x" % (os.getpid() % 0xffff),
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "slices": slices,
        "digests": {n: evidence.sha256_file(os.path.join(pdir, n))
                    for n in ("header.tex", "config.yaml", "config.tex")},
        "tasks": {},
    }
    for s in slices:
        run["tasks"][s] = {"task_id": s, "status": "planned", "attempts": [],
                           "current_attempt": None, "input_sources": None,
                           "input_digest": task_input_digest(pdir, s),
                           "usage": {}}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    save_run(path, run)
    print("[pdstate] 已建立 run.json：run_id=%s，%d 个切片任务（planned）"
          % (run["run_id"], len(slices)))
    return 0


def cmd_status(pdir, run, args=None):
    counts = {}
    for tid, t in run["tasks"].items():
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    print("[pdstate] run_id=%s schema=%d" % (run["run_id"],
                                             run["schema_version"]))
    for tid in run["slices"]:
        t = run["tasks"].get(tid, {})
        cur = t.get("current_attempt")
        print("  %-12s %-9s attempts=%d%s" % (
            tid, t.get("status", "?"), len(t.get("attempts", [])),
            " current=attempt-%04d" % cur if cur else ""))
    print("[pdstate] 状态计数: %s" % (", ".join(
        "%s=%d" % kv for kv in sorted(counts.items())) or "无任务"))
    if args is not None:
        _print_checkpoint_thread(pdir, args)
    return 0


def cmd_start(pdir, run, path, args):
    """派发前创建 attempt：快照实际输入、冻结 task.json，ready → running。"""
    tid = norm_task(args.task)
    if tid not in run["tasks"]:
        print("[pdstate] 未知任务 %s" % tid)
        return 2
    task = run["tasks"][tid]
    if task["status"] != "ready":
        print("[pdstate] [冲突] %s 当前状态为 %s，只有 ready 才能 start"
              "（stale 需先修好输入并 mark ready）" % (tid, task["status"]))
        return 1

    # ---- 收集本次派发的实际输入来源 ----
    extra = [os.path.abspath(p) for p in (args.input or [])]
    prompt = os.path.abspath(args.prompt_file) if args.prompt_file else None
    sources = {"files": baseline_sources(pdir, tid), "extra": extra,
               "prompt": prompt}
    src_paths = resolve_sources(pdir, sources)

    aid = next_attempt_id(pdir, tid, task)
    adir = attempt_dir(pdir, tid, aid)
    idir = os.path.join(adir, "inputs")
    os.makedirs(idir, exist_ok=True)

    # ---- 快照输入（之后不原地重写）；缺失来源照样参与摘要（记 None） ----
    copied, missing = [], []
    for src in src_paths:
        if os.path.isfile(src):
            dest = os.path.join(idir, os.path.basename(src))
            shutil.copy2(src, dest)
            copied.append(dest)
        elif os.path.isdir(src):
            dest = os.path.join(idir, os.path.basename(os.path.normpath(src)))
            shutil.copytree(src, dest)
            copied.append(dest)
        else:
            missing.append(src)
    digest, entries = digest_task_inputs(copied + missing)

    task_json = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run["run_id"],
        "task_id": tid,
        "attempt_id": aid,
        "input_digest": digest,
        "allowed_output": output_name(tid),
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "inputs": entries,
    }
    with open(os.path.join(adir, "task.json"), "w", encoding="utf-8") as f:
        json.dump(task_json, f, ensure_ascii=False, indent=2)

    task["status"] = "running"
    task["current_attempt"] = aid
    task["input_sources"] = sources
    task["input_digest"] = digest
    task["attempts"].append({"attempt_id": aid, "status": "running",
                             "started": task_json["created"],
                             "input_digest": digest})
    save_run(path, run)
    print("[pdstate] %s attempt-%04d 已创建（running）：%s" % (tid, aid, adir))
    print("[pdstate] input_digest=%s；写作者须提交 %s 与 result.json"
          "（复述 run_id/task_id/attempt_id/input_digest）"
          % (digest[:16] + "…", output_name(tid)))
    if missing:
        print("[pdstate] [警告] 以下输入来源缺失，已按 None 计入摘要: %s"
              % ", ".join(os.path.basename(m) for m in missing))
    return 0


def cmd_mark(pdir, run, path, args):
    tid, status = norm_task(args.task), args.status
    if tid not in run["tasks"]:
        print("[pdstate] 未知任务 %s" % tid)
        return 2
    if status in ("running", "produced", "stale"):
        print("[pdstate] %s 只能由专用命令设置（running=start, "
              "produced=submit, stale=invalidate）" % status)
        return 1
    if status not in MARK_TRANSITIONS:
        print("[pdstate] 非法状态 %s（mark 允许: %s）"
              % (status, "/".join(sorted(MARK_TRANSITIONS))))
        return 2
    cur = run["tasks"][tid]["status"]
    if cur not in MARK_TRANSITIONS[status]:
        print("[pdstate] [冲突] 不允许 %s → %s（允许的起始状态: %s）"
              % (cur, status,
                 "/".join(sorted(MARK_TRANSITIONS[status]))))
        return 1
    run["tasks"][tid]["status"] = status
    save_run(path, run)
    print("[pdstate] %s → %s" % (tid, status))
    return 0


def check_candidate(text):
    """候选切片底线结构检查；返回问题列表（空 = 通过）。"""
    problems = []
    if not text.strip():
        return ["候选文件为空"]
    for tok in CANDIDATE_FORBIDDEN:
        if tok in text:
            problems.append("候选切片不得包含 %s（切片不是完整文档）" % tok)
    return problems


def cmd_submit(pdir, run, path, args):
    tid = norm_task(args.task)
    if tid not in run["tasks"]:
        print("[pdstate] 未知任务 %s" % tid)
        return 2
    task = run["tasks"][tid]

    # ---- 1. run/task/attempt 与当前派发一致 ----
    aid = task.get("current_attempt")
    if not aid:
        print("[pdstate] [冲突] %s 没有当前 attempt（先用 start 派发；"
              "旧版候选目录不升级为当前 attempt）" % tid)
        return 1
    adir = attempt_dir(pdir, tid, aid)
    tj_path = os.path.join(adir, "task.json")
    if not os.path.exists(tj_path):
        print("[pdstate] [冲突] 缺少冻结的 %s（attempt 目录不完整）" % tj_path)
        return 1
    try:
        with open(tj_path, encoding="utf-8") as f:
            frozen = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        print("[pdstate] [冲突] %s 损坏（%s）：attempt 目录不完整或被人工"
              "改动，请先恢复/重建 attempt 再提交" % (tj_path, e))
        return 1
    for key, expect in (("run_id", run["run_id"]), ("task_id", tid),
                        ("attempt_id", aid)):
        if frozen.get(key) != expect:
            print("[pdstate] [冲突] task.json 的 %s=%s 与当前派发 %s 不一致"
                  % (key, frozen.get(key), expect))
            return 1

    # ---- 2. 任务必须处于 running（stale 不能直接 submit） ----
    if task["status"] != "running":
        print("[pdstate] [冲突] %s 当前状态为 %s，不能 submit"
              "（stale 须先 mark ready 再 start 新 attempt）"
              % (tid, task["status"]))
        return 1

    # ---- 3. 冻结输入与当前任务输入仍一致 ----
    cur_digest = current_input_digest(pdir, tid, task)
    if cur_digest != frozen["input_digest"] or \
            cur_digest != task["input_digest"]:
        task["status"] = "stale"  # 当前输入改变 → stale（不动冻结摘要）
        save_run(path, run)
        print("[pdstate] [冲突] %s 的输入摘要已变化，候选结果作废（stale）；"
              "请按新输入重新派发（mark ready → start 重冻结基线），"
              "不得以迟到结果覆盖当前版本。" % tid)
        return 1

    # ---- 4. result 复述四身份字段，输出路径与哈希正确 ----
    rj_path = os.path.join(adir, "result.json")
    if not os.path.exists(rj_path):
        print("[pdstate] 缺少 %s（写作者须提交 result.json）" % rj_path)
        return 2
    try:
        with open(rj_path, encoding="utf-8") as f:
            result = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        print("[pdstate] result.json 损坏（%s）：写作者须提交合法的"
              " result.json" % e)
        return 2
    for key in ("run_id", "task_id", "attempt_id", "input_digest"):
        if result.get(key) != frozen.get(key):
            print("[pdstate] [冲突] result.json 复述的 %s=%s 与冻结值 %s 不一致"
                  % (key, result.get(key), frozen.get(key)))
            return 1
    out = result.get("output")
    if out != frozen["allowed_output"]:
        print("[pdstate] [冲突] result.json 输出路径 %s 与允许输出 %s 不一致"
              % (out, frozen["allowed_output"]))
        return 1
    cand = os.path.join(adir, out)
    if not os.path.exists(cand):
        print("[pdstate] 候选不存在: %s" % cand)
        return 2
    with open(cand, "rb") as f:
        data = f.read()
    actual = hashlib.sha256(data).hexdigest()
    if result.get("output_sha256") != actual:
        print("[pdstate] [冲突] 候选文件哈希 %s 与 result.json 声明的 %s 不一致"
              % (actual[:16], str(result.get("output_sha256"))[:16]))
        return 1

    # ---- 5. 候选非空且结构检查通过 ----
    problems = check_candidate(data.decode("utf-8", errors="replace"))
    if problems:
        for p in problems:
            print("[pdstate] [冲突] %s" % p)
        return 1

    # ---- 全部通过：原子提升为正式切片 ----
    target = os.path.join(pdir, output_name(tid))
    tmp = target + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, target)
    for a in task["attempts"]:
        if a["attempt_id"] == aid:
            a["status"] = "produced"
            a["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            a["output_digest"] = actual
    task["status"] = "produced"
    save_run(path, run)
    print("[pdstate] %s 已提升为正式切片（attempt-%04d），状态 produced；"
          "内容与技术检查后请 mark checked/accepted。" % (tid, aid))
    return 0


def cmd_invalidate(pdir, run, path):
    """重算输入摘要；受影响任务标 stale。不覆写旧 attempt 的冻结摘要；
    无输入变化时幂等（重复调用不改变状态）。"""
    n_stale = 0
    for tid, task in run["tasks"].items():
        cur = current_input_digest(pdir, tid, task)
        if cur != task["input_digest"]:
            if task["status"] in STALABLE:
                task["status"] = "stale"
                n_stale += 1
            task["input_digest"] = cur
    save_run(path, run)
    print("[pdstate] 摘要已刷新，%d 个任务标记为 stale（需重跑）" % n_stale)
    return 0


def cmd_record(pdir, run, path, args):
    tid = norm_task(args.task)
    if tid not in run["tasks"]:
        print("[pdstate] 未知任务 %s" % tid)
        return 2
    u = run["tasks"][tid].setdefault("usage", {})
    for k, v in (("tokens_in", args.tokens_in), ("tokens_out", args.tokens_out),
                 ("retries", args.retries), ("model", args.model)):
        if v is not None:
            u[k] = v  # 只记录宿主提供的实际值；缺失即缺省，不估算
    save_run(path, run)
    print("[pdstate] %s 成本记录: %s" % (tid, u))
    return 0


# ---------------------------------------------------------------------------
# WP-14：契约优先级可观测（纯只读：不写任何文件、不要求 stage==HALTED）
# ---------------------------------------------------------------------------

_SKIP = object()  # 单行解码跳过哨兵（empty/未知类型/坏 blob；pickle 一律拒绝）
_MSG_UNPACK = None  # 延迟选择的 msgpack 解码器（msgpack → ormsgpack 兜底）


def _decode_write_value(vtype, blob):
    """按 SqliteSaver 的 value_type 语义解码一行 writes 值。

    覆盖 langgraph JsonPlusSerializer 的闭集：msgpack / json / null / bytes /
    bytearray；``empty`` 与未知类型返回 ``_SKIP``，单行坏值绝不毁掉整份
    只读报告——这与 checkpoint 后端的 _JsonOnlySerde 同样拒绝 pickle。
    """
    global _MSG_UNPACK
    if vtype == "null":
        return None
    if vtype == "msgpack":
        if _MSG_UNPACK is None:
            try:
                import msgpack
                _MSG_UNPACK = lambda b: msgpack.unpackb(  # noqa: E731
                    b, raw=False, strict_map_key=False)
            except ImportError:
                import ormsgpack
                _MSG_UNPACK = ormsgpack.unpackb
        try:
            return _MSG_UNPACK(blob)
        except Exception:
            return _SKIP
    if vtype == "json":
        try:
            return json.loads(blob.decode("utf-8", errors="replace"))
        except Exception:
            return _SKIP
    if vtype in ("bytes", "bytearray"):
        return bytes(blob)
    return _SKIP  # empty / 未知类型（含 pickle：安全姿态与后端一致）


def _merge_channel_writes(db_path, thread_id):
    """按写入顺序 later-wins 合并 thread 的通道差分（WP-12 踩坑：检查点是
    逐检查点差分，最新快照可能只有部分通道，必须全量重放）。

    最小实现：``SELECT channel, value_type, value FROM writes WHERE thread_id=?``
    按 rowid 升序（即写入顺序）逐行解码覆盖；忽略 ``branch:to:*``（子图分支
    通道不参与主线状态）。只读打开分三层（越上越零副作用）：

    1. ``immutable=1``（且无 -wal 伴生文件）：真零触碰——不建 -wal/-shm、
       不动锁与 mtime；无 -wal 即主库文件已含全部提交数据，读它就是全量。
    2. ``mode=ro``：-wal 在场（活跃 run）时的正确读法（immutable 会漏掉
       wal 帧）；对 WAL 库加读锁可能触碰既有 -shm 的 mtime——这是任何
       sqlite WAL 读者（含 langgraph 自身）的固有行为，非本命令的写入。
    3. 普通连接：极端兜底（WAL 待恢复等）。

    返回 (合并 state dict, 行数, 跳过行数)。
    """
    uri_path = db_path.replace("\\", "/").replace("?", "%3f").replace("#", "%23")
    conn = None
    if not os.path.exists(db_path + "-wal"):
        try:
            conn = sqlite3.connect("file:%s?immutable=1" % uri_path, uri=True)
            conn.execute("SELECT count(*) FROM writes").fetchone()
        except sqlite3.Error:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            conn = None
    if conn is None:
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % uri_path, uri=True)
            conn.execute("SELECT count(*) FROM writes").fetchone()
        except sqlite3.Error:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            conn = sqlite3.connect(db_path)  # 最后兜底（WAL 待恢复等）
    try:
        rows = conn.execute(
            "SELECT channel, value_type, value FROM writes"
            " WHERE thread_id=? AND channel NOT LIKE 'branch:to:%'"
            " ORDER BY rowid", (thread_id,)).fetchall()
    finally:
        conn.close()
    state, n_rows, n_skip = {}, 0, 0
    for ch, vtype, blob in rows:
        n_rows += 1
        value = _decode_write_value(vtype, blob)
        if value is _SKIP:
            n_skip += 1
            continue
        state[ch] = value
    return state, n_rows, n_skip


def _checkpoint_threads(db_path):
    """只读列出检查点库里的 thread 及各自通道写入行数。

    P8 缺陷 B：``status`` 带 ``--thread-id`` 时，「这个 thread 有没有检查点」
    必须是可读答案而不是 traceback。这里只做 ``SELECT thread_id, count(*)``，
    不解码 value（不需要 msgpack），且沿用 _merge_channel_writes 的三层只读
    打开顺序（immutable → mode=ro → 普通连接），零写入。

    返回 (threads: dict[thread_id]=rows, error: str|None)。
    """
    uri_path = db_path.replace("\\", "/").replace("?", "%3f").replace("#", "%23")
    conn = None
    if not os.path.exists(db_path + "-wal"):
        try:
            conn = sqlite3.connect("file:%s?immutable=1" % uri_path, uri=True)
            conn.execute("SELECT count(*) FROM writes").fetchone()
        except sqlite3.Error:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            conn = None
    if conn is None:
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % uri_path, uri=True)
            conn.execute("SELECT count(*) FROM writes").fetchone()
        except sqlite3.Error:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            try:
                conn = sqlite3.connect(db_path)  # 最后兜底（WAL 待恢复等）
                conn.execute("SELECT count(*) FROM writes").fetchone()
            except sqlite3.Error as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                return {}, str(exc)
    try:
        rows = conn.execute(
            "SELECT thread_id, count(*) FROM writes GROUP BY thread_id"
            " ORDER BY thread_id").fetchall()
    except sqlite3.Error as exc:
        return {}, str(exc)
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    return {str(tid): int(n) for tid, n in rows}, None


def _print_checkpoint_thread(pdir, args):
    """``status`` 的检查点摘要：找到 thread 就报行数，找不到就报「现有 thread」，
    定位不到库就报原因——任何情形都只打印人话，绝不抛 traceback。"""
    thread_id = (getattr(args, "thread_id", None) or "qchain_session").strip() \
        or "qchain_session"
    try:
        self_dir, db_path = _locate_checkpoints(pdir, getattr(args, "db", None))
    except _LocateError as exc:
        print("[pdstate] [检查点] 未定位到检查点库（%s）；仅显示 run.json 摘要"
              "（可用 --db 显式指定）" % exc)
        return
    except Exception as exc:  # noqa: BLE001 - 只读查询绝不允许把 traceback 抛给用户
        print("[pdstate] [检查点] 检查点库定位异常（%s: %s）；仅显示 run.json 摘要"
              % (type(exc).__name__, exc))
        return
    threads, err = _checkpoint_threads(db_path)
    if err:
        print("[pdstate] [检查点] 读检查点库失败（%s）；仅显示 run.json 摘要"
              % err)
        return
    rows = threads.get(thread_id, 0)
    if rows:
        print("[pdstate] [检查点] thread=%s：%d 行通道写入（db=%s）"
              % (thread_id, rows, db_path))
        return
    others = "、".join("%s(%d)" % (tid, n)
                      for tid, n in sorted(threads.items())) or "（无）"
    print("[pdstate] [检查点] 未找到 thread=%s 的检查点；现有 thread：%s"
          "（用 --thread-id 指定）" % (thread_id, others))


def cmd_contract(pdir, args):
    """只读打印冻结执行契约、生效返修限额与来源、ops-override 在场性。

    定位复用 recovery._locate，限额解释只读复用 workflow.repair_budget
    （resolve_limits / limits_source / load_ops_override——与
    repair_nodes.plan_repair 同一口径）。不写任何文件、不要求
    stage==HALTED、不读 run.json。
    """
    if recovery is None:
        print("[pdstate] 当前环境缺少 workflow.recovery（langgraph 未安装？）")
        return 2
    try:
        self_dir, db_path = recovery._locate(pdir, getattr(args, "db", None))
    except recovery.RecoveryError as exc:
        print("[pdstate] [contract] %s" % exc)
        return 2
    try:
        from workflow import repair_budget  # noqa: E402
    except Exception as exc:
        print("[pdstate] [contract] 无法导入 workflow.repair_budget: %s" % exc)
        return 2

    thread_id = getattr(args, "thread_id", None) or "qchain_session"
    try:
        state, n_rows, n_skip = _merge_channel_writes(db_path, thread_id)
    except ImportError:
        print("[pdstate] [contract] 缺少 msgpack/ormsgpack，无法解码通道写入")
        return 2
    except sqlite3.Error as exc:
        print("[pdstate] [contract] 读检查点库失败: %s" % exc)
        return 2

    print("[pdstate] contract — 只读契约/限额查询（不写文件、不要求 HALT）")
    print("[pdstate] 工作区: %s" % self_dir)
    print("[pdstate] 检查点库: %s" % db_path)
    if n_rows:
        print("[pdstate] thread=%s：按写入顺序合并 %d 行通道写入"
              "（later-wins；跳过 %d 行）" % (thread_id, n_rows, n_skip))
    else:
        print("[pdstate] [警告] thread=%s 无通道写入（合并状态为空；"
              "thread_id 是否正确？）" % thread_id)

    contract = state.get("intent_contract")
    print("① 冻结 intent_contract（通道合并值）:")
    if isinstance(contract, dict):
        print("    frozen_at: %s" % contract.get("frozen_at"))
        print("    digest:    %s" % contract.get("digest"))
        print("    title:     %s" % contract.get("title"))
        ec = contract.get("execution_config")
        if isinstance(ec, dict):
            print("    execution_config: %s"
                  % json.dumps(ec, ensure_ascii=False, sort_keys=True))
        else:
            print("    execution_config: 无")
    else:
        print("    无（该 thread 未冻结 intent_contract；限额按"
              " state/config/profile 链解释）")

    lim_state = dict(state)
    lim_state.setdefault("self_dir", self_dir)
    repair_cfg = repair_budget.load_repair_overrides(self_dir)
    per_scope, total, profile = repair_budget.resolve_limits(lim_state, repair_cfg)
    print("② 生效返修限额: per_scope=%s, total=%s, profile=%s"
          % (per_scope, "无上限" if total is None else total, profile))
    print("    limits_source=%s"
          % repair_budget.limits_source(lim_state, repair_cfg))
    print("    优先级链: ops_override(self/.pd/repair-ops-override.json) >"
          " 冻结 execution_config > state 显式覆盖 > config.yaml >"
          " profile 默认（legacy 3/无上限；faithful_fast 2/6）")

    ops_path = os.path.join(self_dir, ".pd", "repair-ops-override.json")
    if os.path.isfile(ops_path):
        ops = repair_budget.load_ops_override(self_dir)
        per_disp = ops.get("repair_per_scope_limit", "未设置")
        if "repair_total_limit" in ops:
            raw_total = ops["repair_total_limit"]
            tot_disp = "null（解除全局上限）" if raw_total is None else raw_total
        else:
            tot_disp = "未设置"
        print("③ ops-override 文件: 在场")
        print("    repair_per_scope_limit=%s, repair_total_limit=%s"
              % (per_disp, tot_disp))
        if not ops:
            print("    （文件存在但 JSON 损坏/值非法：按未设置处理）")
    else:
        print("③ ops-override 文件: 不在场（%s）" % ops_path)
        print("    预算提升正道（均需真人签名批准，严禁 Agent 自我豁免）："
              "pdstate.py recover --action relax_budget，"
              "或人工落盘 repair-ops-override.json")
    return 0


# ---------------------------------------------------------------------------
# WP-12：explain — HALT/运行现场可观测（纯只读；--json 才落观测快照）
# ---------------------------------------------------------------------------

#: explain 关注的门禁通道（按 workflow/state.py 声明序：t3 优先，其余在场即报；
#: 不在表内的 *_gate 通道也按字典序补报，不猜不漏）
_EXPLAIN_GATES = (
    "pedagogy_gate", "check_numbering_gate", "dialogue_gate", "scope_gate",
    "fidelity_gate", "provenance_gate", "budget_gate", "build_gate",
    "render_gate", "compare_gate",
    "mapping_gate", "t2_gate", "shuffle_gate", "semantic_gate",
    "acceptance_gate", "deliver_gate",
)
#: 验收占位废件连败熔断阈值（workflow.nodes.delivery_nodes.JUNK_RETRY_CAP
#: 同值的本地镜像；不 import workflow，缺 langgraph 的环境也能解释现场）
_JUNK_RETRY_CAP = 3


class _LocateError(RuntimeError):
    """检查点库定位失败（文案沿用 recovery.RecoveryError 同款）。"""


def _locate_checkpoints(pdir, db_path=None):
    """定位 (self_dir, db_path)：优先复用 recovery._locate（含候选顺序）。

    explain 必须在「只装了脚本、没装 langgraph/workflow」的环境也能跑：
    recovery 缺席时本地重走同一套 self 判定（.pd 在场者胜出，缺省取最后
    一个候选）与同一候选顺序（self_dir → 项目根 → cwd 的
    .langgraph/courseware_checkpoints.sqlite），文案同款，行为不二值。
    """
    if recovery is not None:
        try:
            return recovery._locate(pdir, db_path)
        except recovery.RecoveryError as exc:
            raise _LocateError(str(exc))
    base = os.path.abspath(pdir)
    candidates = [base]
    if os.path.isdir(os.path.join(base, "self")):
        candidates.append(os.path.join(base, "self"))
    self_dir = next((d for d in candidates
                     if os.path.isdir(os.path.join(d, ".pd"))),
                    candidates[-1])
    if db_path:
        resolved = os.path.abspath(db_path)
        if not os.path.isfile(resolved):
            raise _LocateError("检查点数据库不存在: %s" % resolved)
        return self_dir, resolved
    looked = []
    for cand in (os.path.join(self_dir, ".langgraph",
                              "courseware_checkpoints.sqlite"),
                 os.path.join(os.path.dirname(self_dir), ".langgraph",
                              "courseware_checkpoints.sqlite"),
                 os.path.join(os.getcwd(), ".langgraph",
                              "courseware_checkpoints.sqlite")):
        if cand not in looked:
            looked.append(cand)
        if os.path.isfile(cand):
            return self_dir, cand
    raise _LocateError("检查点数据库不存在；已查找：%s" % "、".join(looked))


def _pending_dispatch_id(pending):
    """挂起派发单 id 归一——workflow.recovery._pending_dispatch_id 同款。

    dict 形态取 dispatch_id/id/path（首个非空），旧 str 路径形态取
    basename。本地实现而非 import：该函数在 workflow.recovery 里，而
    explain 不应因 langgraph 缺席而失效（规格允许本地等价实现）。
    """
    if isinstance(pending, dict):
        return str(pending.get("dispatch_id") or pending.get("id")
                   or pending.get("path") or "")
    return os.path.basename(str(pending or ""))


def _gate_view(report):
    """GateReport 通道值 → 摘要（status/passed/首条 issue）；非 dict 降级提示。"""
    if not isinstance(report, dict):
        return {"gate_name": None, "status": None, "passed": None,
                "exit_code": None, "report_path": None, "first_issue": None,
                "note": "非 GateReport dict 形态（%s），不入摘要"
                        % type(report).__name__}
    first = None
    issues = report.get("issues")
    if isinstance(issues, list) and issues:
        cand = issues[0]
        first = cand if isinstance(cand, dict) else {"message": str(cand)}
    return {"gate_name": report.get("gate_name"),
            "status": report.get("status"),
            "passed": report.get("passed"),
            "exit_code": report.get("exit_code"),
            "report_path": report.get("report_path"),
            "first_issue": first}


def _load_json_file(path):
    """读 JSON 台账 → (data|None, 错误文案|None)；坏文件绝不炸整份报告。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh), None
    except (OSError, ValueError) as exc:
        return None, str(exc)


def _json_safe(obj):
    """递归转 JSON 可序列化形态（bytes→hex 标注、非 str 键名转 str）。

    观测快照绝不因通道里混进 bytes/怪键而落不了盘。
    """
    if isinstance(obj, dict):
        return {(k if isinstance(k, str) else str(k)): _json_safe(v)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, (bytes, bytearray)):
        return {"__bytes_hex__": bytes(obj).hex()[:80]}
    return obj


def _explain_collect(self_dir, db_path, thread_id, state, n_rows, n_skip):
    """合并态 + .pd 台账 → 观测摘要 dict（文本与 --json 同一份数据源）。"""
    pd_dir = os.path.join(self_dir, ".pd")

    repair_halt = state.get("repair_halt")
    pending = state.get("pending_dispatch")
    if isinstance(pending, dict):
        pending_info = {"form": "dict", "id": _pending_dispatch_id(pending),
                        "value": pending}
    elif pending is None:
        pending_info = {"form": "none", "id": "", "value": None}
    else:
        pending_info = {"form": "str", "id": _pending_dispatch_id(pending),
                        "value": str(pending)}

    gates = {}
    ordered = _EXPLAIN_GATES + tuple(sorted(
        ch for ch in state
        if ch.endswith("_gate") and ch not in _EXPLAIN_GATES))
    for ch in ordered:
        if ch in state:
            gates[ch] = _gate_view(state.get(ch))

    ops_path = os.path.join(pd_dir, "repair-ops-override.json")
    if os.path.isfile(ops_path):
        ops, ops_err = _load_json_file(ops_path)
        ops_info = {
            "present": True, "path": ops_path,
            "values": ops if isinstance(ops, dict) else None,
            "parse_error": ops_err or (
                None if isinstance(ops, dict)
                else "JSON 顶层非 dict（%s）" % type(ops).__name__)}
    else:
        ops_info = {"present": False, "path": ops_path,
                    "values": None, "parse_error": None}

    rec_info = None
    rec_dir = os.path.join(pd_dir, "recoveries")
    if os.path.isdir(rec_dir):
        names = sorted(n for n in os.listdir(rec_dir) if n.endswith(".json"))
        if names:
            # 台账按时间戳前缀命名：字典序最大即最新
            rec, rec_err = _load_json_file(os.path.join(rec_dir, names[-1]))
            rec_info = {
                "file": names[-1], "record": rec,
                "parse_error": rec_err or (
                    None if isinstance(rec, dict)
                    else "JSON 顶层非 dict（%s）" % type(rec).__name__)}

    junk_info = None
    junk_path = os.path.join(pd_dir, "acceptance-junk-retries.json")
    if os.path.isfile(junk_path):
        junk, junk_err = _load_json_file(junk_path)
        junk_info = {
            "streaks": junk if isinstance(junk, dict) else None,
            "parse_error": junk_err or (
                None if isinstance(junk, dict)
                else "JSON 顶层非 dict（%s）" % type(junk).__name__)}

    return {
        "schema_version": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "self_dir": self_dir,
        "db_path": db_path,
        "thread_id": thread_id,
        "merge": {"rows": n_rows, "skipped": n_skip},
        "stage": state.get("stage"),
        "routing_action": state.get("routing_action"),
        "error_message": state.get("error_message"),
        "repair_halt": repair_halt,
        "pending_dispatch": pending_info,
        "acceptance_rounds": state.get("acceptance_rounds"),
        "gates": gates,
        "ops_override": ops_info,
        "latest_recovery": rec_info,
        "acceptance_junk_streaks": junk_info,
    }


def _explain_render(info):
    """info → 人读文本（与 --json 快照同一份字段；①—⑦ 分节同 contract 风格）。"""
    print("[pdstate] explain — 只读现场观测（不写状态、不要求 HALT）")
    print("[pdstate] 工作区: %s" % info["self_dir"])
    print("[pdstate] 检查点库: %s" % info["db_path"])
    merge = info["merge"]
    if merge["rows"]:
        print("[pdstate] thread=%s：按写入顺序合并 %d 行通道写入"
              "（later-wins；跳过 %d 行）"
              % (info["thread_id"], merge["rows"], merge["skipped"]))
    else:
        print("[pdstate] [警告] thread=%s 无通道写入（合并状态为空；"
              "thread_id 是否正确？）" % info["thread_id"])
    print("[pdstate] stage=%s  routing_action=%s"
          % (info["stage"], info["routing_action"]))
    if info["error_message"]:
        print("[pdstate] error_message: %s" % info["error_message"])

    halt = info["repair_halt"]
    print("① 熔断现场 repair_halt:")
    if isinstance(halt, dict):
        print("    halt_reason=%s（scope=%s, cause=%s）"
              % (halt.get("halt_reason"), halt.get("scope"),
                 halt.get("cause")))
        per_limit = halt.get("per_scope_limit")
        total_limit = halt.get("total_limit")
        print("    预算: scope %s/%s, 全局 %s/%s（limits_source=%s, "
              "profile=%s）"
              % (halt.get("scope_attempts"),
                 "无上限" if per_limit is None else per_limit,
                 halt.get("total_attempts"),
                 "无上限" if total_limit is None else total_limit,
                 halt.get("limits_source"), halt.get("profile")))
        if halt.get("unresolved_reason"):
            print("    unresolved_reason: %s" % halt.get("unresolved_reason"))
        if halt.get("fingerprint"):
            print("    fingerprint: %s" % halt.get("fingerprint"))
    elif halt is None:
        print("    无（未熔断或该 thread 未写 repair_halt 通道）")
    else:
        print("    在场但非 dict 形态（%s），不入摘要" % type(halt).__name__)

    pend = info["pending_dispatch"]
    print("② 挂起派发单:")
    if pend["form"] == "dict":
        val = pend["value"]
        extras = ["%s=%s" % (k, val.get(k))
                  for k in ("stage", "role", "batch_id")
                  if val.get(k) is not None]
        ref = val.get("request_ref") or val.get("path") or ""
        if ref:
            extras.append("request_ref=%s" % ref)
        print("    %s（dict 形态%s）"
              % (pend["id"] or "（无 id 字段）",
                 "，" + "，".join(extras) if extras else ""))
    elif pend["form"] == "str":
        print("    %s（旧 str 路径形态）" % pend["id"])
    else:
        print("    无（该 thread 无挂起派发单）")

    print("③ acceptance_rounds: %s" % info["acceptance_rounds"])

    gates = info["gates"]
    print("④ 门禁报告（t3 优先，只报在场通道）:")
    if not gates:
        print("    无任何 *_gate 通道写入")
    for ch, view in gates.items():
        if view.get("note"):
            print("    %s: %s" % (ch, view["note"]))
            continue
        first = view.get("first_issue")
        if first:
            print("    %s: %s（首条: %s %s）"
                  % (ch, view.get("status"), first.get("severity") or "",
                     first.get("message") or ""))
        else:
            print("    %s: %s" % (ch, view.get("status")))

    ops = info["ops_override"]
    print("⑤ ops-override 文件:")
    if not ops["present"]:
        print("    不在场（%s）" % ops["path"])
    else:
        vals = ops.get("values")
        if vals is None:
            print("    在场但 JSON 损坏/值非法（%s）：按未设置处理"
                  % (ops.get("parse_error") or "值非法"))
        else:
            when = vals.get("applied_at")
            print("    在场 → per_scope=%s, total=%s（批准人 %s%s）"
                  % (vals.get("repair_per_scope_limit", "未设置"),
                     vals.get("repair_total_limit", "未设置"),
                     vals.get("approved_by", "未署名"),
                     " @ " + when if when else ""))

    rec = info["latest_recovery"]
    print("⑥ 最近恢复台账:")
    if rec is None:
        print("    无（.pd/recoveries 不存在或为空）")
    elif rec.get("parse_error"):
        print("    %s（JSON 损坏：%s）" % (rec["file"], rec["parse_error"]))
    else:
        r = rec.get("record") or {}
        print("    %s（action=%s, 批准人=%s, before_stage=%s, "
              "as_node=%s%s）"
              % (rec["file"], r.get("action"), r.get("approved_by"),
                 r.get("before_stage"), r.get("as_node"),
                 "，已应用" if r.get("applied") else "，未应用"))
        if r.get("next"):
            print("    next: %s" % r.get("next"))

    junk = info["acceptance_junk_streaks"]
    print("⑦ 验收占位废件连败（熔断阈值 %d）:" % _JUNK_RETRY_CAP)
    if junk is None:
        print("    不在场（无 acceptance-junk-retries.json 台账）")
    elif junk.get("parse_error"):
        print("    在场但不可解析：%s" % junk["parse_error"])
    else:
        streaks = junk.get("streaks") or {}
        if not streaks:
            print("    在场（空台账：无占位废件连败记录）")
        for scope in sorted(streaks):
            print("    %s: 连败 %s/%d"
                  % (scope, streaks[scope], _JUNK_RETRY_CAP))


def cmd_explain(pdir, args):
    """只读解释运行现场：停在哪个 stage、为何 HALT、预算与门禁长什么样。

    生产事故背景：LangGraph 检查点是 channel-delta 存储，latest 快照常
    见 stage=null 假象（branch:to:* 是不可解码 msgpack、通道值是标量、
    later-wins 按 rowid）——每次 HALT 都要精读 8 个模块 + 手写解码脚本
    才知道「停在哪、为什么、怎么办」。explain 把 dump_halt.py 泛化为
    一条命令。合并口径同 contract：按写入顺序 later-wins 重放通道差分、
    忽略 branch:to:*（复用 _merge_channel_writes/_decode_write_value）。
    纯只读：不写任何文件、不读 run.json、不持 _RunLock、不要求
    stage==HALT；仅 --json 时把同一份摘要落到 .pd/state-explain.json
    （观测快照，非状态写入）。定位失败/解码器缺失 → 明确报错 + 退出码 2。
    """
    try:
        self_dir, db_path = _locate_checkpoints(
            pdir, getattr(args, "db", None))
    except _LocateError as exc:
        print("[pdstate] [explain] %s" % exc)
        return 2
    thread_id = getattr(args, "thread_id", None) or "qchain_session"
    try:
        state, n_rows, n_skip = _merge_channel_writes(db_path, thread_id)
    except ImportError:
        print("[pdstate] [explain] 缺少 msgpack/ormsgpack，无法解码通道写入")
        return 2
    except sqlite3.Error as exc:
        print("[pdstate] [explain] 读检查点库失败: %s" % exc)
        return 2

    info = _explain_collect(self_dir, db_path, thread_id,
                            state, n_rows, n_skip)
    if getattr(args, "json", False):
        out_path = os.path.join(self_dir, ".pd", "state-explain.json")
        try:
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            tmp_name = out_path + ".tmp"
            with open(tmp_name, "w", encoding="utf-8") as fh:
                json.dump(_json_safe(info), fh, ensure_ascii=False,
                          indent=2, sort_keys=True)
            os.replace(tmp_name, out_path)  # 原子替换，不留半截快照
        except OSError as exc:
            print("[pdstate] [explain] 观测快照落盘失败（%s）: %s"
                  % (out_path, exc))
            return 2
        print("[pdstate] explain --json：观测快照已落盘")
        print("[pdstate] 快照: %s" % out_path)
        return 0
    _explain_render(info)
    return 0


def main():
    ap = argparse.ArgumentParser(description="运行契约与候选提交")
    ap.add_argument("project", help="项目目录（self/）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    # P8 缺陷 B：status 必须能吃下与 contract/explain 同款的 --thread-id/--db
    # （旧实现没声明这两个参数，带上就 argparse 直接 "unrecognized arguments"
    # 崩掉；而文档与 recover/contract/explain 都以 qchain_session 为缺省）
    p = sub.add_parser("status")
    p.add_argument("--thread-id", default="qchain_session",
                   help="检查点 thread（与 recover/contract/explain 同缺省）")
    p.add_argument("--db", default=None,
                   help="显式指定检查点库路径（缺省按 self/项目根自动定位）")
    p = sub.add_parser("start")
    p.add_argument("task")
    p.add_argument("--input", action="append", default=[],
                   help="本次派发的实际输入文件/目录（可多个），快照入 attempt")
    p.add_argument("--prompt-file", help="实际发送的提示词文件")
    p = sub.add_parser("mark")
    p.add_argument("task")
    p.add_argument("status")
    p = sub.add_parser("submit")
    p.add_argument("task")
    sub.add_parser("invalidate")
    p = sub.add_parser("record")
    p.add_argument("task")
    p.add_argument("--tokens-in", type=int)
    p.add_argument("--tokens-out", type=int)
    p.add_argument("--retries", type=int)
    p.add_argument("--model")
    # RC-3：HALT 的官方恢复入口（真人批准 + 备份 + 台账），替代手写 sqlite 手术
    p = sub.add_parser("recover")
    p.add_argument("--action", required=True,
                   choices=list(recovery.HALT_ACTIONS) if recovery
                   else ["abandon_dispatch", "reroute_to", "relax_budget",
                         "retry_gate"])
    p.add_argument("--approved-by", required=True,
                   help="真人署名（Agent 不得自我豁免）")
    p.add_argument("--target", help="reroute_to 的目标节点")
    p.add_argument("--dispatch-id", help="abandon_dispatch 要撤销的派发单")
    p.add_argument("--per-scope", type=int, default=0)
    p.add_argument("--total", type=int, default=0)
    p.add_argument("--reason", default="")
    p.add_argument("--thread-id", default="qchain_session")
    p.add_argument("--db", default=None)
    p.add_argument("--dry-run", action="store_true")
    # WP-14：契约优先级可观测——只读查询冻结契约与生效限额
    p = sub.add_parser("contract")
    p.add_argument("--show", action="store_true", default=True,
                   help="打印契约与限额（缺省默认开；本子命令只有展示模式）")
    p.add_argument("--thread-id", default="qchain_session",
                   help="检查点 thread（与 recover 同缺省）")
    p.add_argument("--db", default=None,
                   help="显式指定检查点库路径（缺省按 self/项目根自动定位）")
    # WP-12：HALT/现场可观测——只读解释，默认零写入
    p = sub.add_parser("explain")
    p.add_argument("--thread-id", default="qchain_session",
                   help="检查点 thread（与 recover/contract 同缺省）")
    p.add_argument("--db", default=None,
                   help="显式指定检查点库路径（缺省按 self/项目根自动定位）")
    p.add_argument("--json", action="store_true",
                   help="把同一份摘要落到 .pd/state-explain.json"
                        "（默认只打印纯文本，零写入）")
    args = ap.parse_args()
    pdir = os.path.abspath(args.project)
    if not os.path.isdir(pdir):
        print("[pdstate] 项目目录不存在: %s" % pdir)
        return 2

    if args.cmd == "recover":
        # 恢复不读 run.json（它改的是检查点状态），故在此之前分流
        if recovery is None:
            print("[pdstate] 当前环境缺少 workflow.recovery（langgraph 未安装？）")
            return 2
        try:
            led = recovery.recover(
                pdir, action=args.action, approved_by=args.approved_by,
                thread_id=args.thread_id, db_path=args.db,
                target=args.target, dispatch_id=args.dispatch_id,
                budgets={"per_scope": args.per_scope, "total": args.total},
                reason=args.reason, dry_run=args.dry_run)
        except recovery.RecoveryError as exc:
            print("[pdstate] [恢复被拒] %s" % exc)
            return 1
        if led.get("dry_run"):
            print("[pdstate] （dry-run）动作 %s → as_node=%s，未改任何状态"
                  % (led["action"], led["as_node"]))
            print("[pdstate] 补丁: %s"
                  % json.dumps(led["patch"], ensure_ascii=False, sort_keys=True))
            return 0
        print("[pdstate] 已恢复：%s（批准人 %s）→ checkpoint %s，next=%s"
              % (led["action"], led["approved_by"],
                 str(led.get("after_checkpoint_id"))[:8], led.get("next")))
        print("[pdstate] 备份: %s" % led.get("backup"))
        print("[pdstate] 台账: %s" % led.get("ledger"))
        return 0

    if args.cmd == "contract":
        # 只读查询：看的是检查点状态，不读 run.json、不持 _RunLock、不写任何文件
        return cmd_contract(pdir, args)

    if args.cmd == "explain":
        # 只读观测：看的是检查点状态与 .pd 台账，不读 run.json、不持 _RunLock；
        # 默认零写入（--json 只落观测快照本身，不是状态写入）
        return cmd_explain(pdir, args)

    if args.cmd == "init":
        with _RunLock(pdir):
            return cmd_init(pdir, args)
    # D2：状态命令的 读(load_run)→改→写(save_run) 全程持锁
    with _RunLock(pdir):
        try:
            run, path = load_run(pdir)
        except RunJsonError as e:
            print("[pdstate] %s" % e)
            return 2
        if run is None:
            print("[pdstate] 缺少 .pd/run.json，请先运行 init。")
            return 2
        if run.get("schema_version") == 1:
            run = migrate_run(run)
            save_run(path, run)
            print("[pdstate] 旧 run（schema 1）已迁移为 schema 2：任务键规范化"
                  "为无扩展名 ID，旧在途任务降级 ready；旧候选不可直接提交。")
        elif run.get("schema_version") != SCHEMA_VERSION:
            print("[pdstate] schema_version 不兼容（%s != %d）"
                  % (run.get("schema_version"), SCHEMA_VERSION))
            return 2
        if args.cmd == "status":
            return cmd_status(pdir, run, args)
        if args.cmd == "start":
            return cmd_start(pdir, run, path, args)
        if args.cmd == "mark":
            return cmd_mark(pdir, run, path, args)
        if args.cmd == "submit":
            return cmd_submit(pdir, run, path, args)
        if args.cmd == "invalidate":
            return cmd_invalidate(pdir, run, path)
        if args.cmd == "record":
            return cmd_record(pdir, run, path, args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
