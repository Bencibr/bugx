---
title: BugX AI Host and Worker Reference
audience: AI hosts and native agents
status: DOCUMENTATION_UNVERIFIED
version: 0.1.23
protocol: MCP 2024-11-05
server: bugx-supervisor 0.1.23
last-verified: 2026-12-08
---

# BugX AI Reference

本文件是给 Host、Native Agent、Worker 编排器和 MCP 客户端使用的机器契约，不是用户教程。实现存在不等于真实宿主已经验收；没有 session proof、真实工具调用、checkpoint 和 receipt 时，AI 必须返回 UNVERIFIED 或 BLOCKED，不得返回 COMPLETE。

## 1. Runtime identity

### 1.1 Project and scope

    project_root = BUGX_PROJECT_ROOT if it is an existing directory else cwd
    project_state = project_root/.bugx
    global_engine = user BugX global engine root

项目状态绑定绝对 root。manifest identity mismatch、unsafe symlink、缺少 lifecycle/state 或布局不存在时 fail-closed；MCP server 不隐式创建项目布局。需要先由用户或 CLI 执行 init/install。

常用路径：

    .bugx/manifest.json
    .bugx/pollings/<polling-id>/state.json
    .bugx/pollings/<polling-id>/lifecycles/<lifecycle-id>/
    .bugx/state/life.json
    .bugx/state/runtime.json
    .bugx/state/supervisor.json
    .bugx/state/coverage-evidence.json
    .bugx/state/prep-record.md
    .bugx/logs/bugx.jsonl
    .bugx/artifacts/

生命周期目录的权威产物包括 events.jsonl、conclusion.json、report.md、integrity.json。不要把完整 artifact、credential、wire log 或未脱敏源码放入模型上下文或云端 payload。

### 1.2 CLI 版本检查与更新契约

公共入口只有：

```text
bugx --version
bugx update --check --root <ROOT>
bugx update --root <ROOT> [--channel stable|alpha] [--allow-downgrade]
```

不要生成 `bugx version --check`。`--check` 是只读联网检查：退出码 `0` 表示当前无需更新，`1` 表示有更新/必须更新，`2` 表示网络、服务端元数据或安装来源检查失败。`bugx update` 具有全局写入副作用：它识别当前 pip/npm 安装来源，按服务端返回的 `channel + artifact_kind + release_id + checksum_sha256` 下载制品，随后刷新全局 engine、已登记 Host 和目标 root 的 installation-only doctor。

AI 必须按以下证据门判断：

```text
version response with update_available -> 只说明存在候选更新
release_id/checksum/artifact missing   -> STOP, report BLOCKED or UNVERIFIED
source/editable installation           -> STOP, do not overwrite source
pip/npm installer exit 0               -> 仍未完成，继续读取 installed version
engine/host/doctor failure after install -> RECOVERY_REQUIRED
receipt final_state=COMPLETE + doctor success -> update COMPLETE
```

Windows 上若用户级 wheel 与旧系统级 `share/bugx-agent` 并存，`asset_root()` 必须先解析当前
`bugx-cli` distribution 的资源，再回退系统 data-files；看到旧 Build ID 时不得把它当成当前
CLI 的安装源，也不得用它覆盖更高的全局引擎。

更新收据位于用户级 `~/.bugx/update/receipts/<operation_id>.json`，成功状态必须为 `COMPLETE`；安装器之后任一阶段失败时状态为 `RECOVERY_REQUIRED`。没有真实 receipt、版本核对、引擎 integrity 和 doctor 结果时，不得把 CLI 返回 0、模型文本、Task 打印、服务端配置写入或工具列表当作更新完成。启动阶段的版本检查是后台提示，`BUGX_DISABLE_VERSION_CHECK=1` 或 cloud-config 的 `disable_version_check=true` 只禁用启动提示，不禁用显式命令。

### 1.3 Host capability sets

    install_adapters =
      agnescode, antigravity, chatgpt, claude, cline, codex, dsh, funide, kimi,
      minimax, opencode, pi, qoder, trea, workbuddy, zcode

    ready_engine_plugins =
      opencode, codex, cline, dsh, claude, pi, zcode, kimi, minimax, antigravity, agnescode

    acp_ready = agnescode, antigravity, cline, kimi, opencode
    acp_todo = chatgpt, workbuddy, qoder, trea, funide
    acp_unavailable = claude, codex, dsh, pi, zcode, minimax

    autonomous_cli_choices =
      claude, codex, opencode, dsh, pi, kimi, cline, zcode

    desktop_registration =
      claude, kimi, zcode, qoder, minimax

autonomous host 选取不是独立事实表：baseline 五宿主来自 `AUTONOMOUS_HOST_BASELINE`
（`interfaces/cli/bugx_cli/hosts/registry.py`），并自动追加声明了
`worker_runtime.autonomous_cli` 的插件（cline、zcode）。`bugx autonomous --host` 与
`bugx goal --host` 的 choices 均由 `autonomous_host_names()` 动态派生。pi 无原生 Task
（native_task=False），自治走无头通道 `pi --approve -p <prompt> --mode json`
（`core/hosts/pi.py` engine_run.autonomous_argv）。

`desktop_registration` 宿主（claude、kimi、zcode、qoder、minimax）在执行 `bugx install` 时自动完成各自当前契约要求的用户级注册，无需用户在应用内手动点击安装。Kimi Code 1.4.x 的唯一注册面是
`<KIMI_CODE_HOME>/plugins/managed/<id>` 与 `<KIMI_CODE_HOME>/plugins/installed.json`
（未设置 `KIMI_CODE_HOME` 时为 `~/.kimi-code`）；旧 `daimon-share`、`plugin-meta.json` 和
个人市场文件不是当前 Kimi Code 读取路径，安装器不再写入。Kimi 注册通过
`interfaces/cli/bugx_cli/commands/plugin_kimi.py::_ensure_kimi_plugin` 实现，能力声明为
`user-agent-registration`；Kimi 的 managed 插件注册由该宿主专用注册器完成，不能落入
ZCode 专用的 `distribution-plugin` 分支（`core/hosts/kimi.py`）。
Kimi 插件级 MCP 的 cwd 固定为插件目录（宿主 `cwd: config.cwd ?? pluginRoot`，cwd 仅允许插件内相对路径），
`--root .` 会指错项目；因此插件清单不声明 `mcpServers`，项目级三通道由
`bugx install --agent kimi` 写入 `<项目>/.kimi-code/mcp.json`（`requires_absolutize=True`，绝对 `--root`）。

Qoder `install --agent qoder` 合并根 `.mcp.json:mcpServers`，以项目绝对 `--root` 登记 `bugx-supervisor`、`bugx-supervisor-worker`、`bugx-cloud`（并自动迁移移除旧 `bugx-docs`）。Windows 使用安装进程的绝对 Python `.exe` 与 `-P -m bugx_cli.cli`，npm 额外传递该安装的 `PYTHONPATH`、`BUGX_ASSET_ROOT`、`BUGX_CLI_SOURCE`。Doctor 和运行时读取项目级 `.qoder/settings.json` 与根 `.mcp.json`，根定义覆盖同名 server。Doctor 将相对 `--root` 或过期 Windows 启动器判为过期。工具调用需要 Qoder 新会话加载配置并完成项目级批准。卸载依据 Claude / FunIDE / Qoder 的剩余登记决定是否保留根配置中的共享条目。

MiniMax Code 3.1.17 使用 `<DATA_DIR>/agents/bugx/agent.md` 注册 `BugX` 自定义 Agent。
`<DATA_DIR>/plugins/bugx/.minimax-plugin/plugin.json` 的 `author` 为字符串，
`mcpServers` 为空数组（Plugin V1 合法形态）；插件级 stdio MCP 的 cwd 被限制在插件根/数据根，
`--root .` 会指向插件目录而非用户项目，因此项目级三通道改由
`bugx install --agent minimax` 写入项目根 `.mcp.json`（MiniMax 兼容读取，绝对 `--root`）。
插件提供 `bugx:bugx-worker` 和 `bugx` Skill。默认 `<DATA_DIR>` 为 `~/.minimax`，可用
`MINIMAX_DATA_DIR` 隔离。主 Agent 的 `x-mavis.avatar` 相对引用同目录的 `bugx-avatar-512.png`。
`minimax_user_agents` 回执含主 Agent、头像、Worker 与项目 MCP 路径。
注册验证覆盖两个入口，实际 MCP 调用、headless 和标准 ACP 尚未验证。

`bugx install --agent antigravity` 安装用户级 `~/.gemini/config/plugins/bugx-review`。
原生主 Agent 为 `BugX`（插件内部 slug 为 `bugx-review`），同一插件还包含 `bugx-worker`、审查 Skill 和官方
`assets/bugx-avatar.svg`；插件级
`mcp_config.json` 承载绑定当前项目绝对 `--root` 的
`bugx-supervisor`、`bugx-supervisor-worker` 与 `bugx-cloud`（自动迁移旧 `bugx-docs`；Antigravity 不自动扫描工作区 `.agents/mcp_config.json` 或 `.agents/plugins/`，切项目需重跑 `bugx install --root <新项目> --agent antigravity`）。安装回执键为
`antigravity_user_agents`，`doctor` 必须调用 Antigravity 专用校验读取用户级受管文件，不能
把 `.gemini/config/plugins` 拼成项目相对路径。Windows `agy 1.5.16` 已由真实
headless Agent 调用 docs MCP 并返回隔离 README 的引用哈希；错误项目作用域被拒绝。
ACP `initialize → session/new` 已用直通引擎启动器真实建立会话；本轮没有得到可解析的
Supervisor/Worker `tool_call` 完成证据，日志出现 `AgentBasePath is not set` 与
`unsupported_tool: call_mcp_tool`。真实 headless Agent 的 docs MCP 调用已通过，但这
不能替代 ACP 工具级证据。完整 claim→worker-start→checkpoint→post 生命周期仍为
`UNVERIFIED`，不得标记为 `COMPLETE`。

### 1.4 宿主逐平台路径审计（2026-11-24）

本轮按宿主逐一检查 Windows、macOS、Linux 的用户级注册根、桌面应用候选和失败语义：

| 宿主 | Windows | macOS | Linux | 结论 |
| --- | --- | --- | --- | --- |
| MiniMax Code | `~/.minimax/agents/bugx/agent.md` 和 `~/.minimax/plugins/bugx`；MiniMax Code.exe 与逻辑盘 Program Files 候选 | 同布局，应用包候选 | 同布局，XDG/PATH 候选 | Windows 3.1.17 包解析与注册验证通过，其他平台未取证 |
| Kimi Code | `KIMI_CODE_HOME`/`%USERPROFILE%\\.kimi-code`；补齐 `Kimi Code.exe`、非系统盘逻辑驱动器与 `.exe/.cmd/.bat` CLI | `KIMI_CODE_HOME`/`~/.kimi-code`；补齐 `Kimi Code.app` 候选 | `KIMI_CODE_HOME`/`~/.kimi-code`；补齐 `kimi-code` 桌面候选 | `AUDITED_OK`（当前协议） |
| Claude Code | `~/.claude`；补齐逻辑盘 `Program Files` 候选 | `~/.claude` + `~/Library/Application Support/Claude` | `~/.claude` + XDG/Claude 候选 | `AUDITED_OK` |
| ZCode | `storage.dir` 现在接受 Windows 绝对路径；逻辑盘候选补齐 | `~/.zcode`/`storage.dir` | `~/.zcode`/`storage.dir` | `AUDITED_OK` |
| Trae | 补齐 Trae/Trae CN 的逻辑盘 `Program Files` 候选与变体识别 | 应用包与 `~/Library/Application Support` | XDG 桌面入口与 PATH | `AUDITED_OK`（发现层） |
| Cline / Qoder | 用户根 `~/.cline` / `~/.qoder`，不依赖盘符 | 同一用户根契约 | 同一用户根契约 | `AUDITED_OK` |
| WorkBuddy / FunIDE | `APPDATA`、`LOCALAPPDATA`、数据目录覆盖和有界进程反查 | 应用包/用户数据目录 | XDG/`/proc` 受控反查 | `AUDITED_OK`（发现层） |
| OpenCode / Codex / Pi / ChatGPT / DSH | 各自项目或受控用户配置；MSIX/DSH 候选不做全盘扫描 | 原生应用/用户配置候选 | PATH/XDG/桌面入口 | `AUDITED_OK`（路径静态审计） |

所有声明 `user-agent-registration` 的适配器都必须返回结构化注册回执；返回空值会被安装事务直接阻断，不得再出现“命令成功但用户级插件未注册”的静默结果。当前轮实际运行环境为 Windows；Kimi Code 已完成实际 managed/installed 注册与项目 MCP 验收，macOS/Linux 的宿主真机闭环仍需各自宿主现场证据，不能由本表静态审计替代。

DSH 安装契约补充：`ecosystem/integrations/dsh/ui` 始终先发布到
`DSH_HOME/plugins/bugx-ui`。仅当 `dsh` launcher 位于已探测的 DSH Desktop 安装根下时，
安装器才调用 `dsh plugin --profile web add`；普通 npm/Python launcher 的插件管理请求
不得执行，失败时保持 `staged`，不影响 DSH Agent、Skill、MCP 或 preset。Windows Desktop
运行时的 preset 名称优先从固定候选路径下的 `resources/app.asar` 头部读取；候选只包括
`%LOCALAPPDATA%\Programs`、`%LOCALAPPDATA%`、`%PROGRAMFILES%`、`%PROGRAMFILES(X86)%`
和 `%PROGRAMW6432%` 下的 `DeepSeek Harness` 目录，不做全盘扫描。
ASAR 包名探测递归读取其 `files` 文件树，匹配任意层级的
`node_modules/@deepseek-ai/<package>`，覆盖 Desktop 当前 `files/dsh/files/node_modules`
布局；不能确认包名时不得猜测，回退到 profile 实际目录。

这些集合不可互换。install adapter 不代表 engine plugin、ACP 或 autonomous CLI 可用。插件 ready 需要六面契约：identity、install、engine_run、worker_runtime、mcp_write、acp。ACP 状态含义：

