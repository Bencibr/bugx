---
title: BugX 故障排查与恢复
audience: Public users
status: DOCUMENTATION_UNVERIFIED
source-of-truth: Current CLI, lifecycle, supervisor, host, and cloud implementations
last-verified: 2026-12-08
---

# BugX 故障排查与恢复

本手册按“症状 → 证据 → 最小动作 → 终态”组织。每次排障先保存第一份错误输出，再做下一步；不要连续盲目重试、删除状态文件或把降级开关当成修复。

## 0. 排障总流程

`BugX 故障排查路由图` (`docs/06_diagrams/04_bugx-troubleshooting-router.svg`)

`BugX 故障排查路由图（Mermaid 源文件）` (`docs/06_diagrams/04_bugx-troubleshooting-router.mmd`)

先判断问题属于 CLI/安装、项目布局、Host/MCP/ACP、生命周期、Provider/凭据、Cloud、报告还是破坏性恢复；然后只执行对应分支的最小动作。

## 1. 先建立安全证据

在项目根执行以下只读检查：

    bugx --version
    bugx hosts --root . --json
    bugx doctor --root . --json
    bugx engine --root . status --json
    bugx log --root . --errors --timing --json

同时记录：

- 实际项目根、polling、lifecycle、runtime、supervisor ID；
- 命令完整参数、退出码、stdout/stderr；
- 是否使用了 provider/model、Host、网络或 cloud scope；
- .bugx/logs/bugx.jsonl 中对应的时间段；
- 是否有 checkpoint、Finding verify receipt、artifact SHA-256 和最终状态。

不要记录或粘贴 credential 文件、API key、refresh token、完整 cookie、MCP wire log 原文或包含业务源代码的 artifact。只提供 auth 状态字段、错误码和脱敏后的路径。

常见终态：

| 状态 | 处置 |
|---|---|
| COMPLETE | 仍需核对 coverage、Finding、receipt、report 和 integrity |
| INCOMPLETE | 交付不完整；处理 coverage/open finding/confirmation debt |
| BLOCKED | 找到 gate、依赖、认证、Host、交互或网络阻塞；按本手册恢复 |
| ABORTED | 运行被中止；保留原因和残留 runtime，再决定 recover 或新轮次 |
| BUDGET_EXHAUSTED | 预算耗尽；只在明确允许重新开始时 reset budget |
| RECOVERY_REQUIRED | 不能继续正常状态机；先走 Host recovery/salvage，不要直接删状态 |

## 2. 命令不存在、版本异常或入口不匹配

### 症状

- shell 找不到 bugx；
- bugx --version 失败或版本不是预期；
- 直接输入 bugx pre、bugx post、bugx watch 被拒绝；
- Python 或 Node runtime 不满足要求。

### 证据

    command -v bugx
    bugx --version
    python3 --version
    node --version

### 最小动作

使用 npm wrapper 或官方插件时仅需 Node 至少 18：若系统缺失 Python 3.11+，`scripts/python-bootstrap.mjs` 会自动从 `runtime.lock.json` 下载、校验 SHA-256 并解压独立便携 CPython 至 `~/.bugx/python`。仅在纯内网离线且无可用 Python 时，再通过 `BUGX_PYTHON`、`BUGX_PYTHON_URL`、`BUGX_PYTHON_MIRROR` 或本地包管理器提供环境：

    python -m pip install bugx-cli
    npm install -g bugx-cli

如果是源码工作树，先确认当前工作树和包入口没有混用，再重新执行 bugx --version。不要用旧版本的顶层 lifecycle 命令；当前入口是：

    bugx engine --root . pre
    bugx engine --root . status
    bugx log --root . --watch

### 终态

版本查询能够返回声明版本，且命令使用当前 parser 的入口。若 shell 仍指向另一份安装，状态是 BLOCKED，先修正 PATH/安装来源后再进入项目排障。

## 2.5 Dev 模式未生效、引擎来源错误或启动行为过于激进

### 适用范围

本节处理两类容易混淆的问题：

- 设置 `BUGX_DEV_MODE=1` 后，BugX 仍使用 `~/.bugx/core` 或其他安装目录；
- 使用 `pre --dev` 后出现自动修复、自动轮询、自动提交、没有交互提问或 cloud policy 与预期不同。

`BUGX_DEV_MODE=1` 只选择源码 engine；`pre --dev` 是生命周期快捷模式。两者可以同时使用，也可以只使用其中一个。`BUGX_DEV_ASSET_ROOT=1` 是前者的兼容别名，不是路径值；`BUGX_ASSET_ROOT=<PATH>` 是另一条资产覆盖路径。

### 症状

- `engine path --name launch_bugx.py` 输出不在当前 checkout 的 `core/`；
- 修改源码后运行结果没有变化；
- 已设置 Dev 变量，但 `pre` 仍加载旧 build；
- `pre --dev` 未询问策略却自动修复或生成 Git commit；
- `--dev` 预期 local，但实际进入 cloud onboarding 或同步；
- 资源错误要求重新安装，或提示 `BUGX_ASSET_ROOT` 无效/不安全。

### 证据

先执行不修改项目状态的来源确认。不要把 token、完整 `BUGX_CLOUD_*` 值或 credential 内容打印出来：

```sh
command -v bugx
git rev-parse --show-toplevel
env | grep -E '^BUGX_(DEV_MODE|DEV_ASSET_ROOT|GLOBAL_ENGINE_ROOT|ASSET_ROOT|PROJECT_ROOT)=' || true
test -f scripts/bump_version.py && echo checkout-marker-ok
test -f core/bugx.md && test -f core/launch_bugx.py && echo core-assets-ok
bugx engine --root <ROOT> path --name launch_bugx.py
bugx engine --root <ROOT> status --json
```

正常源码 Dev engine 的 `path` 结果必须类似：

```text
<BUGX_SOURCE_CHECKOUT>/core/launch_bugx.py
```

如果输出是 `~/.bugx/core/launch_bugx.py`、wheel、npm 包或其他目录，不能继续执行 `pre` 并声称正在测试当前源码。

### 处置

