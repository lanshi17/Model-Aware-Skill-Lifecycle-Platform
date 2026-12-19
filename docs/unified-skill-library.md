# 统一技能库运维指南

本文档说明如何把 `~/.agents/skills/` 作为所有 Agent 的单一技能来源，并通过
`skill-registry` 完成同步、审批、发布、分发、发现、审计、检索、用量统计和回滚。

## 1. 运行态与路径

平台默认使用本地优先目录，所有路径都可以通过参数或环境变量覆盖：

| 内容 | 默认位置 / 环境变量 |
| --- | --- |
| 中心技能库 | `~/.agents/skills/`，或 `SKILL_REGISTRY_SKILLS_ROOT` / `--skills-root` |
| 元数据注册表 | `.skill-registry/registry.db`，或 `--database` |
| Git 内容仓库 | `.skill-registry/repo`，或 `--repo` |
| 生命周期事件账本 | `<skills-root>/.skill-registry.jsonl`，或 `SKILL_REGISTRY_EVENTS` / `--event-log` |
| 共享账本目录 | `SKILL_REGISTRY_SHARED_LEDGER` / `--shared-ledger`，按设备分片 `<device>.jsonl` |
| 读取 hook | `~/.omp/agent/hooks/post/skill-registry.js`，或 `SKILL_REGISTRY_HOOK_DST` |
| 看板输出 | `.skill-registry/dashboard.html`，或 `--output` |

`SKILL_REGISTRY_EVENTS=off` 可关闭本地事件写入；`SKILL_REGISTRY_DEVICE` 可显式设置设备
标识（默认主机名）。多设备共享账本通过 `SKILL_REGISTRY_SHARED_LEDGER` 指向一个各设备
都可读写的同步目录（NFS、Syncthing、网盘同步目录等）；每个设备只追加自己的
`<device>.jsonl` 分片，不写其他设备的分片。未设置环境变量时，若技能库根目录下存在
`.skill-registry-shared/` 目录，hook 与 CLI 会自动将其作为共享账本，无需在每台机器
单独配置环境变量。

中心技能库目录结构：

```text
~/.agents/skills/
├── README.md
├── .skill-registry.jsonl       # 本地遥测账本，git ignored
├── <skill-name>/
│   ├── SKILL.md                 # 必需，Agent Skills 规范
│   ├── adapters/<key>/SKILL.md  # 可选的模型适配器
│   ├── references/ scripts/ assets/
│   └── evaluations/<task-set>/
└── .archive/                    # 可选的历史归档目录
```

## 2. 生命周期状态

```text
扫描/导入                 独立审批                    分发/观测
sync --apply  ──> pending candidate ──> approve ──> released vX.Y.Z
     │                                  │               │
     └─ 事件账本                         └─ 拒绝记录      ├─ agents sync（符号链接）
                                                         ├─ search / usage / audit / visualize
                                                         ├─ rollback（保留历史）
                                                         └─ retire（不删除历史）
```

关键约束：

- **候选与发布分离**：`sync --apply`、`optimize` 和外部 harness 只产生 pending candidate；
  只有 `approve`（或并入审批的策略）会推进 release。
- **内容不可变**：Git 提交按 `<kind>/<name>/` 保存，版本 tag 为
  `<kind>/<name>/v<version>`；rollback 只移动 release 指针。
- **退役不删除内容**：`retire` 记录 `retired_at` 和可选 `superseded_by`，内容、tag 和
  历史仍保留。
- **Agent 根只管理符号链接**：`agents sync` 只创建、替换、清理指向中心库的链接；不覆盖
  Agent 根里的真实目录。

## 3. 日常操作手册

### 3.1 首次接管或新增技能

```bash
# 预览扫描结果和事件
skill-registry sync --dry-run --json

# 暂存变化：新技能、变更技能都会成为 pending candidate
skill-registry sync --apply --json

# 查看注册表和完整记录
skill-registry list --json | jq '.[] | {name, status, release: .release.current.version}'
skill-registry show <skill-name> --database .skill-registry/registry.db

# 审批发布（reviewer 是审计字段，不会自动推断）
skill-registry approve <skill-name> 0.1.0 --reviewer <name> --reason "initial import"
```

人工审批发布后写回技能库内容（不自动审批其他候选）：

