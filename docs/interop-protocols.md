# 通用协议接入（MCP / ACP / OTel）

本页说明 SkillRegistry 的三个标准接入层，以及它们与既有内部协议、审批门禁和账本的关系。
三个接入层均不改变发布门禁：它们只能读、记录信号或产生 pending candidate；
`approve` / `retire` / `rollback` / `merge` / `split` / `sync --apply` / `agents sync` / `automation` 永远不暴露给 Agent。

| 层 | 标准 | 方向 | 命令 / 模块 |
| --- | --- | --- | --- |
| Agent ↔ 平台能力 | **MCP**（pin `2026-07-28` 规范） | 新增 | `skill-registry mcp serve`，`interop/tools.py` + `interop/mcp_server.py` |
| 平台 ↔ Agent 运行时 | **ACP**（Agent Client Protocol v1） | 新增 | `evaluate --harness-protocol acp`，`interop/acp_harness.py` |
| 遥测/反馈 | **OpenTelemetry GenAI semconv**（Development，pin `1.46.0` 线） | 新增 | `skill-registry export-otel`，`interop/otel.py` |
| 只读发现元数据（P5） | **A2A v1.0 Agent Card** / **MCP Registry `server.json`** | 新增（只读） | `skill-registry mcp agent-card` / `mcp server-json`，`interop/agent_card.py` |

Skill 资产格式仍以 Agent Skills（`SKILL.md`）为唯一真相源，Prompt 资产使用独立 bundle（`prompts/<name>/PROMPT.md`）；MCP 不暴露 prompts，不内置 MCP client，
不监听 HTTP/SSE。A2A Agent Card / MCP Registry `server.json` 作为只读发现元数据实现，
仍不提供 A2A 任务端点、远程审批或任何发布入口。

## MCP server（stdio）

传输只有 stdio，逐行 JSON-RPC 2.0；握手字段、方法名与错误码对齐 pinned `2026-07-28` schema，
版本常量见 `src/skill_registry/interop/mcp_server.py` 顶部。服务声明 `tools`（`listChanged=false`）
与 `resources`（`subscribe=false`、`listChanged=false`），不声明 prompts / sampling / elicitation。

同时支持双 era：

- **现代生命周期（`2026-07-28`）**：实现 `server/discover`（返回 `supportedVersions`、`capabilities`、
  `instructions`、`ttlMs`、`cacheScope` 与 `_meta["io.modelcontextprotocol/serverInfo"]`），校验每个请求的
  `params._meta`（`io.modelcontextprotocol/protocolVersion`、`clientCapabilities` 必填，`clientInfo` 可选）；
  缺少必填字段返回 `-32602`，不支持的现代版本返回 `-32022` + `data={supported, requested}`。
  所有结果带 `resultType="complete"` 与 serverInfo `_meta`；列表/读取结果带 `ttlMs=0`、`cacheScope="private"`。
  `clientInfo` 仅作用于当前请求（`proposed_by="mcp:<clientInfo.name>"`），不跨请求泄漏。
- **兼容旧握手**：`initialize` 按请求的 `protocolVersion` 协商，已知兼容版本
  （`2026-07-28`、`2025-11-25`、`2025-06-18`、`2025-03-26`、`2024-11-05`）原样返回，
  未提供或未知版本回退到 pinned `2026-07-28`。

### 启动

```bash
# 默认只读
uv run skill-registry mcp serve \
  --skills-root ~/.agents/skills \
  --repo .skill-registry/repo \
  --database .skill-registry/registry.db \
  --experiments-db .skill-registry/experiments.db

# 显式开启提案工具（永远只产生 pending candidate）
uv run skill-registry mcp serve --enable-propose

# 显式开启优化工具；命令只能在服务启动时固定
uv run skill-registry mcp serve \
  --enable-optimize --optimizer-command "python path/to/skillopt-wrapper.py" \
  --optimizer-timeout 600
```

`--event-log`、`--shared-ledger` 与 `--skills-root` 遵循现有 `SKILL_REGISTRY_*` 环境变量规则；
`--optimizer-command` 可重复（依次对应 `skill-opt` 与 `skillopt-sleep`），使用 `shlex.split`
在启动时解析为 argv，模型输入不能影响命令。stdin 关闭即退出（退出码 0），stdout 不打印 traceback。
`skill_optimize` 的 `task_set` 默认必须位于 `--skills-root` 内；可用可重复的 `--task-set-root DIR`
显式增加额外白名单根目录（默认仍拒绝根外路径）。

