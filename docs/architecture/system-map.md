# 系统与所有权地图

WordLight 的用户在浏览器管理 Agent、技能和团队，发送消息、观察工具执行，并从持久化历史重新进入任务。这里记录 `d97df09` 的运行时入口和所有权，[设计总览](../../design/0_outline.md)覆盖产品设想，[OpenSpec](../../openspec/specs)保存已确立的行为规范。

```mermaid
flowchart LR
  UI["React pages / hooks"] --> HTTP["FastAPI routes"]
  UI --> SSE["EventSource"]
  SSE --> Events["StreamEventService"]
  HTTP --> Use["Agent / session / team use cases"]
  Use --> Runner["AgentLoopRunner"]
  Runner --> Graph["LangGraph WorkflowBuilder"]
  Graph --> Model["LLM provider registry"]
  Graph --> Tool["ToolRegistry + 执行中间件"]
  Use --> Repo["SQLAlchemy repositories / SQLite"]
  Runner --> Files["SessionFileStorage / checkpoint saver"]
  Events --> Files
```

| 范围 | 权威状态与边界 | 已查到的偏离或约束 |
| --- | --- | --- |
| UI 与设计 | React Router 在 App.tsx 注册 10 条业务路径和根重定向；index.css 与 Tailwind 配置提供主题、按钮和输入组件样式。 | 创建/编辑重复选择工具。不同页面的头像色盘和团队状态展示要分别核对。 |
| 业务模型 | Agent 管理七份配置文本；Task、Session/SessionMessage、Team/Member、Skill、Memory 各有子域。AgentLoopRunner 编排一次执行。 | 相似状态类的 reducer 语义有差异，消息删除和同 ID 替换是压缩契约。 |
| 接口与状态流 | routes 暴露 HTTP；StreamEventService 发布 task 事件；useChat 和 useSessionService 管理运行中增量与持久消息。 | 慎保 segments、旧消息回退、冒号事件名和 SSE 连字符事件名。 |
| 数据访问 | SQLite 存元数据、终态消息；任务目录保存事件、检查点、待提交输入和长工具输出。运行任务表、订阅者和审批记录在进程内。 | 任务重启、回放、重复终结和旧数据库迁移要分别验证。 |
| 配置、错误及观测 | LLMSettings、provider registry、模型工厂处理供应商配置；图的错误处理器、工具中间件和传输层处理各自错误。FastAPI 启动装配日志。 | 每次建模与进程缓存的设置读取需追踪；外部调用须用替身做验证。 |
| 身份与权限 | 命令审批、工具注册/选择、执行上下文在执行层生效。 | 用户身份、租户授权、远端部署不可由工具审批推断，新增策略须产品决策。 |
| 工具链 | 后端 pyproject.toml、pytest、Ruff；前端 npm 锁文件、tsc、Vite；setup/bootstrap 提供本地安装和服务管理。 | 严格类型检查基线失败；运行完整应用会执行数据库初始化。 |

## 状态读写与恢复边界

