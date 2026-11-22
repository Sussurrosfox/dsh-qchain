# 更新日志

## 3.4.1（2026-11-22）——映射行单一真源 / 证据容差 / 四组冷视角审计修复批

本批来自 1.4.1 实战（§1.4.1 置换与逆序数）后的三条远期建议 + 对仓库里
全部未提交改动的四组独立只读审计（核心引擎与 CLI / 证据链与返修 /
渲染与对话与门禁 / 测试可信度）。审计发现的**高危**问题全部修复并补回归。

### 远期建议落地（三条）

- **映射行单一真源**：新增 `workflow/source_map.py`（`ROW_RE`/`DECOR_RE`/
  `CANDIDATE_RE`/`ACTIONS`/`STATUSES`/`scan_source_map`）。口径统一为
  **检测宽松、解析严格**：判「这行是不是映射行」先剥列表符号/序号/粗体/
  BOM 再大小写归一（`src-001`、`SRC_007`、`**SRC-009**`、`（1）SRC-008`
  都算映射行，坏分隔照旧报格式错并带行号）；F2（`mapping_nodes`）、F3
  （`check_fidelity`）、`fast_mapping_nodes._parse_source_rows` 三处解析器
  全部改为调用它，杜绝「一处放过、一处失明」。历史事故写进模块 docstring：
  1.4.1 说明行（`行格式：source_id -> …`）被当映射行 → REPLAN 至 HALT。
- **分层地图预算倒挂告警**：`dispatch_runtime.mjs` 新增
  `warnIfBudgetInverted`（`maxMapChars <= layeredMapChars` 时告警一次）。
  此前 env 把 `maxMapChars` 调到 12000 以下时，分层超限回退到硬顶的空间
  为零、回退恒不生效，且无声无息。
- **回退仍按 scope 过滤**：`selectMapRows(..., {alwaysFilter})`。此前
  「放宽上限后整表返回」的早退分支会让 sec3 的「不得先行写入」治理行泄漏
  进 sec1+sec2 批的写作者提示词（击穿反越界前提），且 `budget` 字段按档位
  而非实际生效上限推导；现降级路径记 `budget: layered-fallback-maxMapChars`
  并写 `map_budget_fallback` 调试记录，`.pd` 可查。

### 证据链容差（`workflow/digest_tolerance.py`）

- 新增统一容差模块：`digest_match()` 在字面 sha256 之外接受三类合法血缘
  ——**shuffle 血缘**（`.pd/shuffle-map.json` 的 before→after，BFS 限深，
  与 `check_semantic` 同义）、**验收盖章剥离**（七个 stamped 键）、
  **generated-by 标记**（classroom-plan）。此前 `evidence_matches` 只做
  字面比较：门禁判 PASS 而 `run_dispatch` 判 `attested_mismatch` HALT，
  两条口径互相打脸。

### 返修与派发

- **void_repair 清 NO_PROGRESS 指纹**：作废单此前只退计数不清指纹，同
  scope+同 digest 再 plan 立即 HALT `no_progress`「已修 0 次」（recover
  retry_gate 死锁）。现按 `fingerprint`/`input_digest` 精确比对后解绑，
  返回 `fingerprint_cleared`。
- **已完成派发单不再重放**：新增 `split_pending_requests`，三处 dispatch
  循环（T2 切片 / T2 语义审读 / T4 合并审读）提交前跳过证据在案的完成单。
  重放已完成单在产物被返修改写过时会直接 `attested_mismatch` HALT，产物
  未变时也白烧一次子 Agent。
- **返修单 report_issues 补齐**：`_REASON_GATE_MAP` 新增「语义审读未通过」
  「对话层预检未通过」两类 reason（WP-6 之后新产），此前这两类返修单
  的 `report_issues` 恒空、返修专员拿不到定位信息。

### 对话 hook 登记与人工复核断点