### 只读工具（始终注册）

| 工具 | 说明 |
| --- | --- |
| `skill_search` | BM25 检索；追加 `skill.search`（`source="mcp"`），data 与 CLI `search --json` 一致 |
| `skill_read` | 读取 `<skills-root>/<name>/` 内文本文件；追加 `skill.read`（`source="mcp"`） |
| `skill_list` | 列出 active/retired 技能与 released version |
| `skill_show` | 返回完整 `SkillRecord` |
| `skill_usage_report` | 返回 `UsageReport`，支持 `since` / `sort` / `top` / `missing` / `local_only` |
| `skill_events_summary` | 返回 `EventSummary` |
| `skill_events_list` | 过滤返回生命周期事件子集，`limit` 1..500 |
| `skill_discover` | 返回 `DiscoveryReport`（不修改文件） |
| `skill_audit` | 返回 `{ok, errors, warnings, findings}`，不直接 exit |
| `skill_agents_status` | 返回各 Agent 根 `AgentRootReport[]` |

所有输入/输出模型在 `interop/tools.py` 中定义，pydantic `extra="forbid"`；`tools/list` 的
`inputSchema`/`outputSchema` 由模型生成，工具注解包含 `readOnlyHint` / `destructiveHint`。

### 写工具（显式开关）

| 开关 | 工具 | 行为 |
| --- | --- | --- |
| `--enable-propose` | `skill_propose_candidate` | 全量 `parse_skill_bundle` 校验后 `import_skill`，只产生 pending candidate（`origin=human`，`proposed_by=mcp:<clientInfo.name>`），记录 `skill.imported`（`source="mcp"`）；校验失败返回 `isError` + findings，不落库 |
| `--enable-propose` | `skill_pending_list` | 只读列出 skill/workflow 待审候选 |
| `--enable-optimize` + `--optimizer-command` | `skill_optimize` | 调用启动时固定的 `SubprocessOptimizer` wrapper，写实验账本、pending candidate 与 `optimizer.proposed` 事件；`task_set` 解析后必须落在 `--skills-root` 或 `--task-set-root` 白名单内 |

审批仍只能通过操作员 CLI（`approve` / `evolution decide`）或既有 automation 策略。
MCP 提案沿用 `RevisionOrigin.HUMAN`，审计通过 `proposed_by="mcp:<client>"` 与事件 `source="mcp"` 区分。

### 治理审计报告（MCP / ACP）

```bash
uv run skill-registry mcp governance-report \
  --skills-root ~/.agents/skills --database .skill-registry/registry.db \
  --event-log ~/.agents/skills/.skill-registry.jsonl --output governance.json
```

只读输出 `InteropGovernanceReport`：`proposals[]`（pending/rejected/released 及
`origin`/`proposed_by`/reviewer/reason/decided_at）、`releases[]`（release history 与 current 标记）、
`event_sources`/`mcp_event_counts` 统计，以及 `governance_violations`。检测到 MCP source 发出
`candidate.promoted`/`candidate.rejected`/`release.rolled_back`/`skill.retired`/`merge.completed`/
`split.completed` 等非授权写事件，或 `proposed_by=mcp:*` 的候选 `origin != human` 时列入 violations。
缺失 registry 返回空集合且不创建 DB；损坏 DB 非零退出。

### 资源面

- `resources/list`：返回 active、已 release 且中心源目录存在 `SKILL.md` 的技能，URI `skill://<name>`，`mimeType="text/markdown"`。
- `resources/templates/list`：`skill://{name}` 与 `skill://{name}/{path}`。
- `resources/read`：读取技能目录内 UTF-8 文本文件（单文件 ≤ 256 KiB；拒绝绝对路径、`..`、反斜杠、符号链接逃逸与二进制文件），并追加 `skill.read`（`source="mcp-resource"`）。

读取类工具的事件写入失败只向 stderr 告警，不阻塞读取；`SKILL_REGISTRY_EVENTS=off` 时静默。
提案/优化类操作的事件写入失败会向上返回错误。MCP 事件沿用 `append_shared_event` 共享账本镜像规则，
因此 MCP host 读取技能产生的用量信号会被 `usage report` 的 `search_bias` / `search_priority` 统一统计。

### 错误语义