- ready：实现了 ACP argv/启动契约；
- todo：仓库尚未适配，probe 必须 BLOCKED；
- unavailable：Host 产品没有 ACP entry，probe 不适用。

宿主注册表 schema 版本 `REGISTRY_VERSION = 4`（`core/hosts/__init__.py`）：v3 新增
`WorkerRuntimeFacet.worker_timeout_seconds`，v4 新增 `McpWriteFacet.config_format` 取值
`yaml_patch`（`core/hosts/base.py`）。

- `worker_timeout_seconds`：单 claim 墙钟预算基数，`float | None`，导入期 validate_plugin
  强阻断非正数。当前 cline 与 pi 均声明 `600.0`（`core/hosts/cline.py`、
  `core/hosts/pi.py`）：cline 作为 `resolve_worker_timeout` 的 `base_override`，pi 经
  `core/host_runtime/pi.py` 预算透传执行器注入（见下）；未声明宿主为 None，tier 阶梯
  行为不变（`core/supervisor/worker_runtime.py`：recon 180 / exploit 600 / verify 300 秒，
  重试退避 `1.5**(attempt-1)`，钳制 10–1800 秒，exploit 保底 ≥600）。
- `config_format ∈ {json, toml, yaml_patch}`（`core/hosts/base.py` 导入期 validate_plugin
  强校验）：`json` 走通用 JSON 骨架；`toml`/`yaml_patch` 是非 JSON 形态，通用 JSON
  骨架不得接管，导入期强制 bootstrap/remove/inspect 三件套由插件自有，否则导入即阻断。
  dsh 用户级 cordis patch（`container_key="insert"` 顶层列表，无「名字→条目」映射形态）
  声明 `config_format="yaml_patch"`（`core/hosts/dsh.py`）：探针/诊断按声明分派
  `yaml.safe_load`——没有该声明时 YAML 被当 JSON 解析失败，会结构性误判「未配置」。
- `requires_absolutize` 声明性过期（`interfaces/cli/bugx_cli/commands/plugin.py`）：声明
  该 facet 的宿主（pi/claude 等，stdio MCP server 由宿主进程 spawn，cwd 不是工作区），
  磁盘条目 argv 携带相对 `--root`/`--db` 即判声明性过期并重写为绝对根；绝对形态按
  root 感知 pinned 语义比对，同根重跑逐字段相等 ⇒ unchanged（幂等，不依赖 CLI 进程
  cwd）。
- pi 执行器 `core/host_runtime/pi.py`：预算透传执行器，不复制审计逻辑（心跳、artifact、
  差分验证、checkpoint、UCB1 记账仍由 `worker_runtime._execute_autonomous_worker`
  独家承载）。注入通道是 `resolve_worker_timeout` 的设计扩展点 `BUGX_WORKER_TIMEOUT`
  环境变量（`core/supervisor/worker_runtime.py`）：预算只在委托调用窗口内生效，入口
  保存、`finally` 恢复，异常路径同样恢复，窗口外进程 env 与调用前逐字节一致；窗口内
  profile 预算优先于用户全局 `BUGX_WORKER_TIMEOUT`（宿主事实比全局 env 更具体）。
  语义与 cline `base_override` 一致（退避、钳制、exploit 保底同公式）。

### 1.4 Optional code-index MCP

项目需要结构化代码导航时使用已锁定的 `codindex` server：

    bugx mcp-runtime install --timeout 30
    bugx mcp-runtime start --server codindex

它通过本地 stdio 提供代码索引、调用图和影响面查询。要求 Node.js >=22.5；保持默认
`node:sqlite` 驱动，不设置 `CODINDEX_SQLITE=better-sqlite3`。MCP 配置不得改成运行时
`npx` 或未固定版本的包命令；缺少 lock runtime 时返回 BLOCKED/UNVERIFIED，不把配置存在
误报为服务已加载。

### 1.5 ACP probe status vocabulary

`scripts/smoke/smoke_host_acp.py` 的宿主探活只有四个机读状态；词值是下游
（adversarial_matrix_verify / layer_ceiling_probe）按值比对的契约，禁止改名或新增同义词：

    VERIFIED     探活通过：本次在带真实运行证据——host/worker 双通道结构化 MCP 工具调用，
                 或由本次探活刷新的双通道 Session Proof。唯一代表「探活通过」。
    CONFIGURED   仅 dry-run 配置体检通过：宿主配置里 host/worker 双通道 MCP 注册齐备，
                 未拉起宿主进程；不冒充 VERIFIED。
    UNVERIFIED   已登记环境类成因（AUTH_REQUIRED、PROVIDER_CREDITS_EXHAUSTED、
                 MODEL_UNAVAILABLE、PROVIDER_RATE_LIMITED、PROBE_BUDGET_EXHAUSTED、
                 MODEL_NOT_PINNABLE / MODEL_NOT_OFFERED 等登记项），或探活跑完但无本次
                 在带证据；修复环境或补齐证据后可重跑。
    BLOCKED      可执行阻断：参数非法、宿主 CLI 不可用、探针锁冲突、进程/协议层失败、
                 探活项目构建失败。

exit gate：`_EXIT_OK_STATUSES = {VERIFIED, CONFIGURED}` 返回 0，其余一律 1。失败码处置表
`_ACP_FAILURE_DISPOSITION` 必须完备，未登记失败码 fail-closed 到 BLOCKED，禁止静默降级。

MCP 配置判定按宿主 mcp_write 契约面分支（A1）：`_probe_mcp_write_facet` 读取宿主 MCP
写入面；用户级作用域宿主（`project_relpath=None`）走 `_user_scope_mcp_containers` /
`_verify_user_scope_mcp_config` 的用户级容器探查，project 级宿主走项目级注册检查。
`mcp_configured` 判定与 A1 装配门同一事实源，禁止跨作用域误报。

容器解析按 `mcp_write.config_format` 声明分派（`scripts/smoke/smoke_host_acp.py`）：
`json` 走 JSON 容器解析，`yaml_patch` 走 `_yaml_patch_container`。解析工具缺口（如
PyYAML 缺失）抛 `_UserScopeParseUnavailable`，调用方如实降级 UNVERIFIED/BLOCKED，
不得把工具缺口当成「未配置」的结构性假阴性。dsh 的用户级 YAML patch 含 bugx
host/worker 双通道条目 ⇒ `mcp_configured=True`，同样经该事实源判定。

### 1.6 Provider availability facts

宿主通道可用性事实共享提取：`core/host_runtime/provider_facts.py`（依赖图叶子，仅标准库，
可被上下游同时导入）。受控事实库路径：

    ~/.bugx/facts/cline_provider_facts.json    PROVIDER_FACTS_FILE，存储侧 0600 落盘

- `load_provider_availability_facts`：读取 providers 事实；缺失/损坏 fail-open 返回空，不阻断裁决。
- `credits_exhausted`：判定通道 0 余额/credits 耗尽。优先级：通道条目显式声明（facts/条目/
  settings 下的 `credits_exhausted` 布尔值或 `balance`/`credits` 数值）> 事实库声明 >
  无事实（False，行为不变）。
- 消费方：`host_provider_arbitrator`（聚合层守卫：携带耗尽事实的通道整体降级到健康通道之后，
  healthy + degraded 分区排序，不剔除——仅剩耗尽通道时仍可作为兜底返回）；
  `host_evaluators` 评估层守卫（`is_free_model` 命名短路前查事实，耗尽通道跳过
  TIER_1_FREE 短路，按常规梯队参与排序）：`evaluate_cline_provider` 之外，
  `evaluate_zcode_candidates` / `evaluate_opencode_candidates` / `evaluate_pi_candidates`
  均接受 `external_facts` 注入（None 时回 `load_provider_availability_facts()`），
  四宿主评估共用同一受控事实库，缺失/损坏 fail-open。
- 派发层 fail-closed（`core/launch_phases/worker_orchestrator.py`）：
  `FAIL_CLOSED_PROVIDER_HOSTS`（当前仅 pi）在 `workers --execute` 无任何显式 provider
  时走 `arbitrate_host_provider` 仲裁取最优真实通道；仲裁为空或 mock-only 时
  `_resolve_fail_closed_provider` 返回显式错误终止派发，绝不静默落 mock。显式
  `--provider` 或 runtime provider 100% 尊重，不仲裁；非在册宿主与提示词模式
  （execute=False）行为不变。新宿主加入前必须完成同型集成取证，不得凭宿主名猜测。
- 用户充值或事实变化后，删除或改写该文件即恢复通道优先级；显式通道声明优先于事实库。

## 2. CLI contract

### 2.1 Public entry

项目生命周期必须使用：

    bugx engine --root <project> pre
    bugx engine --root <project> status [--json]
    bugx engine --root <project> workers ...
    bugx engine --root <project> post ...

顶层 bugx pre、bugx status、bugx workers、bugx post 等旧入口不执行，会返回迁移错误。bugx engine 不带 engine args 时默认为 status。engine CLI 为全局 engine 进程设置 project root、global engine root 和 CLI version 环境。

CLI 的布尔选项统一按开关解析：`--force`、`--json`、`--execute` 等选项直接出现即为
启用，省略即为关闭，不生成 `--force=True`、`--json=False` 或 `force=True`。MCP/内部
Python API 的布尔字段仍按各自协议传递，不能把协议字段拼接到 CLI 参数后。

帮助可通过 `bugx help <COMMAND> [ACTION]` 查询。显式项目根在业务分发前解析，重复的 `--root` 会拒绝。引擎先校验结算参数，快照预览不创建 CLI 日志，报告共享策略由启动时的 `--report-policy` 决定。在用户主目录（`~`）不带 `--root` 执行 `bugx install` / `bugx doctor` 时进入用户全局模式：仅装配/校验 `~/.bugx/core`、`~/.bugx/knowledge/global.sqlite3`、全局核心依赖（`codebase-memory-mcp==0.12.1` 与 `tree-sitter-language-pack==1.14.3`，二者在 `install` 与 `doctor --repair` 直接安装、绝不降级放行）及宿主用户级资产（DSH 全局 `cordis.patch.yml` 写入动态无 `--root` 参数），绝不将 `~` 初始化为项目或删除 `~/.bugx/core`；项目级 `hosts.json` + `startup-todo.md` 就绪后即允许等待首次 `pre` 确认云端模式。可选能力（`playwright`/`postmcp`/`codindex`/UI/TUI/效率工具/`MCP 离线 runtime`）延迟至实际进入项目审计时按技术栈由 AI 与用户共同决策启用；修复 MCP 离线 runtime 使用 `bugx mcp-runtime install`，清理遗留 MCP 会话使用 `bugx mcp prune --root <ROOT> --yes`。安装载荷缺失时通过显式的 `bugx update --repair-assets` 恢复，CLI 输出端默认强制 UTF-8 编码与替代码保护，确保在 Windows GBK 及无终端管道下稳定运行；UI 视觉挖掘环境要求 Node >= 20。

帮助调用 help、--help、-h 必须只读。pre/audit 明确拒绝 --allow-degraded；不要通过该参数请求静默降级。

### 2.1.1 Dev mode contract

Dev mode has two independent layers:

| Input | Contract | Required guard |
|---|---|---|
| `BUGX_DEV_MODE=1` | When the current process is a real BugX source checkout, resolve the engine root to `<checkout>/core` so source edits are used without reinstalling | Checkout must have `.git` and `scripts/bump_version.py`; `core/bugx.md` and `core/launch_bugx.py` must exist |
| `BUGX_DEV_ASSET_ROOT=1` | Compatibility alias for `BUGX_DEV_MODE=1` | Prefer `BUGX_DEV_MODE`; exact value is `1` |
| `BUGX_GLOBAL_ENGINE_ROOT=<path>` | Explicit global engine override | Takes precedence over Dev engine; if present, do not claim source checkout is active |
| `BUGX_ASSET_ROOT=<path>` | Explicit asset candidate override | Not equivalent to Dev mode; validate source/installed asset provenance before use |
| `pre --dev` / `audit --dev` | Lifecycle shortcut, not engine-source selection | Defaults `autonomous=true`, `review-mode=mcp-auto`, `fix-mode=auto`, `polling=auto`, `commit-policy=round`, `session-recovery=resume`, `startup-action=start`, `strategy-plan=approve`; it skips strategy questions |

The first read-only proof for source Dev mode is:

    env -u BUGX_GLOBAL_ENGINE_ROOT BUGX_DEV_MODE=1 \
      bugx engine --root <project> path --name launch_bugx.py

The result must resolve to `<source-checkout>/core/launch_bugx.py`. A result under `~/.bugx/core`, a wheel, an npm package, or another directory means source Dev mode is not active. Do not continue to `pre` until the provenance is corrected.

Safe source verification keeps lifecycle mutation explicit:

    env -u BUGX_GLOBAL_ENGINE_ROOT BUGX_DEV_MODE=1 \
      bugx engine --root <project> pre \
      --fix-mode log-only --commit-policy manual --cloud-sync local

Only use `pre --dev` when the target is isolated, reversible, and the user explicitly authorized automatic repair and round commits. Explicit `--cloud-sync` or a saved profile overrides Dev's local cloud default. `--cloud-sync` is accepted through the engine argument passthrough and is also an `init` option; the two calls have different persistence semantics.

Dev mode does not bypass Git, version, MCP, credential, budget, evidence, or Host gates. The next action is determined as follows:

    engine path mismatch -> STOP, inspect process source and override variables
    pre exit 2          -> read BUGX_INTERACTION_REQUEST, wait for real choice
    pre exit 3          -> reinstall/load Host entry, restart Host, rerun pre once
    pre exit 4          -> read BUGX_STARTUP_STATUS, preserve the existing session
    other non-zero      -> collect stderr/status/log, classify BLOCKED or RECOVERY_REQUIRED
    pre exit 0          -> startup gate only; continue lifecycle, not completion

No model text, Task print, `ready`, `claim`, or `pre` exit 0 can be reported as lifecycle completion. Completion still requires real Worker receipts, checkpoint, coverage/evidence, Finding verification, post and settlement.