- **台账 `written[]` 补 `after_sha256`**：与 `check_agent_audit` 的契约
  对齐（此前 coverage-map.md 一被改写就判 `EVIDENCE_STALE`，`error` 级，
  `allow_unattested`/`superseded` 都救不了）；顺带补 `_prev_endorsement`
  （幂等重跑沿用上一版「仍与盘面一致」背书）与 CRLF 行尾、records 为空
  不得伪造骨架。
- **人工复核断点收紧**：清单里的 PNG 必须在盘（否则「真人看过这页」无从
  核对）；`output_format` 改用与全仓一致的三级表达式（此前只读
  `state["output_format"]`，漏掉 `user_spec` 里写死 html 的交付）。

### 其他

- `state.py` 声明 `halt_payload`：hook_register/build/repair 三处都写它，
  未声明即被 LangGraph 静默丢弃（自纠判定与 `pdstate explain` 永远读到 None）。
- `patch_artifact.py`：dry-run 与全 no-op 不再盖 `applied_at`（未落地却有
  时间戳可被当成写盘背书）；`--json` 台账改 tmp+`os.replace` 原子写。
- `index.js`：`resolveSelfWorkspaceDir` 不再把「cwd 派生候选」unshift 到最前
  （会把显式 `self_dir` 压后：宿主 cwd 落在别的 qchain 工作区里就解析到那个
  旧工程、证据台账跟着写错地方，与 A15 同型事故）；`describeSelfDirSearch`
  把派生候选也列出来。
- 口径变更：批次索引的 `plan_digest` 失配不再判 `STALE_OR_AMBIGUOUS_BATCH`
  （`plan_rel` 指向共享可变的 `.pd/dispatch-plan.json`，旧索引必然失配 →
  产物齐全的旧批次永远派不出去），改为「按索引 request_ids 继续 + note 提示
  快照不可核验」；`scripts/test_dispatch_batch_selection.mjs` PARSEL-02e 同步
  改判并断言不阻断。
- 测试可信度：修 5 处零断言/恒真断言（publish_lock 过期接管与坏 JSON 接管、
  register_hooks 的 `assertNotIn("stage", …)` 恒真、pdstate explain 只断
  rc）、`_status_counts` 三态分明回归（此前把 voided 记成 committed 的变异
  整条存活）、render_smoke 退化路径在无 Pillow 环境不再 skip 而是钉金标。

## 3.4.0（2026-11-19）——「七次 HALT 事故」复盘修复批

本版本是对 3.1.2.tex 题链实战中 7 次 HALT 停机事故的系统性复盘修复，
完整方案见 `docs/fix-plan-20261119.md`（14 个工作包，三波执行，全部落地）。
验收金标：本会话 7 次 HALT 事故形态回放，5 次不再发生、其余 2 次按设计
显式放行并给出正确恢复出口。

### 硬 bug 修复

- **WP-1 relax_budget 契约自毁**：恢复动作 `relax_budget` 此前只改
  checkpoint 的 execution_config、不同步冻结的 intent-contract，resume
  必撞 `EXECUTION_CONTRACT_CONFLICT`（事故：3/12 vs 2/6 拒绝恢复）。
  现同步重算契约 digest（canonical_digest，frozen_at/policy_digest
  不动），磁盘镜像 `self/.pd/intent-contract.json` 原子重写，恢复台账
  记录新旧值。
- **WP-2 abandon_dispatch DICT 比对失效**：pending_dispatch 是 DICT 而
  CLI 传字符串，旧实现 str(dict) 后取 basename 永不匹配 → 无法丢弃
  挂起单。新增 `_pending_dispatch_id`（dict→dispatch_id/id/path 兜底，
  str→basename），比对精确匹配 id（含 `.json` 后缀两种形态）。