- 非法 JSON → JSON-RPC `-32700`；非法请求 / 参数 → `-32600` / `-32602`；未知方法 → `-32601`；
  资源不存在、路径非法或工具参数校验失败 → `-32602`（pinned `2026-07-28` 已移除旧 `-32002`）；
  不支持的现代协议版本 → `-32022`。
- 工具业务错误（`ToolError`）与输入模型校验失败 → `CallToolResult` `isError=true`，JSON-RPC 层仍成功，message/findings 可被模型消费。
- 工具输出优先 `structuredContent`（`model_dump(mode="json")`），`content[0].text` 是 `summary()` 生成的文本 fallback。

### 官方 SDK 一致性测试

运行时不新增依赖；`mcp` 官方 Python SDK 只加入 `[dependency-groups].dev`
（当前锁定 `mcp==2.3.0`）。
`tests/test_interop_mcp.py` 的官方 client 一致性用例在 SDK 不可用时以 `pytest.importorskip`
跳过并说明原因；在 dev 环境会真实启动 `mcp serve` 子进程并分别用现代
（`mode="2026-07-28"`）与 legacy（`mode="legacy"`）客户端执行 `tools/list`、
`resources/list`、`resources/templates/list`、`tools/call`、`resources/read`。
其余 MCP 集成测试直接以逐行 JSON-RPC 驱动真实 `mcp serve` 子进程。

已用 `mcp==2.3.0` 在隔离 venv 验证：

- `mode="2026-07-28"` 与现代生命周期：`server/discover`、`tools/list`（10 tools）、
  `resources/list`、`resources/templates/list`、`tools/call(skill_search/skill_read)`、
  `resources/read` 全部成功；事件账本产生 `skill.search`/`skill.read`（`source="mcp"`）与
  `skill.read`（`source="mcp-resource"`）。
- `mode="legacy"` 与 `initialize` 握手（协商为 `2025-11-25`）：同一组调用全部成功；
  测试中据此修正了 legacy SDK 对 `Tool.outputSchema` 必须为 object 的约束——非 object 的
  RootModel 输出 schema 省略 `outputSchema`，仍返回 `structuredContent`。
- 打开 `--enable-propose --enable-optimize` 后，官方客户端成功执行 `skill_propose_candidate`
  （pending candidate，`proposed_by="mcp:<clientInfo>"`）、`skill_optimize`（实验账本 +
  pending candidate + `optimizer.proposed`）与 `skill_pending_list`，当前 release 指针保持不变。

官方客户端调用后运行 `export-otel --source events --otlp-endpoint http://127.0.0.1:<port>/v1/traces`：
3 个事件批次全部 POST 成功、本地输出与收到的批次一致、默认不含 `skill_registry.detail`、
重复导出 ID 完全稳定。

### 真实 MCP host 手工 smoke（本会话实测）

在隔离的临时 `HOME` / project 目录中用 Claude Code `2.1.352` 配置项目级 server 并运行健康检查：

```bash
HOME="$SMOKE/home" claude mcp add --scope project skill-registry \
  -e "PYTHONPATH=$REPO/src" -- "$REPO/.venv/bin/python" \
  -c "from skill_registry.cli import main; raise SystemExit(main())" \
  mcp serve --skills-root "$SMOKE/skills" --repo "$SMOKE/repo" \
  --database "$SMOKE/registry.db" --experiments-db "$SMOKE/experiments.db" \
  --event-log "$SMOKE/events.jsonl"
HOME="$SMOKE/home" claude mcp list
```

输出（节选，已通过 `server/discover` 现代发现与 `initialize` 兼容协商）：

```text
Checking MCP server health…
skill-registry: ... mcp serve --skills-root ... --repo ... - ✔ Connected
```

## ACP harness（`evaluate --harness-protocol acp`）

`AcpHarness` 实现既有 `Harness` 协议，通过 stdio JSON-RPC 2.0 驱动真实 ACP v1 Agent 子进程；
六配置 runner、records、trace、`ingest`/`report`/`compare` 全部复用现有代码。

```bash
uv run skill-registry evaluate ... \
  --harness-protocol acp \
  --harness-command "claude-code-acp" \
  --grader-command "python grader.py" \
  --grader-timeout 120 \
  --acp-permission-policy deny \
  --harness-id claude-code
```

