# 更新日志

## 3.5.0（2026-12-02）——删除课堂教案（时间表）组件 + T4 视觉能力可选声明

### 一、删除课堂教案（classroom-plan）组件

用户反馈：插件总是规划出课堂时间表，但真实课堂里教师**按需选用**要讲的内容，
并不会严格遵循这张表——该产物在实践中只是额外的一轮生成与门禁负担。本版把这
整条链路删除，工作流改为「按需选用」：

- 删除生成器 `scripts/gen_classroom_plan.py` 与模板 `templates/classroom-plan.md`
  （生成、`--check` 只读体检、占位符拦截一并移除）。
- 解析能力保留并独立：`parse_coverage_map` 迁入新脚本 `scripts/coverage_map.py`
  （行字典契约逐字段不变：`node_id`/`section`/`objective`/`problem`/
  `delivery_role`/`practice_mode`/`carrier_qid`/`planned_minutes`/… ），
  `check_budget`、`estimate_minutes` 改为指向它；表格竖线容差（`\|` → `‖`）与
  `scripts/md_table.py` 单一入口语义不变。
- `check_budget` 的 delivery 阶段不再需要教案：删除 `CLASSROOM_PLAN_MISSING` /
  `CLASSROOM_PLAN_INVALID` 两个码与 `classroom_plan` 统计项；课时预算、学生页数
  （`STUDENT_PDF_PAGE_OVERFLOW`）与教师选用范围（`.pd/classroom-selection.json`，
  即「按需选用」的落盘机制）校验原样保留。
- `build_nodes` 删除 `_require_classroom_plan` / `_pregenerate_classroom_plan` 及
  T3 的预生成调用：delivery 预算检查改为**只读核验** coverage-map 与页数，不再
  在检查之前生成任何东西；`delivery_nodes` 里的教案生成调用同步移除。
- 路由与交付：`workflow/issues.py` 删除相关错误码、消息正则与按类别映射
  （无法定位产物时仍按 `unknown_target` 停机，不按 category 猜文件）；
  `repair_nodes` 的预算门禁触发词改为「教学预算检查未通过」，与 `build_nodes`
  的 fallback 文案逐字一致；`deliver.py` 交付清单去掉教案；`digest_tolerance`
  与 `check_agent_audit` 去掉教案专用的 generated-by 盖章分支。
- 执行策略：`require_classroom_plan` 从 `EXECUTION_DEFAULTS` /
  `LEGACY_EXECUTION_DEFAULTS` / `FROZEN_POLICY_KEYS` 移除——legacy 与
  faithful_fast 两个变体现在行为一致。`scripts/gen_config.py` 仍**接受**该键但
  完全忽略（旧工程的 `self/config.yaml` 普遍写着它，`validate()` 拒绝未知键会
  硬失败，故保留并标注 DEPRECATED）。旧检查点里冻结的该键在读取时按「冻结键
  过滤」跳过，不需要任何兼容 HALT 逻辑。
- 文档与回归：`README.md`、`USER_GUIDE.md`、`SKILL.md`、`references/production.md`、
  `docs/faithful-fast-migration.md` 同步；`test_artifact_routing.py` 重写为
  PDF 页数与覆盖映射路由（ART-02/ART-03），`test_issue_routing.py`、
  `test_redteam_verification.py`、`test_faithful_policy.py`、
  `test_batch_d_frozen.py`、`test_execution_policy.py`、`test_fast_pipeline.py`、
  `test_coverage_pipe_tolerance.py`、`test_md_table_consumers.py` 同步删改。

### 二、T4 视觉能力可选声明（`agent_dispatch.model_map`）

`agent_dispatch.model_map` 的 T4 路由可显式声明该路由能否读图：

```yaml
agent_dispatch:
  model_map:
    # T4: { provider: <provider>, model: <model>, vision: true }
```

`vision` / `image_input` 缺省时由宿主模型目录自动判定（判定结果见
`.pd/host-capabilities.json`）；显式声明用于纠正自动判定——例如自定义网关后面
的视觉模型，或明确声明某路由**不能**读图。不声明即维持原有行为。