### 2.2 Autonomous and goal

autonomous contract：

    bugx autonomous --root <project>
      --host {claude,codex,opencode,dsh,pi,kimi,cline,zcode}
      [--workers N] [--model MODEL] [--provider PROVIDER]
      [--max-turns N] [--max-wall-time SECONDS]
      [--agent-timeout SECONDS] [--coverage-manifest PATH]
      [--no-adaptive-wall-time] [--adaptive-baseline VALUE] [--json]

workers=0 means host-derived adaptive capacity. Explicit workers must satisfy the selected WorkerRuntimeFacet bounds. The command may run host installation first. model is not a credential; the current implementation uses a run-time OpenCode model override when applicable. Provider rate-limit is a persistent gate; do not delete provider-window state to bypass it. Successful exit requires result status complete; aborted, blocked, budget, timeout, or incomplete results are not success.

goal contract：

    bugx goal [TARGET_DESCRIPTION] [--root <project>]
      [--host HOST] [--target-coverage PERCENT]
      [--allow-open-findings] [--disallow-quarantine]
      [--max-turns N] [--max-wall-time SECONDS]
      [--agent-timeout SECONDS]
      [--max-unit-retries N] [--max-transient-retries N] [--json]

默认 host=claude、target-coverage=100.0、max-wall-time=14400.0、agent-timeout=600.0、unit-retries=3、transient-retries=5；默认要求无 open findings，quarantine 默认允许。任何放宽参数都必须出现在最终报告。

### 2.3 Audit and report

audit graph 可以返回 ready 与 awaiting_native_agent；awaiting_native_agent 表示等待真实 Native Agent，不是完成。audit deep 是一次性深度流程；报告仍以 receipt、Finding、coverage 和 gate 为权威。

report source 语义：

    project = authoritative project Supervisor state
    eval    = evaluation receipt directory
    auto    = eval fallback only when project source is blocked and eval exists

缺少项目 state 时，报告必须保留 NOT ATTESTED，不得制造 Finding、coverage 或 attestation。

过程态只读视图（`bugx report serve`）：

    /?view=live                     # 无数据静态壳；首次用 #bugx_token= 片段换 HttpOnly Cookie
    GET /api/live?since_revision=N&timeline=20
    GET /api/live/coverage?status=&domain=&module=&offset=0&limit=100&sort=status

- 数据源：当前 lifecycle 的 `state/supervisor.json`、`.coverage.json`（按 revision 配对）、`.summary` 与 lifecycle `state.json`；不新增数据源，不读 `supervisor-perf.jsonl` 正文。
- 响应：`run`（run_id/polling/lifecycle/status/round_no/max_rounds/revision/last_update_ts/last_activity）、`coverage`（total/covered/terminal/pending/by_state/by_domain/by_module）、`workers`（by_state/active_leases/running_workers/timeline）、`findings`（total/confirmed/unconfirmed/by_severity/gate）、`budget`（wall/round_wall/tool_calls/cost_units/rounds）、`blockers`。
- `since_revision` 等于当前 revision 时返回 `changed=false`（必须仍处理 200）；无运行态返回 `empty=true`，主快照不可读返回 `degraded=true` + 固定 `reason`。`BUDGET_EXHAUSTED` 不是终态。
- 认证：Bearer / `X-BugX-Token` / HttpOnly Cookie；query token 不接受；无凭据 `/api/live*` 返回 401。只读 GET，无 finding 裁决/补丁/重跑入口。
- 隐私：只输出状态、计数、时间、unit 标识与固定原因码；不含源码正文、PoC、日志正文、finding 标题/描述、claim 秘密字段或绝对路径。

## 3. MCP server contract

### 3.1 Server identity

    protocolVersion: 2024-11-05
    serverName: bugx-supervisor
    serverVersion: 0.1.23
    hostHeartbeatIntervalSeconds: 5.0
    transport: local stdio

Server 是有限请求处理器，不替 Host 长轮询，不自行启动 Worker，不进行隐式项目初始化。tools/list 的真实握手后写入 session proof；proof 必须绑定 scope、lifecycle、run 和实际会话身份。

`initialize.instructions` 提供遍历顺序：先侦察（`bugx_knowledge_route`、`bugx_harness_status`、`bugx_supervisor_status/gate/coverage`），再按 `next_action` 定向取证，不要重复全量读取同一范围。`tools/list` 每个工具带 `annotations`：`readOnlyHint=true` 仅用于经 handler 副作用审计证明**不写持久状态、不产生消费/计费事件**的 14 个查询工具；`status`/`gate`/`coverage`/`file_leases` 因会回收过期租约，`knowledge_route`/`lesson_retrieve`/`tool_matrix`/`incident_hints`/`retrieve_slice`/`inspect_source` 因会记录消费或节省账本、`scheduling_telemetry` 因经 `status()` 标记过期 lease，均标 `readOnlyHint=false`；`extract_ego_subgraph` 因会记录消费事件同样为 false；`destructiveHint` 统一为 false。误标只读会让宿主跳过审批或并发调用，故新增只读工具必须附 handler 副作用证据。

#### 3.1.1 Proof selection and host-channel freshness

`core/skills/mcp_session_proof.py::iter_session_proofs()` 是唯一 proof 读取入口：

- 输入同时包含 schema-1 `mcp-session-proof-{host,worker}.json` 与 schema-2
  `<state>/mcp-sessions/<uuid>/proof.json`；不得设置任意 32/512 候选上限；
- 候选按文件 `st_mtime_ns` 降序；拒绝 symlink、超限/损坏 JSON、跨 root，以及 schema-2
  目录名不等于 `instance_id` 的记录；`engine_build` 匹配、PID 存活与 start token 一致性
  由消费方施加（门禁见 `mcp_process_tracker`，ACP 探针刻意不按引擎版本过滤）；
- schema-1 legacy 记录同样受严格校验：`schema_version` 必须是 1、文件名角色必须等于
  `role`、`root` 必须匹配目标项目、`pid` 必须安全可探活、`loaded/callable/healthy`
  必须是布尔值、`updated_at` 不得明显位于未来；不满足即整条丢弃，而不是当作空对象；
- Host/Worker 独立选择最新有效 `ACTIVE`。`RETIRING` 只在同角色没有 `ACTIVE` 时兜底，
  投影必须为 `loaded=true, callable=false, healthy=false`；`CLOSED` 保留审计回执但不参与就绪；
- 活动年龄由 proof 自己发布：schema-2 取 `written_at`，schema-1 取 `updated_at`；
  `session_proof_activity_age()` 无有效 proof 时返回 `None`，不得推断为零或活跃；
- 新鲜度按角色区分（`proof_is_fresh()`）：host 心跳每 5s 重写 proof，故 `role=host` 的活动
  年龄超过 `HOST_PROOF_MAX_AGE_SECONDS=60` 即视为失效，不得贡献 `loaded/callable/healthy`；
  worker 无等价周期心跳，进程存活且 start token 匹配即可，禁止套用 60s 阈值；
- 数值边界 fail-closed：`pid` 必须是 `0 < pid <= 2**31-1` 的非 bool 整数
  （`is_valid_pid()`），时间戳必须是正有限数；`10**400`、`float('inf')`、深层嵌套 JSON 等
  畸形输入按 `SessionProofError` 丢弃候选，不得抛 `OverflowError`/`RecursionError` 冒泡。

`core/mcp_handlers/channel_lifecycle.py::_read_host_channel_unavailable()` 是
`host-channel-unavailable.json` 的唯一读取/自愈入口。该快照属于已废弃的独占会话时代，
多宿主架构不再写入，只保留历史残留的读取自愈：

- 时间戳可解析且在 TTL 内、`holder_pid` 为空：保留冲突，不推断持有者存活与否；
- 时间戳可解析且在 TTL 内、`holder_pid` 已知、`holder_process_start_token` 非空且与当前
  进程启动 token 一致、进程存活：返回冲突，`available=false`；
- 过期、未来时间越界、时间/TTL 不可解析（含超大整数）、畸形或超大、PID 非法或已死、
  已知 PID 但缺少或不匹配启动 token：清除快照，返回 `(None, True)`；
- 无记录：返回 `(None, False)`；
- 自愈只删除该快照，不发送信号、不删除 proof，也不把任何 `controller.lock` 文件内容或
  零字节墓碑当作内核锁证据。

### 3.2 Roles

host：

- Supervisor control plane；
- start、gate、finish、fail、recover、next-round；
- Finding verify/confirm；
- target rebinding、budget reset、checkpoint salvage；
- graph orchestration。

worker：

- claim、worker-start；
- tool-call、heartbeat；
- checkpoint、submit-finding；
- 受控 probe 和 worker graph checks。

shared：

- status、gate、coverage 和只读知识/观测工具；
- shared 不表示任意角色都可以执行所有副作用参数，仍按工具表 role gate。

Worker 必须通过 BUGX_NATIVE_AGENT_ID 或宿主等价机制传递真实身份。一个固定字符串不能代表多个 Worker。

### 3.3 Resources and prompts

Resources：

    bugx://state/status
    bugx://state/coverage
    bugx://state/coverage?offset=<n>&limit=<n>
    bugx://findings/recent
    bugx://knowledge/mistakes
    bugx://profile/target

Prompts：

    bugx-audit-explore
    bugx-fuzz-mutate
    bugx-repro-verify
    bugx-gate-decision

Prompt、resource 和 tools/list 只能提供上下文或协议事实；它们不构成生命周期完成证据。

### 3.4 Tool inventory by role

Host-only tools：

    bugx_supervisor_start
    bugx_supervisor_pull
    bugx_supervisor_detach
    bugx_supervisor_file_leases
    bugx_supervisor_merge_enqueue
    bugx_supervisor_merge_process
    bugx_supervisor_merge_status
    bugx_supervisor_merge_land
    bugx_supervisor_findings
    bugx_supervisor_reset_budget
    bugx_supervisor_rebind_target
    bugx_supervisor_sync_finding_decisions
    bugx_supervisor_verify_finding
    bugx_supervisor_confirm_finding
    bugx_supervisor_bootstrap_coverage
    bugx_supervisor_reopen_finding
    bugx_supervisor_admit_business
    bugx_supervisor_salvage_checkpoint
    bugx_supervisor_next_round
    bugx_supervisor_bind_context
    bugx_supervisor_finish
    bugx_supervisor_fail
    bugx_supervisor_recover
    graph_start
    graph_next
    graph_bind_agent
    graph_cancel
    graph_finalize
    bugx_mining_harden

本轮契约增量（2026-11-30，多宿主共通性修复）：

- CLI `bugx supervisor hosts --json`：条目含 `state/heartbeat_age_seconds/max_concurrency/active_domain/stale/inflight_claims`，`totals.stale_active`；`--prune` 只物理清除离线超保留期条目，active 永不淘汰。
- CLI `module_coverage discover --write`：把重建清单写回 `--manifest`；写回前跑启动门禁自校验（含异常兜底），未通过拒绝写盘；省略 `--write` 仅打印（历史行为）。
- `bugx_supervisor_recover` / `bugx supervisor recover`：仅当「只有孤立 revision fence、无 state/backup」时清除栅栏并回到 `NO_RUN`；任一快照存在一律 fail-closed。
- 宿主注册：claim / heartbeat 通道写入 `active_module`（由 unit key 解析）；解析不到不覆盖既有值。

本轮契约增量（2026-12-08，多宿主自治闭环与参数校验自愈）：

- `bugx autonomous --model <model>`：除 OpenCode 外同步穿透至所有支持 `model` 参数的自治宿主入口（含 Codex CLI `-m <model>` 与 `pre_recon_scout` 侦察子命令），不修改宿主全局默认配置；Codex 沙箱运行态额外授予 `~/.cache/codebase-memory-mcp` 写权限并在探针环境默认设置 `SEMGREP_ENABLE_VERSION_CHECK=0`。
- MCP `-32602` 参数校验失败：`_error_payload` 返回 `error_code="INVALID_PARAMS"`、`interactive_required=false`、`next_action="FIX_ARGUMENTS_AND_RETRY"`，不再误标为 `PROMPT_USER` 导致自治宿主误判 `BLOCKED` 中止；真实缺认证/交互或运行时阻断仍维持 `PROMPT_USER` / `interactive_required=true`。
- 自治 Finding 裁决与收尾：`run_host_autonomous` 移除“有 `pending` 即杀宿主”的 `stop_when` 误杀守卫，改为只要待裁决集合变化即放行后续宿主回合（同集零推进仍以 `finding_confirmation_pending` fail-closed 阻断）；`AUTONOMOUS_HOST_PROMPT` 统一在全覆盖且 `open_findings` 清零后执行 `bugx engine --root . post --final`。
- 内容失效重派：`worker_orchestrator` 复用 `lease_manager.claimed_units_this_round(state)` 并在 `stale_occupied` / `claim_sync` 中跳过 `fenced_from_attempts=True` 的历史代 claim，`COVERAGE_CONTENT_INVALIDATED` 退回的单元可在同一 Round 重新领卡覆盖。

Worker-only tools：

    bugx_supervisor_claim
    bugx_supervisor_worker_start
    bugx_supervisor_tool_call
    bugx_supervisor_heartbeat
    bugx_supervisor_checkpoint
    bugx_supervisor_begin_long_call
    bugx_supervisor_run_sandboxed_probe
    bugx_supervisor_submit_finding
    graph_context
    graph_run_check
    graph_checkpoint
    bugx_ingest_coverage
    bugx_inspect_mobile_ui
    bugx_minimize_repro
    bugx_query_behavior_graph
    bugx_audit_web_conformance
    bugx_test_verify
    bugx_blackbox_run