```bash
skill-registry materialize <skill-name> --skills-root ~/.agents/skills --json
# 导出任意已发布资产的内容（skill / workflow / prompt）
skill-registry files <skill-name> --kind skill --json
```

`sync` 默认读取 `~/.agents/skills/`。对已有已发布版本再次批准同一个版本的候选会被拒绝；
内容变更由 `sync --apply` 按版本递增规则生成新的 pending candidate。

### 3.2 发布到 Claude / Codex / OpenCode

```bash
# 先看计划，不修改文件系统
skill-registry agents status --json
skill-registry agents sync --dry-run --json

# 执行链接协调
skill-registry agents sync --json
```

只对满足以下条件的技能建立链接：

1. registry 中存在；
2. `status` 为 `active`；
3. 存在 `release.current`；
4. 中心库源目录 `skills/<name>/SKILL.md` 存在。

Agent 根默认候选为：

- Claude：`~/.claude/skills/`
- Codex：`~/.codex/skills/`
- OpenCode：`~/.config/opencode/skills/`
- AgentScope：`~/.agentscope/skills/`

只管理当前机器实际存在父目录的候选根；需要自定义时使用 JSON 覆盖：

```bash
export SKILL_REGISTRY_AGENT_ROOTS='{
  "claude": "/path/to/claude/skills",
  "codex": "/path/to/codex/skills"
}'
skill-registry agents status --json
```

`agents sync` 遇到真实目录冲突、错误或缺失中心源时返回非零退出码；`errors`、
`conflicts`、`missing_sources` 都保留在 JSON 报告中，不会被静默忽略。

### 3.3 自动发现与审计

```bash
skill-registry discover --json
skill-registry audit --json
skill-registry audit --strict --json
```

`discover` 只读扫描中心库和 Agent 根，识别：

- `managed`：中心库技能；
- `linked`：Agent 根中指向中心库的有效符号链接；
- `unmanaged`：Agent 根中的真实技能目录；
- `external`：指向中心库之外的符号链接；
- `broken_link`：失效或指向非技能目录的链接；
- `duplicate_names`：排除已链接项后，同名技能出现在多个来源目录。

`audit` 在 `discover` 基础上进一步检查：

- `SKILL.md` 和适配器是否通过校验；
- active released 技能是否有中心源、Git release 内容是否存在、安装内容哈希是否漂移；
- pending candidate、unreleased skill、unregistered skill、retired skill 是否残留；
- Agent 根缺失链接、过期链接、冲突真实目录和同步错误；
- 读取 hook 是否缺失、过期或不可读；
- 事件账本是否缺失、不可读或存在损坏行；
- 旧版 `skill-usage` / `skill-router` 工件是否残留。

退出语义：

- 默认：存在 `error` 时返回 `1`；
- `--strict`：存在 `warning` 时也返回 `1`。

常用审计 finding codes：

| Code | 严重级别 | 含义 |
| --- | --- | --- |
| `skills_root_missing` / `skills_root_unreadable` | error | 中心库不存在或不可读 |
| `registry_missing` | error | 注册表数据库不存在 |
| `content_store_missing` | error | Git 内容仓库不可用 |
| `invalid_skill` | error | 中心库技能校验失败 |
| `missing_source` | error | active released 技能缺少中心源目录 |
| `release_content_missing` | error | release 引用的 Git 内容不存在 |
| `content_drift` | error | 中心库内容与 release 内容哈希不一致 |
| `agent_conflicts` / `agent_sync_errors` | error | Agent 根存在真实目录冲突或链接错误 |
| `event_ledger_unreadable` / `event_ledger_malformed` | error | 事件账本无法读取或包含坏行 |
| `unmanaged_skill` | warning | Agent 根中存在未托管技能 |
| `duplicate_skill` | warning | 同名技能出现在多个来源 |
| `pending_candidates` / `pending_skill` / `unreleased_skill` | warning | 尚未发布的候选或技能 |
| `unregistered_skill` | warning | 安装目录没有 registry 记录 |
| `retired_skill_present` | warning | retired 技能仍在中心库 |
| `agent_missing_links` / `agent_stale_links` | warning | Agent 根链接未同步 |
| `hook_missing` / `hook_stale` / `hook_unreadable` | warning | 读取 hook 状态异常 |
| `event_ledger_missing` / `event_ledger_disabled` | warning | 事件账本未初始化或被关闭 |
| `legacy_artifact` | warning | 仍存在旧版 skill-usage/router 工件 |

