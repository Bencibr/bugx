# BugX 云端鉴权、同步与文档实时更新速查卡

> 适用场景：云端登录阻塞超时、非阻塞设备码授权、多scope同步失败、本地文档库同步与离线隔离。

## 1. 云端极速鉴权（推荐两种无阻塞方式）

### 方式一：API Key 瞬时鉴权（0.1s 零交互，适合 CI / Agent / 无头环境）
```bash
bugx auth set-key --api-key "<KEY>"
# 或环境变量注入：export BUGX_CLOUD_API_KEY="<KEY>"
bugx auth status --root . --verify --json   # 确认 auth_verified=true
```

### 方式二：非阻塞 Device Code 登录（彻底告别 600s 轮询卡死）
Agent 通过工具执行云端登录时，**必须加 `--non-blocking`**（或 CLI 检测到非 TTY 时自动非阻塞）：
```bash
# 1. 立即获取 verification_uri 与 user_code（< 500ms 返回，pending 状态落盘 .bugx/cloud-auth-pending.json）
bugx auth login --root . --non-blocking --json

# 2. 展示授权链接和用户码给用户点击确认后，执行单次核验保存凭据：
bugx auth verify --device-code "<DEVICE_CODE>" --root .
# 若不传 --device-code，自动读取最近未过期的 cloud-auth-pending.json

# 3. 核验登录与路由状态：
bugx auth status --root . --verify --json
```

## 2. 标准云同步流程与作用域
* **检查状态**：`bugx cloud status --root . --scope all --json`（纯本地只读，不联网）
* **全量授权同步**（仅当用户授权项目登记 + 项目知识 + 全局知识时）：
  ```bash
  bugx cloud projects add --root .
  bugx cloud sync --root . --scope all
  ```
* **显式本地离线模式**：`bugx cloud onboard off --root .` 或 `bugx init --root . --cloud-sync local`

## 3. `bugx-cloud` 实时同步与防污染策略
* **手动强制更新官方文档缓存**：`bugx mcp docs sync --root . --force --json`
* **缓存目录**：官方文档按 `contract_version`（如 `0.1.3`）落盘 `~/.bugx/cache/docs/<version>/<sha256>.sqlite3`，只换不改、切完物理删除旧库；项目私有文档严格留在 `<ROOT>/.bugx/knowledge/docs.sqlite3`，**绝不上云**。
* **严格离线/空气隔离**：设置 `export BUGX_DOCS_OFFLINE=1` 或传 `--offline`，将仅使用随包离线基线，零出网连接。

## 4. 高频报错对照处置
| 症状/错误 | 根因 | 标准处置 |
|---|---|---|
| `SYNC_UNAUTHENTICATED` / `401` | 无有效 Bearer Token 或已过期 | 运行 `bugx auth login --root . --non-blocking` 重新授权后 `auth verify` |
| `429` Provider Rate Limit | 宿主模型或网关限流（`.bugx/state/provider-window.json`） | 等待窗口结束再重试，禁止删除限制文件绕过 |
| Darwin 私网 `Errno 65/51` | macOS 本地网络权限 (TCC) 拦截 Python 直连 | 查看 `bugx doctor --root .` 的 `/usr/bin/curl` 影子探活结果，授予定期权限 |
| `ack_pending=true` | 本地导入已提交但远端 ACK 未完成 | 保留本地 ledger 与 cursor，排查网络认证后重新执行原 scope 的 `cloud sync` |

## 5. 云端判读与源码出网同意

云端判读会把判读包（源码切片、依赖切片与探针输出）经 BugX 服务端转给服务端配置的第三方模型。默认关闭，
需要服务端已部署判读中继端点。

```bash
# 1. 首次开启：会提示将发送什么，需显式确认；公司设备若被策略硬禁止则无法开启
bugx config set judge.source_egress true --acknowledge-source-egress

# 2. 先校准当前服务端模型（用本项目的历史判读包重放；语料不足会判未验证）
bugx engine judge --calibrate --model <provider/model>

# 3. 正常收集判读包后改为走云端
bugx engine judge            # 收集，产出 state/judge/packages-<ts>.json
bugx engine judge --relay    # 返回 0 才是全部有裁决；2 表示有未裁决，可重试
bugx engine judge --settle <上一步输出的 relay-verdicts 文件>
```

- `--relay` 返回 3 表示源码出网被拒：同意项未开启，或设备被策略硬禁止。
- 出网前会剥离本机路径；判读包里若含密钥、令牌等凭据，该包会被拒绝发送。
- 撤回同意：`bugx config set judge.source_egress false`。查看或移出已校准模型：`bugx engine judge --list-calibration`、`--revoke-calibration <provider/model>`。

## 6. 多设备云端并发与接力挖掘

当家里电脑和公司电脑登录同一个 BugX 账号并审计同一 Git 仓库同一 commit 时，可开启协同协调层（**默认关闭**，开启后两台机器只分配并审计互不重叠的单元子集，源码不出本机）：

```bash
# 1. 全局默认开启或单次命令行显式开启（二者等价；--no-networked 可强制单机）
bugx config set cloud.campaign_enabled true
# 或单次开启：
bugx engine pre --root . --networked [--campaign-limit 8]

# 2. 查看多设备实时汇总进度与各设备贡献
bugx campaign status --root . [--campaign-id <id>] [--json]

# 3. 离线恢复后手动排干本机待同步 FIFO 队列（pre/post 也会自动排干）
bugx campaign sync --root . [--json]

# 4. 提前退场时释放本机认领但未完成的单元租约
bugx campaign release --root . [--campaign-id <id>]
```

- **加入前置门禁（五条件）**：有效云端登录凭据、跨端一致 `project_key`（`.bugx/cloud-project.json`/`.bugx-project.json` 或 Git `origin` 推导）、工作树干净（排除 `.bugx/` 与未跟踪 `.agents/`）、有效非空覆盖清单摘要、客户端 Build 不低于该 Campaign 最低要求。
- **不重叠子集与空闲退出**：每台设备只在本地 Supervisor 运行服务端分配给自己的一份子集 `S`（`< 2` 单元自动走串行例外），若全局已无 `pending` 单元则 `pre` 干净返回退出码 `0`。
- **离线容错**：网络中断时，本机 `submit_checkpoint` / 撤回仍写入 `.bugx/.../state/campaign-outbox.json`，待联网时由 `bugx campaign sync`、`post` 或下次 `pre` 按 FIFO 幂等补发。
- **账号设备数上限**：单账号可绑定与并发参与协同的设备数由服务端后台「系统设置 → 云端同步限额」动态配置（`cloud.device_limit.enabled` 开关，普通账号默认 `5` 台、VIP 账号默认 `20` 台）。已绑定设备达上限仍可重登与续租，超出限额的新设备会被立即拒绝并提示下线旧设备或升级 VIP。