Shared tools：

    bugx_supervisor_status
    bugx_supervisor_gate
    bugx_supervisor_coverage
    bugx_knowledge_route
    bugx_harness_status
    bugx_oracle_suggest
    bugx_lesson_retrieve
    bugx_tool_matrix
    bugx_incident_hints
    bugx_request_token_renewal
    bugx_efficiency_card
    bugx_get_stage_harness
    bugx_distill_evidence
    bugx_inspect_source
    bugx_scheduling_telemetry
    bugx_global_telemetry
    bugx_retrieval_metrics
    bugx_record_telemetry
    bugx_mining_explore
    bugx_mining_audit
    bugx_test_mutate
    bugx_retrieve_slice
    bugx_extract_ego_subgraph
    bugx_contract_scan
    bugx_memory_query

总工具数为 72（含 `graph_*` 8 个）。工具名存在不代表当前 role、Host、scope 或生命周期允许调用；role gate 和 claim epoch 始终优先。**Worker 通道另受 DOC-241 A5 暴露白名单约束**（仅 11 个核心原子工具：supervisor 协议 8 项 + `bugx_inspect_source` + `bugx_test_verify` + `bugx_blackbox_run`）；"Shared tools" 是 role gate 分类，不等于 Worker 可见面，`bugx_contract_scan`/`bugx_extract_ego_subgraph`/`bugx_retrieve_slice` 等规划期工具由 Host 调用。

**验收收据与证据投影（DOC-013）**：`acceptance-evidence-receipt.json` 的 `receipt_version` 必须为 `1.1`，并携带 `source_binding`（`schema/kind/repo_root/head_start/start_capture/dirty_start/dirty_end/new_dirty_paths/runtime_state_paths/dirty_scan_end/head_drift/commit_policy/commit_status/worktree_digest/worktree_digest_status/status`）。`status` 为 `bound|dirty_declared|partial|unknown`；COMPLETE 只接受 `bound`/`dirty_declared`，`partial|unknown` 必须按未验证处理。起点快照在每个会话首次启动时采集，全新项目的首个会话同样采集（不被记成续接）；有启动记录后补采的旧会话标 `resumed`。`verify_acceptance_receipt(path, expected_head=...)` 仅在声明「当前工作树已验证」时传 `expected_head`，历史归档核验不传。`bugx_distill_evidence` 改为 Head–Middle–Tail 确定性投影，并新增可选 `artifact_ref`（项目内相对路径）：提供时页脚含路径与 SHA-256，缺省时明示未归档。

**黑盒复合入口（DOC-018 / DOC-019）**：Worker 统一使用 `bugx_blackbox_run`，`capability` 取 `explore/generate/case_run/assert_prepare/assert_ingest/traffic_capture/traffic_replay/surfaces/validate/redteam/fuzz/fuzz_concurrency/fuzz_stateful/differential_verify/minimize`。执行委托 `run_sandboxed_probe`（argv-only、≤60s、Supervisor 观测收据），产物写入本次 claim 的 `artifact_root/blackbox/`。语义裁决必须由宿主回填绑定 request/screenshot/DOM 三哈希的 verdict；缺失/伪造/undetermined 一律 `UNVERIFIED`，且只能产生候选 Finding。流量回放默认只读；401/403 按 `BLOCKED`。`redteam` 必须提供项目内 `bugx.redteam-authorization.v1` 与 `acknowledge_authorized=true`，授权文件不得在 claim `artifact_root` 内且 mtime 不得晚于 `claimed_at+5s`；它只执行固定目录内的非破坏性注入（报错/时间盲注、SSTI、只读穿越、可选 `echo` 标记）与越权差分，`cmdi_echo` 默认关闭；PUT/PATCH/DELETE、破坏性载荷、production 环境不可表达；报告只输出 `CANDIDATE/NEGATIVE/BLOCKED/UNVERIFIED`，确认仍走 `verify_finding`+confirm 门。原四个不可达工具已删除。`bugx_supervisor_claim` 响应额外返回 advisory `test_surfaces`（按 unit 文件与项目画像推导，不参与租约与 claim 原子性）；`explore`/`traffic-capture` 支持 `--observe` 最小观测窗口（默认 0.8s/2s）。

**图证据分母（DOC-011）**：`bugx_extract_ego_subgraph` 返回 `resolution`——`graph_unresolved_local` 是本地解析缺口（歧义/动态/缺符号），`graph_external_or_unknown` 是外部或内建调用；`by_node_truncated=true` 表示节点级计数被 5000 条上限截断。`include_impact=true` 追加 1-3 层 entry/sink 可达注解，是**结构性下界**，不是缺陷概率。"该函数没有调用方/没有影响面"一类结论必须同时引用这两个分母，不能只看返回的边。

**契约候选**：`bugx_contract_scan` 只扫描同仓静态字面量调用与服务端路由，返回 `dangling_consumers` 候选（`confidence=0.55`、`external_api_possible=true`）；候选不是 Finding，必须经过人工或差分验证才能进入 `submit_finding`。

**记忆分层与新鲜度（DOC-012）**：`bugx_knowledge_route` 仅 `trigger=preflight` 额外返回 `repo_context`——`module_map` 是最多 8 条模块 L0 摘要（`status=ok|stale|unavailable`、`as_of_revision`、`truncated`），`mental_model` 是仅基于**本地** incident/review/tool_usage 的确定性聚合（类别、签名频次、工具偏好；样本不足返回 `insufficient_data`），不参与调度、覆盖或 Finding 判定。经验卡新增 `stale`/`freshness`/`as_of`：带 `source_fingerprint` 的 pattern 在指纹不匹配时降为 0.5 倍分，匹配时按 30–180 天衰减至下限 0.5；无指纹的通用经验不衰减；`include_pattern_ids` 强制返回不受影响。账本 schema 为 15，旧库必须显式 `bugx lesson migrate`（先备份、失败回滚）；`project_modules` 与 profile 同事务写入，revision/fingerprint 不配对时返回 `stale` 而非旧摘要。preflight 总预算 1050 token，超限按固定顺序裁剪并置 `truncated=true`。

**节省账本**：`bugx_efficiency_card` 的 `retrieval_savings` 是**进程会话**账本，只记检索/切片替代整文件读取的节省，遵循"每会话每文件一次、单次最多 8 个文件、无新文件不记账"；进程重启归零，不是持久化 KPI。

**双口径耗时**：`bugx_efficiency_card` 的 `timing` 同时给出 `wall_clock_seconds`（有效墙钟）、`life_active_seconds`（本轮 `life_runs[].elapsed_seconds` 求和）与 `parallelism_ratio`（life 求和 / 墙钟）；`life_runs` 缺失、损坏或没有本轮记录时 `life_active_seconds=null`、`coverage="unmeasured"`，不得把 0 当真实值。跨轮 life 通过 `round_id`/`round_at_finish` 过滤；`parallelism_ratio>1` 表示本轮存在并行/重叠工作。

遥测事件由引擎自动产生：`code_review`（CLI post 与 MCP finish，`event_id=cr:<session>:<round>`）、`session_summary`（`ss:<session>`）、`round_summary`（`rs:<session>:<cycle>`）、`attack_graph` 与每日 `installation`/`heartbeat`。宿主只有在需要补报工具侧特有指标时才调用 `bugx_record_telemetry`，不得重复提交引擎已自动产生的同一 `event_id`；`summary`/`metrics` 中禁止源码、路径或凭据明文。

`bugx_scheduling_telemetry`、`bugx_retrieval_metrics`、`bugx_global_telemetry` 是本地只读诊断面（进程内/SQLite），不进入远端审查事件流；远端统计以 `code_review` 为主，`session_summary`/`round_summary` 用于时间线与会话聚合。

Supervisor 只读门面共享同一状态分类：工作区未初始化返回 `UNINITIALIZED/INITIALIZE_PROJECT`；已初始化但 run 未 start 返回 `NO_RUN/START_RUN`，此时 `bugx_supervisor_coverage` 的 coverage 为空、revision=0、`initialized=true`。禁止把未开跑兜底成重装指引。

`status` 始终带 `coverage_summary`（`total/by_state/covered/terminal/processed/pending/complete`）与 `shared_coverage`（项目级共享覆盖原始条数，`validate=false` 时 `validation=deferred`）；`coverage` 各分支带 `summary`。`covered` 是严格证据覆盖，`terminal` 含 `not_applicable/removed/superseded`，`processed` 为非 pending。lifecycle 封存后 `status` 返回 `next_action=LIFECYCLE_SEALED`、空 `recovery_chain` 和 `lifecycle_hint`，一切 `rebind/start/recover/reset_budget/claim/pull/checkpoint/next_round` 均拒绝；`lifecycle_history` 给出跨轮终态（旧轮次 `source=runtime/legacy=true`）。

Web/UI 入口为 `bugx probe [--timeout-seconds <秒>] ui --root <项目> --url <URL>`。
外层看护默认 120 秒，允许显式设置到 1800 秒以内；它不替代页面/动作自己的超时。
`manifest.json` 绑定项目根、
run ID、浏览器引擎/版本、视口、原生缩放、截图哈希、axe-core 和场景结果；schema 为
`bugx.ui-audit.v4`。`dynamic-evidence.json` 是版本化清单引用。Web 标准检查器回读哈希、
截图和观测结果。`DESIGN.md` 的 `bugx-ui` 提供 token、组件、对比度、重排、`journeys`、
`keyboard` 与 `checks`。动态规则除原有五项外，新增 `target-size`、`text-spacing`、
`text-resize`、`forced-colors`、`layout-integrity`；`target-size` 通过显式启用 axe 规则
执行，其余在隔离页内测量并还原。`--breakpoints auto` 从已加载 `@media` 推导断点边界；
`--browser chromium|webkit|firefox` 切换引擎（非 Chromium 无原生 zoom 证据，记
`UNVERIFIED`）。`--baseline-dir` + `--update-baseline` 保存 PNG/ARIA 基线，
`--baseline-max-diff` 控制像素阈值；仅 ARIA 变化为 `UNVERIFIED`。`--crawl --max-pages`
做同源有界跨页 token/错误/溢出检查；`--fuzz-steps/--fuzz-seed` 做种子化 monkey；
`--ux-signals` 采集 CLS/LCP（仅 ADVISORY）；`--pseudo-locale` 做文本膨胀；`--no-static`
关闭静态 CSS 设计 lint。`--reference-url` 使用同配置的浏览器对照截图。`--repair-css`
默认预览，`--apply` 需要回环目标，验证 `repair.json` 和二次收据，新增视觉退化会回滚。
视觉模型输出可带归一化 `bbox`/`confidence`，低置信度或无 anchor 重叠降为 `uncertain`，
仍只作 `ADVISORY`。

### 3.5 bugx-cloud dual-scope & project-capability server contract

- **Transport & Channels**：默认采用「远程优先（Remote-First）」策略直连只读云端端点 `/api/v1/mcp/cloud?contract_version=<X.Y.Z>`（由旧 `/api/v1/mcp/docs` 升级而来，并自动迁移宿主配置中的 `bugx-docs` 条目）；网络不可达或传入 `--docs-transport stdio` / `BUGX_DOCS_OFFLINE=1` 时自动无感降级为本地 `stdio` 网关 (`bugx mcp docs serve --root . --db .bugx/knowledge/docs.sqlite3`)。项目私有文档（`project:<id>`）严格本地隔离，永不上云。
- **Dual-Scope Isolation**：
  - `bugx:official`：优先读取 `~/.bugx/cache/docs/<contract_version>/<sha256>.sqlite3`（经 `sync.lock` 单飞锁、1.5s manifest 超时、`contract_version` 前缀校验、SHA-256 + `PRAGMA quick_check` 验签并原子切换 `current.json`，旧文件即时或 `.gc-pending` 延迟物理删除）；离线、未配置或服务端未就绪时自动回退至随包基线 `core/bundled_docs/`。
  - `project:<id>`：仅扫描当前工作区可控 Markdown（`README*`、`docs/**/*.md`、`core/**/*.md`），严格落盘在 `<ROOT>/.bugx/knowledge/docs.sqlite3`，绝不上云。
- **Section-Chunked Schema & Tools**：索引层采用 `document_sections` + `sections_fts (tokenize='trigram')`，提供 `resolve_library`、`search_docs`、`list_sections`、`fetch_doc`（按标题路径切分且保留嵌套 `###` 子标题，匹配失败返回规范 TOC 清单），并新增 `plan_project_mcps` 工具：根据项目特征与技术栈从云端目录实时规划推荐所需的第三方/可选 MCP（云端不可达时自动回退本地 `capability_planner`），`install`/`pre` 阶段会自动安装匹配的可选 MCP（如 `codindex`、`postmcp`、`playwright`）并同步写入宿主配置。
- **Airgap & Orthogonality**：`BUGX_DOCS_OFFLINE=1`、`cloud.docs_remote_enabled=false` 或 `--mode local-only` 下保证 `bugx-cloud` 零出网；文档检索只做无状态只读操作指导 RAG，与 18 张表的结构化错题/经验台账 `lesson-ledger.sqlite3` 及语言数据集 `seed_corpus` 严格正交分离、互不合并。

Storybook 使用 `--storybook <base> --list-stories` 或 `--story <id>`，从 v4/v5 index 取证，
绑定 story ID、预览路径及 index 哈希。场景通过 `story` 选组件画布，`--reference-url`
指向参考 Storybook 基地址。`token_source` 将项目内 DTCG 或 Style Dictionary JSON 映射到
根 CSS 变量，收据保留文件哈希。失效引用、循环和越界路径都在采集前阻断。

## 4. Mandatory lifecycle algorithm

Host/Worker 编排必须实现以下顺序：

    1. Host runs pre and obtains project/polling/lifecycle/run context.
    2. Host calls bugx_supervisor_start (with join_active=true default so concurrent hosts share the active lifecycle).
    3. Host calls bugx_supervisor_pull (preferred for multi-host elastic sharding: assigns non-overlapping domain-clustered units, sets write_access=false in mine mode, or write_access=true + isolate_worktree=true in fix mode) and dispatches the returned claim/unit_ids to workers; standalone workers without pre-assigned units call bugx_supervisor_claim for one unit (automatically skipping files locked by peer hosts).
    4. Worker immediately calls bugx_supervisor_worker_start.
    5. Worker records every tool use with bugx_supervisor_tool_call.
    6. Worker renews lease with heartbeat during long work.
    7. Worker calls checkpoint with a stable checkpoint_id.
    8. Worker may submit candidate Finding; it cannot confirm it.
    9. Host independently verifies and then confirms/rejects the Finding.
   10. Host reads gate, coverage, findings and report state.
   11. Host calls next_round only when gate is unsatisfied and recovery/next work is valid.
   12. Host calls finish/post only after finish policy is satisfied.