### 3.4 检索、用量与事件

```bash
# BM25 检索；usage-aware 会把读取次数和搜索命中注入排序
skill-registry search "commit push" --top 5 --usage-aware --json

# 用量报告（读取账本 + 可选的旧账本迁移数据）
skill-registry usage report --missing --sort usage_score --json

# 旧 .skill-usage.jsonl / shard / remote cache 去重迁移为 skill.read
skill-registry usage migrate --dry-run --json
skill-registry usage migrate --json

# 事件查询与 hook 安装
skill-registry events summary --json
skill-registry events list --skill <name> --json
skill-registry events install-hook --json

# 多设备共享账本
export SKILL_REGISTRY_SHARED_LEDGER=/path/to/shared/skill-registry
skill-registry events install-hook --json   # 刷新 hook，开始双写本地与共享分片
skill-registry events share --json          # 补发本地账本中尚未进入共享分片的事件
skill-registry events sync --json           # 回补分片 → 提交 → pull --rebase → push
skill-registry events install-timer --json  # 安装 systemd 用户定时器，每 5 分钟自动 sync
skill-registry events summary --json        # 自动读取本地账本 + 共享分片并去重
skill-registry usage report --json          # 合并所有设备的读取/搜索事件
skill-registry usage report --local-only --json  # 只看本机数据
```

共享账本行为：

- hook 每次记录 `skill.read` 时同时写本地账本和 `<shared>/<device>.jsonl`，共享目录不可写
  不会阻塞工具调用；离线期间产生的事件可用 `events share` 补发。
- `sync`、`search`、`retire`、`usage migrate` 等 CLI 事件在配置共享目录后也会镜像到当前
  设备分片；`--shared-ledger DIR` 可临时覆盖读取/补发目录。
- 读取命令合并本地账本与共享目录下所有 `*.jsonl` 分片，按
  `(device, event, skill, ts, data)` 去重并按时间排序；坏行沿用宽松跳过策略。
- 共享分片按设备追加，不覆盖其他设备文件；请为每台设备设置唯一的
  `SKILL_REGISTRY_DEVICE`，避免主机名相同导致同一分片并发写。
- `usage report --local-only` 不读取共享分片；默认配置下未设置共享目录时行为与之前一致。
- `<skills-root>/.skill-registry-shared/` 可随技能库 Git 仓库分发：其他机器拉取后目录
  存在即自动启用共享账本；把本机分片随技能库提交并推送即可共享本机新事件。
- `events sync` 把本地账本回补进当前设备分片，仅提交共享账本目录（`git commit --only`），
  然后 `git pull --rebase --autostash` 拉取其他设备分片并 `git push`；工作区其他未提交
  改动保留不动，拉取冲突时中止 rebase 并原样保留本地状态。`--no-pull` / `--no-push`
  可拆分步骤，`--json` 输出机器可读报告。
- 拉取后 `events sync` 还会刷新技能库 README 中 `<!-- skill-registry:usage:start -->` 与
  `<!-- skill-registry:usage:end -->` 之间的使用统计表（总计、Top 10 技能、最近使用日期），
  并用同一份合并账本重绘 `assets/dashboard.svg`，把两者单独提交为
  `docs(readme): refresh usage stats and dashboard` 随分片一起推送；数据未变化时不产生提交。
  README 没有这两个标记时跳过文档刷新；`README.md` 或 `assets/dashboard.svg` 存在未提交
  改动时也会跳过并保留用户改动，只同步账本分片。
- `events install-timer` 写入 `~/.config/systemd/user/skill-registry-sync.{service,timer}`
  并 `systemctl --user enable --now`，默认每 300 秒（`--interval-seconds`，最小 60）运行一次
  `events sync`；无 systemd 环境可加 `--no-enable` 仅生成 unit 文件。
- 检测到共享账本且系统有 user systemd 时，`events install-hook`（以及平台 `bootstrap.sh`）
  会自动安装该定时器，无需手动执行 `events install-timer`；`bootstrap.sh` 默认每
  12 小时（43200 秒，`--sync-interval-seconds` 或 `SKILL_REGISTRY_SYNC_INTERVAL_SECONDS`
  可覆盖）上传同步一次；`SKILL_REGISTRY_SYNC_TIMER=0` 或 `bootstrap.sh --no-sync-timer`
  可关闭自动安装。