- `--harness-protocol {json,acp}` 默认 `json`，默认行为与既有 `SubprocessHarness` 完全一致。
- `json` 模式下传 `--grader-command` / `--grader-timeout` / `--acp-permission-policy` 直接报参数错误。
- `acp` 模式缺少 `--grader-command` 拒绝运行（`ExecutionError`）；ACP 本身不定义评分，不默认 0/1。
- `--harness-id` 默认取 Agent 命令首项。

每次 `run(HarnessRequest)`：

1. 启动 Agent 子进程（独立 session/process group，stderr 有界缓冲，`cwd = request.workdir or working_directory`）。
2. `initialize`：`clientInfo` 为 `skill-registry/<版本>`，`clientCapabilities` 不声明 `fs/*`、`terminal/*`。
3. `session/new`：`cwd` + `mcpServers: []`（默认不挂外部 MCP）。
4. `session/prompt`：若 `instructions` 非空先放一个 text 块，再放 `prompt` text 块；`metadata` 不注入 prompt，只随 trace 记录。
5. 处理 `session/update` 通知与 Agent 发起的请求：累计最终文本、按 `toolCallId` 去重统计工具调用、捕获 usage；
   `session/request_permission` 按策略应答（`deny` 默认选择拒绝选项并计数；`allow-session` 优先选择
   `allow_once` 选项并在 trace 记录 `permission_allowances` 计数），
   不声明能力的 `fs/*` / `terminal/*` 等请求直接返回 JSON-RPC method-not-found（`-32601`）。
6. 正常结束且 `initialize` 的 `agentCapabilities.sessionCapabilities.close` 存在时，发送
   `session/close`（退出时兼容未声明该能力的 Agent，不发送）；超时、非 JSON、JSON-RPC error、
   非对象 result 等协议失败先显式发送 `session/cancel` 通知，再杀进程组并抛 `HarnessError`，中止 replay。
7. 调用 grader 子进程得到质量与门禁字段。
8. 返回 `HarnessOutcome`。

### Outcome 映射

| 字段 | 来源 |
| --- | --- |
| `success`, `quality`, `regression`, `safety_violation` | grader 输出（`success`/`quality` 必填） |
| `latency_ms` | 发出 `session/prompt` 到收到响应的墙钟毫秒 |
| `tool_calls` | 不同 `toolCallId` 数量 |
| `cost_usd` | grader `cost_usd`，否则 trace usage 中的成本字段，否则 `0.0` |
| `human_interventions` | `0`（被拒绝的权限请求数量记入 trace `permission_denials`；放行次数记入 `permission_allowances`） |
| `trace_ref` | 直接 `run`：`acp/<harness_id>/<task_set_id>/<task_id>`；`evaluate` 六配置变体通过 `variant_scope` 插入配置段：`acp/<harness_id>/<config>/<task_set_id>/<task_id>`，确保同一 run 唯一 |
| `trace_payload` | `{stop_reason, final_text(≤16 KiB), tool_calls:[{name,status}], permission_denials, permission_allowances, usage, metadata}`；仅配置 `--trace-dir` 时落盘 |
| `error` | 不使用；协议失败统一 `HarnessError` |

### Grader 外部 JSON 协议

stdin（单 JSON 对象）：

```json
{"request": "<HarnessRequest>", "acp": {"stop_reason": "end_turn", "final_text": "...", "tool_calls": [], "usage": {}, "duration_ms": 123}}
```

stdout（单 JSON 对象，退出码 0）：

```json
{"success": true, "quality": 0.9, "regression": false, "safety_violation": false, "cost_usd": 0.02, "reason": "ok"}
```

非零退出、超时、非 JSON、非对象或字段不合法（`quality` 不在 0..1 等）均抛 `HarnessError`，replay 中止。
Python 侧契约：`GraderRequest` / `GraderVerdict`。

### 多 grader 聚合

ACP 模式支持重复传入 `--grader-command`（`MultiGrader`）：

```bash
uv run skill-registry evaluate ... --harness-protocol acp \
  --grader-command "python grader-a.py" \
  --grader-command "python grader-b.py"
```

- 每个 grader 都收到同一 `GraderRequest`；任一 grader 进程失败/超时/非法输出即中止 replay。
- 聚合规则：`success = all(success)`；`quality` 为算术平均；`regression` /
  `safety_violation` 任一为真则真；`cost_usd` 为所有非空成本之和（全空则 `None`）；
  `reason` 合并为 `grader-1: ...; grader-2: ...`。