- **WP-3 渲染定位器宏名扫库误路由（GR.5 死循环类）**：`_extract_render_
  target_sec` 旧实现按宏名（如 `\fillin`——每节都有）扫库取首个命中节，
  必然误路由 sec0。重写为三级：①消息 token 定位（可核实性校验：expected
  命中或盘上 secN.tex 存在，不可核实宁停不猜）→②`check_render` v1.5 新增
  顶层 `section_deltas` 逐节差分台账结构化定位（html 槽位按 data-slot
  最长前缀归因 + 相邻槽位区间归因按钮，归因不可信整版弃用）→③None
  （HALT 无法定位，不再盲改）。消费方 `issues.locate_section` 同步修复
  消息 token 截断（`sec2-03`→`sec2`，杜绝幽灵节名路由）。
- **WP-4 对话错误分类过粗 → 白名单不可修复死锁**：coverage-map.md 的
  dialogue-hook 承接记录缺失被归类 DIALOGUE_OTHER → 路由到 secN.tex
  返修单（白名单不含 coverage-map.md），代理永远修不了 → 预算烧尽。
  新错误码 `DIALOGUE_HOOK_RECORD_MISSING`（check_dialogue v1.4）路由到
  coverage-map 通道；issues.py normalize_issue 带版本期防御（旧报告
  message 含 coverage-map.md → 重映射新码）。
- **WP-5 验收占位垃圾记 ok + 熔断误计**：T4 复评子 Agent 两次写出
  `{...}` 占位废件，fan-in 记 dispatch ok、`acceptance_rounds` 熔断
  （4>3）且无差别烧轮次。新增占位废件判定（evidence.py：字面占位/
  模板残留/微型不可解析/缺键/无结构，≥200B 保守不判废防误伤），delivery
  节点按 scope 计 `junk_retries`（磁盘台账，连续 3 → 专项 HALT「占位废件
  连续超限」），**不烧验收轮次**；废件优先于 REVISE/NEEDS_EVIDENCE 判定。
- **验收轮次熔断假阳性**（并行维护者协作）：结论持续 REVISE 的真返修与
  占位垃圾共用同一个 `acceptance_rounds` 熔断。现在轮次上限可显式放行
  （`resolve_acceptance_round_limit`），junk 与 REVISE 分道计数。

### 流程设计与事务化

- **WP-9 返修预算 reserve→commit→void 事务化**：旧实现创建即扣费且永不
  可退（事故：sec0 三次白烧额度）。现在 plan_repair 预留（计入限额口径
  committed + active reserved）、repair_await 成功路径 commit、闭集原因
  作废退款（misrouted / no_change_true / dropped_by_recovery）；attempt
  log 保留完整审计轨迹不物理删除；halt 载荷附 attempt_states。
  **预算熔断时旧误派单先退再 HALT**（收尾修复）：no-change 分歧点旧单仍
  是 reserved → 确属误派即退款腾出限额，recover retry_gate 重跑门禁后
  重规划即用腾出的额度。
- **WP-13 no-change 误路由单次自纠**：no-change 时先判「目标未被失败
  门禁报告引用」→ 误路由；内联构建纠正单（镜像 node_repair_section 形状，
  report_issues 随单携带、盘上通道 + 磁盘报告兜底），单次自动改派 + 旧单
  退款；真没修好 / 已自纠过 / 无备选 → [MISROUTE] HALT 附恢复出口清单。
- **WP-10 批次钉死（重建 STALE_OR_AMBIGUOUS_BATCH 死循环）**：同一
  未派发边界每次 resume 重建新批次 → 旧请求文件全部孤儿。新增内容签名
  钉死层（agent_evidence.py）：内容不变 → 复用 batch_id + 请求文件 +
  按证据台账刷新 status；内容变 → 重建；工具侧 STALE_OR_AMBIGUOUS_
  BATCH 保留为最终防线。T2 / T2_CHECK / T4_COMBINED_REVIEW / T4 复评
  四个规划节点全部接入。