| 数据 | 写入者 | 读者与时效 |
| --- | --- | --- |
| Agent 七文件与版本 | AgentManagementUseCase → SQLiteAgentRepository。配置列为 identity、soul、agents、bootstrap、memory、tools、user 的 Markdown。 | Prompt、配置 API、团队成员及子 Agent 装配。Agent.memory_md 与可检索的 Memory 记录具有不同语义。 |
| Session、Task 与 SessionMessage | SendMessageUseCase 建 Task、写 user_msg.json 并登记用户输入。TaskCompletionService 取得同一任务的终结权后，在同一 SQLite 事务中保存任务、消息对和会话摘要。 | list/detail API 返回 SQLite 历史。useSessionService 保存消息数组，useChat 应用实时增量，session:message:saved 携带持久结果。子 Agent 共享会话但跳过普通用户/助手消息对。 |
| HTTP 与后台数据库会话 | 请求依赖管理发送阶段的会话。后台图和团队执行在各自协程内打开、关闭同库会话；图装配和审批登记后释放已结束写入所留下的只读事务。 | 模型等待、人工审批、任务退出和取消分别有连接池检查。自动标题用独立短事务写入。直接传入的仓储由调用方管理。 |
| 事件与序号 | StreamEventService 持有进程内序号、订阅队列与缓冲，SessionFileStorage 追加 events.jsonl。团队组长和成员在首次发事件前准备各自的日志。 | SSE 先订阅再回放，Last-Event-ID 用于增量；重启时按所属会话定位现有日志，从有效最大序号继续。 |
| 会话计数、预览和设置 | SQLite 会话仓储按消息创建时间原子更新计数与预览。内部 `last_message_at` 排序消息，`updated_at` 还记录手工编辑。自动标题只填空值，显式编辑按字段写入。 | 列表仍按会话活动时间排序。旧库历史与计数和预览吻合时，取末条消息时间。如果能辨认同一在途任务的一问一答和未更新的预览，则取该问题的时间。证据不足时沿用旧活动时间。 |
| 图与检查点 | 正常执行使用进程级 MemorySaver，自定义 saver 用于磁盘恢复。任务目录的 checkpointer.json 保存 storage、writes、blobs；turn_NNN.json 是另一个调试快照。 | GraphResumeManager 和 SSE 的磁盘恢复路径。生产 AgentState 的 add_messages 按 ID 替换、支持 RemoveMessage，另一份列表拼接定义不能替代该契约。 |
| 文件与目录 | SQLite 固定在 backend/app.db。SessionFileStorage 的默认目录相对于启动时 cwd；技能 ZIP 解包在 backend/storage/skills/<uuid>，路径存在 Skill 表。 | 任务工作区来自 Task.workspace；团队文件浏览使用团队工作区。路径迁移会影响旧记录。启动 init_db 会移除旧 sse_events 表，验证只使用临时数据。 |
| 任务运行、取消与审批 | app.state.running_tasks 关联 asyncio.Task。审批登记和图恢复上下文均为进程内对象。 | HTTP 取消、审批和断线重连分别消费。工具选择、命令分类、批准决定各有不同的授权作用。 |
| 团队与子任务 | 团队、成员和会话元数据落 SQLite；协作队列属于一次执行。成员任务有自己的数据库会话，子事件附带 sub_task_id 转发到父流。 | 团队执行页合并成员进度，聊天页按主/子任务区分回放。team_messages 已建表，扫描未见业务读写。 |
| UI 草稿及恢复 | 创建/编辑表单各自持有草稿。聊天使用 activeTaskState，团队执行使用 activeTeamExecution 和过期时间。 | 页面刷新、手动回放和断线重连优先级有差异。旧消息缺 segments 时用 content 回退。 |

## 依赖图与技术方案

前端 TypeScript 解析器在初次扫描中解析 64 个源文件和 136 条内部静态导入/导出，包含类型引用，未检出环。入口连 presentation；presentation 连 application、domain 和 infrastructure；application 连 infrastructure 与 domain；infrastructure 连 domain。主要的额外依赖位于直接请求接口的页面及组件。Vite 服务代理 /api，REST 通过 Axios，SSE 通过 EventSource。这两种传输分别承担请求响应与长连接。

后端 Python AST 扫描涵盖绝对导入、相对导入与函数体内的延迟导入。排除 TYPE_CHECKING 分支，未展开框架回调、动态加载和 Python 的隐式包初始化。批次 A/F 工作区快照有 262 个模块和 572 条显式运行时边。domain 无向外层的直接导入。除了 presentation 的装配依赖，较重的反向边集中于 application 创建 SQLite/工具/图基础设施，以及基础设施回调到 application 和 presentation。模块顶层静态导入未形成环；计入函数内导入后要处理以下四组。

| 环 | 当前依赖原因 | 验证边界 |
| --- | --- | --- |
| database.session ↔ models.agent_model / team_model | ORM 模型依赖 session 中的 Base；init_db 反向导入以注册表。 | 保持旧表名/列/外键与可复用的 SQLAlchemy metadata，在临时数据库验证。 |
| workflow_builder ↔ save_checkpoint_node | 默认图组装节点，节点反向读取全局 saver。 | 由实际执行的图提供 saver，验证缓存、自定义图及多任务隔离。 |
| send_message → runner → context → sub_agent_runtime → send_message | 运行时注入子 Agent 的用例与数据库会话工厂。 | 子任务共享 workspace、使用独立会话并可取消；组装层所有权需要单独验证。 |
| team_tools ↔ presentation.dependencies | 团队工具通过 HTTP 依赖装配器查询运行资源，而装配器注册团队工具。 | 团队工具与 HTTP 入口应在同一组合根获取依赖；验证实际注册及 leader/member 串联。 |

LangGraph 管理循环、消息 reducer 与压缩；LangChain 适配器及 provider registry 对接模型。工具通过注册表、中间件、命令确认管线执行。SQLAlchemy 提供同步初始化和异步请求连接；文件存储保留长输出和可回放状态。Python 后端集成主要由 pytest 覆盖；严格 TS 配置是前端构建的一部分。未发现仓库内 CI 工作流的基线。已选治理方案与保留的差异见[决策记录](decisions.md)。

## 相对于基线的变化

消息对由 SQLite 仓储在同一事务内写入。事件名清单由后端枚举生成，前端的连接实例持有重连计时器。创建与编辑 Agent 共享工具选择组件。图的默认和自定义构建入口使用同一拓扑，文件快照归实际执行任务的 saver 管理，正常和暂停恢复两条路径共用终态服务。