| 证据 | 根因 | 最小恢复 |
|---|---|---|
| checkout marker 或 `core/` 入口缺失 | 当前目录不是完整源码 checkout | 切换到正确 checkout；不要把任意目录设置为 `BUGX_ASSET_ROOT` |
| `BUGX_GLOBAL_ENGINE_ROOT` 已设置 | 显式全局 engine 覆盖 Dev engine | 仅在本次纯源码验证中用 `env -u BUGX_GLOBAL_ENGINE_ROOT`，不要覆盖用户长期配置 |
| `BUGX_ASSET_ROOT` 已设置且来自另一份安装 | 资产候选混用 | 保存原值；确认目标后再用 `env -u BUGX_ASSET_ROOT` 做一次纯源码诊断 |
| `BUGX_DEV_MODE` 值不是精确的 `1` | 开关未生效 | 改为 `BUGX_DEV_MODE=1`，或旧脚本使用 `BUGX_DEV_ASSET_ROOT=1`；二选一即可 |
| `path` 已指向 checkout，但 `pre --dev` 行为超出预期 | `--dev` 默认 `fix=auto`、`commit=round`、`polling=auto`、`strategy=approve` | 取消 `--dev`，按需明确 `--fix-mode log-only --commit-policy manual`，保留已有云同步授权 |
| Dev 预期 local 但进入 cloud onboarding | 显式 `--cloud-sync` 或 profile cloud policy 优先于 Dev local 缺省 | 读取 profile、`cloud status` 和 consent；没有联网授权时停止，不要设置 `BUGX_ACCEPT_DATA_SHARING=1` |
| 资源目录缺 `bugx.md` 或 `launch_bugx.py` | 资产不完整或安装来源不一致 | 恢复到完整受信资源目录或重新安装正确版本；不要用 `--force` 覆盖未知目录 |

仅在用户明确要求离线核对源码时，使用以下命令。在已启用云端的项目中，按实际 onboarding 状态和授权处理。

```sh
env -u BUGX_GLOBAL_ENGINE_ROOT \
    BUGX_DEV_MODE=1 \
    bugx engine --root <ROOT> pre \
    --fix-mode log-only \
    --commit-policy manual \
    --cloud-sync local
```

下例仅用于用户明确选择离线，且授权在隔离项目中自动修复和按轮次提交的情形。

```sh
env -u BUGX_GLOBAL_ENGINE_ROOT \
    -u BUGX_ASSET_ROOT \
    BUGX_DEV_MODE=1 \
    bugx engine --root <ROOT> pre --dev --cloud-sync local
```

### 什么时候停止

- engine path 不是当前 checkout 的 `core/launch_bugx.py`；
- 同时存在不明来源的 engine/asset override；
- `pre` 返回 2、3 或其他非零而没有完成对应交互/重启/根因定位；
- 目标文件出现未授权修改或自动提交；
- 状态进入 `BLOCKED`、`RECOVERY_REQUIRED`、`STALLED` 或证据缺少 artifact/hash；
- 同一命令失败且没有新的外部事实。

停止时保留 `status --json`、错误输出、`bugx.jsonl`、Git diff、当前 engine path 和已有 receipt。不要第一时间执行 `reset`、删除 `.bugx/`、手改 manifest 或重复 `pre`。

### 终态

只有同时满足以下条件，才可以报告“源码 Dev 启动门禁就绪”：

1. engine path 指向当前 checkout；
2. `pre` 返回 0，且没有未处理交互或 restart gate；
3. `status --json` 的 engine、project、runtime 和 supervisor 身份一致。

这仍然不是完整审计完成。完整完成还必须有 Worker `claim → worker-start → tool_call/heartbeat → checkpoint`、coverage、Finding verification、post 和 settlement receipt。

## 2.6 启动硬门禁阻断：三方版本契约不一致与 Onboarding Pending 复合自愈

### 适用场景与安全边界

在启动 BugX（如 `bugx audit`、`bugx engine --root . pre` 或各 AI 编程宿主 Agent/MCP 接入）时，启动预检被硬门禁阻断：
- **版本契约不一致**：CLI 版本（如 `0.1.6`）、全局引擎版本（如 `0.1.2`）与项目清单版本（如 `0.1.4`）三者漂移不一致；
- **云端同步未决 (Onboarding Pending)**：当前项目的 `.bugx/cloud-onboard.json` 处于 `state: "pending"`，未决议是走云端同步还是纯本地模式；
- **当前状态安全边界**：
  1. 调度器尚未派发任何 Worker（Claim 计数为 0，无任何长跑或子进程并发任务）；
  2. 被测项目的任何业务源码未发生改动（Git 工作树保持干净）。

### 根因分析

1. **三方版本漂移 (Three-way Version Drift)**：
   - 开发者通过包管理器更新了全局 CLI（`pip install -U bugx-cli` 或 `npm i -g bugx-cli`），此时 `bugx --version` 升级至最新版；
   - 位于用户目录 `~/.bugx/core/` 的全局引擎为之前安装遗留的旧版本，尚未同步刷新；
   - 被测项目 `.bugx/manifest.json` 为更早时初始化生成的历史版本；
   - BugX 启动门禁 `startup_version_gate` 采取严格的 fail-closed 防护，禁止新 CLI 驱动旧引擎和旧项目，以防止通信协议截断和数据损坏。
2. **Onboarding 未决状态 (Pending State)**：
   - 项目在非交互式终端或无头自动化模式下运行，未显式指定 `--cloud-sync local` 或 `--cloud-sync sync`；
   - 隐私合规红线要求系统不得在未获授权时隐式上传项目数据，因此产生未决挂起。

### 证据取证

运行以下只读检查验证当前三方版本状态与 Onboarding 状态：

```sh
# 1. 验证 CLI 版本
bugx --version

# 2. 检查三方版本契约状态
bugx engine --root . status --json | grep -A 10 "version"

# 3. 检查当前项目 Onboarding 状态
bugx cloud status --root . --scope project --json
```

若输出显示类似如下内容，即确诊为本复合阻断：
```text
[BugX] Version contract: cli=0.1.6 project_manifest=0.1.4 engine=0.1.2
[launch_bugx] ✗ 启动版本门禁失败：版本不一致
.bugx/cloud-onboard.json: "state": "pending"
```

### 规范三步自愈操作（无需改动任何源码）

因为当前未派发任何 Worker 且未改动源码，可直接执行受控闭环修复三部曲：

#### 步骤 1：对齐全局引擎至当前 CLI 版本 (Refresh Global Engine)
执行资产自愈命令，将最新 CLI 内置的核心引擎资源同步部署至 `~/.bugx/core/`：
```sh
bugx update --repair-assets
# 或执行全量用户级自愈：
bugx doctor --repair
```
> **判定**：运行 `bugx doctor --installation-only --json`，确认 `engine_metadata` 与 `cli` 一致为当前版本（如 `0.1.6`）。

#### 步骤 2：对齐当前项目清单版本 (Sync Project Manifest)
在项目根目录下刷新项目元数据清单（安全保留已有 `sessions/`、`logs/` 与错题集，将 `manifest.json` 契约版本安全对齐）：
```sh
bugx init --root . --force
```
> **判定**：检查 `.bugx/manifest.json` 中的 `"bugx_version"` 与 CLI 版本一致。

#### 步骤 3：消除 Onboarding Pending 挂起态 (Resolve Onboarding State)
根据当前网络环境与合规要求选择分支：
- **分支 A（纯本地/离线模式，推荐内网开发或无需云端协同）**：
  ```sh
  bugx cloud onboard off --root .
  # 或显式写入 local 策略：
  bugx init --root . --cloud-sync local
  ```
- **分支 B（云端协同模式，需已登录或准备登录 BugX 平台）**：
  ```sh
  bugx cloud onboard on --root .
  # 并在获得全量授权后完成推拉同步：
  bugx cloud sync --root . --scope all
  ```