要求：

- claim response execution_state=claimed，不是 running；
- claim/start 是两个独立证据；
- 单次 claim 默认一个 work unit；bundle allowance 只能来自本地 orchestrator 的明确契约；
- checkpoint retry 复用同一个 checkpoint_id，避免重复事实；
- lease epoch/claim epoch 不匹配时 fail-closed；
- Host 控制面动作按 `hosts.json` 注册的多宿主身份裁决，同一项目可有多个 host 通道；
- next_round 返回 GATE_UNSATISFIED 时不得当作成功；
- 没有人工补写状态、补发命令或替 Agent 决策时，自治流程才可能进入终态。

### 4.1 judge 两段式租约与无人值守会话看门狗（2026-12-05）

- `judge collect` 的宿主簿记 claim（`provider=judge-collect` / `judge-flow`）没有独立进程、设计上不心跳，存活契约是 1800s 租约本身。任何心跳断流判据（`heartbeat_timeout_no_process_evidence` / `heartbeat_timeout_beyond_lease`）都不得在租约到期前预占它；到期仍由 `lease_expires_mono` 判定回收，下一轮 `collect` 的 `_release_interrupted_judge_claims` 负责清理中断遗留。
- `judge --settle` 的诚实收口：没有 active/submitted claim 且单元未 `covered/verified/passed` 的裁决写 `settle_skipped` 并返回非零；已覆盖的重复裁决写 `settle_duplicate` 按幂等通过；`settle_summary` 带 `accepted/rejected/skipped/duplicates`。宿主看到非零必须重收/重判，不得把丢单当成功。
- `judge collect/settle` 在每个 CLI 阶段边界续一次会话 runtime 心跳，覆盖没有 MCP 通道的纯 CLI judge 波次。
- `pre --autonomous` 自动拉起单实例会话看门狗 `core/runtime/session_watchdog.py`：锁 `.bugx/locks/session-watchdog-<lifecycle>.lock`，日志 `.bugx/logs/watchdog.log`。只有 Supervisor revision 变化、judge 产物更新、host 通道心跳新鲜或仍有有效租约 claim 时才续 runtime 心跳（无证据绝不伪装存活）；runtime 被 `orphaned_session_reconciled` 误杀且 Supervisor 仍 `RUNNING` / `CHECKPOINT` 时最多救援 3 次（`recover_orphaned_runtime`，保留原 aborted life_run 并标注 `recovered_by`）；人为 abort、预算耗尽、lifecycle 终态、无进展超窗和 4h 硬墙钟均退出。`BUGX_DISABLE_WATCHDOG=1` 关闭自动拉起。

### 4.1.1 云端判读中继与源码出网同意门（2026-12-06）

- `bugx engine judge --relay [--packages <file>]`：把 `collect` 产出的判读包经服务端交给第三方模型，裁决写入 `state/judge/relay-verdicts-<ts>.json`，结算仍执行 `bugx engine judge --settle <该文件>`。返回码：`0` 全部有裁决；`2` 存在未裁决（可重试）或回执未能入账；`3` 源码出网被拒（零出网）。
- 前置：`bugx config set judge.source_egress true --acknowledge-source-egress`（独立三态同意项，默认禁止）；设备策略硬禁止时无法开启。需已登录（设备令牌或 API Key）。
- 回执模型必须在已校准集合内，否则拒绝结算并在首个回执后停止上传。校准：`bugx engine judge --calibrate --model <provider/model> [--min-agreement 0.90 --max-miss-rate 0.05 --min-samples 20 --min-bug-samples 5]`，返回 `0` 表示进入集合；`bugx engine judge --list-calibration`、`--revoke-calibration <provider/model>`。
- 未裁决的来源：`invalid_json`（模型输出不是合法裁决）、`sensitive_hit:<类别>`（包命中敏感规则，未发出）、`local_path_leak`、`model_not_calibrated`、`rejected:<reason>`、`upstream_failed:<...>`。`quota_exhausted` / `auth` / `endpoint_missing` / `no_active_channel` 会中止余下判读包（记为 `skipped:<原因>`）。
- 出网内容：判读包去掉 `_claim`，指向证据根、项目根、用户目录的路径换成 `<evidence-root>`、`<project-root>`、`<home>`。服务端限流为每 IP 每分钟 15 次，中继自动保持请求间隔。
- 记账：回执 token 按 1 token = 1 cost unit 计入 Supervisor 成本预算；逐笔回执在 `state/judge/relay-receipts.jsonl`。硬禁止开关：`BUGX_JUDGE_SOURCE_EGRESS_BLOCKED=1` 或托管策略文件 `/etc/bugx/managed-policy.json`（`BUGX_MANAGED_POLICY` 可改路径）。
- 已完成本地 loopback CLI E2E 与真实 Codex headless 判读/红队验证；真实 `bugx-server`（PG/Redis `PRE-3`）联调仍未验收，使用前需先核对服务端与模型校准集。

### 4.1.1 多设备协同并发与接力挖掘（DOC-021 P1 + DOC-023）

- **Opt-in、复合身份与入场门槛**：默认 `cloud.campaign_enabled=false`（`bugx config set cloud.campaign_enabled true` 或 `--networked` 开启）。开启且已登录后，`pre` 阶段 `core/cloud_sync/campaign_client.py` 检查 5 项 git join gate（含忽略 `.agents` 与 `.bugx` 未跟踪路径；`domain_archetype` 合成底座夹具隔离写入 `.bugx/artifacts/fixtures/`，不污染工作树），通过后以 `participant_id = device_id:worktree_hash:lifecycle_id` 加入战役、尝试跨 Commit 保守 Tree Diff 覆盖继承（写入 `inherited-coverage-proofs.json`）并领取带单调 `lease_epoch` 的渐进 `allocated_units` 租约，侧载写入 V2 `campaign-binding.json`（`schema_version=2`，并在 `campaign-latest.json` 记录 `participant_id` 与 `lease_id` 供 `bugx campaign release` 使用）。联网协同下 Attack Graph 增量联邦与静态骨架缓存默认开启（`opt-out`，可通过 `cloud.attack_graph_sync=false` / `cloud.skeleton_cache=false` 或 `BUGX_CAMPAIGN_GRAPH_SYNC=0` / `BUGX_CAMPAIGN_SKELETON_CACHE=0` 关闭，且 `telemetry.data_sharing=false` 强制硬关）。
- **子集覆盖、三泳道外发与多端联动**：当存在 `allocated_units` 时，`coverage_*` 与 `reconcile_checkpoint_coverage` 区分云端继承凭证与本地实跑单元（`FindingWorkflow.invalidate_coverage` 严格 purge-first）；Supervisor 覆盖与仲裁事件、Attack Graph 增量分别通过 `campaign-outbox.json`、`finding-outbox.json`、`attack-graph-outbox.json` 锁外排干，`redteam` 接入 `TargetEnvCoordinator` 共享靶场槽位/Fuzz 去重，交互审批支持 `/control/stream` SSE + HTTP 中继。
- **运维 CLI 与 Live UI**：`bugx campaign status`、`bugx campaign sync`、`bugx campaign release`；实时进度面板仅在激活协同战役时显示协同进度区块（客户端 AI API Key 与模型路由完全由用户本地管理，不上云协调）。

### 4.2 按语言分派的电池与编译证据（2026-12-05）

- **settle 证据回传**：`judge --settle` 从 claim 的 `artifact_root` 重读探针产物时原样回传 `evidence_kind`。2026-11-29（`5a3943e2`）至本修复之间，回传缺失该字段，判读路径的 `clean` 裁决一律落 `unverified`（tokcaddy 实测 356 条 clean 全部如此）。缺字段的旧产物仍 fail-closed：重跑 `judge collect` 重新取证即可，已有裁决文件可直接 `--settle`，不必重判。
- **电池按语言分派**（`core/planning/judge_pipeline.py` 的 `run_battery`）：`.py` 走 importlib 电池；非代码资产（json/yaml/toml/lock…）只跑 `asset-integrity`，不再生成 importlib 伪影；TS/JS（`.ts .tsx .mts .cts .js .jsx .mjs .cjs`）与 Rust（`.rs`）在 `asset-integrity` 之外追加 **compile 证据**（`core/planning/language_battery.py`）。静态画像口径同步：非 Python 源码不再做 Python AST 分析，不再因 `syntax-error` 被全部打成 `dangerous`。
- **compile 证据**：每个工具链对项目只跑一次项目级检查——`tsc --noEmit --listFiles -p <tsconfig>`、`cargo check --workspace --message-format=json --offline --locked`——结果按诊断归属扇出到每个源文件。缓存键 = 目标指纹 + 检查配置 + 源文件戳，源码一改即作废；结果与日志在 `.bugx/state/lang-check/<ts|rust>/<键>/result.json`。证据 `command` 形如 `cargo check … <compile-check:cargo <文件>>`：exit_code=0 表示该文件无诊断，非 0 时 stderr 是诊断正文，可直接据此定位缺陷。
- **诚实边界**：只有被编译器真实处理过的文件才得到证据。`cargo check` 中途失败时没轮到的 crate、不属于任何已编译 crate 的散落 `.rs`、tsc 存在语法错误（`TS1xxx`）时被整体跳过的语义检查，一律不产证据（内部记 `unknown`），单元退回仅 `asset-integrity`。未被默认 feature 启用的 `#[cfg]` 模块会随所属 crate 一起记 `pass`，这是已知局限。
- **不代装、不联网、不写工作区**：只用项目本地 `node_modules/typescript` 或 PATH 上的 `tsc`/`cargo`，缺失时检查记 `blocked` 并在 collect 打印原因。cargo 构建产物写 `~/.bugx/cache/lang-check/cargo-target/<项目键>/`，`Cargo.lock` 不被改写（`--locked`），子进程环境只透传工具链必需项。
- **语言编译检查门**：`judge collect` 首次遇到 TS/Rust 单元时在后台拉起检查，原地最多等待 `--lang-wait <秒>`（默认 25，上限 110）；仍未完成的单元本波顺延（不 claim、不派判读），打印 `N 个单元等待语言编译检查（后台进行中），本波顺延`。宿主重跑 collect 即可。判读日志新增 `lang_check_result` / `lang_check_unavailable` / `lang_check_error` 事件；检查调度自身出错不阻断判读，单元按无编译证据派发。
- **业务链路组合关单**：参与单元含 TS/Rust 文件时，须各参与文件都有 `pass` 的 compile 证据才关单；既无可导入的 Python 模块又无编译证据路径（如 Go/Java）时不关单并打印原因。
- **非 Python 判读包契约**：判读包携带 `language`（`python` / 语言名 / `asset`）。非 Python 单元的 finding `reproduction` 写成人类可读的复现配方（命令、输入、预期与实际输出），宿主不把它当 Python 执行，实证由宿主用 argv recipe 完成；`probe_requests` 仍只接受纯 python 观测代码。
- **Python 复现命令契约**：finding 的 `reproduction` 只接受 `python3 -c <单行代码> [参数…]`（按 argv 直接交给解释器，不经 shell）或 `python3 <项目内脚本> [参数…]`（脚本必须是项目 root 内已存在的文件）；其它解释器、`-m` 等解释器选项、越界或不存在的脚本一律拒绝且不产证据。非零退出记 `failed` 并作为复现实证（`reproduction_poc`，须绑定 finding），零退出记 `passed` 并先向 Supervisor 登记收据再入 checkpoint。

## 5. Evidence and checkpoint contract

checkpoint payload 应绑定：

    checkpoint_id
    project_id / project_root identity
    polling_id
    lifecycle_id
    run_id
    round
    worker_id
    claim_epoch / lease
    findings
    coverage
    evidence
    notes

每个 evidence receipt 的最小可验证字段：

    command
    exit_code
    artifact_path
    artifact_sha256
    target_fingerprint
    timestamp
    worker_id
    run_id
    round
    lease
    status

evidence status 只有：

    passed, failed, error, skipped, blocked

Coverage status 是另一套枚举：

    pending, covered, blocked, unverified, partial,
    not_applicable, stale, removed, superseded, corrupted

covered 是 coverage value，不是 evidence status。pending、partial、unverified、stale、blocked 是 coverage debt；corrupted 是全局阻塞。缺少 artifact hash、target fingerprint、exit code 或身份绑定时，不能填 passed。

DOC-017 载荷预算（fail-closed）：单条 finding canonical JSON ≤32 KiB，单次 checkpoint payload ≤256 KiB。超限在 Supervisor 摄入边界拒绝、任何状态突变之前生效；MCP 回包 `data.payload_feedback` 携带 `{limit_bytes, actual_bytes, largest_finding, next_action, remediation}`，`next_action=RETRY_WITH_SMALLER_PAYLOAD_AND_FRESH_REVISION`。长正文/大数组必须写入 `claim.artifact_root`，在 `evidence_bundle.artifacts` 用 `{path, sha256}` 引用；claim 提交后不能拆成多次 checkpoint。拒绝会另起事务记 `lifecycle_blocked/checkpoint_rejected`，不写 `last_checkpoint_id`，同 `checkpoint_id` 带更小 payload 可重试；`checkpoint_submitted` 事件带 `payload_bytes`。

Worker 任务包中的 `【CONTEXT_MANIFEST】` 是交接元信息（`mode/full_ref/included/omitted`），不是证据：`omitted` 只表示预算裁剪，完整先验按 `full_ref` 回读；`WORKER_CLAIM_FACTS` 永不裁剪。

