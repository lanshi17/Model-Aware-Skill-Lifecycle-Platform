# 自进化编排与 AgentOpt 适配

本文档说明 `skill-registry evolution`、AgentOpt 组件适配器与执行运行时 profile 的使用方式。
平台只负责管理面、协议边界、实验记录、审批和发布；上游优化器、评估器与执行运行时由外部 wrapper 提供。

## 1. 三层边界

| 层级 | 组件 | 平台职责 |
| --- | --- | --- |
| Layer 1 | Skill Manager / Workflow Manager / Prompt Manager / Model Manager / Adapter Resolver | 版本、审批、发布、回滚、merge/split、Prompt bundle、Core + Adapter 解析 |
| Layer 1 | Evolution Orchestrator | 调用 AgentOpt 外部适配器，持久化实验，执行审批门禁与发布 |
| Layer 2 | SkillLens / SkillOpt / Resource2Skill / EvalOpt | 源码通过 git submodule 固定在 `third_party/microsoft-agentopt/`；通过 stdin/stdout JSON 协议调用外部 wrapper |
| Layer 2 | SkillOpt-Sleep / FreeHand | SkillOpt-Sleep 位于 `third_party/microsoft-agentopt/SkillOpt`；FreeHand 单独子模块；EnvOpt 子模块已内置但暂不接入主链路 |
| Layer 3 | Claude Code / Codex / OpenCode / AgentScope | 技能根发现、release-gated symlink 同步；运行时执行由外部 harness 提供 |
| Layer 3 | Agent Skills / MCP / Tools | 作为外部运行时能力边界复用；仓库不内置 MCP 客户端或工具执行器 |

## 1.1 Microsoft AgentOpt 子模块

| 子模块 | 路径 |
| --- | --- |
| SkillLens | `third_party/microsoft-agentopt/SkillLens` |
| SkillOpt（含 `skillopt-sleep`） | `third_party/microsoft-agentopt/SkillOpt` |
| Resource2Skill | `third_party/microsoft-agentopt/Resource2Skill` |
| EvalOpt | `third_party/microsoft-agentopt/EvalOpt` |
| EnvOpt（暂不接入主链路） | `third_party/microsoft-agentopt/EnvOpt` |
| FreeHand | `third_party/microsoft-agentopt/FreeHand` |

初始化或更新子模块：

```bash
git submodule update --init --recursive --depth 1
```

## 1.2 全自动事件驱动

`skill-registry automation watch` 使用 Linux inotify 递归监听技能库根目录（忽略 `.git`、`.archive`、`__pycache__` 与共享账本目录）。检测到文件系统变化并完成去抖后，`AutomationEngine.run_cycle()` 依次执行：

1. `sync_installed(..., apply=True)`：扫描安装技能变化，写入事件账本并暂存 pending candidate。
2. 自动退役：`skill.removed` 对应的 active 技能会自动标记 retired（`--no-auto-retire` 关闭）。
3. 审批策略：默认 reviewer 为 `skill-registry-automation`，自动审批 pending candidate（`--no-auto-approve` 关闭）；如果配置了候选评估器，则先运行评估器再决定通过或拒绝。
4. 回填：将 active released 内容写入 `--skills-root/<name>/`，并记录 `skill.changed` 事件，避免下次扫描重复检测（`--no-materialize` 关闭）。
5. Agent 链接：执行 `agents sync` 维护 Claude/Codex/OpenCode/AgentScope 符号链接（`--no-sync-agents` 关闭）。

事件驱动服务：

```bash
skill-registry automation install-service --json
systemctl --user status skill-registry-automation.service
```

候选评估器协议（可选）：

- 命令通过 stdin 接收 JSON：`asset_kind`, `asset_name`, `base_version`, `candidate_version`, `base_files`, `candidate_files`, `metadata`。
- stdout 必须返回 JSON：`{"approved": true|false, "reason": "..."}`。
- 非零退出、超时、无输出、非 JSON 或缺少布尔 `approved` 都视为评估失败：候选保持 pending，周期报告记录错误。

## 2. 实验账本