- `library install-bootstrap --sync-repo` 会在技能库仓库安装受管的
  `.git/hooks/post-merge`：后续 `git pull` 静默执行 `bootstrap.sh --no-repo-sync
  --no-approve`，刷新平台、CLI、hook 与共享账本配置；技能库 `bootstrap.sh` 也会对已安装
  的平台仓库执行 `git pull --ff-only`。已有机器首次启用需手动运行一次 `./bootstrap.sh`
  来安装该 post-merge hook（Git 不会通过拉取分发本地 hook）。

事件种类包括 `skill.read`、`skill.search`、`skill.added`、`skill.changed`、
`skill.removed`、`skill.invalid`、`skill.imported`、`candidate.promoted`、
`candidate.rejected`、`release.rolled_back`、`skill.retired`、`merge.completed`、
`split.completed`、`evaluation.completed` 等。账本只追加，不删除历史。

### 3.5 统计看板

```bash
# 自包含 HTML（含数据表）
skill-registry visualize --output .skill-registry/dashboard.html

# 独立 SVG 复杂组图（适合 README / 文档）
skill-registry visualize --format svg --output docs/assets/dashboard.svg

# JSON 摘要
skill-registry visualize --format svg --output /tmp/dashboard.svg --json
```

HTML/SVG 不依赖外部网络或脚本，可在浏览器中直接打开。

### 3.6 回滚、退役与版本差异

```bash
# 回滚 release 指针（内容与历史保留）
skill-registry rollback <skill-name> --to 0.1.0 --reviewer <name> --reason "rollback"

# 退役，不删除内容；可选指向替代技能
skill-registry retire <skill-name> --reviewer <name> \
  --reason "superseded" --superseded-by <replacement>

# 版本间 unified diff
skill-registry diff <skill-name> --from 0.1.0 --to 0.2.0
```

## 4. 全新机器初始化

新电脑一句话安装（自动拉取平台与技能库并完成下面全部初始化）：

```bash
curl -fsSL https://raw.githubusercontent.com/lanshi17/SkillRegistry/master/scripts/install.sh | bash
```

脚本支持 `SKILL_REGISTRY_PLATFORM_DIR`、`SKILL_REGISTRY_SKILLS_ROOT`、
`SKILL_REGISTRY_PLATFORM_URL`、`SKILL_REGISTRY_SKILLS_REPO` 覆盖默认位置与仓库地址，
其余参数传给 `scripts/bootstrap.sh`（如 `| bash -s -- --reviewer YOUR_NAME`）。

手动分步初始化：

```bash
git clone https://github.com/lanshi17/SkillRegistry.git
cd SkillRegistry
git clone <skills-library-url> ~/.agents/skills

# 安装 CLI、扫描克隆库、首次自动审批、安装 hook、协调 Agent 链接、发现审计
scripts/bootstrap.sh

# 自定义 reviewer 或强制保留 pending 门禁
scripts/bootstrap.sh --reviewer YOUR_NAME
scripts/bootstrap.sh --no-approve
```

`bootstrap.sh` 在 repository 根的 `.skill-registry/` 下保存 registry、Git repo 和
看板。脚本执行期间 registry 已有记录时默认不再自动审批，除非显式传 `--approve`；
随后安装的 `skill-registry-automation.service` 会在文件系统事件触发时按 automation
策略自动处理后续变更（可用 `automation install-service --no-enable` 或
`automation run --no-auto-approve` 保留人工门禁）。

平台会把可移植的技能库自举脚本写入 `<skills-root>/bootstrap.sh`，并随平台
`bootstrap.sh` 自动刷新；也可手动执行：

```bash
skill-registry library install-bootstrap --skills-root ~/.agents/skills --sync-repo --json
```

当 `<skills-root>` 是 Git 仓库时，`--sync-repo` 会在工作区干净时执行 `git pull --ff-only`，
随后仅提交 `bootstrap.sh` 并推送到当前分支上游；存在无关未提交改动时跳过 pull，
不影响其提交。平台 init 默认开启该行为，可用 `scripts/bootstrap.sh --no-repo-sync` 关闭。
设置 `SKILL_REGISTRY_SKILLS_REPO` 可在技能库根目录不存在或为空时自动 `git clone`。

