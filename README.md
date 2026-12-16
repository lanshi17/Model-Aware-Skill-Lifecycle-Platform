# Model-Aware Skill Lifecycle Platform

![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![Local-first](https://img.shields.io/badge/local--first-yes-0ea5e9)
![Approval-gated](https://img.shields.io/badge/approval-gated-16a34a)
![Multi-Agent](https://img.shields.io/badge/multi--agent-Claude%20%7C%20Codex%20%7C%20OpenCode-7c3aed)

**把散落在不同 Agent 里的 Skills，变成可版本化、可评估、可分发的统一技能资产。**

统一管理 `~/.agents/skills/`，把 Skill / Workflow / Model 的版本、审批、发布、回滚、检索、用量、审计和评估串成一条可审计的生命周期。让 Claude Code、Codex、OpenCode 和 OMP 共享同一套能力底座，让每次技能变更都先过回放与审批。

![Skill Library Dashboard](docs/assets/dashboard.svg)

## 为什么需要它

- **技能库正在分裂**：每个 Agent 一个目录，手动复制、版本漂移、重复技能越来越多，没人知道哪份才是最新。
- **发布缺少门禁**：一个 Prompt 或 Skill 的改动可能悄悄降低成功率；没有回放、审批、回滚，线上行为不可控。
- **模型升级缺少依据**：换模型后，旧 Skill 还有多少价值？Core 是否足够？Adapter 和优化 Workflow 谁更好？需要数据而不是感觉。
- **用量与搜索彼此割裂**：哪些技能正在被调用、哪些被搜索命中、哪些是僵尸技能，应该成为检索排序和优化的输入。

平台把这些问题收敛成一个本地优先、Git 可版本化、审批驱动的工作流。

## 实机演示

下面不是 UI mockup，而是从本地真实技能库执行的 CLI 实录：`agents status → audit → search --usage-aware → visualize`。

![CLI live demo](docs/assets/cli-demo.gif)

- 终端演示视频：[docs/assets/cli-demo.mp4](docs/assets/cli-demo.mp4)
- 六面板复合看板：[docs/assets/dashboard.svg](docs/assets/dashboard.svg)

## 核心能力

| 能力域 | 说明 | 常用命令 |
| --- | --- | --- |
| 统一技能库 | 扫描 `~/.agents/skills/`，把安装变化写入事件账本并暂存为 pending candidate；`list --json` 提供脚本可读的完整记录 | `sync --dry-run` / `sync --apply` / `list --json` |
| 发布与回滚 | 候选必须经独立审批才发布；回滚保留历史与审计记录；退役不删除内容 | `approve` / `rollback` / `retire` / `diff` |
| 多 Agent 分发 | 只向 Claude Code、Codex、OpenCode 链接 active 且已 release 的技能，自动清理悬空链接 | `agents status` / `agents sync` |
| 自动发现与审计 | 发现中心库、Agent 根中的 managed / linked / unmanaged / broken / duplicate 技能；检查内容漂移、链接、hook、账本与遗留工件 | `discover` / `audit --strict` |
| 检索与用量 | BM25 检索可融合 usage signals；事件账本记录 `read` / `search` / 生命周期变化；多设备共享账本支持环境变量或技能库内 `.skill-lifecycle-shared/` 自动发现，拉取后由 post-merge hook 自动刷新；`events sync` 回补并提交推送分片，并按 `<!-- skill-lifecycle:usage:start/end -->` 标记刷新 README 使用统计与 `assets/dashboard.svg`，`events install-timer` 安装定时同步；支持旧 usage 迁移 | `search` / `usage report` / `usage migrate` / `events share` / `events sync` / `events install-timer` |
| 统计可视化 | 自包含 HTML 仪表盘或独立 SVG 复杂组图，汇总用量、活跃度、Agent 分布、管理状态与审计结果 | `visualize` |
| 资产与工作流 | Skill / Workflow / Model 注册表、Git 内容仓库与版本 tag、Core+Adapter 解析、merge/split 计划与依赖校验 | `workflow` / `model` / `merge` / `split` |
| 执行与进化 | 外部 harness 回放、六配置模型升级比较、优化器 subprocess 协议、trace payload 持久化；优化结果只写 pending candidate | `evaluate` / `optimize` |
| 评估分析 | 评估记录 ingest、隔离与冲突检测、同模型 lift、跨模型 quality/cost/p95、bootstrap、敏感性与报告 | `ingest` / `report` / `compare` |

## 快速开始

前置：Python 3.11+、[uv](https://docs.astral.sh/uv/)、Git。

```bash
git clone https://github.com/lanshi17/Model-Aware-Skill-Lifecycle-Platform.git
cd Model-Aware-Skill-Lifecycle-Platform
uv sync

# 可选：安装为全局命令，之后可直接运行 skill-lifecycle
uv tool install --editable .

# 验证内置的真实样例 Skill
uv run skill-lifecycle validate skills/medical-literature

# 生成自包含 HTML 看板
uv run skill-lifecycle visualize --output .skill-lifecycle/dashboard.html
```

## 全新机器一句话安装

新电脑只需运行一条命令：自动克隆平台与技能库、安装 `skill-lifecycle` CLI、读取 hook、Agent 链接和定时同步 timer，并完成首次发布：

```bash
curl -fsSL https://raw.githubusercontent.com/lanshi17/Model-Aware-Skill-Lifecycle-Platform/master/scripts/install.sh | bash
```

默认安装平台到 `~/.local/share/skill-lifecycle-platform`、技能库到 `~/.agents/skills`。可用环境变量 `SKILL_LIFECYCLE_PLATFORM_DIR` / `SKILL_LIFECYCLE_SKILLS_ROOT` / `SKILL_LIFECYCLE_SKILLS_REPO` 覆盖路径与仓库地址；需要传参时用 `| bash -s -- --reviewer YOUR_NAME`（`--no-sync-timer` 可关闭定时器）。

## 仓库内手动初始化

仓库自带 `scripts/bootstrap.sh`，会在仓库根目录创建 `.skill-lifecycle/` 运行态。已被平台接管的技能库克隆到新机器后，默认执行即可完成初始化：

```bash
git clone https://github.com/lanshi17/Model-Aware-Skill-Lifecycle-Platform.git
cd Model-Aware-Skill-Lifecycle-Platform
git clone <skills-library-url> ~/.agents/skills

# 安装 CLI、扫描克隆的技能库、发布初始候选、安装 hook、链接 Agent 根、发现并审计
scripts/bootstrap.sh

# 自定义 reviewer
scripts/bootstrap.sh --reviewer YOUR_NAME
```

行为说明：

- 首次初始化（registry 不存在或为空）会自动审批本次 `sync --apply` 暂存的候选，使已接管技能库在克隆后直接恢复为 released 并分发到已安装的 Agent 根。
- registry 已有记录时，默认只暂存变更；后续变更仍需显式 `approve`，或用 `--approve` 让脚本审批本次暂存候选。
- 使用 `--no-approve`（或 `--stage-only`）可在首次初始化时也保留人工审批门禁。
- 自动审批记录的 reviewer 默认为 `$SKILL_LIFECYCLE_REVIEWER` 或 `$USER`。

平台统一管理技能库自举脚本：`scripts/bootstrap.sh` 会调用
`skill-lifecycle library install-bootstrap --sync-repo` 把可移植启动器写入
`<skills-root>/bootstrap.sh`；若技能库本身是 Git 仓库，init 会自动拉取（工作区干净时）、
只提交该启动器变更并推送到上游分支（可用 `--no-repo-sync` 关闭）。
设置 `SKILL_LIFECYCLE_SKILLS_REPO` 可在技能库根目录缺失或为空时自动克隆技能库仓库。
手动刷新可运行
`uv run skill-lifecycle library install-bootstrap --skills-root ~/.agents/skills --sync-repo`。
如果新机器只拉取了技能库，可在技能库根目录直接运行 `./bootstrap.sh`，它会自动克隆本平台并执行上述初始化。

接管你现有的技能库（默认 `~/.agents/skills/`）：

```bash
# 1. 查看并暂存安装目录变化
uv run skill-lifecycle sync --dry-run --json
uv run skill-lifecycle sync --apply --json

# 2. 审批并发布候选版本
uv run skill-lifecycle approve SKILL_NAME 0.1.0 --reviewer YOUR_NAME --reason "initial import"

# 3. 分发到 Claude / Codex 技能根并安装读取 hook
#    已配置共享账本时，install-hook 会自动安装定时上传同步 timer
uv run skill-lifecycle agents status --json
uv run skill-lifecycle agents sync --json
uv run skill-lifecycle events install-hook

# 4. 发现、审计与可视化
uv run skill-lifecycle discover --json
uv run skill-lifecycle audit --strict --json
uv run skill-lifecycle visualize --output .skill-lifecycle/dashboard.html
```

## 架构

![Architecture](docs/assets/architecture.svg)

- **管理面**：Skill / Workflow / Model 注册表、能力画像、Core+Adapter 解析器、候选与发布状态机、审计回滚、合并/拆分。
- **执行面**：`Harness` 协议与 `SubprocessHarness`、任务集加载、回放聚合、六配置升级比较、按 case 记录与 trace 持久化。
- **进化面**：`Optimizer` 协议与 `SubprocessOptimizer`、外部优化器请求/提案契约；提案绝不自动发布。
- **可观测面**：本地事件账本、自动发现、审计、BM25 + usage-aware 检索、统计看板。
- **存储面**：Git 内容仓库与版本 tag、SQLite/内存元数据注册表、目录型 `TraceStore`。

## 真实内测结果

以下数据来自本机真实技能库的一次完整接管与清理：

| 指标 | 结果 |
| --- | --- |
| 管理技能 | **30** 个 active released 技能（版本 `0.1.0`） |
| 退役技能 | `skill-usage`、`skill-router`（保留历史与归档） |
| Agent 分发 | Claude **30/30**、Codex **30/30**，0 broken / 0 conflict |
| 历史读取 | **176** 次读取 · 29 个被读取技能 · 3 台设备 |
| 自动发现 | **92** 个发现项，覆盖中心库与 Agent 根 |
| 审计结果 | `warn`：0 errors / 3 warnings（未托管 `cpp-anything` 重复项） |
| 自动化验证 | **417 passed** · branch coverage **95.49%** · ruff 通过 · mypy 通过 |

## 设计原则

- **发布门禁不可绕过**：`sync --apply`、`optimize`、外部 harness 都只产生候选；release 只能由独立审批推进。
- **不重复造运行时**：不内置模型 harness 或厂商优化器，只提供可注入的 subprocess JSON 协议。
- **只追加审计，不删除历史**：回滚、退役、合并都保留内容、tag 与 provenance。
- **不拼接 Markdown**：合并/拆分要求作者提供并通过校验的新 bundle，任务集覆盖必须可验证。
- **本地优先**：默认数据在 `~/.agents/skills/` 与 `.skill-lifecycle/`，事件 hook 只记录 `read skill://<name>`，不阻塞调用；多设备共享账本通过 `SKILL_LIFECYCLE_SHARED_LEDGER` 指向同步目录并按设备分片追加。
- **用量是评审信号，不是自动发布条件**：调用次数、搜索偏向与 usage score 进入检索和优化反馈，最终仍由回放与审批把关。

## 项目结构

| 路径 | 内容 |
| --- | --- |
| `src/skill_lifecycle/domain/` | 无框架依赖的模型、状态机、merge/split、workflow DAG |
| `src/skill_lifecycle/spec/` | `SKILL.md`、adapter、bundle 与 workflow JSON 校验 |
| `src/skill_lifecycle/storage/` | Git 内容仓库、SQLite/内存注册表、目录 trace store |
| `src/skill_lifecycle/execution/` | harness 协议、任务集、回放与六配置升级比较 |
| `src/skill_lifecycle/optimization/` | 优化器协议、subprocess 适配与候选暂存 |
| `src/skill_lifecycle/analytics/` | ingest、隔离、lift、跨模型比较、报告与迁移 |
| `src/skill_lifecycle/events.py` / `usage.py` / `routing.py` | 事件账本、用量迁移/统计、BM25 + usage-aware 检索 |
| `src/skill_lifecycle/installed.py` / `agents.py` / `discovery.py` / `audit.py` | 技能库同步、多 Agent 链接、自动发现与审计 |
| `src/skill_lifecycle/visualization.py` | HTML / SVG 统计看板与六面板复杂组图 |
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
- 评估分析细节：[docs/evaluation-analytics.md](docs/evaluation-analytics.md)
- 合成评估演示：[docs/synthetic-demo.md](docs/synthetic-demo.md)
- 规模验证计时记录：[docs/scale-timing.json](docs/scale-timing.json)
- 仓库开发与契约说明：[AGENTS.md](AGENTS.md)
- 真实样例 Skill：[skills/medical-literature](skills/medical-literature)、[skills/clinical-trial-extraction](skills/clinical-trial-extraction)
- 样例 Workflow：[workflows/clinical-evidence-review/workflow.json](workflows/clinical-evidence-review/workflow.json)
- CLI 总览：`uv run skill-lifecycle --help`