实验记录默认保存在 `.skill-registry/experiments.db`（`--experiments-db` 可覆盖）。
每条记录包含 `experiment_id`、`component`、`status`、资产与候选版本、摘要、详情、时间与审批字段。

状态流转：

```text
pending ──approve──> approved
pending ──reject───> rejected
分析/评估器实验 ───> succeeded
外部调用失败 ──────> failed
```

候选实验（优化/生成）只写 pending candidate；`approved` 必须经过独立的 `evolution decide`
或既有 `approve` 命令，不存在自动发布路径。

## 3. 外部适配器协议

所有适配器通过 subprocess 交换一个 JSON 对象：stdin 传入请求，stdout 返回结果，退出码 0。

### SkillLens · SkillAnalysisRequest → SkillAnalysisReport

请求字段：`asset_name`, `base_version`, `files`, `task_set`, `metadata`。

返回字段：`analyzer_id`, `asset_name`, `base_version`, `summary`, `findings`,
`recommendations`, `metrics`, `metadata`。`component` 可省略，默认 `skill-lens`。

### Resource2Skill · SkillGenerationRequest → SkillGenerationProposal

请求字段：`skill_name`, `version`, `resources`, `target_model`, `instructions`, `metadata`。

返回字段：`skill_name`, `version`, `files`, `rationale`, `generator_id`, `metadata`。
返回的完整 bundle 会经过平台 Skill 校验后再以 `origin=optimizer` 暂存。

### EvalOpt · EvaluatorOptimizationRequest → EvaluatorOptimizationProposal

请求字段：`task_set`, `evaluator_spec`, `feedback`, `metadata`。

返回字段：`task_set_id`, `evaluator_id`, `evaluator_spec`, `rationale`, `optimizer_id`, `metadata`。

### SkillOpt / SkillOpt-Sleep

使用既有 `Optimizer` 协议（`OptimizationProposal`），分别由 `SkillOptOptimizer` 与
`SkillOptSleepOptimizer` 提供默认 `optimizer_id`。CLI 传入 `--optimizer-command` 指向外部 wrapper。

### FreeHand

`FreeHandHarness` 继承 `SubprocessHarness`，默认 `harness_id=freehand`；eval 命令可配合
`--harness-id freehand` 使用外部 FreeHand harness wrapper。

## 4. CLI 示例

```bash
# 组件注册表
skill-registry agentopt list --json

# 执行运行时 profile
skill-registry runtimes list --json
skill-registry runtimes show agentscope --json

# 优化实验
skill-registry evolution optimize medical-literature \
  --component skill-opt \
  --optimizer-command "python skillopt_wrapper.py" \
  --json

# SkillLens 分析
skill-registry evolution analyze medical-literature \
  --lens-command "python skilllens_wrapper.py" --json

# Resource2Skill 生成
skill-registry evolution generate new-skill --version 0.1.0 \
  --resource notes.md \
  --generator-command "python resource2skill_wrapper.py" --json

# EvalOpt 评估器优化
skill-registry evolution optimize-evaluator \
  --task-set medical-qa-v3 \
  --evaluator-spec evaluator-spec.json \
  --evalopt-command "python evalopt_wrapper.py" --json

# 已由外部（如 dsh-pi）生成的提案：直接暂存为 pending experiment
skill-registry evolution stage medical-literature \
  --kind skill --files-dir path/to/candidate \
  --rationale "Raise quality." --optimizer-id dsh-pi-evolution --json

# Prompt / 系统提示词资产（prompts/<name>/PROMPT.md）
skill-registry prompt import path/to/persona --version 0.1.0 \
  --approve --reviewer reviewer
skill-registry prompt files persona --json
skill-registry prompt rollback persona --to 0.1.0 --reviewer reviewer

# 实验查询与独立审批
skill-registry evolution list --json
skill-registry evolution show <experiment-id> --json
skill-registry evolution decide <experiment-id> --reviewer reviewer --reason "approved"

# 人工审批后回填技能内容到技能库（不触发自动审批）
skill-registry materialize medical-literature --skills-root ~/.agents/skills --json
```

`evolution decide` 与 `approve` 一样记录 reviewer 与理由；外部适配器失败时实验记录为 `failed`，
CLI 返回非零退出码，但已产生的候选不会自动发布。