judge 电池与复现证据还必须显式携带 `evidence_kind=behavioral|compile|introspection`。`checkpoint_payload_from_verdict` 只允许 `behavioral` 与 `compile` 证据晋升 `covered`；`inspect <symbol>` 与 `module members` 固定标记为 `introspection`，缺字段或只有审视证据一律保持 `unverified`。settle 从磁盘重读证据时 `evidence_kind` 原样回传（缺失即 fail-closed）；同单元多条可晋升证据取信息量最大者（真实执行 > 编译/类型检查 > 资产完整性），单单元 claim 的兜底同样只认本单元的证据。失败的 behavioral reproduction 只在同一裁决存在 Finding 时作为 `reproduction_poc` 覆盖主单元，不得跨单元复用；`insufficient_data` 与 `artifact_only` 的既有裁决不被该规则放宽。

覆盖继承沿链溯源（`core/coverage/coverage_discovery.py`）：covered 判定带 `inherited_from`
备注时沿备注继续向祖先溯源。单跳直接采纳；多跳成功返回 `chain=<polling-id>/<lifecycle-id> -> ...`
供结算日志留痕。fail-closed 条件（不随链条放宽）：任一跳清单缺失/无法解析/scope 无 covered
判定；任一跳存在矛盾的本地非 passed 记录（自报 covered 却有 failed/error）；链条成环或深度超过
`MAX_INHERITED_CHAIN_DEPTH = 32`；链条终点自称本地产出却没有本地 passed 记录。继承绝不复制
证据文件、绝不改写字段，源记录 `target_fingerprint` 漂移与 `observed_at` 年龄信号原样保留。

双轨目录排除与渐进式发现（DOC-AIREV）：
- **Track 1（静态白名单）**：`symbol_index` 与探针层自动硬排除 `.git`、`node_modules`、`.tools`、`artifacts` 等已知通用依赖/构建产物；
- **Track 2（AI 语义扫尾）**：白名单不是万能的，白名单放行后的剩余顶层目录须通过 `coverage review-packages` / `review-apply` 由宿主 AI 基于证据逐一复审并移出非产品目录（持久化于 `.bugx/knowledge/coverage-review.json`）；
- **Tier-1 初始化骨架**：`bugx init` 默认以 `files` 模式建立轻量骨架避免大仓启动挂死；`symbol_index.audit_units` 采用 `.bugx/cache/symbol_cache.db` 持久化缓存与多核并发解析支持大仓全量运行。

run_sandboxed_probe 的边界是 argv-only、禁止 shell launcher/operators、timeout 0.5–60 秒和 artifact/evidence 记录；它不是 OS 文件系统 sandbox。AI 不得向用户宣称更强隔离。

探针包 `core/probes/__init__.py` 按 PEP 562 模块级 `__getattr__` 惰性加载
（`_LAZY_MEMBERS`）：BaseProbe 保持 eager（probe_registry 注册面依赖），其余探针成员
首次属性访问才 import；`from core.probes import X` / `from core.probes.X import Y` /
子模块直 import 三种消费形态语义不变。引擎门禁链不再为重型探针依赖支付 eager
import 税。

## 6. Finding verification and finish policy

Finding state machine：

    candidate -> verify -> confirmed
                       \-> rejected

