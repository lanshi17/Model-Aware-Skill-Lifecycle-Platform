# SkillRegistry

![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![Local-first](https://img.shields.io/badge/local--first-yes-0ea5e9)
![Approval-gated](https://img.shields.io/badge/approval-gated-16a34a)
![Multi-Agent](https://img.shields.io/badge/multi--agent-Claude%20%7C%20Codex%20%7C%20OpenCode%20%7C%20AgentScope-7c3aed)

**把散落在不同 Agent 里的 Skills，变成可版本化、可评估、可分发、可自进化的统一技能资产。**

统一管理 `~/.agents/skills/`，把 Skill / Workflow / Model 的版本、审批、发布、回滚、检索、用量、审计和评估串成一条可审计的生命周期。让 Claude Code、Codex、OpenCode、AgentScope 和 OMP 等兼容 Agent 共享同一套能力底座，让每次技能变更都先过回放与审批；用量、回放与评估信号再驱动外部优化器提出下一版候选，形成审批门禁下的自进化闭环。

采用三层结构：**Management Platform（自研）** 管理 Skill / Workflow / Model、Adapter Resolver 与 Evolution Orchestrator；**Microsoft AgentOpt（复用）** 提供技能分析、优化、生成与评价器优化；**Execution Runtime（复用）** 接入 Claude Code、Codex、OpenCode、AgentScope 及其他兼容 Agent。

![SkillRegistry Dashboard](docs/assets/dashboard.svg)

## 为什么需要它

- **技能库正在分裂**：每个 Agent 一个目录，手动复制、版本漂移、重复技能越来越多，没人知道哪份才是最新。
- **发布缺少门禁**：一个 Prompt 或 Skill 的改动可能悄悄降低成功率；没有回放、审批、回滚，线上行为不可控。
- **模型升级缺少依据**：换模型后，旧 Skill 还有多少价值？Core 是否足够？Adapter 和优化 Workflow 谁更好？需要数据而不是感觉。
- **用量与搜索彼此割裂**：哪些技能正在被调用、哪些被搜索命中、哪些是僵尸技能，应该成为检索排序和优化的输入。
- **能力不会自动进化**：模型、任务和用量持续变化，Skill 需要把反馈变成候选、把候选交给回放和审批，才能稳定地越用越好。

平台把这些问题收敛成一个本地优先、Git 可版本化、审批驱动的工作流。

## 三层结构

本平台与 Microsoft 无隶属关系；Microsoft AgentOpt 系列作为外部能力复用，而不是复制实现。以下是目标架构与复用边界，当前实现状态见本节末尾。

### Layer 1 · Management Platform（自研）

| 组件 | 职责 |
| --- | --- |
| Skill Manager | Skill CRUD / Merge / Split |
| Workflow Manager | 工作流管理与组合 |
| Model Manager | 模型版本与能力画像 |
| Adapter Resolver | Core + Model Adapter |
| Evolution Orchestrator | 统一调用 AgentOpt 项目，管理实验、审批和发布 |

### Layer 2 · Microsoft AgentOpt（复用）

| 项目 | 职责 |
| --- | --- |
| [SkillLens](https://github.com/microsoft/SkillLens) | 技能分析 |
| [SkillOpt](https://github.com/microsoft/SkillOpt) | 技能优化 |
| [Resource2Skill](https://github.com/microsoft/Resource2Skill) | 技能生成 |
| [EvalOpt](https://github.com/microsoft/EvalOpt) | 评价器优化 |

补充：SkillOpt-Sleep 负责离线经验回放（由 `SkillOpt` 仓库内的 `skillopt-sleep` 提供）；FreeHand 负责 Harness 对照；EnvOpt 暂不接入主链路。

#### Microsoft AgentOpt 上游子模块

Microsoft AgentOpt 仓库通过 Git submodules 固定在 `third_party/microsoft-agentopt/`：

| 子模块路径 | 上游仓库 | 用途 |
| --- | --- | --- |
| `third_party/microsoft-agentopt/SkillLens` | `microsoft/SkillLens` | 技能分析 |
| `third_party/microsoft-agentopt/SkillOpt` | `microsoft/SkillOpt` | 技能优化；含 `skillopt-sleep` 离线经验回放 |
| `third_party/microsoft-agentopt/Resource2Skill` | `microsoft/Resource2Skill` | 技能生成 |
| `third_party/microsoft-agentopt/EvalOpt` | `microsoft/EvalOpt` | 评价器优化 |
| `third_party/microsoft-agentopt/EnvOpt` | `microsoft/EnvOpt` | 环境优化（暂不接入主链路） |
| `third_party/microsoft-agentopt/FreeHand` | `microsoft/FreeHand` | Harness 对照 |

首次克隆时执行 `git clone --recurse-submodules ...`，已有仓库执行：

```bash
git submodule update --init --recursive --depth 1
```

### Layer 3 · Execution Runtime（复用）

Claude Code · Codex · OpenCode · AgentScope · 其他兼容 Agent；Agent Skills · MCP · Tools。

上游源码通过 Git submodules 内置在 `third_party/microsoft-agentopt/`；平台自身发行包仍只包含 `src/skill_registry`，不把上游 Python 包装入依赖图。具体优化器/评估器 wrapper 仍通过外部命令接入，子模块源码可供本地包装器复用。

### 当前实现状态

| 范围 | 状态 |
| --- | --- |
| Layer 1 · Skill Manager / Workflow Manager / Model Manager / Adapter Resolver | **已实现**：导入、校验、版本、审批、回滚、merge/split、workflow 与 model 管理、Core + Adapter 解析 |
| Layer 1 · Evolution Orchestrator | **已实现**：`EvolutionOrchestrator` 管理实验记录、外部组件调用、独立审批与发布；`evolution` CLI 已暴露完整流程 |
| Layer 2 · SkillOpt / SkillOpt-Sleep | **已内置子模块 + 外部适配**：`third_party/microsoft-agentopt/SkillOpt`；`SkillOptOptimizer` / `SkillOptSleepOptimizer` 与 `evolution optimize`；wrapper 需外部传入命令 |
| Layer 2 · SkillLens / Resource2Skill / EvalOpt | **已内置子模块 + 外部适配**：对应目录均在 `third_party/microsoft-agentopt/`；`SkillLensAnalyzer` / `Resource2SkillGenerator` / `EvalOptOptimizer` 及对应 CLI 实验命令 |
| Layer 2 · FreeHand | **已内置子模块 + 外部接口**：`third_party/microsoft-agentopt/FreeHand`；`FreeHandHarness` 复用 `SubprocessHarness` JSON 协议（需外部 wrapper） |
| Layer 2 · EnvOpt | **按设计不接入主链路**：源码已作为子模块内置在 `third_party/microsoft-agentopt/EnvOpt` |
| Layer 3 · Claude / Codex / OpenCode / AgentScope | **已实现技能根管理**：运行态 profile、技能根发现与 symlink 同步；真实执行仍由外部 harness 提供 |
| Layer 3 · MCP / Tools | **已实现 MCP server（stdio）**：`skill-registry mcp serve` 暴露只读 tools/resources，写工具需显式 `--enable-propose` / `--enable-optimize` 且只产生 pending candidate；不内置 MCP 客户端或工具执行器，真实执行仍由外部 harness / ACP Agent 提供 |
| 全自动事件驱动 | **已实现**：`InotifyWatcher` 监听技能库变化，`AutomationEngine` 自动执行同步、审批策略、回填、Agent 链接与可选候选评估 |

## 实机演示

下面不是 UI mockup，而是从本地真实技能库执行的 CLI 实录：`agents status → audit → search --usage-aware → usage report → visualize`。

![CLI live demo](docs/assets/cli-demo.gif)

- 终端演示视频：[docs/assets/cli-demo.mp4](docs/assets/cli-demo.mp4)
- 六面板复合看板：[docs/assets/dashboard.svg](docs/assets/dashboard.svg)

## 核心能力

| 能力域 | 说明 | 常用命令 |
| --- | --- | --- |
| 统一技能库 | 扫描 `~/.agents/skills/`，把安装变化写入事件账本并暂存为 pending candidate；`list --json` 提供脚本可读的完整记录 | `sync --dry-run` / `sync --apply` / `list --json` |
| 发布与回滚 | 手动模式必须经独立审批；自动化模式使用配置的 reviewer 策略；回滚保留历史与审计记录；退役不删除内容 | `approve` / `rollback` / `retire` / `diff` |
| 多 Agent 分发 | 向 Claude Code、Codex、OpenCode、AgentScope 等已存在技能根链接 active 且已 release 的技能，自动清理悬空链接 | `agents status` / `agents sync` |
| 自动发现与审计 | 发现中心库、Agent 根中的 managed / linked / unmanaged / broken / duplicate 技能；检查内容漂移、链接、hook、账本与遗留工件 | `discover` / `audit --strict` |
| 检索与用量 | BM25 检索可融合 usage signals；事件账本记录 `read` / `search` / 生命周期变化；多设备共享账本支持环境变量或技能库内 `.skill-registry-shared/` 自动发现，拉取后由 post-merge hook 自动刷新；`events sync` 回补并提交推送分片，并按 `<!-- skill-registry:usage:start/end -->` 标记刷新 README 使用统计与 `assets/dashboard.svg`，`events install-timer` 安装定时同步；支持旧 usage 迁移 | `search` / `usage report` / `usage migrate` / `events share` / `events sync` / `events install-timer` |
| 统计可视化 | 自包含 HTML 仪表盘或独立 SVG 复杂组图，汇总用量、活跃度、Agent 分布、管理状态与审计结果 | `visualize` |
| 资产与工作流 | Skill / Workflow / Prompt / Model 注册表、Git 内容仓库与版本 tag、Core+Adapter 解析、merge/split 计划与依赖校验；Prompt 资产使用 `prompts/<name>/PROMPT.md` bundle | `workflow` / `prompt` / `model` / `merge` / `split` |
| 发布回填 | 将已发布技能内容写回中心技能库并记录事件；人工审批后无需运行完整自动化周期 | `materialize` |
| 执行与进化 | 外部 harness 回放、六配置模型升级比较、优化器 subprocess 协议、外部提案直接暂存（`evolution stage`，支持 skill/workflow/prompt）、trace payload 持久化；优化结果只写 pending candidate | `evaluate` / `optimize` / `evolution stage` |
| 进化编排 | 统一调用 SkillOpt / SkillOpt-Sleep / SkillLens / Resource2Skill / EvalOpt 外部适配器，记录实验、审批与发布 | `evolution optimize` / `analyze` / `generate` / `optimize-evaluator` / `decide` |
| 事件驱动自动化 | inotify 监听 `~/.agents/skills/`；自动 sync → 审批策略 → 回填中心库 → Agent 链接；支持可选外部候选评估门禁 | `automation run` / `watch` / `install-service` |
| 通用协议接入 | MCP stdio server（只读 tools + resources，写工具仅产生 pending candidate；可选 task-set 白名单根）；ACP v1 harness 驱动真实 Agent 执行 `evaluate`（强制/可聚合多 grader）；事件账本、评估记录与指标导出 OTLP/JSON（默认脱敏、ID 幂等、semconv 版本校验）；只读 A2A Agent Card、MCP Registry `server.json` 与 MCP 治理审计报告 | `mcp serve` / `mcp governance-report` / `mcp agent-card` / `mcp server-json` / `evaluate --harness-protocol acp` / `export-otel` |
| 评估分析 | 评估记录 ingest、隔离与冲突检测、同模型 lift、跨模型 quality/cost/p95、bootstrap、敏感性与报告 | `ingest` / `report` / `compare` |

## 快速开始

前置：Python 3.11+、[uv](https://docs.astral.sh/uv/)、Git。

```bash
git clone --recurse-submodules https://github.com/lanshi17/SkillRegistry.git
cd SkillRegistry
# 已有克隆补充子模块：git submodule update --init --recursive --depth 1
uv sync

# 可选：安装为全局命令，之后可直接运行 skill-registry
uv tool install --editable .

# 验证内置的真实样例 Skill
uv run skill-registry validate skills/medical-literature

# 生成自包含 HTML 看板
uv run skill-registry visualize --output .skill-registry/dashboard.html

# 查看可复用的 AgentOpt 组件与执行运行时
uv run skill-registry agentopt list
uv run skill-registry runtimes list
```

## 自进化实验

`evolution` 命令组把 AgentOpt 家族外部工具统一纳入实验、审批和发布流程；实验记录保存在
`.skill-registry/experiments.db`（可用 `--experiments-db` 覆盖）。

```bash
# SkillOpt / SkillOpt-Sleep 优化实验：只暂存 pending candidate
uv run skill-registry evolution optimize medical-literature \
  --component skill-opt \
  --optimizer-command "python path/to/skillopt-wrapper.py"

# SkillLens 技能分析实验
uv run skill-registry evolution analyze medical-literature \
  --lens-command "python path/to/skilllens-wrapper.py" --json

# Resource2Skill 生成新 Skill，暂存为 pending candidate
uv run skill-registry evolution generate new-skill --version 0.1.0 \
  --resource notes.md \
  --generator-command "python path/to/resource2skill-wrapper.py"

# EvalOpt 评价器优化实验
uv run skill-registry evolution optimize-evaluator \
  --task-set path/to/task-set \
  --evaluator-spec evaluator-spec.json \
  --evalopt-command "python path/to/evalopt-wrapper.py"

# 外部已生成提案直接暂存为 pending experiment（不经过外部 wrapper 进程）
uv run skill-registry evolution stage medical-literature \
  --kind skill --files-dir path/to/candidate   --rationale "Raise quality." --optimizer-id dsh-pi-evolution --json

# Prompt / 系统提示词资产：同样走版本、实验、审批与回滚
uv run skill-registry prompt import path/to/dsh-pi-persona --version 0.1.0 \
  --approve --reviewer reviewer
uv run skill-registry prompt files dsh-pi-persona --json
uv run skill-registry prompt list --database .skill-registry/registry.db

# 查看实验并执行独立审批门禁
uv run skill-registry evolution list --json
uv run skill-registry evolution show <experiment-id> --json
uv run skill-registry evolution decide <experiment-id> --reviewer <name>
```

上游 SkillLens / SkillOpt / Resource2Skill / EvalOpt / SkillOpt-Sleep / FreeHand 的具体 wrapper
仍由外部提供；`skill-registry` 负责 JSON 协议、实验记录、候选校验、回放评估、审批与发布。
详见 [docs/evolution-orchestrator.md](docs/evolution-orchestrator.md)。

## 全自动事件驱动

`skill-registry automation` 提供事件驱动的自动闭环：

```bash
# 执行一次同步/审批/回填/Agent 链接
skill-registry automation run --json

# 监听文件系统事件，持续自动协调
skill-registry automation watch --json

# 安装并启用 systemd 用户服务（也由 scripts/bootstrap.sh 默认安装）
skill-registry automation install-service --json
```

自动化周期执行：

1. 通过 Linux inotify 递归监听 `--skills-root`（忽略 `.git`、`.archive`、共享账本目录等）。
2. 扫描已安装技能变化并暂存 pending candidate。
3. 默认使用 `skill-registry-automation` reviewer 执行自动审批策略；可用 `--no-auto-approve` 恢复人工审批门禁。
4. 删除已安装技能目录时默认自动退役；可用 `--no-auto-retire` 关闭。
5. 将 released 内容回填到中心技能库目录，并执行 `agents sync` 维护 Claude/Codex/OpenCode/AgentScope 链接。
6. 可选 `--candidate-evaluator-command "CMD"` 在审批前调用外部候选评估器：stdin 接收 JSON 请求，stdout 返回 `{"approved": true|false, "reason": "..."}`；失败或未通过会阻止/拒绝发布。

所有自动动作均可通过 `--no-materialize`、`--no-sync-agents` 等开关拆解；完整评估协议见
[docs/evolution-orchestrator.md](docs/evolution-orchestrator.md)。

## 全新机器一句话安装

新电脑只需运行一条命令：自动克隆平台与技能库、安装 `skill-registry` CLI、读取 hook、Agent 链接和定时同步 timer，并完成首次发布：

```bash
curl -fsSL https://raw.githubusercontent.com/lanshi17/SkillRegistry/master/scripts/install.sh | bash
```

默认安装平台到 `~/.local/share/skill-registry`、技能库到 `~/.agents/skills`，并默认每 12 小时定时上传同步共享账本。可用环境变量 `SKILL_REGISTRY_PLATFORM_DIR` / `SKILL_REGISTRY_SKILLS_ROOT` / `SKILL_REGISTRY_SKILLS_REPO` 覆盖路径与仓库地址；需要传参时用 `| bash -s -- --reviewer YOUR_NAME`（`--no-sync-timer` 可关闭定时器，`--sync-interval-seconds` 可调整周期）。

## 仓库内手动初始化

仓库自带 `scripts/bootstrap.sh`，会在仓库根目录创建 `.skill-registry/` 运行态。已被平台接管的技能库克隆到新机器后，默认执行即可完成初始化：

```bash
git clone --recurse-submodules https://github.com/lanshi17/SkillRegistry.git
cd SkillRegistry
git clone <skills-library-url> ~/.agents/skills

# 安装 CLI、扫描克隆的技能库、发布初始候选、安装 hook、链接 Agent 根、发现并审计
scripts/bootstrap.sh

# 自定义 reviewer
scripts/bootstrap.sh --reviewer YOUR_NAME
```

行为说明：

- 首次初始化（registry 不存在或为空）会自动审批本次 `sync --apply` 暂存的候选，使已接管技能库在克隆后直接恢复为 released 并分发到已安装的 Agent 根。
- registry 已有记录时，脚本默认只暂存本次变更；事件驱动 automation 服务启用后，后续变更由配置的自动审批策略处理，也可用 automation 的 `--no-auto-approve` 保留人工门禁。
- 使用 `--no-approve`（或 `--stage-only`）可在首次初始化时也保留人工审批门禁。
- 自动审批记录的 reviewer 默认为 `$SKILL_REGISTRY_REVIEWER` 或 `$USER`。

平台统一管理技能库自举脚本：`scripts/bootstrap.sh` 会调用
`skill-registry library install-bootstrap --sync-repo` 把可移植启动器写入
`<skills-root>/bootstrap.sh`；若技能库本身是 Git 仓库，init 会自动拉取（工作区干净时）、
只提交该启动器变更并推送到上游分支（可用 `--no-repo-sync` 关闭）。
设置 `SKILL_REGISTRY_SKILLS_REPO` 可在技能库根目录缺失或为空时自动克隆技能库仓库。
手动刷新可运行
`uv run skill-registry library install-bootstrap --skills-root ~/.agents/skills --sync-repo`。
如果新机器只拉取了技能库，可在技能库根目录直接运行 `./bootstrap.sh`，它会自动克隆本平台并执行上述初始化。

接管你现有的技能库（默认 `~/.agents/skills/`）：

```bash
# 1. 查看并暂存安装目录变化
uv run skill-registry sync --dry-run --json
uv run skill-registry sync --apply --json

# 2. 审批并发布候选版本
uv run skill-registry approve SKILL_NAME 0.1.0 --reviewer YOUR_NAME --reason "initial import"

# 3. 分发到 Claude / Codex 技能根并安装读取 hook
#    已配置共享账本时，install-hook 会自动安装定时上传同步 timer
uv run skill-registry agents status --json
uv run skill-registry agents sync --json
uv run skill-registry events install-hook

# 4. 发现、审计与可视化
uv run skill-registry discover --json
uv run skill-registry audit --strict --json
uv run skill-registry visualize --output .skill-registry/dashboard.html
```

## 架构

![Architecture](docs/assets/architecture.svg)

- **Layer 1 · Management Platform（自研）**：Skill Manager（CRUD / Merge / Split）、Workflow Manager、Model Manager、Adapter Resolver（Core + Model Adapter）、Evolution Orchestrator（统一调用 AgentOpt 项目，管理实验、审批和发布）。
- **Layer 2 · Microsoft AgentOpt（复用）**：SkillLens 技能分析、SkillOpt 技能优化、Resource2Skill 技能生成、EvalOpt 评价器优化；SkillOpt-Sleep 负责离线经验回放；FreeHand 负责 Harness 对照；EnvOpt 暂不接入主链路。
- **Layer 3 · Execution Runtime（复用）**：Claude Code、Codex、OpenCode、AgentScope 及其他兼容 Agent；Agent Skills、MCP、Tools。`Harness` / `SubprocessHarness` 负责外部执行、任务集加载、回放聚合与六配置升级比较。
- **自进化闭环**：用量 / 回放 / 评估信号 → `Optimizer` 协议与 `SubprocessOptimizer` 请求 → 外部优化器提案 → 校验、回放与审批策略（手动独立审批或 automation reviewer + 可选候选评估器）→ 发布新版；外部优化器不能绕过审批策略直接发布。
- **可观测面**：本地事件账本、自动发现、审计、BM25 + usage-aware 检索、统计看板。
- **存储面**：Git 内容仓库与版本 tag、SQLite/内存元数据注册表、目录型 `TraceStore`。

## 真实内测结果

以下数据来自本机真实技能库的一次完整接管与清理：

| 指标 | 结果 |
| --- | --- |
| 管理技能 | **35** 个 active released 技能（版本 `0.1.0`） |
| Agent 分发 | Claude **35/35**、Codex **35/35**，0 broken / 0 conflict |
| 历史读取 | **276** 次读取 · 34 个被读取技能 · 3 台设备 · 7 次检索 |
| 自动发现 | **105** 个发现项，覆盖中心库与 Agent 根（35 managed） |
| 审计结果 | `warn`：0 errors / 1 warning（遗留 `.skill-usage.jsonl` 工件） |
| 本地验证 | `ruff` / `mypy` 通过；`pytest` 598 passed（3 个 DSH ACP 真机用例需可写 profile 目录） |

## 设计原则

- **发布门禁不可绕过**：`sync --apply`、`optimize`、外部 harness 都只产生候选；手动模式 release 只能由独立审批推进，automation 模式则由配置的 reviewer 策略（可叠加候选评估器门禁）审批。
- **不重复造运行时**：不内置模型 harness 或厂商优化器，只提供可注入的 subprocess JSON 协议。
- **只追加审计，不删除历史**：回滚、退役、合并都保留内容、tag 与 provenance。
- **不拼接 Markdown**：合并/拆分要求作者提供并通过校验的新 bundle，任务集覆盖必须可验证。
- **本地优先**：默认数据在 `~/.agents/skills/` 与 `.skill-registry/`，事件 hook 只记录 `read skill://<name>`，不阻塞调用；多设备共享账本通过 `SKILL_REGISTRY_SHARED_LEDGER` 指向同步目录并按设备分片追加。
- **用量是评审信号，不是自动发布条件**：调用次数、搜索偏向与 usage score 进入检索和优化反馈，最终仍由回放与审批把关。

## 项目结构

| 路径 | 内容 |
| --- | --- |
| `src/skill_registry/domain/` | 无框架依赖的模型、状态机、merge/split、workflow DAG |
| `src/skill_registry/spec/` | `SKILL.md`、adapter、bundle 与 workflow JSON 校验 |
| `src/skill_registry/storage/` | Git 内容仓库、SQLite/内存注册表、目录 trace store |
| `src/skill_registry/execution/` | harness 协议、任务集、回放与六配置升级比较 |
| `src/skill_registry/optimization/` | 优化器协议、subprocess 适配与候选暂存 |
| `src/skill_registry/analytics/` | ingest、隔离、lift、跨模型比较、报告与迁移 |
| `src/skill_registry/events.py` / `usage.py` / `routing.py` | 事件账本、用量迁移/统计、BM25 + usage-aware 检索 |
| `src/skill_registry/installed.py` / `agents.py` / `discovery.py` / `audit.py` | 技能库同步、多 Agent 链接、自动发现与审计 |
| `src/skill_registry/visualization.py` | HTML / SVG 统计看板与六面板复杂组图 |
| `third_party/microsoft-agentopt/` | Microsoft AgentOpt 上游 Git submodules：SkillLens、SkillOpt、Resource2Skill、EvalOpt、EnvOpt、FreeHand |
| `skills/` / `workflows/` | 可运行的真实样例资产与评估任务集 |
| `tests/` | 单元、CLI 与全生命周期样例集成测试 |

## 开发与验证

```bash
uv run ruff check .
uv run mypy src tests
uv run coverage run --branch -m pytest -q
uv run coverage report
```

CI 等价命令对应 `.github/workflows/ci.yml`：`uv sync --locked` → ruff → mypy → pytest + branch coverage（Python 3.11）。覆盖率按项目配置 `fail_under = 95` 作为门禁。

## 文档与样例

- 文档索引：[docs/README.md](docs/README.md)
- 统一技能库运维指南：[docs/unified-skill-library.md](docs/unified-skill-library.md)
- 自进化编排与 AgentOpt 适配：[docs/evolution-orchestrator.md](docs/evolution-orchestrator.md)
- 评估分析细节：[docs/evaluation-analytics.md](docs/evaluation-analytics.md)
- 通用协议接入与真实运行时验收：[docs/interop-protocols.md](docs/interop-protocols.md)
- 合成评估演示：[docs/synthetic-demo.md](docs/synthetic-demo.md)
- 规模验证计时记录：[docs/scale-timing.json](docs/scale-timing.json)
- 仓库开发与契约说明：[AGENTS.md](AGENTS.md)
- 真实样例 Skill：[skills/medical-literature](skills/medical-literature)、[skills/clinical-trial-extraction](skills/clinical-trial-extraction)
- 样例 Workflow：[workflows/clinical-evidence-review/workflow.json](workflows/clinical-evidence-review/workflow.json)
- CLI 总览：`uv run skill-registry --help`
- 统一验证脚本：`scripts/verify.sh`（ruff/mypy/pytest/coverage）；`scripts/interop_smoke.py`（凭据门控真实 MCP/ACP/OTLP 冒烟）