## OTel 导出（OTLP/JSON）

OTel 只导出，不替代本地账本；OTel GenAI semconv 当前为 Development，本实现 pin 到 `1.46.0` 线，
并在模块 docstring 与输出 `resource.attributes["skill_registry.semconv_version"]` 标注 `1.46.0`。

```bash
# 账本事件 -> OTLP/JSON
uv run skill-registry export-otel --source events \
  --event-log ~/.agents/skills/.skill-registry.jsonl \
  --output traces.jsonl [--since 2026-01-01T00:00:00Z] [--include-payload]

# 评估记录 -> OTLP/JSON（自动读取 run 目录 evaluation.meta；可选覆盖 skill/harness/trace-dir）
uv run skill-registry export-otel --source evaluation \
  --records-dir .skill-registry/records --run-id RUN_ID \
  --output traces.json [--skill-name NAME] [--harness-id ID] \
  [--trace-dir .skill-registry/traces] [--include-payload]

# 指标 -> OTLP/JSON（可只用事件账本、评估记录或两者同时）
uv run skill-registry export-otel --source metrics \
  --event-log ~/.agents/skills/.skill-registry.jsonl \
  --records-dir .skill-registry/records --output metrics.json

# 可选：stdlib urllib POST 到 OTLP/HTTP JSON 接收端
uv run skill-registry export-otel --source events \
  --event-log ~/.agents/skills/.skill-registry.jsonl \
  --output - --otlp-endpoint http://127.0.0.1:4318/v1/traces
```

- `--source events` 的 `--event-log` 可省略，默认按 `SKILL_REGISTRY_EVENTS` 或
  `--skills-root/.skill-registry.jsonl` 解析；`SKILL_REGISTRY_EVENTS=off` 时非零退出并提示禁用。
- `--source metrics` 至少需要 `--event-log` 或 `--records-dir` 之一；输出
  `ExportMetricsServiceRequest`（`resourceMetrics`/`scopeMetrics`/`metrics`）：
  - 事件指标（cumulative sum）：`skill_registry.skill.reads`、`skill_registry.skill.searches`、
    `skill_registry.lifecycle.events`，按 skill/source/event 维度聚合，时间取事件最小/最大值；
  - 评估指标：`skill_registry.eval.quality`（gauge 均值）、`skill_registry.eval.success_rate`
    （gauge）、`skill_registry.eval.requests`（sum）、`skill_registry.eval.cost_usd`（sum），
    按 model/config/task_set/evaluator/agent（及可用时 skill.name）分组；
  - 默认脱敏：不导出 detail/query/cwd/prompt/final_text；重复导出字节稳定。
- semconv 版本策略：`--semconv-version` 默认且当前唯一支持 `1.46.0`（Development 线，实验性映射），
  不支持版本在校验阶段报错；升级需同步更新映射、golden fixtures 与文档，不静默改属性名。
- 输出：每个输入项一个 `ExportTraceServiceRequest` JSON 批次。`.json` 后缀写单文件 JSON 数组，其余写 JSONL；
  `--output -` 写 stdout。
- 映射：
  - 评估 case → `invoke_agent <agent>` span（kind CLIENT），属性含 `gen_ai.operation.name=invoke_agent`、
    `gen_ai.agent.name` / `gen_ai.request.model`、`skill_registry.task_set.id`、`skill_registry.evaluator.id`、
    `skill_registry.skill.name`（来自 run 目录 sidecar `evaluation.meta` 或 `--skill-name`，缺失时省略）、
    `skill_registry.skill.version`（有则写）、
    `skill_registry.eval.{success,quality,cost_usd,latency_ms,tool_calls,human_interventions,regression,safety_violation}`；
    `gen_ai.agent.name` 优先级为 `--harness-id` / sidecar `harness_id` / `acp/<harness_id>/...` trace_ref 推导 /
    `model_id` 回退；trace payload 的 `trace_dir` 可直接由 sidecar 提供，`--trace-dir` 可覆盖。
    trace_payload 的 `tool_calls` → 子 span `execute_tool <tool>`（`gen_ai.operation.name=execute_tool`、`gen_ai.tool.name`），
    usage 有则写 `gen_ai.usage.input_tokens` / `output_tokens`。
    usage 形状边界：只映射非负整数 token 字段（`input_tokens`/`inputTokens`、
    `output_tokens`/`outputTokens`）；布尔、字符串、负数与其它形状（例如 DSH 的上下文窗口
    `{size, used}`）不臆造为 token 用量，成本只来自已有 cost 字段。
  - 账本 `skill.read` → `skill.read` span（不用 gen_ai 操作名），属性含 `skill_registry.event`、`skill.name`、`device`、`source`。
  - 账本 `skill.search` → `skill.search` span，属性含 query 长度与 SHA-256（默认不导出原文）、hits 数、top hit、`usage_weight`。
  - 其它生命周期事件 → `skill-registry.lifecycle` span，属性含 `skill_registry.event`、skill、version、reviewer（有则写）。
