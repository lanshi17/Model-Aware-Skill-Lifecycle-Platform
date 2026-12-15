# Model-Aware Skill Lifecycle Platform

统一管理版本化 Agent Skills 与 Workflows：资产入库、候选评审、发布回滚、跨 Agent 分发、检索路由、事件账本与用量信号，以及模型升级时的六配置评估。

## 核心能力

- **统一技能库**：默认管理 `~/.agents/skills/`，以本地事件账本 `~/.agents/skills/.skill-lifecycle.jsonl` 记录安装变化、读取、搜索、导入、晋升、回滚与退役。
- **发布门禁**：`sync --apply` 把新增/变更技能暂存为 pending candidate；`approve` 通过后才发布；`retire` 保留 release 历史和内容以便审计与回滚。
- **多 Agent 分发**：`agents status` / `agents sync` 只把 registry 中 active 且有 released revision 的技能链接到 Claude Code、Codex、OpenCode 技能根；清理悬空/过期符号链接，不覆盖真实目录。
- **检索与用量**：`search` 提供 BM25 技能检索并可混入 usage signals；`usage report` 合并事件账本与可选设备分片；`usage migrate` 把旧 skill-usage 记录折叠进生命周期事件账本。
- **事件 hook**：`events install-hook` 安装 post-tool `skill.read` hook，仅记录本地 `read skill://<name>` 事件，不阻塞工具调用。
- **资产管理**：Skill / Workflow / Model 注册表、Git 内容仓库与版本 tag、Core+Adapter 解析、merge/split 计划、独立审批与审计回滚。
- **执行与进化**：外部 harness 回放、六配置升级比较、优化器 subprocess 适配、trace payload 持久化、候选项暂存。
- **评估分析**：评估记录 ingest、隔离与冲突检测、同模型 lift、跨模型 quality/cost/p95 比较、bootstrap、敏感性与 Markdown/CSV 报告。

## 快速开始

```bash
uv sync

# 统一技能库
uv run skill-lifecycle sync --dry-run --json
uv run skill-lifecycle sync --apply --json
uv run skill-lifecycle approve NAME VERSION --reviewer REVIEWER --reason "..."
uv run skill-lifecycle retire NAME --reviewer REVIEWER --reason "..."

 # 跨 Agent 链接
 uv run skill-lifecycle agents status --json
 uv run skill-lifecycle agents sync --dry-run --json
 uv run skill-lifecycle agents sync --json

 # 自动发现与审计
 uv run skill-lifecycle discover --json
 uv run skill-lifecycle audit --json
 uv run skill-lifecycle audit --strict

# 统计可视化（自包含 HTML + 复杂组图）
uv run skill-lifecycle visualize --output .skill-lifecycle/dashboard.html

# 路由、事件与用量
uv run skill-lifecycle search "QUERY" --top 5 --usage-aware --json
uv run skill-lifecycle events summary --json
uv run skill-lifecycle usage report --missing --sort usage_score --json
uv run skill-lifecycle usage migrate --dry-run --json

# 样例资产与评估
uv run skill-lifecycle validate skills/medical-literature
uv run skill-lifecycle evaluate --help
uv run skill-lifecycle ingest --help
uv run skill-lifecycle report --help
```

## 架构

- `src/skill_lifecycle/domain/`：无框架依赖的模型、解析器、发布状态机、合并/拆分与 workflow DAG 校验。
- `src/skill_lifecycle/spec/`：`SKILL.md`、bundle、adapter 与 workflow JSON 校验。
- `src/skill_lifecycle/storage/`：Git 内容仓库、内存/SQLite 注册表、目录 trace store。
 - `src/skill_lifecycle/installed.py`：扫描安装技能目录并生成生命周期事件、暂存候选。
 - `src/skill_lifecycle/agents.py`：发现 Agent 技能根并对已发布技能执行符号链接协调。
 - `src/skill_lifecycle/discovery.py`：跨中心库与 Agent 根自动发现技能、识别链接/未托管/重复项。
 - `src/skill_lifecycle/audit.py`：审计文件、发布内容哈希、Agent 链接、hook、事件账本与遗留工件。
 - `src/skill_lifecycle/visualization.py`：生成自包含 HTML 仪表盘与六面板复杂组图，汇总用量、活跃度、Agent 分发、管理状态与审计结果。
- `src/skill_lifecycle/events.py`、`usage.py`、`routing.py`：事件账本、用量迁移/统计与 BM25 检索。
- `src/skill_lifecycle/execution/`、`optimization/`、`analytics/`：回放、优化器适配与分析报告。
- `src/skill_lifecycle/cli.py`：`skill-lifecycle` 命令行入口。

## 验证

```bash
uv run ruff check .
uv run mypy src tests
uv run pytest -q
```

详细评估分析说明见 `docs/evaluation-analytics.md`。