## 3.4.2（2026-11-27）——CA.11.2 实战暴露的工程缺陷修复批（A26–A33 / P1–P8）

本批**全部来自一次真实运行**（`CA_11.2.md` → 双源自学案，run_id
`20261127-083551-8880`）：从 T1 映射到 T4 交付，主 Agent 被迫做了 5 次人工
`pdstate recover`、手工重写 2 张返修派发单、手工修补 16 处表格竖线、手工
改写 138 处切片排版，才把材料送出门。这些「人工救火动作」每一个都对应插件
的一个可确定性修复点，本批按取证逐条修掉，并各自补了回归测试。

### 一、确定性修补器与数据解析

- **coverage-map 转义竖线（P1）**：`gen_classroom_plan.parse_coverage_map` 用
  朴素 `line.split("|")[1:-1]` 切单元格，作者在单元格里写 LaTeX 范数
  `\|a×b\|`、`\|r'(t)\|` 时整行右移——实测 `carrier_qid` 列读出相邻的
  `delivery_role` 值 `"core"`，`check_budget` 于是报「qid 'core' 未精确匹配，
  顺序兜底到第 1 道题」并 fail，流水线进 REPLAN 死循环。
  新增单一解析入口 `_split_row()`（按**未转义**竖线切分：`\|` → 单元格内
  字面量并规范化为 `‖`(U+2016)，`\\|` 仍是分隔符，首尾边界竖线不产生空
  单元格），表头与数据行共用；导出公开别名 `split_coverage_row` 供其它脚本
  复用。`check_budget` 的兜底文案在命中角色词（core/support/task/…）时追加
  「疑似表格竖线转义导致列错位」定位提示（**判定逻辑不变**，普通拼错不误报）。
  新增 `scripts/test_coverage_pipe_tolerance.py`（16 例，含事故行逐字段复现）。

### 二、门禁假阳性

- **provenance 手工编辑登记短路（A26）**：`check_provenance._writer_certifies`
  一旦发现 `.pd/manual-edits.json` 里该节的登记摘要与当前文件不符就
  `return False`，**压死了真实派发血缘**——此后每次 shuffle 改字节或引擎
  补丁后，必假阳性 `PROV_WRITER_DIGEST_MISSING`，再生成一张「修不存在的
  问题」的返修单。实测 CA.11.2 里 sec1/sec2 各被误派一次，白烧返修额度。
  现在摘要不符只记 `manual_note` 并**继续走派发单血缘**，失败时把两条原因
  合并进 detail（「…；另：登记已过期，请重新 --register-manual-edit」），
  运维不再只看到「派发单无证据台账」。`scripts/test_provenance.py` 新增
  `T10StaleManualEdit`（过期登记 + 真血缘 → 通过；只有过期登记 → 仍报错且
  提示「重新」；摘要一致 → 仍豁免）。

- **证据「无逃生阀」把引擎补丁一并判死（A34）**：`agent_evidence.evidence_matches`
  只认「子 Agent 写下的摘要 == 盘面摘要」，CA.11.2 里 Lead 用
  `patch_artifact.py` 修掉 coverage-map 的竖线后，该产物的派发证据立刻过期
  → resume 必 `attested_mismatch` HALT，且**这条状态码按设计没有逃生阀**
  （模块 docstring 自己写着「resume 场景必死」），唯一出路是手工改写派发单
  重派（本次就是这么救的）。既然 `check_agent_audit` 早已把
  `.pd/repairs/*.result.json` 认作合法引擎写者（CAS + `expect_count` +
  事务落盘），证据侧同口径即可：**若证据摘要能沿台账里已落盘的
  `before→after` 逐跳走到磁盘摘要（同一产物、连续、≤8 跳），视为「子 Agent
  产物 + 引擎确定性补丁」成立**。手工改写、别处覆写、台账与盘面脱节、
  `ok=false` 的半成品台账都不背书，抗伪造性不变。新增
  `load_engine_patch_edges()` / `engine_patch_attests()` 与
  `TEV_EnginePatchAttest`（6 例：一跳 / 两跳 / 无台账 / 别的产物 / 断链 /
  跳数上限与失败台账）。