- 脱敏默认开启：不导出 prompt / final_text / detail / cwd；`--include-payload` 才写 `skill_registry.detail`
  （评估 trace payload 写 `skill_registry.final_text`）。账本与 OMP hook 行为不变。
- ID 幂等：`traceId` / `spanId` 由事件键（含事件时间/device/data）或评估记录 run/case/config 键哈希派生，
  重复导出同输入产生相同 ID，collector 可按 ID 去重。
- 规范一致性：`tests/fixtures/otel_events_golden.json` 与 `otel_evaluation_golden.json` 固定完整
  OTLP/JSON 批次，测试逐字段校验 span kind（CLIENT=3 / INTERNAL=1）、resource attrs
  （`service.name`、`skill_registry.semconv_version=1.46.0`）、事件/评估 attrs、status code 与
  JSON 字段类型，并验证重复导出字节稳定。
- 失败语义：输入缺失/损坏、输出写入失败、POST 失败均非零退出并打印 stderr；导出是独立后处理，不影响 `evaluate`。
- `evaluate --records-dir` 会在 run 目录写非 JSONL 的 `evaluation.meta` 元数据 sidecar（`skill_name`、`harness_id`，
  可选 `trace_dir`），不改变既有 case JSONL 模型与 schema，也不会被 analytics ingest 扫描。

## 只读发现元数据（P5：A2A Agent Card / MCP `server.json`）

`interop/agent_card.py` 提供只读发现导出；不包含 A2A 任务服务端、远程审批或任何注册表写操作。

```bash
# A2A v1.0 Agent Card：列出 active、已 release 且中心源目录存在 SKILL.md 的技能
uv run skill-registry mcp agent-card \
  --skills-root ~/.agents/skills \
  --database .skill-registry/registry.db \
  --url local://skill-registry \
  --output agent-card.json

# MCP Registry 风格的 server.json 元数据参考（stdio transport）
uv run skill-registry mcp server-json --output server.json
```

- `A2AAgentCard`：`protocolVersion="1.0"`、`capabilities` 全部为 `false`（无 streaming / push / state history）、
  `defaultInputModes` / `defaultOutputModes` 为 `["text/plain"]`，`url` 默认 `local://skill-registry` 仅作本地标识；
  `skills[]` 按 `id` 排序，字段为 `id` / `name` / `description` / `tags` / `examples`。
- `McpServerMetadata`：`schemaVersion="2025-09-29"`（MCP Registry 参考格式）、`name="io.github.lanshi17/skill-registry"`、
  `version` 与包版本一致、`packages[0]` 为 `{registryType:"pypi", identifier:"skill-registry", version, transport:{type:"stdio"}}`。
- 只读语义：缺失 registry/技能目录时返回空 `skills` 且不创建数据库；损坏 registry 以错误退出并写 stderr；
  `--output -` 或省略 `--output` 写 stdout，其余写文件并打印 `written: <path>`。
- 字段边界校验：`A2AAgentCard.url` 必须是非空绝对 URI（scheme + authority，且不含空白）；
  `McpServerMetadata.name` 必须是 `namespace/name` 形态；`version` 与 package `version` 使用
  SemVer；未知字段一律 `extra="forbid"` 拒绝。

## 安全边界

- MCP 不暴露任何发布/审批/合并/同步动作；写工具最多产生 pending candidate。
- MCP 优化命令只来自启动参数；`task_set` 必须位于 `--skills-root` 内。
- 技能文件读取与资源读取限制在 `<skills-root>/<name>/` 内（解析路径 + 根包含校验 + 256 KiB 上限 + UTF-8）。
- ACP 不声明文件/终端客户端能力；权限默认拒绝，无交互放行；超时/协议错误杀进程组中止 replay。
- 遥测默认脱敏，账本仍为本地真相源。
- P5 元数据仅只读导出，不提供 A2A 任务端点、远程审批或发布路径。