- **WP-6 对话门禁前移**：对话层违规从 T3 才暴露前移到 T2 写手派发——
  semantic 节点先跑 `check_dialogue --sections` 预检，失败并入同一张
  返修单（不另烧熔断）；写手派发提示词烘焙「对话层硬规则」框（悬置词/
  过早收束词/冲突词/禁宏/放置/轮次）。
- **WP-7 dialogue-hook 自动登记**：新增引擎节点 `t2_register_hooks`
  （t2_assemble_main 之后），调 register_dialogue_hooks.py 把各节
  sectiondialogue/exampledialogue 标题与绑定 qid 自动登记进 coverage-map.md
  （幂等 skip/漂移原位更新/缺文件重建骨架），彻底消灭「hook 跨期死锁」。
- **WP-8 审计写者统一三源**：check_agent_audit 原来只认 agent-calls
  台账 → 引擎（RC-2 plan）与人工（manual-edits）写入一律 EVIDENCE_STALE
  ERROR，交付被迫走 redeliver 对账。现在三源（agent 引证 / 引擎台账 /
  人工登记）统一背书：digest 相等性校验（语义强于时间序），新计数
  superseded_engine / superseded_manual。
- **WP-11 冒烟证据三件套 + HUMAN_REVIEW 断点**：render_smoke v1.2 自动
  生成 machine-check.json（确定性像素分析：墨量/分带密度/最大连续空白行/
  网格覆盖，PIL 缺席时纯 stdlib PNG 解码兜底）；新增图节点
  `t4_human_review`（验收 PASS 后、交付前）：缺 human-review.json →
  interrupt 挂起等真人目视，resume 重读盘复校验不采信响应文本，台账
  .pd/human-reviews/；html-only 跳过。T4 派发单按评审模型视觉能力预检
  （config agent_dispatch.model_map.T4 可声明 vision），无视觉模型时
  指示双通道证据路径、不判 NEEDS_EVIDENCE。

### 工程与可观测

- **WP-12 `pdstate contract` / `pdstate explain` 子命令**：契约通道只读
  查询（冻结契约全量 + digest + resolve_limits 优先级链解释 + ops-override
  在场性）与运行态透视（16 门禁通道、halt 载荷、恢复动作清单、pending
  派发归一）——把「查状态」从逆向工程 sqlite 降级为一条 CLI。
- **templates/config.yaml 优先级链文档化**：五级（ops_override > 冻结契约 >
  state 键 > config.yaml > profile 默认）+ Phase 0 冻结后 config 改动无效
  （assert_config_not_overriding 拒绝）+ 两条正道（recover relax_budget /
  repair-ops-override.json）。
- patch_artifact 台账增 `applied_at`（UTC ISO）；recovery reroute_to
  分支接退款 + 台账 refunded 名单补全。

### 已知问题（本批不修，有 workaround）

- T2 批次混「写手失败 + checker 补派失败」时，补派通过后 PROCEED patch
  会覆盖 repair_target → 写手返修静默丢失（pre-WP-6 既有怪癖，D 标记；
  需动图拓扑，建议下批处理）。
- check_render.py 在 .gitignore 命中范围内（历史规则误伤，文件本身已
  v1.5 在盘；建议下批修 .gitignore）。

### 回归

全插件 91 个 Python 套件 + node --test mjs 套件全部通过（退出码判定）；
新增测试 22 个文件 / 190+ 用例，含 7 次事故形态的回归夹具（HALT 现场
工件回放）。实战工作区（D:\teaching\algebra\sildes\chapter_3\3.1\3.1.2）
全程作为只读冒烟对象，零写入。

### 协作说明

本批与并行维护者（appleade）同仓协作：维护者的 8 个 live 提交（含
abandon_dispatch 先行修复、compare 选项区全角假阳性修复、验收轮次
显式放行）与本批 14 WP 内容互不冲突、互相吸收；维护者扫荡提交
（acb5fb1）吸收了本批 Wave-1 全部产物。