### 三、熔断与恢复通道

- **no-change 真空置后仍 HALT（A27）**：`node_repair_await` 的
  `void_repair(VOID_NO_CHANGE_TRUE)` 成功退款后仍返回 `stage=HALTED`，逼人工
  再跑一次 `pdstate recover --action retry_gate`（CA.11.2 连撞两次）。现在
  退款成功即回 `T3_CHECKS_PENDING` + `PROCEED` 直接重跑门禁，并清空
  `error_message/halt_payload/pending_dispatch/repair_target`。
  `test_repair_budget.py` 两例随新契约改写（旧断言 `stage=="HALTED"` 记录的
  正是缺陷本身）。
- **悬空返修单撤不掉（A29）**：`recovery.recover()` 的 stage 门只对
  `retry_gate` + `T4_DELIVERED` 开 ENTER 口子，于是 `REPAIR_LOOP` 阶段发现
  返修单是假阳性时，唯一出路是「先 resume 让子 Agent 白跑一次 → 撞 no-change
  熔断 → 再 retry_gate」。新增 `PENDING_STAGES=("REPAIR_LOOP",)` +
  `PENDING_ACTIONS=("abandon_dispatch","reroute_to")` 例外通道（前提红线：
  调用者确认没有别的进程在跑同一 thread），台账补 `before_next` 与
  `reopened_from_pending`，`dropped_dispatch_id` 覆盖三种动作并剥掉 `.json`
  后缀。`test_recovery.py` 新增三例（含「REPAIR_LOOP 下 retry_gate /
  relax_budget 仍拒」这一反向保护）。

### 四、派发单可执行性

