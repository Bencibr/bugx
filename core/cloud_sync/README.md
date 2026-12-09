# BugX Cloud Sync (云端飞轮协同与跨端知识同步)

`core/cloud_sync/` 负责 BugX 攻防知识经验、匿名对抗模式与安全规则与 BugX 云端飞轮（Flywheel）的双向安全同步。它内置严格的知情同意、敏感凭据脱敏以及设备指纹认证机制。

---

## 1. 架构拓扑与同步时序 (Sync Flow)

```mermaid
flowchart TD
    subgraph Privacy["1. 隐私与设备认证"]
        CS["consent.py<br/>用户知情同意与遥测授权管理"]
        DI["device_identity.py<br/>安全设备公私钥身份与设备指纹生成"]
        SF["sensitive_filter.py<br/>敏感信息脱敏 (API Key / 源码路径 / Token 清洗)"]
    end

    subgraph SyncCore["2. 同步调度与飞轮客户端"]
        OW["onboard_wizard.py<br/>首次配置与协同接入向导"]
        AS["auto_sync.py<br/>后台静默自适应增量同步调度"]
        FC["flywheel_client.py<br/>云端飞轮 API 客户端"]
    end

    subgraph Transport["3. 网络传输与路由"]
        ER["endpoint_router.py<br/>多环境/私有部署 API 端点路由"]
        NT["network_transport.py<br/>带重试/指数退避的 HTTPS 网络传输层"]
        SP["sync_push.py<br/>本地模式与经验增量推送"]
        SPL["sync_pull.py<br/>云端最新防御规则增量拉取"]
    end

    Privacy --> SyncCore
    SyncCore --> Transport
```

---

## 2. 模块文件物理索引与职责清单 (File Inventory)

| 文件名 | 职责与功能定位 | 关键类 / 函数 |
| :--- | :--- | :--- |
| `__init__.py` | Python 包初始化与核心模块符号导出 | `__all__` |
| `auto_sync.py` | 自动化增量同步引擎，在会话结算后触发非阻塞后台同步 | `AutoSyncCoordinator` |
| `campaign_client.py` | DOC-021/DOC-023 多设备云端并发/接力挖掘客户端协调、三泳道 Outbox 与 `participant_id`/`lease_epoch` 栅栏 | `evaluate_join_gate`, `pre_join_and_claim`, `flush_campaign_outbox` |
| `campaign_doc023.py` | DOC-023 Finding 仲裁、Attack Graph 联邦、跨 Commit 覆盖继承、骨架缓存、靶场协调与跨端审批 | `TargetEnvCoordinator`, `pull_and_merge_attack_graph`, `compute_safe_tree_diff_inheritance` |
| `cloud_client.py` | 云端 OpenAPI 客户端，封装鉴权请求、协议序列化与异常转换 | `CloudClient`, `CloudClientError` |
| `cloud_onboard.py` | 云端入网注册与登录控制器，处理授权状态与凭据绑定 | `onboard_project`, `CloudOnboardError` |
| `cloud_schema.py` | 云端交互数据 Schema 强类型定义与结构校验器 | `validate_cloud_payload` |
| `consent.py` | 隐私授权与合规授权控制器，记录并验证用户是否明确同意同步及报错脱敏档位（DOC-025/DOC-026/DOC-027 默认 `minimal`） | `ConsentManager`, `auto_report_enabled`, `error_redaction_level` |
| `device_identity.py` | 设备身份签名器，生成 ED25519 密钥对并管理全局唯一匿名设备 ID | `DeviceIdentity` |
| `endpoint_router.py` | 云端服务端点动态路由器，支持公有云与企业私有化部署地址切换 | `EndpointRouter` |
| `flywheel_client.py` | 飞轮系统业务客户端，封装模式上报、规则拉取与认证刷新 | `FlywheelClient` |
| `INTERFACE.md` | 云同步子系统对外部提供的标准 API 接口与传输模型契约 | 同步接口契约说明 |
| `network_transport.py` | 高可靠 HTTP/REST 网络传输层，支持 TLS 证书校验与重试熔断 | `NetworkTransport` |
| `onboard_wizard.py` | 终端交互式入网向导，引导用户完成授权同意与凭据配置 | `OnboardWizard` |
| `sensitive_filter.py` | 敏感信息过滤器，统一全量 Token 计量与 `session_id` 豁免、赋值前缀保留与按需路径/秘钥清洗（DOC-026/DOC-027） | `redact_diagnostics_payload`, `redact_sensitive_text`, `prepare_records_for_sync` |
| `SPEC.md` | 云端数据同步架构与安全加密设计规范文档 | 加密与脱敏规范 |
| `sync_pull.py` | 增量拉取操作器，下载云端最新提炼的攻击特征与防御模式并合入本地 | `pull_cloud_updates` |
| `sync_push.py` | 增量推送操作器，将本地脱敏后的成功防御经验加密推送至飞轮系统 | `push_local_lessons` |
| `cloud_mcp_client.py` | 云端知识与文档 MCP 客户端封装 | `CloudMcpClient` |
| `issue_uploader.py` | 最小脱敏诊断现场、CLI 崩溃及 AI 运行报错上报器（`minimal`/`strict` 档位 + 会话/30d `usage_summary` + Crash Outbox `<=50`）（DOC-025/DOC-027） | `upload_issue`, `auto_report_crash`, `auto_report_ai_error`, `compute_ai_error_fingerprint`, `flush_pending_crashes` |

---

## 3. 核心设计契约与公理 (Design Axioms)

1. **知情同意绝对先验 (Explicit Consent First)**：未经用户通过 `consent.py` 显式确认授权，严禁任何网络请求向公网外发数据。
2. **源码物理零外发**：`sensitive_filter.py` 确保向云端推送的仅为抽象后的抽象语法模式与规则签名，严禁任何被测仓库的原生源代码落入上报报文。
3. **凭据读取 fail-closed**：`flywheel_client.py::_stored_auth_token` 通过 `secure_atomic.read_regular_file` 读取凭据；符号链接、重解析点、非普通文件、超限或读取中变更均拒绝，不降级为跟随链接的读取。