> **判定**：检查 `.bugx/cloud-onboard.json` 中的 `state` 为 `"local"` 或 `"done"`，不再为 `"pending"`。

#### 步骤 4：复验门禁解除
重新运行启动预检：
```sh
bugx engine --root . pre
```

### 终态标准

- `pre` 预检退出码严格为 `0`；
- 版本契约核对一致：`cli == engine == project_manifest`；
- Onboarding 状态明确为 `local` 或 `done`；
- 系统成功越过启动门禁，输出就绪标志，且未对项目业务源码产生任何侵入或脏改动。

## 3. init 不能完成

### 症状

- 非交互 shell 提示缺少 cloud-sync 决策；
- 项目根不存在或不是目录；
- .bugx 是 symlink、布局不安全、manifest 损坏或项目身份不一致；
- 初始化过程中遇到旧项目级 .bugx/core；
- 初始化完成但 doctor 仍提示布局或 runtime 错误。

### 证据

    pwd
    test -d . && echo project-root-ok
    bugx engine --root . status --json
    bugx doctor --root . --installation-only --json
    bugx cloud status --root . --scope project --json

### 处置

1. 在真实项目根执行，并显式指定 --root。
2. 确认是全新项目时，按[初始化项目](01_USER_GUIDE.md#3-初始化项目)登录并按范围初始化。已有账本或项目云状态时先诊断再恢复。仅明确要求离线才选择 Local。
3. 不要手工删除 .bugx/core、manifest 或 state。先保存错误，确认是否需要项目 rebind 或 init 迁移。
4. 身份已经绑定错误根目录时，使用：

       bugx project rebind --root . --json

   只有明确需要迁移并已确认目标时才使用 --migrate。
5. `init` 报标准 Skill 缺失时，检查当前 CLI 的安装来源，重新安装包含该资产的版本。若报目标路径不安全，检查 `.agents/skills/bugx/SKILL.md` 的父目录和目标类型。`--force` 适用于刷新已有的普通 Skill 文件，刷新前会备份。

### 终态

doctor 不再报告 unsafe layout、identity mismatch 或 missing lifecycle；如果 layout 尚未初始化，engine status 只能是有限只读结果，不能当成 pre 通过。

## 4. Host 未检测到或安装不生效

### 症状

- bugx hosts 找不到目标 Host；
- install 报缺少 Host 资产；
- install --allow-missing 成功但 Host 仍不是 ready；
- 安装后用户原有配置不见或被覆盖；
- autonomous --host 拒绝 Host。

### 证据

    bugx hosts --root . --json
    bugx doctor --root . --agent opencode --strict --json
    bugx install --root . --agent opencode --non-interactive --json

替换 opencode 为实际目标，不要一次配置全部 Host。

### 处置

先区分四套能力：

- 安装/检测适配器 16 个；
- ready engine plugin 11 个；
- ACP ready 包含 agnescode、antigravity、cline、kimi、opencode；
- autonomous CLI choices 包含 agnescode、antigravity、claude、codex、opencode、dsh、cline、zcode。

可安装不等于 ACP ready。--allow-missing 只允许缺失可选资产时继续，不会制造插件 facet。--force 只在确认 BugX-owned 静态资产可以更新时使用；普通 install 不应擅自覆盖用户文件。

### 终态

如果目标 Host 只在 install 列表而不在 autonomous 或 ACP 列表，正确状态是 BLOCKED/UNVERIFIED，不是“安装成功所以支持”。如果 doctor 报受管理文件被用户修改，先保留文件并检查 owned/preserved 结果。

## 5. MCP server 找不到、角色错误或 session proof 缺失

### 症状

- Host 找不到 bugx MCP tools；
- worker 看到 host-only 工具，或 Host 看到 worker 状态不一致；
- tools/list 成功但没有 session proof；
- MCP 启动时提示项目未初始化；
- 过期 session proof、重复 server 或旧 polling 残留；
- status 中 `loaded=true` 但 `callable=false`，或历史冲突快照报告已被不存在的 PID 占用。

### 证据

    bugx mcp schema --role host
    bugx mcp schema --role worker
    bugx doctor --root . mcp-runtime --json
    bugx engine --root . status --json

### 处置

项目级 MCP 必须使用已初始化项目的配置；MCP 不会隐式创建 .bugx：

    bugx mcp serve --root . --role host
    bugx mcp serve --root . --role worker

Host 只能执行控制面动作；Worker 应由宿主注入真实 native agent identity。claim 不是 running，worker 必须紧接 worker-start。

Session proof 同时接受旧版 `mcp-session-proof-host.json` / `mcp-session-proof-worker.json`
和 schema-2 `<state>/mcp-sessions/<uuid>/proof.json`。读取不设固定数量上限；Host/Worker
分别优先最新有效 `ACTIVE`，只有没有 `ACTIVE` 时才接受最新 `RETIRING` 为
`loaded=true, callable=false, healthy=false`。`CLOSED` 是审计回执，不表示通道可用。
schema-2 活动时间读取 `written_at`，旧版读取 `updated_at`，并校验项目根、engine build、
PID 与进程启动 token。因此不要只检查一个旧文件名，也不要仅凭 proof 文件存在判断就绪。

Host proof 还受新鲜度约束：host 心跳每 5 秒重写一次 proof，因此活动时间超过 60 秒的 Host
回执一律视为失效，不会贡献 `loaded/callable/healthy`。Worker 没有等价的心跳线程，长时间
空闲但进程仍存活、启动 token 仍匹配的 Worker proof 依然有效——不要用 Host 的 60 秒阈值
判断 Worker 通道。

`host-channel-unavailable.json` 是历史独占会话时代遗留的冲突快照，当前多宿主架构已不再写
入该文件，只保留读取时的自愈：TTL 过期、时间戳不可解析或位于未来越界、内容畸形/超大，
或 `holder_pid` 已知但缺少／不匹配 `holder_process_start_token`（PID 复用）的快照会被清除。
PID 未知的快照在 TTL 内保持原样，既不宣称持有者存活也不宣称其已死亡。自愈只清理该快照，
不杀进程、不删除 proof。

若明确是过期的本地服务实例，先保存状态后使用：

    bugx mcp prune --root . --older-than 1800 --yes

prune 是清理动作，只在确认目标是过期实例时执行。

### 终态

至少观察到 tools/list、role、session/lifecycle/run 身份和一次 checkpoint receipt。只有 schema 输出、提示词或模型文本时，状态仍是 UNVERIFIED。

## 6. ACP 被阻塞或不适用

### 症状

- ACP 探活返回 BLOCKED；
- Host 有 install adapter 但没有 ACP；
- Host 进入 todo/unavailable；
- 真实宿主没有建立会话或没有调用 MCP。

### 证据

    bugx hosts --root . --json
    bugx doctor --root . --agent cline --strict --json

### 解释

ACP 状态的含义是：

- ready：实现了 ACP 启动契约，可以探活；
- todo：仓库尚未适配，探测应 BLOCKED；
- unavailable：产品没有 ACP entry，探测不适用。

当前源码的 ACP ready 只有 Cline 和 OpenCode。Claude、Codex、DSH、Pi、ZCode 的 ACP 状态不是 ready；ChatGPT、WorkBuddy、Qoder、Trea、FunIDE 处于 todo。不要通过修改项目 MCP 文本或伪造 native agent identity 绕过。

### 终态

没有目标宿主真实 ACP session、tools/list、worker identity 和 checkpoint 的结果时，只能报告 ACP UNVERIFIED/BLOCKED。

## 7. engine pre、worker 或 post 卡住

### 症状

- pre 返回非零；
- status 显示 RUNNING/STALLED/INCOMPLETE；
- worker claim 后没有 worker-start；
- heartbeat 丢失、lease 过期；
- post 不能结算或 report consumption 进入 recovery。

### 证据

    bugx engine --root . status --json
    bugx supervisor --root . status
    bugx supervisor --root . gate --json
    bugx log --root . --timeline --timing --json

先判断是 gate、租约、预算、checkpoint、Finding 或 report 状态，不要先 reset。

### 处置

1. claim 后没有 worker-start：停止把该 Worker 当作运行中，检查宿主是否真正接到 task。
2. heartbeat/lease 失败：保留最后一份 receipt，使用 Supervisor 的 recover/salvage 路径；不要直接删除 lease。
3. 明确需要中止时：

       bugx engine --root . abort --reason "operator recovery"

4. Supervisor 进入 recovery required 时：

       bugx supervisor --root . recover

5. 只有结构化状态明确为 BUDGET_EXHAUSTED 且允许新一轮时，才使用：

       bugx supervisor --root . reset-budget --force

6. post 预览可以先使用：

       bugx engine --root . post --dry-run

   dry-run 只评估冻结 snapshot，不会替代真正 post。

### 终态

系统应进入 COMPLETE、ABORTED、INCOMPLETE、BUDGET_EXHAUSTED 或 RECOVERY_REQUIRED 之一；不能无限等待，也不能把“稍后由用户决定”当作自治完成。

## 8. Coverage 不完整、Evidence 缺失或 Finding 未确认

### 症状

- coverage 是 pending、partial、unverified、stale 或 blocked；
- checkpoint 有 findings 但没有 artifact/hash；
- Worker 提交 Finding 后 finish 不通过；
- report 显示 open findings 或 NOT ATTESTED。

### 证据

    bugx engine --root . status --json
    bugx supervisor --root . coverage --json
    bugx supervisor --root . findings --json
    bugx report --root . --source project --format md --json

### 处置

Coverage 和 evidence 是两套状态。Coverage 的债务状态包括 pending、partial、unverified、stale、blocked；Evidence 的状态是 passed、failed、error、skipped、blocked。不要用 evidence passed 代替 coverage covered，也不要用 covered 代替验证 receipt。

checkpoint 重试必须复用稳定 checkpoint_id，并补齐 command、exit_code、artifact_path、artifact_sha256、target fingerprint、timestamp、worker/run/round/lease/status。Finding 按以下流转：

    candidate -> verify -> confirmed/rejected -> report/post

Worker 自报不能确认 Finding。Host verify 需要两条独立正向用例和固定 negative control；确认必须绑定 verify receipt。

### 终态

要报告 COMPLETE，coverage、open findings、confirmation、预算/期限、报告持久化和并发 gate 都必须满足。任何未解释的 coverage debt 或 open Finding 都只能是 INCOMPLETE/UNVERIFIED。

## 9. Provider、Model 或凭据失败

### 症状

- 传了 model 仍提示未认证；
- auth status 显示 expired/unavailable；
- --verify 返回 TLS 或 local network blocked；
- provider rate limit 阻塞自治；
- 用户把 API key 写进了项目或日志。

### 证据

    bugx auth status
    bugx auth verify
    bugx auth status --verify
    bugx autonomous --root . --host opencode --json

只收集状态字段，不收集 credential 内容。若在外部项目里需要即时核对认证/配置规范或排障命令，可运行 `bugx guide "登录"`（离线加 `--offline`），或运行 `bugx mcp docs sync --root . --offline` 修复双域文档索引。

### 处置

先看报错来自宿主 Provider 还是 BugX 云端。对于宿主返回的 429，按该 Provider 的等待窗口处理。下面的认证命令用于已确认的 BugX 云端登录问题：

    bugx auth login [--non-blocking]
    bugx auth verify
    bugx auth set-key --api-key '<key>'

auth status 只显示 presence 和状态；--verify 可能访问网络。provider rate limit 有持久化的 .bugx/state/provider-window.json；先等待窗口结束或根据结构化输出恢复，不要删除该文件绕过限制。检查 shell history、项目 diff 和日志是否已经泄露 key；若已泄露，按 Provider 的撤销/轮换流程处理，并只保留脱敏证据。

### 终态

认证状态为 valid、Provider window 不再阻塞、Host 具备对应能力，并且一次真实 tool/checkpoint receipt 成功。仅有 model 字符串时仍是 BLOCKED/UNVERIFIED。

## 10. Cloud sync、scope 或网络失败

同步完成却搜不到时，从源端记录 ID 开始查，依次确认账本入账、过滤、push、远端确认、接收端导入和 ACK、检索类型。相似标题、报告存在、旧 `done` 状态都不足以证明本轮该记录已同步。接收端已有目标记录且最终仍报告 ACK 失败时，保留本地记录和游标，先恢复对应错误，再用已授权的全量同步复核。若同一次命令已自愈，最终推拉和 ACK 成功且状态错误已清除，直接核对目标记录。

### 已进入 Local，或同步完成后找不到经验

先用 `bugx cloud status --root . --scope all --json` 核对 `onboarding`、绑定和目标层，用 `bugx auth status --root . --verify --json` 核对登录。排查最近的 `init` 或 `pre` 参数、项目 profile/preset 和日志。当前源码会在 `pre --dev` 无显式或 profile 策略，以及自治项目仍处于 `pending` 且无策略时选择 Local。未登录、没有终端交互且 `pending` 的普通启动也可能把状态写成 Local。全新项目以交互终端执行 `init` 时，省略策略也会落到 Local。

日志出现“已标记 sync_pending”时，应视为本轮云同步未完成。已开启同步的项目在一些网络故障下会继续本地执行并尝试后台恢复，项目仍可能显示 `done`。日志里的 `report_policy=local` 是单独的报告分享设置。项目知识同步以 onboarding 和本轮推拉结果为准。

需要恢复云同步时，保留状态与账本，登录正确账号后直接执行已授权范围的 `bugx cloud sync --root . --scope <SCOPE>`。包含项目层的同步成功会把 onboarding 置为 `done`。若同步显示成功但搜不到卡片，先确认记录已写入账本、记录属于所选层、项目绑定一致，且记录未被过滤或拒绝。用 `bugx lesson retrieve --root . --query "<关键字>" --json` 查同一条已知记录。已有队列但网络、认证或冲突尚未恢复时，按下节处理。

### 症状

- sync 被 consent 拒绝；
- scope 处理了错误层级；
- auth valid 但 TLS/network blocked；
- upload 后出现 conflict 或 dead-letter；
- 用户不确定命令是否会发送数据。

### 证据

    bugx cloud status --scope all --json
    bugx cloud config --json
    bugx auth status --verify
    bugx cloud conflicts list --scope all --json
    bugx cloud dead-letter list --scope all --json
    bugx cloud onboard status --root .

### 处置

1. `cloud status` 是本地只读状态，不等于网络验证；`auth status --verify` 才是网络认证检查。先保存两者的 JSON、退出码和 `.bugx/logs/bugx.jsonl` 相关错误。
2. 核对 `telemetry.data_sharing`、`cloud.sync_scope_default`、`cloud.sync_detail_mode`、`cloud.sensitive_policy`，并记录本次真实 scope。缺省 `cloud sync` scope 读取配置，配置缺失时是 `project`；`onboard on` 和启动 onboarding 可能直接同步 global + project。
3. 显式拒绝状态会在网络和 SyncStore 变更前硬阻断 push/pull；不要通过删配置或换 scope 绕过。`--cloud-sync local` 只影响当前启动策略，不会撤销用户级同意。
4. 先用本地导出检查边界，不会联网：

       bugx cloud export --scope project --detail-mode summary --output ./bugx-bundle.json

   检查 bundle 的 scope、记录数量、manifest/hash 和敏感策略，不要把完整 bundle 粘贴到聊天或 issue。
5. 确认 payload 和授权后再 upload；这是显式网络动作，成功后还会尝试采用 snapshot 并拉取基线：

       bugx cloud upload --input ./bugx-bundle.json --mode merge

6. `project sync` 是另一条网络路径，只上传紧凑项目画像/指标；`telemetry flush/upload` 是独立的飞轮 outbox；`log-report` 上传诊断日志尾部；非 dry-run `feedback` 上传 lesson feedback。它们不能互相替代，也不能用一条路径的成功证明另一条路径成功。
7. conflict `resolve --side remote` 会联网拉取远端权威内容，`local` 主要是本地决议；dead-letter `purge` 先 list，再确认 reason、范围和归档路径。不要以 `cloud status` 的本地 pending=0 推断远端已经可见。
8. 如果出现 `ack_pending=true`，按“本地导入/游标可能已提交、云端 ACK 未完成”处理：不要先 reset、删除 SQLite 或重复 upload，先恢复认证/网络，再做一次同 scope 的明确同步。
9. 错误明确属于可恢复 cursor/baseline 失配时，按命令参考核对受影响的范围和 `--calibrate` 的副作用，获得对应修复授权后再执行。TLS、认证、权限、payload 拒绝和项目绑定错误均应先处理各自根因。

### 10.1 数据上传边界

按命令收集最小证据：

| 命令 | 发送内容 | 本地证据 | 无法确认时 |
|---|---|---|---|
| `cloud sync` | V2 knowledge records；`full/summary` 与 `block/redact/allow` 共同决定内容 | 每层 summary、SyncStore cursor/error/outbox/inbox/conflict/dead-letter、policy audit | 停止在 `UNVERIFIED`，不把 `ok` 或 0 当远端收敛 |
| `cloud upload` | 指定 JSON bundle；`merge/local_authoritative` 还会影响基线采用 | bundle SHA-256、JSON response snapshot、上传后 status | 保存 bundle 和 response；无法确认 snapshot/收敛时 `RECOVERY_REQUIRED` |
| `project sync` | 紧凑项目画像和代码指标，不是 knowledge ledger | `--json` 中 `status/project_id/synced/result`、绑定文件 | 不因绑定文件存在而报告已上传 |
| `telemetry flush/upload` | 独立脱敏飞轮队列；普通 CLI 命令还会每日最多自动记录一次安装/心跳 | `telemetry inspect --latest --json`、本地 outbox/audit、flush 的 `sent/remaining` | 门禁关闭时不联网；启用但没有 2xx/audit 或服务端统计时标记 `UNVERIFIED`，不要把退出码 0 当接收成功 |
| `cloud log-report` | 诊断日志尾部，默认 256 KB，可能含路径/上下文 | 上传前人工审查尾部、`--json` bytes/lines、退出码 | 无法脱敏就只保留本地日志 |
| `cloud feedback` | lesson_id/outcome，最多 100 条 | `--dry-run --json` 预览和条目数 | 先 dry-run；空列表不联网 |

`summary` 不是“不会上传业务内容”，`redact` 不是凭据轮换，`telemetry` 也不是 cloud knowledge。用户只授权部分范围时，拒绝该同步请求。标准恢复路径需要完整授权。

### 终态

报告中记录 consent、scope、detail mode、sensitive policy、网络验证状态、上传/同步退出码和冲突处理结果。网络不可用不是“本地已同步”，应标记为 `UNVERIFIED`/`BLOCKED`；存在 ACK pending、open conflict、dead-letter 或本地/远端 project identity 不一致时应标记 `RECOVERY_REQUIRED`。

### 10.2 遥测默认开启、关闭或安装统计不增长

#### 症状

- 普通命令后出现了遥测安装/心跳事件，用户原本以为只有显式 `telemetry flush` 才会出网；
- `telemetry flush/upload` 返回 0，但没有事件发送；
- 已经运行 CLI，服务端“独立安装数/近 30 天活跃安装”仍没有变化；
- 关闭遥测后仍能看到旧的本地审计行或 outbox 文件。

#### 证据与判定

```sh
bugx telemetry status --json
bugx telemetry inspect --latest --json
bugx telemetry flush --batch-size 20
bugx config set telemetry.data_sharing false
BUGX_TELEMETRY_ENABLED=0 bugx telemetry flush --batch-size 20
```

- 未配置 `telemetry.data_sharing` 且未设置 `BUGX_TELEMETRY_ENABLED` 时，源码默认门禁为开启；普通 CLI 命令每天最多生成一次 `installed`（首次）或 `heartbeat`（后续）事件。
- 关闭时应看到 `遥测已关闭，未执行网络上传。`，退出码 0 只表示安全跳过；`BUGX_TELEMETRY_ENABLED=0` 或非法值会关闭当前进程，持久化 `telemetry.data_sharing=false` 是硬关闭，不能用 `BUGX_TELEMETRY_ENABLED=1` 绕过。
- 启用时，`status` 中的 `count`/`event_types`/`last_error`、`flush` 输出中的 `sent`/`remaining`、`~/.bugx/telemetry/egress_audit.log` 的 HTTP 状态必须与服务端事件接收/安装统计一起判断。没有服务端 2xx 或管理端统计证据只能是 `UNVERIFIED`。
- 出现 `401` 时客户端会尝试用 refresh token 续期并重试一次；服务端 telemetry ingest 对过期/吊销 bearer 降级为匿名事件而不是丢弃。若 `status` 仍持续显示 401，检查服务端凭据/会话缓存并重新登录，而不是反复 `flush`。
- `~/.bugx/telemetry/installation-state.json` 是本地每日节流状态，不是服务端 receipt；旧 audit 行不会因关闭而消失。

#### 恢复

1. 如果用户不希望任何新遥测，保留 `telemetry.data_sharing=false`；需要只影响当前命令时使用 `BUGX_TELEMETRY_ENABLED=0`，不要删除身份密钥或手工修改 outbox。
2. 如果用户明确重新启用，执行 `bugx config set telemetry.data_sharing true`，确认没有进程级 `BUGX_TELEMETRY_ENABLED=0`，再运行一次显式 `telemetry flush`；先保留 `inspect`、audit 和退出码。
3. 如果队列持续 `remaining>0`，检查 `BUGX_TELEMETRY_ENDPOINT`/`BUGX_CLOUD_API_BASE`、TLS、网络和服务端 `/api/v1/agent/telemetry/flywheel`，不要连续盲目重试；网络失败时队列应保留，属于 `RECOVERY_REQUIRED` 或 `UNVERIFIED`。
4. 如果服务端有事件但安装数不增长，检查事件是否包含格式合法且稳定的 `installation_id`，以及服务端 migration `00053_agent_installations.sql` 和管理权限；不要把每条事件数当成安装数。

#### 必须停止

遇到凭据/TLS/服务端 schema 错误、发送状态无法和 audit 对齐、需要扩大到 knowledge/profile/log/bundle 数据面，或用户没有授权新的网络动作时，停止在 `BLOCKED`/`UNVERIFIED`/`RECOVERY_REQUIRED`，只报告已收集证据和下一步，不删除队列、不重置安装身份、不伪造服务端统计。

### 10.2 云端项目登记 409 冲突（Project Key / Slug 漂移）快速自愈与身份对齐

#### 症状
- 执行 `bugx cloud onboard on` 或 `bugx cloud sync --root . --scope all` 时输出：
  ```text
  [cloud] project: 登记失败 code=409 ...
  [cloud] ok: False
  ```
- 项目在云端已存在相同 `project_key`，但当时登记的 `slug`（例如 `my-project-copy`）与本地当前的 `slug`（例如 `my-project`）不一致。

#### 根因
BugX 项目通过仓库 Git 历史及 Commit 特征计算出全局唯一的 `project_key`。当同一个仓库被复制到新目录、重命名或从异地克隆后，本地推导出的 `project_key` 与云端已有项目完全一致，但本地目录名推导出的默认 `slug` 与云端记录不一致。云端服务端为了防串号和覆盖保护，返回 HTTP 409 Conflict。

#### 自动化与一步到位处置（严禁翻读源码）

##### 路径 A：BugX 0.1.6+ 自动自愈
在 BugX 0.1.6+ 中，`sync_layers` 已内置 409 自动自愈：
当捕获到 409 冲突时，系统会自动调用 `client.list_projects()` 检索与当前 `project_key` 匹配的远端项目，自动对齐本地 `.bugx-project.json` 与 `.bugx/cloud-project.json` 的 slug 及 project_id，并在终端输出 `[cloud] ✨ [AI 自动自愈] 检测到云端已存在相同 project_key 项目...`，零人工干预完成对齐。

##### 路径 B：手动 1 步对齐（若网络或权限受限）
1. 查询云端项目真实 Slug：
   ```sh
   bugx cloud projects list --root .
   ```
   记录输出列表中与当前仓库匹配的项目 `slug`（如 `bug-hunter-copy`）。

2. 一步对齐本地项目身份：
   ```sh
   bugx cloud projects add --project-slug <REMOTE_SLUG> --root .
   ```
   （或直接编辑根目录 `.bugx-project.json`，将 `"slug"` 改为云端对应的 `<REMOTE_SLUG>`）

3. 重新同步：
   ```sh
   bugx cloud onboard on --root .
   ```

## 11. Report 未认证、来源不对或浏览器打不开

### 症状

- 报告显示 NOT ATTESTED；
- report source=auto 使用了意外的 eval；
- 报告没有 Finding 或覆盖记录；
- report serve 启动但浏览器无法访问。

### 证据

    bugx report --root . --source project --format both --json
    bugx report serve --root . --host 127.0.0.1 --port 8080 --once
    bugx engine --root . status --json

### 处置

项目实际 Finding 以 source=project 的 Supervisor state 为准；source=eval 只适用于 eval receipt；source=auto 只有项目阻塞且存在 eval 时才回退。项目 state 缺失时，正确行为是 NOT ATTESTED，不是补写报告。

serve 默认绑定 127.0.0.1:8080。先确认端口占用和本机访问，再考虑显式 host/port；不要为了跨设备访问直接暴露未审查报告。

### `?view=live` 显示需要认证 / 空态 / 降级

- **需要认证**：过程态页面必须从 `bugx report serve` 输出的带 `#bugx_token=` 片段链接进入；直接复制 `http://127.0.0.1:8080/?view=live` 不带凭据会显示该面板。重启服务后旧实例 Cookie 会被新 Bearer token 在 `/auth/bootstrap` 自动轮换，无需手动清 Cookie。
- **当前无进行中审计**：`.bugx/current.json` 缺失、当前 lifecycle 没有 `state/supervisor.json`，或报告以 `--source eval` 启动（没有项目运行态）。先运行 `bugx engine --root . status --json` 确认是否有 Supervisor run。
- **运行态暂时不可读**：页面会显示固定原因码（如 `PRIMARY_UNREADABLE` / `SIDECAR_REVISION_MISMATCH`）。通常发生在持久化写入窗口或 sidecar 与主快照 revision 不匹配；只读视图会 fail-closed，不会展示半份数据，下一次持久化后自动恢复。不要删除或手改 `state/` 文件。
- **预算封板（可 reset）**：`BUDGET_EXHAUSTED` 不是 lifecycle 终态；需要继续审计时按 Supervisor 流程 `reset-budget`，不要把它当“已结束”。

### 终态

报告应展示真实 attestation、coverage、Finding decision、receipt/hash、integrity 和任何 gate blocker。浏览器能打开但这些字段缺失时，报告仍未完成。

## 12. Reset、uninstall 或迁移失败

### 症状

- reset 前不确定会删什么；
- reset 被活动 runtime blocker 拒绝；
- uninstall 删除后需要恢复；
- purge 或 no-backup 造成不可逆风险；
- global/project scope 混淆。

### 证据

先只做 dry-run：

    bugx reset --scope project --root . --dry-run --json
    bugx reset --scope global --dry-run --json
    bugx uninstall --root . --agent opencode --dry-run --json

### 处置

- reset 默认生成外部 backup；只有明确接受风险时才使用 --no-backup/--skip-backup。
- project reset 默认保留项目 knowledge，除非显式 --reset-knowledge。
- global reset 的 identity、credentials、MCP runtime、backups 是不同开关，不要混用。
- 活动 blocker 先使用 engine abort 或 Supervisor recover；不要直接 force。
- uninstall 的 --purge-data 必须配 --all；--purge-global-data 还必须配 --purge-data；实际 purge 需要 --yes。
- 普通 uninstall 尽量保留非 owned/已修改文件；检查 JSON 中 removed、preserved、backup。
- 如果 reset/install 发现项目根身份错误，先使用 project rebind；只有已确认迁移目标时才加 --migrate。

### 终态

JSON 明确给出 scope、backup、recreated、preserved、removed 和状态。无法证明 backup 或目标边界时，停止并标记 BLOCKED，不继续扩大删除范围。

## 13. 交互请求一直 pending

### 症状

- pre/自治停在 startup interaction；
- Host 等待用户选择 review、tooling、share 或 recovery；
- Agent 自己给出一个答案但系统没有消费。

### 证据和动作

    bugx interaction list --root . --json
    bugx interaction show QUESTION_ID --root . --json

使用本次 `BUGX_INTERACTION_REQUEST` 中的 ID。若该请求支持信箱，提交用户实际选择，再把返回的 `resume_args` 附到原命令。

    bugx interaction answer QUESTION_ID --request-id ID --value VALUE --root . --json

取消当前启动问题时使用同一个 ID。

    bugx interaction cancel QUESTION_ID --request-id ID --root . --json

若 `pre` 返回退出码 4，查看 `BUGX_STARTUP_STATUS` 里的现有会话状态。若心跳仍在但进度没有变化，用 `engine status --json` 分别查看 Worker 活动、调度轮次和生命周期覆盖。常规日志读取不需等待引擎同步。

不要让 Agent 猜测 consent、report policy、repair strategy 或 destructive action 的答案。

### 终态

问题变为 answered/cancelled，后续 gate 重新计算；没有用户决定时保持 BLOCKED/等待交互，而不是 COMPLETE。

## 14. 宿主输出被截断、MCP 失败或 checkpoint 重试

### 症状

- Host 返回文本但没有结构化 receipt；
- MCP 工具调用超时或部分成功；
- checkpoint 失败后重复提交导致冲突；
- heartbeat 中断后 Worker 仍自称运行。

### 处置

1. 用 status、log 和 supervisor findings/coverage 保存最后一致状态。
2. 区分 MCP request 失败、工具本身 error、heartbeat lease 失效和宿主输出截断。
3. checkpoint 使用原 checkpoint_id 重试；不要用新 ID 伪装同一个 checkpoint。
4. 过期 claim 由 Host 走 salvage/recover；Worker 不得自行恢复控制租约。
5. 输出截断时，缺少 command/exit code/artifact/hash 的证据标记 error 或 unverified，不能补写 passed。
6. 不能恢复时调用 Host recovery，最终状态应是 ABORTED、RECOVERY_REQUIRED 或 BLOCKED。

## 14.1 项目画像、项目绑定或项目列表异常

### 症状

- `project show` 没有画像，或自动分析失败；
- `project sync` 报未认证、项目绑定不一致或服务端拒绝；
- 项目被移动/改名后，`project rebind` 提示 identity 不一致；
- `project list`/`refresh` 与当前工作区不一致。

### 证据和处置

    bugx project show --root . --json
    bugx project analyze --root . --json
    bugx project list --root . --json
    bugx project rebind --root . --json

先区分本地画像、全局受管项目列表和云端项目绑定。`project analyze` 会重新扫描并写入画像；`show` 在没有缓存时也可能就地分析并持久化，不能按纯只读命令理解。`project sync` 是独立联网动作，只上传紧凑画像/指标；看到 `<ROOT>/.bugx/cloud-project.json` 只能证明本地绑定存在。

只有在已经确认项目是搬移/改名、而不是错误地打开了别人的 `.bugx/` 时，才使用：

    bugx project rebind --root . --migrate --json

不要在 identity、账号或目标根不明确时使用 `--migrate`，也不要手改绑定 JSON。项目画像和云端同步无法对应时，停止在 `BLOCKED/RECOVERY_REQUIRED`，保留本地画像、binding、status 和 JSON 输出。

### 终态

`project show/list` 的 project identity、当前 root、画像版本和受管项目映射一致；若执行了 `project sync`，还必须有 `status=ok`、`project_id`、`synced=true` 的 JSON 和实际网络结果。仅有本地画像或绑定文件时仍是 `UNVERIFIED`。

## 14.2 知识账本、Knowledge bundle 或 Skill 状态异常

### 症状

- lesson ledger 校验失败、FTS 缺失、事件链或 receipt 不一致；
- `knowledge export/import/rollback` 的 bundle 版本或来源不接受；
- Skill 在列表中但 `status/validate` 失败，或 pull/import 后版本不一致；
- 用户想用 seed/rebuild 直接覆盖当前知识。

### 证据和处置

    bugx knowledge status --root .
    bugx lesson validate --root . --deep --json
    bugx skill list --root . --json
    bugx skill status --root . --skill web-audit --json
    bugx skill validate --root . --skill web-audit --json

先做本地备份/导出，再根据结果选择窄动作：

    bugx knowledge export --root . --output <BUNDLE>
    bugx lesson backup --root . --output <BACKUP>

`lesson init` 只适用于 layout 有效、seed/SQLite/manifest 都真正缺失的全新账本；marker 已存在但数据库缺失时不要 init 或 rebuild 覆盖现场。`lesson rebuild --from-seed --confirm-data-loss` 是明确的数据恢复/替换动作，不是常规修复。Skill 的 `pull/import/rollback` 可能联网或覆盖本地包，先核对包来源、版本、签名和目标范围。

### 终态

`validate --deep`、bundle manifest/hash、Skill status/validate 和本地 ledger 状态互相一致；任何无法定位的 schema、来源或 revision 冲突都保持 `RECOVERY_REQUIRED`，不把导入成功文本当成可检索知识已生效。

## 14.3 Capability、MCP runtime 或 daemon 异常

### 症状

- capability plan 显示缺失 runtime；
- `mcp-runtime verify` 失败、服务启动后立刻退出或锁文件不一致；
- daemon 显示运行但没有当前 lifecycle/lease，或 attach 接到了错误项目；
- 用户把 `--print-command` 当作服务已启动。

### 证据和处置

    bugx capability plan --root . --json
    bugx mcp-runtime verify --root . --json
    bugx doctor --root . mcp-runtime --json
    bugx daemon status --root . --json

先固定 runtime root、lock、server 和 project root，再决定是否安装：

    bugx mcp-runtime install --root . --json
    bugx mcp-runtime start --root . --server <SERVER> --print-command

`capability plan` 只生成计划，`verify` 只核对已有 runtime，`install`/`rollback` 会修改本机环境，`start --print-command` 只打印命令而不启动服务。daemon 的 `start/stop/attach` 影响长任务和运行态；活动 lease 或未知 runtime 时不要直接 stop、rollback 或 prune。

### 终态

runtime 文件/hash、server、project root、MCP session proof 和 daemon/lifecycle identity 一致，并观察到真实服务握手及结构化 receipt。只有 plan、工具列表或进程 PID 时仍是 `UNVERIFIED`。

## 14.4 Probe、测试验证或补丁验证异常

### 症状

- probe 只返回计划或提示词，没有执行 receipt；
- `test-verify verify` 修改/执行了意外目标；
- `patch-forge --submit` 或 `--test-red-green` 的网络/执行范围不清；
- 用户把 test-audit、mutate 或报告模板当成漏洞复现通过。

### 证据和处置

    bugx log --root . --errors --timing --json
    bugx engine --root . status --json
    bugx supervisor --root . findings --json
    bugx report --root . --source project --format md --json

执行前确认 probe kind、目标 root、argv、超时、artifact root 和授权；Worker probe 不是 OS 文件系统沙箱，目标程序仍可能访问项目外路径。`test-audit` 和 `test-verify mutate` 属于分析/预览，不能证明目标行为；`test-verify verify`、`patch-forge --test-red-green` 可能实际执行目标/测试代码，`patch-forge --submit` 还会联网。

若缺少目标命令、退出码、stdout/stderr 摘要、artifact 路径/SHA-256、target fingerprint 或 receipt，停止并标记 `UNVERIFIED`；不要补写 evidence，也不要用新命令覆盖第一次失败。

### 终态

只有实际执行回执与审计生命周期的 execution/checkpoint/Finding 绑定一致，才可把 probe/test 结果用于 Finding verification；孤立测试绿、mutation 预览、patch 包存在或报告生成均不能替代该绑定。

## 15. 最终排障报告模板

交付排障结果时至少包含：

1. 项目根的脱敏标识、BugX 声明版本、Host 和 Provider；
2. command、开始/结束时间、退出码和原始状态字段；
3. project/polling/lifecycle/runtime/supervisor/run/worker 身份映射；
4. 受影响的 coverage、evidence、Finding、report-consumption 状态；
5. artifact 路径和 SHA-256（不附带敏感内容）；
6. 已尝试的恢复动作及其副作用；
7. 最终 COMPLETE、INCOMPLETE、ABORTED、BLOCKED、BUDGET_EXHAUSTED 或 RECOVERY_REQUIRED；
8. 未验证边界：真实 Host ACP、远端同步、跨平台安装、硬件或无法自动化的部分。

如果报告缺少其中一项，不能把“命令没有报错”升级为功能验收。

## 16. 一键异常诊断与会话现场脱敏上报 (bugx issue report / bugx feedback)

当排查遇到偶发死锁、模型解析失败、未知异常或需要维护团队介入时，可直接通过 `bugx issue report`（或等价别名 `bugx feedback`）打包现场并上报排查：

### 快速用法

```bash
# 1. 本地预览脱敏诊断包（仅打印摘要，不联网）
bugx issue report --dry-run

# 2. 一键上报最近一次错误会话现场
bugx issue report --title "问题简述" --desc "复现步骤说明"

# 3. 极速反馈（开启源码遮蔽与匿名防护）
bugx feedback --mask-source --anonymous
```

### 脱敏与安全特性
- **可控隐私过滤**：默认按商业化 `minimal` 档脱敏，严格消除 AI API Key、Bearer Token、JWT、PEM 私钥、DSN 密码及 `env`/`headers`/`cookies`（保留字段名与无熵状态枚举），同时完整保留 Prompt、输出、代码片段、真实路径、`session_id`、全量 Token 用量与 `usage_summary` 便于排查与商业分析；可通过 `bugx config set telemetry.error_redaction_level strict` 或 `BUGX_ERROR_REDACTION=strict` 切换严格源码与路径遮蔽档。
- **源码与隐私保护**：使用 `--mask-source`（等价 `strict` 档）会强行将所有围栏代码块遮蔽为 `[SOURCE_CODE_REDACTED]`，使用 `--anonymous` 自动剥离设备指纹与机器名；
- **自包含与按需控制**：默认提取最近一次发生异常的会话现场与错误日志切片，可传 `--no-logs` 排除日志。

## 17. 文件锁阻塞与平台锁后端缺失（`LockUnavailable` / `LockBackendMissing`）

- **锁文件不可自行删除**：`*.lock` 文件由内核 `flock`/`msvcrt` 随持有进程退出自动释放，`bugx doctor` 与 `heal_stale_locks` 仅执行只读枚举，绝不删除锁文件。若持续报锁占用，请检查是否仍有残留 `bugx` 后台进程在运行。
- **平台锁原语缺失（`LockBackendMissing`）**：当运行环境缺少 `fcntl`（POSIX）与 `msvcrt`（Windows）时，BugX 按 fail-closed 原则拒绝在无互斥保障下写入凭据、会话状态或技能包；请切换至标准 Python 运行时环境，不要尝试绕过锁门禁。

## 18. 判读裁决是 clean 但单元一直 unverified，或语言编译检查不可用

### 症状

- `bugx engine judge --settle` 打印 `verdict=clean`，账本里对应单元却一直是 `unverified`，下一波 collect 又被重领。
- `bugx engine judge` 打印 `语言编译检查不可用` 或 `N 个单元等待语言编译检查（后台进行中），本波顺延`。

### 证据

- `.bugx/…/state/judge/judge-log.jsonl` 里 `settle_ok` 的条数明显多于账本 covered 数。
- 语言检查结果在 `.bugx/state/lang-check/<ts|rust>/<键>/result.json`：`status=blocked|timeout|died` 的 `detail` 是原因（项目未装 typescript、缺 `Cargo.lock`、依赖未缓存、cargo 不在 PATH 等），同目录 `stderr.log` / `runner-error.txt` 是原始输出。

### 处置

1. 2026-12-05 之前的构建有缺陷：settle 回读证据时丢失 `evidence_kind`，clean 裁决无法落 covered。先升级到当日的构建，再重跑 `bugx engine judge --all`（电池重新取证，毫秒级），然后对已有的裁决文件执行 `bugx engine judge --settle <verdicts.json>`——同一份源码的裁决不需要重判。
2. `blocked` 且原因是依赖未安装：在受审项目里自行 `pnpm install` 或 `cargo fetch`，再重跑 collect。BugX 不会代为安装任何依赖。
3. 检查仍在后台：稍后重跑 collect，或加 `--lang-wait <秒>`（上限 110）原地等待。

### 终态

- clean 裁决的单元在 settle 后变为 `covered`。Rust/TS 单元的证据 `command` 含 `<compile-check:…>`；检查不可用时退回 `asset-integrity` 证据，判读照常进行。