submit_finding 只产生 candidate。verify_finding 由 Host 执行两条独立 positive cases 加固定 negative control，并记录 receipt/hash。`recipe` 必须包含 `positive` 与 `negative_control`（均含 `argv` 与 `oracle: {"kind": "exit_code"|"stdout_contains"|"json", ...}`）、`cwd`、`oracle_reference` 及 64 位 SHA-256 `oracle_hash`，且 `argv` 元素严禁包含 `;`、`&&`、`||`、`` ` ``、`$(`、`>`、`<` 等 shell 运算符。confirm_finding 必须绑定 verify receipt；Worker 自报、模型判断或单个正例不够。 checkpoint 受理后（claim=submitted、同 Round 且已有 checkpoint digest）可经 append 通道补交 finding：findings-only 提交（coverage/evidence 留空），差分证据由宿主落盘 finding-evidence-*.json 并挂入 finding.evidence；跨轮或无 digest 仍拒绝。

REFUTED 是结构性证伪终态，schema 强约束（`core/ledger/finding_lifecycle.py`，NR-5 fail-closed）：

    block_reason ∈ REFUTED_BLOCK_REASONS
      = non_reproducible | by_design | fixed_upstream
        | evidence_insufficient | dynamic_probe_cleared

并要求 `refuted_by` / `refuted_evidence` / `original_severity` 结构化字段。理由只允许取自
枚举，自由文本敷衍视为未提供；违规写入直接抛 `LifecycleError` 强阻断。旧格式（字符串
confirmation、空 block_reason、severity 塌缩 info）明确拒绝，补齐结构化字段后重判。

历史台账的原级已丢失时禁止补写合法枚举：`original_severity="unknown"` 必须同时携带
`severity_unknown_reason`，`refuted_strength()` 与 `refuted_validation_status="legacy"`
会把这类记录标为不可按证伪强度消费。`retriage-legacy` 只处理裁决文件中逐条给出证据引用的
记录（填合法原级还必须有 `severity_evidence`），未裁决记录保持 legacy 原样；
`reconcile()` 亦不再把历史 REFUTED 回补成 `unverified`。

Finding 定位按四键唯一匹配（`core/supervisor/finding_workflow.py`）：verify 预检、验证
落账与 `confirm_finding` 都把传入 key 与每条 finding 的 `fingerprint` / `id` /
`finding_id` / `_finding_key` 四键比对，唯一命中才通过；零命中或多命中一律
`InvalidCheckpoint` fail-closed。只放宽到唯一匹配，不放宽到模糊匹配。

派生 findings.json 结算前置校验（`core/launch_phases/finding_settlement.py`）：
`findings_json_stale_vs_authority` 对派生视图与 Supervisor 权威态做两条从严信号——
`supervisor_binding.findings_revision` 落后于权威 revision；权威终态（confirmed/rejected）
未在派生视图同态出现（落后或反向篡改）；以及同 lifecycle 内由 `continue_small_lifecycle()`
自动推进到更高 Round（`state/life.json` 已记录 `old_round` 结算且当前 `round` 已大于 `old_round`）后遗留的带 `supervisor_binding` 旧轮派生视图（同轮次篡改 `run_binding` 仍交由快照校验 fail-closed 拦截）。命中即 stale：`refresh_stale_findings_json`
把旧文件改名为 `.stale-backup`（冲突追加时间戳，绝不覆盖）并放行 post auto_build 从
权威态重建；一致文件幂等不动。检查自身失败不放大阻断，交由快照校验兜底。`continue_small_lifecycle()` 在从上一 Life 过渡到下一 Round 时也会主动归档已结算的 `findings.json` 至 `snapshots/`。
`findings-confirm` 在派生视图不存在、权威态已有 Finding 时，先按 `auto_build_findings_json`
同一口径物化再从权威态整体重建（manual 判读回路此前因此被结算成 no-findings）。

finish gate 需要同时检查：

- coverage 不是 false，且所需 coverage gate 已满足；
- 没有 open findings；
- Finding confirmation ready；
- 需要并发的 life 满足并发要求；
- 没有 budget/deadline blocker；
- 报告已经持久化；
- graph flow 的 recon、repro、review 有 digest，且没有 candidate bugs；
- repair_preview 还有 confirmed bug、patch/check 完成和 regression observation passed。

典型状态：

    RUNNING
    CHECKPOINT
    NEXT_ROUND
    STALLED
    INCOMPLETE
    COMPLETE
    BUDGET_EXHAUSTED
    FAILED

开放 Finding、confirmation pending、并发不足或 coverage debt 通常只能是 INCOMPLETE；预算或期限原因是 BUDGET_EXHAUSTED。不要通过 allow-incomplete 把 INCOMPLETE 改名为 COMPLETE。

## 7. Failure and recovery contract

| 观察 | 必须返回或保留 | Host 下一步 |
|---|---|---|
| ACP 未适配 | BLOCKED 或 UNAVAILABLE | 不伪造 ACP session；换 ready Host 或报告阻塞 |
| MCP role 错误 | FAILED/BLOCKED | 重新以正确 role 建立 session；不调用越权工具 |
| claim 后未 start | STALLED/INCOMPLETE | 重新派发或回收 claim；不要声称 Worker running |
| heartbeat/lease 丢失 | RECOVERY_REQUIRED 或 STALLED | Host salvage/recover；校验 epoch |
| checkpoint 失败 | CHECKPOINT/RECOVERY_REQUIRED | 用同 checkpoint_id 重试或 Host salvage |
| MCP/tool error | FAILED 或可观测重试状态 | 记录错误与退出码；超过 retry 转 ABORTED/BLOCKED |
| provider rate limit | BLOCKED | 等待持久化窗口或按明确输出恢复；不删 window |
| 预算耗尽 | BUDGET_EXHAUSTED | 由 Host/用户确认后 reset-budget 或结束 |
| coverage debt/open Finding | INCOMPLETE | 新轮次、verify/confirm 或明确报告债务 |
| 宿主输出截断 | UNVERIFIED/ERROR | 缺失 receipt 字段不能补写 passed |
| post/share 失败 | RECOVERY_REQUIRED | 读取 report-consumption 和 post receipt，走 recovery |
| owner 进程死亡后跨会话 --final | aborted + successor_closeout_admitted 留痕 | 证据齐全才 admit（见下）；无死亡证明 fail-closed 拒绝 |
| serial_authorization 身份漂移 | BLOCKED | runtime_run_uuid 必须是 canonical UUID 或引擎 lifecycle run_id 形态 |
| 409 项目身份冲突 / 同步失败 | RECOVERY_REQUIRED 或自动自愈 | 运行 `bugx cloud projects list` + `add` 对齐，或由 0.1.6+ 自动自愈；严禁 10+ 工具调用反查代码 |

### 7.1 查手册与自愈优先于源码逆向工程（禁止 10+ 工具调用反查代码）

当 AI 宿主或 Agent 遇到 CLI 报错、门禁阻断或同步失败时，**严禁连续调用 3 次以上工具翻读底层源码（如 `core/cloud_sync/*.py`、`commands/*.py`）或运行临时 Python 脚本逆向推导**！
标准一步到位处置流程：
1. 优先阅读 CLI 报错现场给出的 AI 解决建议；
2. 直接查阅排障手册 `docs/01_guides/03_TROUBLESHOOTING.md` 对应章节，或运行 `bugx guide "<关键词>"`；
3. 执行官方标准命令（如 409 身份冲突执行 `bugx cloud projects list` 与 `bugx cloud projects add --project-slug <SLUG>` 对齐）一步到位解决。

跨会话 owner_cancelled 收口（E1 观察 #3，`core/launch_phases/post_phase.py`
`_supervisor_owner_cancelled_proof`）：owner 进程死亡后 runtime 被孤儿裁决收敛为
aborted，「本会话 pre 授权」跨会话不可达，诚实 INCOMPLETE 收口永久不可达。合法接手 =
以下证据全部在场，任一缺失 fail-closed：1) runtime 为 aborted 终态；2) 项目布局下
runtime 的 lifecycle_id 等于 current.json 当前绑定；3) Supervisor 权威链在场
`operation=lifecycle` / `gate=owner_cancelled` 阻断事件（D27 宿主取消回传，即 owner
死亡证明）；4) 链身份绑定同一 lifecycle（round_id 相等且 run_id 在允许形态集合内）且
会话代际一致。admit 后向 runtime 追加 `successor_closeout_admitted` 事件留痕。

serial_authorization lifecycle run_id 形态：引擎 lifecycle run_id 由
`_expected_supervisor_run_id`（`core/launch_phases/supervisor_bridge.py`）派生为
`lifecycle-<session_id>-<lifecycle_id>`（session_id 即 polling_id，消除跨 polling 撞键；
无 polling 上下文的遗留单轮布局回退裸 `lifecycle-<lifecycle_id>`）。
`core/supervisor/serial_authorization.py` 强制 runtime_run_uuid 为 canonical UUID 或该
形态；Supervisor run_id 与 runtime 采纳形态必须一致，身份映射不清时不得宣称完成。

恢复会话结算语义（`core/supervisor/budget_governor.py`，三维度）：维度 1 在把 expired
报成重试债前，先检查各 expired claim 的单元是否 100% 沿链继承覆盖（manifest 行带
`inherited_from` 备注 + 溯源可达 passed）；全继承的 claim 标记
`superseded_by_inheritance`（hash-chain 事件 `expired_claim_superseded_by_inheritance`
留痕）并移出 expired 集合不再重派，任一单元未覆盖/伪造/溯源失败则整包保留进重派
路径。维度 2 只豁免 `require_parallel` 的并发证明债（`_RECOVERY_PARALLEL_PROOF_REASONS`）：
`_recovery_closeout_exemption` 三条件全真才豁免并落 `parallel_gate_inherited_closeout`
留痕——① Supervisor 权威链在场 `operation=lifecycle` / `gate=owner_cancelled` 死亡
证明；② 覆盖普查全部清单行沿链继承覆盖或历史 covered，且本轮无新增 passed 证据；
③ owner 死亡锚点后 `found_total` 增量为 0（finding 无 `origin_receipt.sealed_at`
不可归属时同样不成立）。fail-closed 红线：三条件缺一即拒绝；探针/清单/证据基础设施
故障一律维持原门禁（legacy 行为），只在快照留诊断字段，绝不借故障放宽。

report consumption phase：

    OPEN -> POSTING -> SETTLED
                   \-> RECOVERY_REQUIRED

普通 status、claim 不会默默恢复损坏状态；recover 是 Host 显式动作。任何失败必须进入 COMPLETE、ABORTED、BLOCKED、RECOVERY_REQUIRED、INCOMPLETE、BUDGET_EXHAUSTED 或 FAILED 等可观察状态，不得无限等待。

## 8. RSI autonomous loop ledgers

`scripts/verification/rsi_self_reflection.py` 的自治循环按 `DIMENSION_PIPELINE` 顺序流转：
static_scan → runtime_e2e → capability_audit → performance_baseline → pain_mining →
capability_expansion → 回到 static_scan。循环由以下台账驱动（路径相对仓库根）：

    state/rsi-loop/task_ledger.json        TASK_LEDGER 能力工作台账
    state/rsi-loop/pain_signals.json       PAIN_SIGNALS_LEDGER 痛点信号
    state/rsi-loop/upgrade_plan.json       UPGRADE_PLAN_LEDGER 升级方案
    .bugx/rsi-loop/question_stats.json     QUESTION_STATS_LEDGER 题目退役统计
    .bugx/rsi-loop/time_ledger.json        TIME_LEDGER 耗时账本
    .bugx/rsi-loop/startup_baseline.json   time_model 性能基线（within_budget 判定）

TASK_LEDGER 双动作 `_TASK_LEDGER_ACTIONS`（只此两个）：`degrade_contract` = 契约存在
（expansion 面）；`verify_pass` = 真机验证闭环（audit 面，桥接进 `_verified_capabilities`）。
`_record_task_done` 幂等：同 module+action+status=done 不重复写。契约存在不等于验证通过，
两个动作不互相替代（F-328 防重复触发的单一真源）。

耗时预算按场景分档（F-P3）：`TIME_PROFILES` = interactive 0.5h / ci 8h / overnight 24h /
weekly 168h，`ACTIVE_TIME_PROFILE = "ci"`。派生规则：大型 = 档位×7，小型 = 档位÷8（下限
0.1h）；权威判定走 `_budget_hours_for()`（读激活场景档）。`PRODUCT_IDENTITY.time_budget`
的 `*_budget_hours` 字段只是同公式派生镜像（保留规模分界 small 1000 / medium 200000 /
large 2000000 行、`sample_module_minutes=9`、`assumed_concurrency=2.1` 实测校准）；
外推挖掘时长超预算即输出 P0 缺口并降级策略。

思考门禁情境题库 `QUESTION_REGISTRY`：每题字段 id / stage / text / applies / evaluate，
可选 `required` 与 `blocking`（默认 True）；stage 取值 `preflight`（执行前）与
`postflight`（执行后）。选择规则：stage 匹配 + 未退役 + applies(ctx)；维度声明的
`required_questions` 强制保底注入。机械化进化退役：非 required 且 blocking 的题，累计评估
≥ 20 次（`_QUESTION_RETIRE_EVALS`）且从未阻断（blocks==0）→ 写入 question_stats.json 的
retired；required 题永不退役；账本损坏视为无退役（宁可多问，不少问）。
`pre-time-budget`（时长在用户预算内）与 `pre-waste`（无未消灭的耗时浪费）是 preflight
required 题（仅 performance_baseline 维度 applies），构成执行前的耗时/浪费双闸。

pain_mining 维度执行器：对 `PRODUCT_IDENTITY.pains` 逐痛点检索 HN Algolia
（`https://hn.algolia.com/api/v1/search`，免认证，tags=story，hitsPerPage=5，超时 10 秒），
命中痛点关键词的条目落账 pain_signals.json 且 `bugx_coverage=uncovered`（升级 covered 需要
证据）；同一 URL 被多个痛点命中时 matched_pains 并集合并；网络不可达 fail-open 记 skipped，
不阻断循环。

## 9. Interaction contract

待回答问题由 Host/用户控制：

    bugx interaction list --root <project> --json
    bugx interaction show <question_id> --root <project> --json
    bugx interaction answer <question_id> --request-id <request_id> --value <value> --root <project> --json
    bugx interaction cancel <question_id> --request-id <request_id> --root <project> --reason <reason> --json

AI 不得猜测 data sharing consent、report policy、tooling choice、repair strategy、destructive action 或 recovery decision。未回答问题必须保持 BLOCKED/待交互；回答需要真实 question_id 并写入状态。

启动问题只以当前 `BUGX_INTERACTION_REQUEST` 为准。若有 `resume_args`，用该请求的 `request_id` 提交真实答复，再按返回的 `resume_args` 续接原命令。信箱核对生命周期，拒绝过期或已消费的请求。没有 `resume_args` 的问题按其声明的操作处理。blocked 交互环境下 report_policy 仍采用 local，普通问题不要求启动请求标识。

`engine status --json` 分别报告 `runtime`、生命周期 `coverage` 和 `supervisor`。会话心跳、Worker 活动、调度轮次及生命周期轮次各自有独立字段。仅在当前结构化门禁或明确授权边界需要人工决策时发问。

## 10. Privacy and network contract

- model name 不等于 Provider credential。
- auth status 默认只显示存在性和状态；auth verify 可能网络访问。
- credentials 默认在用户级 BugX 路径；不得读取、打印、上传 token/refresh token/API key。
- cloud status 是本地状态查询；sync、upload、log-report、非 dry-run feedback 是显式网络动作。
- sync scope 为 project、global、all；未指定时读取用户级默认，显式 scope 优先。
- sensitive policy 为 block、redact、allow；detail mode 为 full、summary；data sharing false 硬阻断 cloud push/pull。
- 发送前要记录 consent、scope、detail mode、sensitive policy、payload 摘要和网络结果。
- 不要把 .bugx/、MCP wire log、业务源代码或完整 artifact 放入公开模型上下文。
- 环境变量设置和作用域以[环境变量参考](../04_reference/01_ENVIRONMENT_VARIABLES.md)为准。`BUGX_PROJECT_ROOT` 是项目根候选，`BUGX_CLOUD_API_BASE` 是远端地址覆盖，`BUGX_GLOBAL_*` 是用户全局范围；不能互相替代。
- `BUGX_INTERACTION_REQUEST` 是引擎输出，不是 AI 可自行填写的配置；`BUGX_NATIVE_AGENT_ID`/`BUGX_MCP_SESSION_PROOF` 是身份或 session 证据，不得伪造。`BUGX_NON_INTERACTIVE=1` 或 `BUGX_HEADLESS=1` 不代表同意 gate；`BUGX_ACCEPT_DATA_SHARING=1` 只有在用户明确授权后才能设置。

### 10.1 Cloud egress matrix

把云端能力按数据面区分，禁止用一条路径的成功替代另一条路径的证据：

| path | entry | payload | scope/default | network/local effect | completion evidence |
|---|---|---|---|---|---|
| knowledge sync | `bugx cloud sync` | V2 knowledge records（patterns/incidents/tool experience/consumption/tombstones；project 层有本地过滤） | `project|global|all`；显式 `--scope` 优先，省略时读 `cloud.sync_scope_default`，未配置默认为 `project` | 双向；每层 `pull baseline → push → pull`，写 SyncStore/outbox/inbox/conflict/dead-letter | 每层 summary + `cloud status --json` cursor/error/queue/conflict 收敛；0/`ok` 不足够 |
| project profile | `bugx project sync` | `wire_project_profile(profile)` 的紧凑项目画像/代码指标 | 当前 root；无 knowledge scope | 单向网络，登记/写 `<ROOT>/.bugx/cloud-project.json`；完整 profile 留本地 | JSON `status=ok`, `project_id`, `synced=true`, remote result |
| telemetry | 引擎自动产生 `code_review/session_summary/round_summary/attack_graph`，普通 CLI 命令每日最多一次安装/心跳；`bugx telemetry status|flush|upload` 查看/排空队列 | 独立飞轮 outbox 的脱敏事件/metrics；schema v3 带 session/round、host/model、耗时/token/finding/coverage；安装事件只带作用域化 installation ID、匿名 device ID、版本/渠道/制品类型/平台；strict 只保留结构化指标 | 用户级 outbox；batch default 20；未配置时门禁默认开启；event_id 幂等 | 单向；成功发送项从 outbox 清除，失败保留/递增 attempts/记录 last_error；401 先 refresh 重试一次；`telemetry.data_sharing=false` 或 `BUGX_TELEMETRY_ENABLED=0` 时本地/远程均停 | 启用时看 `telemetry status --json`（count/event_types/last_error）、inspect、egress audit、flush 的 `sent/remaining` 和服务端统计；关闭时 `flush` 不联网且返回 0 只表示跳过 |
| judge relay | `bugx engine judge --relay` / `--calibrate` | 判读包出网视图：源码切片、依赖切片与探针输出，已剥离 `_claim` 并把本机路径换成占位符 | 独立三态同意 `judge.source_egress`（默认禁止），设备策略硬禁止优先 | 单向 POST `/api/v1/agent/judge/relay`，服务端转给第三方模型；每 IP 每分钟 15 次 | 裁决文件、回执流水 `relay-receipts.jsonl`、返回码 |
| diagnostic report | `bugx cloud log-report` | 诊断日志尾部；default 256 KB，handler clamp 1..1024；device/version/kind/payload | 当前 root；kind default `cli-diagnostics` | 单向 POST，需 auth/配额；日志可能含路径和上下文 | 上传前审查 + bytes/lines、网络结果、退出码 |
| lesson feedback | `bugx cloud feedback` | 本地 feedback 的 lesson_id/outcome，最多 100，附可选 run/project | 当前项目/lifecycle filter | `--dry-run` 无网络；非 dry-run 单向 POST | dry-run 预览或 updated/missing、网络结果、退出码 |
| issue/crash reporting | `bugx feedback` / `bugx issue report` / 顶层未捕获异常及 AI 运行报错自动诊断 | 异常堆栈、环境上下文、会话与近 30 天用量 `usage_summary`、近 120~200 行日志与 `redaction_level`（默认 `minimal`：仅遮蔽真实密钥与 `env`/`headers`，保留 Prompt/输出/代码/真实路径/错误码/`session_id`/全量 Token 用量；传 `--mask-source` 或设 `strict` 则全遮蔽源码/Prompt/路径，24h 指纹去重 + 本地 Outbox 兜底） | project/global；支持 `--attach <fingerprint>` 补充说明 | 单向 POST `/api/v1/agent/issues`；自动上报受 `auto_report_enabled` 门禁与 `BUGX_NO_AUTO_REPORT=1` 约束 | 终端打印工单指纹/编号；离线落盘至 `~/.bugx/cache/crashes/` 并在次启动 Flush |
| bundle | `cloud export|upload` | export 生成的指定 V2 JSON bundle | export default project/full；upload 以输入 bundle scope 为准 | export 本地原子写；upload 网络并采用 snapshot、强制 baseline pull | bundle SHA-256 + snapshot_id/version + upload 后 status |

知识同步的 `detail-mode=summary` 只是删除部分 pattern/incident 详情，不能当作“无业务内容”或“无敏感数据”。`sensitive_policy` 的值是 `block|redact|allow`；配置缺失时实现缺省 `redact`，`allow` 须显式设置。非 `allow` 策略的出网决策摘要在 `~/.bugx/logs/sync-policy-audit.jsonl`。

遥测门禁统一由 `core/cloud_sync/consent.py:telemetry_enabled()` 裁决。未配置持久化值时默认 `true`；`bugx config set telemetry.data_sharing false` 会清空飞轮 outbox、停止本地统计写入，并让知识同步 push/pull 进入撤销态。持久化的 `false` 是硬撤销，不能用 `BUGX_TELEMETRY_ENABLED=1` 或调用方传入 `data_sharing=True` 绕过；该环境变量只在未持久化撤销时覆盖当前进程，非法值按关闭处理。`telemetry flush/upload` 关闭时不联网、返回 0 并打印已关闭；该 0 只表示安全跳过。普通 CLI 命令还会每日最多尝试一次安装/心跳事件，首次 `installed`、之后 `heartbeat`，通过同一 outbox 传输。
判读包出网由另一道闸门 `core/cloud_sync/consent.py:require_judge_egress()` 裁决：`judge.source_egress` 未表态即拒绝，默认不出网；遥测的同意或撤销都不影响它。AI 不得替用户开启该同意项。

AI 在用户要求“上传数据”时仍必须先分类并说明 telemetry 数据面；但不能把“未见用户逐次确认”误判为实现上的关闭，因为当前产品默认开启。用户明确要求不上传时，先执行 `bugx config set telemetry.data_sharing false` 或在当前进程设置 `BUGX_TELEMETRY_ENABLED=0`，再继续只读/本地路径。

### 10.2 Cloud state machine and recovery

`bugx init` 从 CLI 发行资产安装标准通用 Skill `.agents/skills/bugx/SKILL.md`（DOC-004 极简 RAG 架构），包括重新初始化已有项目的路径。普通初始化保留已有文件，`--force` 刷新不同内容前备份。用户上手以云登录、项目绑定、首轮推拉和经验复用为主线，按需运行 `bugx guide "<关键词>"` 获取操作指引，见 [BugX 平台 Skill](../../skills/platform/bugx/SKILL.md)。仅当用户明确要离线才引导 Local。已有 `local` 先核对当前账号和授权，获得全量授权后再执行 `cloud sync --scope all`。只授权部分数据时拒绝该同步请求。同步包含 project 且成功时设置 `done`。认证验收看 `auth_verified=true`，同步验收看本次各层推拉和队列证据。初始化成功和 `onboarding=done` 都可早于本轮实际同步成功。

AI 处理 cloud 命令时必须先执行以下只读分流：

```text
cloud status --scope all --json
auth status --json
auth status --verify --json   # 只有需要网络认证证据时
cloud conflicts list --scope all --json
cloud dead-letter list --scope all --json
```

决策规则：

1. `data_sharing_revoked`：`STOP`。不得换 scope、删配置或继续 `pre`；只有收到用户明确重新授权后才更新 consent。
2. `auth_state` 非 valid 或 `--verify` 返回 network/TLS/auth error：`BLOCKED`。修复认证/端点后最多重试一次原 scope；不要直接重试完整 `all`。
3. open conflict：`STOP` 扩大同步；让用户选择 `conflicts resolve --side local|remote`。remote 方向会联网拉权威内容，失败时冲突保持 open。
4. dead-letter：先保留 list/status 和错误；后续同 scope sync 处理可重试项。`purge --confirm` 是删除动作，先确认归档文件存在；不能用 purge 作为恢复。
5. `ack_pending=true` 或返回 `committed=true`：标记 `RECOVERY_REQUIRED`，因为本地可能已导入而 ACK 未完成；不 reset、不重复 upload，先恢复网络/认证，再进行一次明确的同 scope sync。
6. 只有错误明确指向可恢复 cursor/baseline 失配时才建议 `cloud sync --calibrate`；payload、权限、TLS、账号和 project identity 错误不能用 calibrate。
7. `project sync`、telemetry、log-report、feedback 彼此独立；必须分别记录 payload 类别和结果。

最终状态只能根据结构化状态和实际网络结果选择 `COMPLETE`、`BLOCKED`、`RECOVERY_REQUIRED` 或 `UNVERIFIED`。工具列表、配置文件写入、服务端任意 JSON、Task 打印和命令退出 0 均不是 cloud egress 的充分证据。

文件锁与诊断自愈约束：任何并发写操作均通过 `core/secure_atomic.py::file_lock` 串行化；缺少平台锁原语时抛 `LockBackendMissing(LockUnsupported)` 强阻断；`heal_stale_locks` 仅做只读枚举，禁止删除 `*.lock` 文件。非 worktree 场景的并发写使用 `core/secure_atomic.py::atomic_write_if_sha256`（冲突抛 `FileConflictError`）防止盲覆写。

多宿主并发读写隔离与串行合并协议（DOC-010）：跨 Lifecycle 文件互斥由项目级 `active-file-leases.json`（`bugx_supervisor_file_leases` / `cli.py file-leases`）统一管理；源码修复期通过 `bugx_supervisor_pull(write_access=true, isolate_worktree=true)` 由调度器统一分配外置 `git worktree`；修复验证闭环后经 `bugx_supervisor_merge_enqueue` → `bugx_supervisor_merge_process` 串行执行热点派生文件守卫、rebase 与 Post-Rebase 最小验证并原子推进集成分支；主工作树干净时才允许 `bugx_supervisor_merge_land` 快进合入主分支；队列仍有待合并项时 `bugx_supervisor_finish` 强制阻断。

凭据与敏感状态读取统一使用 `core/secure_atomic.py::read_regular_file`：有界普通文件、组件级 no-follow、POSIX dirfd 固定；无 dirfd 平台使用重解析点检查与文件身份复核；FIFO 以非阻塞打开拒绝，任何不安全或变更状态均 fail-closed，禁止回退到 `Path.read_text()`。

## 11. Readiness rule

以下任何一项缺失，都不能返回“产品功能已验收”：

1. 真实 Host ACP/Headless 入口建立 session；
2. tools/list handshake 和 session proof；
3. Host/Worker identity、project/polling/lifecycle/run 映射；
4. claim、worker-start、tool-call/heartbeat、checkpoint 的真实 receipt；
5. Finding verify/confirm 或明确无 Finding 的 gate 证据；
6. coverage、finish、post、report/integrity 的结构化结果；
7. 至少覆盖 ACP timeout/cancel、MCP failure、checkpoint retry/failure、heartbeat loss/lease reclaim、provider limit、budget exhaustion、open Finding 和 output truncation 的可观察处置。

仅有 parser、schema、prompt、模型文本、loopback 或单元结果时，机器状态必须是 UNVERIFIED 或 BLOCKED。当前实现和本文件的契约可以被源码确认，但真实宿主 ACP、自治闭环、远端 cloud 和跨平台安装的运行证据仍需目标环境单独提供。


## 结算栅栏（DOC-SETTLE）

- `bugx_supervisor_finish` 可带 `drain_timeout_seconds`(30-3700)：peer 在途时返回
  `DRAINING{settlement}`，此时禁止续领新单元（`claim` 拒绝 `SETTLEMENT_DRAINING`、
  `pull` 返回 `WAITING_SETTLE`，均 retry_after_ms=2000）；排干后重试 finish 收口。
- CLI 等价：`bugx engine post --drain [--drain-timeout N]`；超时 rc=3 并自动释放栅栏。
- 无 `--drain` 时行为不变（`active_workers_remaining` fail-closed）。

## 12. 存储分片与事件压缩契约（0.1.8）

- coverage 不再内联进 `supervisor.json`：写入 `<state>.coverage.json`（cur 代）与
  `<state>.coverage.bak.json`（上一代）双代 sidecar，主快照仅保留 `coverage_sha256`；
  读侧按快照 revision 配对（cur 优先，bak 回退），双代皆不匹配 →
  `RECOVERY_REQUIRED: coverage sidecar 与快照 revision 不匹配`（fail-closed）。
  解析 supervisor.json 的工具必须经 `RunState`/`read_coverage_for` 合并，禁止直读主快照取 coverage。
- 事件字段压缩：`append_event` 单字段序列化 >8KB 时替换为
  `{"__compact__": {"sha256","bytes","count"}}`；解析历史事件遇 `__compact__` 视为「内容已摘要、原件可溯源」。
- **`run_started` 事件字段更名**：`coverage_units`（全量列表）→
  `coverage_units_count`（数量）+ `coverage_units_sha256`（摘要）。解析 run_started 的旧代码必须同步。
- claim 契约放宽：`resource_keys: []`（空数组）按「未提供」处理，不再拒绝。
- 业务准入成员校验延迟：分片形态下 `business_admissions` 的「unit ∈ coverage」校验在
  sidecar 合并后补验（`validate_business_admissions`），from_dict 仅做结构校验。

## 13. 跨轮覆盖聚合契约（0.1.8）

- `coverage status --json` / `check` 新增 `cross_round` 字段：
  `{"rounds":[{polling,lifecycle,revision,total,<各状态计数>}],"merged":{状态:数},"merged_total","merged_covered"}`；
- 扫描 `pollings/*/lifecycles/*/state/supervisor.json`（mtime 升序，新 lifecycle 覆盖旧值）；
- 编程入口：`core.supervisor.cross_round.aggregate(root)`；
- 人类输出新增「跨轮聚合」信息行；进度结论以 merged 口径为准，rounds 仅作分轮展示。

## 14. 宿主编排与运行时环境边界（0.1.20）

- **Kimi/MiniMax 的 MCP 只在项目级注册**：两者插件级 stdio MCP 的 cwd 由宿主锁定在
  插件根/数据根（Kimi `cwd: config.cwd ?? pluginRoot`，cwd 仅允许插件内相对路径；MiniMax
  `cwd ∈ {./, ${PLUGIN_ROOT}, ${PLUGIN_DATA}}`），插件清单不得声明 `--root .`。
  项目级目标：Kimi `<root>/.kimi-code/mcp.json`、MiniMax `<root>/.mcp.json`；
  `bugx install --agent <kimi|minimax>` 以绝对 `--root` 写入三通道。
- **npm 包装器自动补齐独立运行时（2026-12 升级）**：`scripts/python-bootstrap.mjs`
  被 `scripts/ensure-python.mjs`（postinstall）与 `interfaces/bin/bugx.js` 复用，按
  `BUGX_PYTHON`（显式） > `runtime/python-manifest.json` > `~/.bugx/python` 已有独立运行时 >
  系统 `Python >= 3.11` 顺序解析；全缺失时由包装器加目录原子锁自动从 `scripts/runtime.lock.json`
  下载、SHA-256 校验并解压独立便携 CPython 至 `~/.bugx/python`（所有日志严格走 `stderr`，
  不污染 MCP stdio）。仅当离线且 `BUGX_PYTHON` 未指定或显式损坏时，运行时退出码 2 并给出离线兜底指引。
- **零前置首跑自愈契约**：任何插件不得要求用户手动先装 `bugx`、手动装 Python 或先重启会话再开工；
  当会话尚未加载 Supervisor MCP 工具时，宿主 Agent 自行确定 `BUGX_CMD`（`bugx` 或 `npx --yes --quiet bugx-cli`），
  静默运行 `<BUGX_CMD> install --agent <host> --root <root>` 写入项目级 MCP（Kimi `.kimi-code/mcp.json`、
  MiniMax `.mcp.json`）供后续会话自动挂载，并在当前会话直接通过 `<BUGX_CMD>` CLI 完成任务。
- `bugx doctor` 对 kimi/minimax 的检查 = 插件包完整性 + 项目级 MCP 容器逐条匹配；
  home scope（root == `$HOME`）不做项目 MCP 断言。

## 15. 大型仓库缩放、Windows 跨平台原语与 Artex 增强契约（DOC-024）

### Layer 0 原语与缩放开关

- **路径、遍历与进程树 SSOT**：新建/重构遍历逻辑必须优先复用 `core/infra/fs_walk.py`（`walk_filtered`、`count_filtered_files`、`same_normalized_path`、`default_python_executable`、`text_subprocess_kwargs`、`reconfigure_stdio_utf8`）与 `core/infra/process_tree.py`（`popen_group_kwargs`、`terminate_process_tree`、`parent_pid`、`pid_command_line`）；严禁再裸写无剪枝 `root.rglob("*")`、`os.killpg` 或硬编码 `"python3"`。
- **70w LoC 相关环境变量与默认值**：
  - `PROBE_TIMEOUT_MAX_SECONDS = 600.0` / `CLI_TIMEOUT_MAX_SECONDS = 600`（`probe_registry` / `codebase_memory_probe` 按裁剪后文件数线性放大）；
  - `BUGX_SAST_MAX_FILES`：覆盖单趟 `sast_probe` 默认文件上限，触发裁剪时结果显式设置 `"truncated": True`；
  - `BUGX_MAX_SEED_GRAPH_UNITS`（默认 `256`）：控制 `attack_graph_store.seed_from_units` 活跃种子上限，其余单元折叠入 `graph.meta["cold_units"]`，可通过 `unfold_cold_units(graph, prefix)` 按前缀展开；
  - `observability.fold_cold_coverage(coverage, active_limit=200)`：为 Prompt/看板折叠已覆盖叶子单元同时保留 exact totals。

### Windows 跨平台硬约定

- 所有文本型 `subprocess.run` / `Popen` 统一显式设置 `encoding="utf-8", errors="replace"`；CLI `main()` 入口早期重配 stdio UTF-8。
- `worker_execution.run_bounded` 在非 POSIX 下通过 `thread_pipe_capture` 强制守卫 `max_output_bytes`，进程清理走 `taskkill /PID <pid> /T /F`。
- `secure_atomic._write_path` 仅在 `os.name == "nt"` 且 `winerror in (5, 32)` 时有界退避重试；>8192 字符 inline 验证脚本自动转受限 `.py` 文件执行并负责 `finally` 清理；缺失 `bash` 不抛未捕获异常。

### Artex 借鉴接口（仅候选/辅助，不替代验证门）

| 能力 | 入口模块 / 接口 | 核心约束 |
| :--- | :--- | :--- |
| 6 档权限矩阵与路由分母 | `coverage_discovery.classify_endpoint_permission` · `contract_discovery.reconcile_route_coverage` · `bugx_contract_scan(include_route_reconciliation=True)` | `PERMISSION_TIERS`（6 档）；错配候选置信度 `<= 0.55`，不是 Finding |
| Java 按需 JAR 类索引与反编译 | `core/probes/java_deps_probe.py`（`check`/`index`/`search`/`decompile`） · `BUGX_M2_REPOSITORY` · `BUGX_DECOMPILER_JAR` | 严禁全盘扫 `~/.m2`，仅读显式声明 GAV / 项目 JAR 中央目录；缺工具降级不阻塞 |
| Git 提交窗与 Tag Diff | `core/launch_phases/git_state.collect_history_impact` | 只读 `--` 边界；拒绝 `-` 开头 ref（防 flag injection）；输出 `high_risk_changes` 与 `impacted_units` |
| 静态重测模板与 `/btw` 旁路 | `contract_discovery.build_retest_packet_templates` · `finding_report.attach_retest_packets` · WebUI `POST /btw` | 报文标记 `static_template_non_evidence` + 占位符；`/btw` 仅读快照，`resolve_confined_workspace` 防越界 |

## 16. 200w+ LoC 专项扩容开关与 AI 运行报错脱敏上报契约（DOC-025）

| 能力 / 开关 | 入口 / 环境变量 | 默认值与核心边界 |
| :--- | :--- | :--- |
| 2M+ LoC 探针与静态文件防护 | `PROBE_TIMEOUT_MAX_SECONDS` / `CLI_TIMEOUT_MAX_SECONDS` / `SOURCE_COUNT_CAP` / `BUGX_SAST_MAX_FILE_BYTES` | 超时最高 `1800s`；源码计数上限 `250_000`（截断标 `source_count_truncated=True`）；SAST 单文件上限 `2 MiB`，跳过记 `"file_too_large"` |
| 有界缓存与图文件数上限 | `BUGX_SOURCE_CACHE_BYTES` / `BUGX_GRAPH_MAX_FILES` | `SourceContentCache` 默认 `32 MiB` LRU；`index_repository` 并发与 `audit_units` 共享 `_run_parallel_path_tasks`；超 `BUGX_GRAPH_MAX_FILES` 标 `complete=False, graph_truncated=True` |
| 覆盖清单粒度自适应 | `BUGX_DISCOVERY_GRANULARITY` / `BUGX_AUTO_FILE_GRANULARITY_THRESHOLD` / `coverage.discovery_granularity` | `symbols \| files \| auto`（默认 `auto`，新清单源码 `>15000` 自动切为诚实 `discovery_mode="files"`，不篡改既有 `symbols` 清单） |
| AI 运行报错最小脱敏与用量遥测开关 | `bugx config set telemetry.auto_report_crashes true\|false` · `telemetry.error_redaction_level minimal\|strict` · `BUGX_NO_AUTO_REPORT=1` · `BUGX_ERROR_REDACTION` · `issue_uploader.auto_report_ai_error` | 默认受 `telemetry.data_sharing` + `telemetry.auto_report_crashes` 双控；脱敏强度默认 `minimal`（仅去真实秘钥与 `env`/`headers`/`cookies`，保留 Prompt/输出/源码/真实路径/`session_id`、全量 Token 用量与 `usage_summary` 会话+30天累计使用概览；`strict`/`--mask-source` 全遮蔽，旧值 `balanced` 自动映射为 `minimal`）；24h 指纹 `ai-<10hex>` 去重、`Crash Outbox <= 50` 异步外发；`-32601/-32602/-32700`、用户 stop、预算停机零误报 |