后端初次识别的四个显式运行时环均已消除。L3 提交包含 266 个模块和包、585 条内部运行时引用。全库拓扑排序、domain 依赖方向、infrastructure 对 presentation 的依赖、子任务组合根和 Runner 冷导入均有自动化检查。可在 backend 目录运行 `python scripts/import_graph.py` 输出 Graphviz DOT。

前端在 frontend 目录运行 `npm run --silent deps:graph` 可输出完整 JSON。H4 后从实际 tsconfig 解析到 71 个项目文件和 248 条引用，包含样式、声明和外部包。执行 `npm run deps:graph -- --check` 可检查内部运行时环、领域层向上的类型及运行时引用、未解析的本地路径。

## 跨模块规则与差异

| 领域 | 权威入口、消费者与保留差异 |
| --- | --- |
| 页面与样式 | 路由覆盖 Agent 列表、创建、编辑、聊天、旧版单 Agent 页、Skill 管理和团队的列表、创建、详情、执行。index.css 与 Tailwind 提供主题和通用控件。NameAvatar 处理姓名首字、色盘和预览，TeamStatus 提供五种团队标签及未知值回退。团队页按分派的 task_id 订阅成员任务，在同一成员标签下展示各任务。 |
| 任务与消息 | Task 和会话消息是已持久化的数据。页面展示的流式占位由 SSE 派生，落库事件替换占位。activeTaskStorage 对当前聊天的恢复记录按所有者操作。团队执行的恢复记录另有过期时间。 |
| 服务端契约 | 八个业务路由器公开 43 个操作，健康检查另计。服务端枚举生成前端 SSE 名称，旧消息无 segments 时使用 content。DTO 的线上字段、历史公共 Python 导入及前端本地扩展分别由契约测试覆盖。 |
| 数据访问与缓存 | Agent、Skill、Team、Session、Message、Task 和 Memory 仓储负责表访问。子任务会话隔离且绑定父引擎。Skill 切换数据库引用后才回收文件包。SSE 从会话目录恢复日志序号；图缓存、浏览器活跃任务、进程内订阅与 SQLite 历史具有不同寿命。 |
| 配置 | LLMSettings 声明模型、供应商与思考预算。HTTP 和团队成员使用进程缓存的默认模型。每次模型构造用一份新设置配置供应商、凭据、输出上限、超时和重试。子任务优先继承父模型，缺少父模型时才读取默认值。搜索工具独立读取 SEARCH_PROVIDER 与供应商选项。LLM_LOG_DIR 由应用工厂消费。 |
| 错误与重试 | 模型超时、上下文超限和普通异常由独立处理器分类。工具中间件负责执行结果，HTTP 路由把业务异常映射为 detail。浏览器可能收到字符串、嵌套错误或 FastAPI 校验列表。EventSource 的重连、JSONL 的写入重试和模型调用具有不同的重试条件。 |
| 可观测性 | 应用工厂将 llm.call、tool.call 与节点日志写入各自文件。重建应用会复用已有处理器，并在锁内切换其文件流。会话事件文件供回放，节点和模型日志供排查。调用日志含业务输入输出，保留期和可见范围由部署决定。 |
| 身份与权限 | 当前客户端使用 /api 的 Axios 实例，后端允许本地前端来源。审批注册表按事件流任务、发卡任务和调用 ID 定位。服务端检查实际等待的图中断。allow-all 存储按会话与分类。工具可见性、命令授权、HTTP 用户或租户身份属于不同契约。 |
| 命名与共用设施 | domain.tools、domain.events、domain.task 为对应的运行时类型来源。旧公开导入保留等价对象或有实际差异的构造器。历史消息中的 ToolCall 描述已经发生的调用。Agent.memory_md 与可检索的 Memory 记录分别有自己的消费者。两个公开 AgentState 共享普通字段，消息和工具结果通道保留各自的 reducer。 |
| 安装与验证 | setup.sh 用 npm ci 消费锁文件。GitHub Actions 运行安装、后端 pytest、Ruff 未定义名称、前端 node 测试和 tsc/Vite。机器门禁和真实路由用例分别验证依赖方向和外部行为。 |

当前源码的后端图有 267 个模块和包、593 条显式运行时引用。前端图有 75 个文件、276 条引用。两侧依赖图都通过无环检查。运行器在图返回后保存该任务的终态检查点。SSE 重连可用独立数据库会话保存已记录的结果，或推进本地压缩与快照步骤。缺少执行上下文时，模型和工具节点在原边界等待。浏览器的七个服务及聊天确认卡共用服务端错误文案解析。

完整批次和待确认事项见[治理任务池](backlog.md)。