- **返修指令只有一句话（A28）**：`node_repair_section` / 误路由自纠单的
  instruction 此前恒为「【定点返修】原因: …。请修改 X.tex 并修复违规项。」，
  `_collect_report_issues` 又只搬 `code/message`、**不区分条目是否已关闭**，
  于是给 sec2 的返修单里塞了 4 条属于 sec1 且早已 `fixed` 的验收条目、定位
  信息全丢。CA.11.2 里两张返修单都得由 Lead 手工重写指令（2729 字符）才能
  派出去。现在：① `_repair_instruction()` 生成逐条问题（`[CODE] qid message`
  + `定位/提示：line=…`，>20 条收口「另有 N 条，见 .pd/agent-requests/*.json」）
  + 五条硬约束（qid 不增删不重排、忠实性、`\ansspace{<高度>}` 独占一行不尾随
  `\\`、`\fillin` 答案须是选项之一、环境成对闭合、必须实质字节变化）+
  完工回报格式；② `_collect_report_issues` 剔除 `status ∈ fixed/resolved/
  closed/…` 的条目，并补 `severity/artifact/scope/detail`；③ `_issue_detail`
  两类 embedded 层都扫（外层 `evidence.raw` 与再套一层的 `raw.evidence.raw`），
  否则定位信息会整层丢掉；④ `agent_nodes` 的自纠单复用同一构造器（延迟
  import 避免与 `repair_nodes` 成环）。新增 `scripts/test_repair_instruction.py`
  （15 例，含 `node_repair_section` 端到端断言指令可直接执行）。
  **反向保护**：过滤只按「是否已关闭」，不按「切片不同」整类剔除——占位
  `test_dispatch_interrupt.TestWP13NoChangeMisroute` 的 w13_e/f/g 正是靠
  「报告点名了别的切片」这条线索做误路由自纠，整类剔除等于把该机制废掉。
- **验收条目没有 `message` 键，C2 化后陈述全丢（A32）**：`.pd/acceptance/*.json`
  的 issue 字段是 `id/qid/part/code/evidence/status/resolution/verified_digest
  + claim + line`，**压根没有 `message`/`detail`**；而 `issues.normalize_issue`
  只认这两个键，于是每一条验收问题的 `message` 恒为空——这才是「返修单只有
  一句话」的另一半病根（A28 让空 message 不再让指令崩掉，A32 让它不再为空）。
  新增 `_issue_message()` 陈述兜底链：message → detail → claim → summary →
  title → description → statement → evidence（字符串形态的验收依据）→
  `artifact:line` 定位；全部缺失才留空。（顺带改善 `locate_section` 的定位
  能力——它也从 message 里找切片名。）

### 五、模板宏与 LaTeX 双版一致性

- **`\ansspace` 双版语义不一致（P7）**：教师分支
  `\newcommand{\ansspace}[1]{\par\vspace{0.4ex}}`（含 `\par`）vs 学生分支
  `{\vspace{#1}}`。切片作者写 `\ansspace{0.6cm}\\`（宏后顺手换行，极自然）时
  **教师版直接炸** `! LaTeX Error: There's no line here to end.`，学生版却
  编译通过——CA.11.2 被迫用 `patch_artifact` 改 138 处切片（sec1 46 + sec2 92）。
  模板改为两版同构：`\par` + `\vspace` + `\@ifnextchar\\` 吞掉尾随 `\\`（含
  `\\*`），于是 `\ansspace{X}` 与 `\ansspace{X}\\` 在双版下完全等价；补齐
  `\providecommand` 别名 `\anspace`（单 s）/ `\anssspace`（三 s）/ `\ansace`
  （旧切片与脚本注释里的真实写法）。实测把 CA.11.2 切片还原成出事写法再编：
  旧 header 教师版 1 页即报错、新 header 教师 31 页 / 学生 11 页双通过，且与
  已打补丁的 `\ansspace{X}\par` 切片向后兼容（无需回退该工程补丁）。
  `scripts/test_templates.py` 补静态契约（10 条，先剥 LaTeX 注释再扫定义体）
  + 真 xelatex 冒烟（三种写法 × 双版），并把该文件从「pytest 收集不到」
  （函数名全 `t_*`）修成可被 CI 收集。
- **门禁侧不认别名拼写（A31）**：模板让四种拼写都能编译后，门禁与统计仍只
  认 `\ansspace`——同一块答案区换个拼写就被判「零填空」或「不是题目」。
  `check_pedagogy.RE_STUDENT_BLANK` → `\\(?:fillin|anss+pace|ansace)\b`；
  `check_dialogue.FORBIDDEN_TOKEN_MACROS` 补三种拼写（并把提示词逐字同步，
  防 prompt 与门禁漂移的既有断言仍然通过）；`tex2cards` 的 HTML 渲染分支
  与 `task_struct.RE_TASK_HINT` 同步。

### 六、人工复核通道与 CLI 可用性

- **human-review.json 只能手写（P6）**：`render_smoke.py` 只在日志里提示
  「请把逐张判定写入 human-review.json」，没有任何生成/落盘通道，于是主
  Agent 只能自己拼 JSON 交人工断点。新增
  `--human-review-template`（按 `smoke-manifest.json` 写骨架，已存在则拒绝，
  `--force` 才覆盖）与 `--record-human-review`（`--judgment FILE=pass|fail`、
  `--evidence`、`--reviewer`、`--note`）：reviewer 必须是真人署名（命中
  agent/subagent 指纹即拒）、fail 必须给依据、每张清单图都要判定，落盘前
  用门禁同口径 `_validate_review` 复检，`tmp + os.replace` 原子写，退出码
  0=全 pass 已落盘 / 2=fail 已作为证据落盘（断点不放行）/ 1=拒绝写入且盘上
  文件逐字节不变。新增 `scripts/test_render_smoke_human_cli.py`（22 例）。
- **`request_ref` 基准不是 cwd（P8）**：`qchain_dispatch` 传
  `.pd/agent-requests/x.json` 这类相对 ref 时按 cwd 解析，实测解析到
  `D:\Scripts` 直接失败。`index.js` 新增 `deriveSelfFromRequestRef()`：ref
  自带工作区前缀就校验后采信，只给文件名则在候选里找「谁真的拥有这张派发
  单」，**唯一命中才采信**（0 个=无线索、≥2 个=歧义一律不猜）；显式传
  `self_dir` 时反推强制关闭（绝不跨工作区读 A 写 B）。报错文案补「也可以
  直接传文件名，会按 ref 反推工作区」。新增 `scripts/test_dispatch_ref_selfderive.mjs`（4 例）。
- **`pdstate status` 认不出 thread**：`status` 子命令缺 `--thread-id`（其它
  子命令都有），报 `unrecognized arguments`。补 `--thread-id`（缺省
  `qchain_session`）与 `--db`，并追加只读检查点摘要（找到报行数、找不到列
  现有 thread、库缺失/不可读只给人话），一律 `rc=0`、零 traceback。新增
  `scripts/test_pdstate_status_thread.py`（9 例）。

### 七、依赖图读取（A33，冷视角审计补记）

- **依赖表路径写错 → 拓扑排序从未生效**：
  `section_batch_nodes.DEPENDENCY_MAP_REL` 硬写 `.pd/dependency-map.md`，
  而 T1 dependency-planner 的产物白名单（`workflow/contracts.py`、
  `mapping_nodes.T1_DEPENDENCY`）与现网工程的真实文件都在
  `<self_dir>/dependency-map.md`（`pdstate.TASK_INPUT_FILES` 也一直按根目录
  计入冻结输入）。结果 `_parse_dependency_map` 恒返回 `{}`，
  `_order_pending_sections` 静默回退 `expected_sections` 顺序——**拓扑排序
  在生产里一次都没跑过**，且不报错、不留痕。同一类错位让
  `t4_review_batch_nodes._chapter_context_digest` 把依赖图记成 `":missing"`：
  依赖图变了，跨节验收缓存（chapter-review 升级判定）却不失效。
  现在统一走 `section_batch_nodes.dependency_map_rel(self_dir)`（根目录优先、
  `.pd/` 老位置只读兜底），排序与 T4 摘要两条读取点共用它。
- **同一节点多行登记被后行覆盖（A33b）**：依赖表合法地「一行一条前置」，
  现网 `dependency-map.md` 里 `sec2` 占 6 行，只有第 4 行是 `sec1`，其余是
  `PK-0x` 知识卡。旧实现 `deps[node] = found` 让最后一行覆盖全部前文 ⇒
  即使路径修对了，`sec2 ← sec1` 仍被抹掉。改为并集累积（保序去重）。
  实测现网文件：修前 `{}`；修后 `{'sec1': [], 'sec2': ['sec1']}`，
  `_order_pending_sections(['sec2','sec1'])` → `['sec1','sec2']`。
  新增 `scripts/test_dependency_map_path.py`（7 例：主路径 / 兜底路径 /
  二选一优先级 / 多行并集 / 拓扑重排 / 摘要对依赖图敏感 / 摘要稳定）。

### 八、门禁与交付的其它同步

- 术语与版本：`package.json` 3.4.1 → 3.4.2；`render_smoke.py` TOOL_VERSION
  1.2 → 1.3。

### 升级提示

- 已有工程**不需要**回退历史补丁：`\ansspace{X}\par`（旧救火写法）与新模板
  双版语义等价；`.pd/manual-edits.json` 里的过期登记现在只产生提示，不再
  阻断血缘——但重新 `--register-manual-edit` 仍是更干净的做法。
- 表格里写 LaTeX 竖线（范数/绝对值）现在两种写法都安全：`` \|x\| `` 与
  `‖x‖`；`check_budget` 若仍报「顺序兜底」，提示里会直接点出是否竖线错位。
- **依赖表开始真正参与调度（A33）**：升级后在途工程首次 resume 时，
  T4 的章节上下文摘要会因依赖图从 `":missing"` 变成真实摘要而**变更一次**
  （这是修复本意——依赖图本来就该让跨节验收缓存失效），已完成过的节会按
  规则重走一次 chapter-review；旧的 `.pd/dependency-map.md` 仍读得到，无需
  搬文件。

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