## 测试

```bash
uv run pytest -q tests/test_interop_tools.py tests/test_interop_mcp.py \
  tests/test_interop_acp.py tests/test_interop_otel.py tests/test_interop_agent_card.py
uv run pytest -q tests/interop/  # DSH ACP 真实 server 测试（缺 DSH 时 skip）；real_smoke 默认 skip
uv run pytest -q tests/test_sample_assets.py   # 默认 json harness 路径回归
uv run ruff check . && uv run mypy src tests
scripts/verify.sh                    # ruff + mypy + pytest + coverage
SKILL_REGISTRY_REAL_SMOKE=1 \
  uv run python scripts/interop_smoke.py --report .skill-registry/real-smoke.json
```

覆盖：工具契约与路径/大小/软事件失败、MCP 只读/写模式与逐行 JSON-RPC、`resources/*`、
fake ACP agent 的正常/权限拒绝/会话放行/超时/提前退出/协议错误/evaluate 全链路、
grader 失败语义、OTel golden 字段/默认脱敏/`--include-payload`/ID 稳定/本地 OTLP collector POST/损坏输入。
真实 MCP host smoke 已记录于上节。

### 真实运行时与凭据门控测试矩阵

- `tests/interop/test_dsh_acp.py`：真实 DSH ACP server（本地 OpenAI-compatible mock provider
  生成 tool_call/`session/update`/权限请求）覆盖 `DENY` 与 `ALLOW_SESSION`、
  `tool_call` 去重、usage、超时取消与进程清理、六配置 evaluate → `ingest` → `report` → `compare`；
  缺 node/DSH 时 skip。
- `tests/interop/test_real_smoke.py`（marker `real_smoke`）：需显式
  `SKILL_REGISTRY_REAL_SMOKE=1`；检查 Claude Code/Codex MCP 实际 tool call（事件账本与 usage
  report）、DSH ACP 真实 provider replay（需 `DEEPSEEK_API_KEY`）；本地 OTLP collector POST
  不需要外部凭据但仍受门控。缺凭据时 pytest.skip 并列出全部缺失项。
- `scripts/interop_smoke.py`：一键运行上述矩阵并输出可审计 JSON；`--check` 只检查缺失项。
- CI 运行 `pytest -m "not real_smoke"`，默认不依赖任何外部凭据；DSH 测试在无 DSH 环境自动 skip。

### 真实 ACP Agent 手工 replay（本会话实测：DSH ACP）

用本机 `dsh-pi` 自带 ACP profile 作为真实 ACP v1 Agent，启动本地 OpenAI-compatible
mock provider（因环境没有外部模型 API key，模型路由为 `local-mock/mock-model`），
通过 `AcpHarness` 单任务冒烟与 `evaluate --harness-protocol acp` 六配置全链路均成功：

```bash
# 真实 ACP Agent 进程（DSH profile acp，附本地 provider patch）
node "$DSH_INSTALL_DIR/lib/bin.js" --profile acp \
  --patch "$SMOKE/acp.patch.yml"

# evaluate 六配置，harness-id=dsh-acp，task set=medical-qa-v3，skill=medical-literature
skill-registry evaluate ... --harness-protocol acp \
  --harness-command "node $DSH_INSTALL_DIR/lib/bin.js --profile acp --patch $SMOKE/acp.patch.yml" \
  --harness-id dsh-acp --grader-command "python real_grader.py" \
  --records-dir "$SMOKE/records" --run-id dsh-acp-real \
  --trace-dir "$SMOKE/traces"
```

实测结果：单任务 `AcpHarness.run` 返回 `stop_reason=end_turn`、`final_text=READY`、
usage `{size:8192, used:12212}`；六配置 `evaluate` 输出 quality/success 全 `1.000`，
6 个配置各自写入 trace、records 与 `evaluation.meta`，trace_ref 唯一。
另用 `@agentclientprotocol/claude-agent-acp` 实测 `initialize`/`session/new` 成功，
`session/prompt` 因无 Claude 登录凭据返回 `Authentication required` 并按协议中止为
`HarnessError`（失败路径验证通过，未产出残缺对比）。