只拉取技能库、尚未安装平台的新机器可直接在技能库根目录运行：

```bash
git clone <skills-library-url> ~/.agents/skills
cd ~/.agents/skills
./bootstrap.sh
```

该脚本默认把平台克隆到 `~/.local/share/skill-registry`（可用
`SKILL_REGISTRY_PLATFORM_DIR` / `SKILL_REGISTRY_PLATFORM_URL` 覆盖），然后调用平台
仓库的 `scripts/bootstrap.sh --skills-root <技能库根目录>` 完成安装、首次发布、
hook 与 Agent 链接恢复。

## 5. 自动化与 CI

事件驱动自动闭环：

```bash
# 单次执行：扫描变化 → 自动审批策略 → 回填中心库 → Agent 链接
skill-registry automation run --json

# 常驻监听（默认由 bootstrap 安装为 skill-registry-automation.service）
skill-registry automation watch --json
skill-registry automation install-service --json

# 保留人工审批，仅自动同步与 Agent 链接
skill-registry automation run --no-auto-approve --json

# 审批前增加外部候选评估器
skill-registry automation run \
  --candidate-evaluator-command "python evaluator.py" \
  --evaluator-timeout 600 --json
```

`automation install-service` 默认把 `skill-registry-automation.service` 安装到
systemd 用户目录并 `enable --now`；旧的 `skill-registry-sync.timer` 仍负责共享账本
分片同步与 README/看板刷新。候选评估器通过 stdin 接收
`asset_kind/asset_name/base_version/candidate_version/base_files/candidate_files/metadata`，
stdout 返回 `{"approved": true|false, "reason": "..."}`。

```bash
uv run ruff check .
uv run mypy src tests
uv run coverage run --branch -m pytest -q
uv run coverage report
```

覆盖率门禁在 `pyproject.toml` 中配置为 `fail_under = 95`，CI 在 Python 3.11 上执行
`uv sync --locked`、ruff、mypy 和分支覆盖率检查。技能库侧可在 CI/脚本中使用：

```bash
skill-registry sync --dry-run --json
skill-registry audit --strict --json
skill-registry agents sync --dry-run --json
```

## 6. 常见问题

| 现象 | 处理 |
| --- | --- |
| `audit` 报 `unmanaged_skill` / `duplicate_skill` | 先检查 Agent 根真实目录是否应迁入中心库；平台不会自动移动或删除真实目录。 |
| `audit` 报 `content_drift` | 中心库内容与 release 不一致；重新 `sync --apply` 生成候选并审批，或确认本地变更来源。 |
| `agents sync` 报冲突 | 目标 Agent 根存在真实目录；保留或手动迁移该目录后再运行 `agents sync`。 |
| `agents sync` 报 `missing_sources` | 已发布技能的中心源目录不存在；恢复目录或回滚/退役该技能。 |
| `audit --strict` 因 warning 失败 | 按 finding code 清理未托管、pending、旧 hook 或旧账本工件后再通过。 |
| hook 未记录 `skill.read` | 运行 `events install-hook`；确认会话重新加载过 hook，或检查 `SKILL_REGISTRY_EVENTS` 是否设置为 off。 |
| 多设备用量互相看不到 | 所有设备设置同一 `SKILL_REGISTRY_SHARED_LEDGER` 同步目录，运行 `events install-hook` 刷新 hook，并用 `events sync --json`（或 `events share --json`）补发历史事件；确认 `SKILL_REGISTRY_DEVICE` 各不相同，定时同步可用 `events install-timer` 或 `systemctl --user status skill-registry-sync.timer` 检查。 |
| README 使用统计或 dashboard.svg 不更新 | 确认 README 含 `<!-- skill-registry:usage:start -->` / `<!-- skill-registry:usage:end -->` 标记；确认这两个文件没有未提交改动（`git status --short README.md assets/dashboard.svg`）；运行 `events sync --json` 查看 `docs` 字段。 |
| 需要迁移旧 skill-usage 数据 | 先运行 `usage migrate --dry-run --json`，确认计数后运行 `usage migrate --json`。 |

## 7. 相关文档

- [项目 README](../README.md)
- [评估分析细节](evaluation-analytics.md)
- [合成评估演示](synthetic-demo.md)
- [规模验证计时记录](scale-timing.json)
- [仓库开发与契约说明](../AGENTS.md)
