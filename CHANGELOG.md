# Changelog

All notable changes to the **BugX** project will be documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

> **Note for Users**: For granular internal commit notes from previous alpha/patch development cycles, see the internal development records in `docs/08_internal/`.

## [0.1.9] - 2026-12-01

### ✨ 本次亮点
1. **遥测事件流 v3**：审查轮次自动上报会话/宿主/模型/耗时/Token/覆盖率结构化指标，云端可做审查 ROI 与趋势分析
2. **宿主插件运行边界修复**：Kimi / MiniMax 改用项目级 MCP 配置，插件不装运行时，缺环境给出可执行修复指引
3. **异常工单现场完整化**：崩溃工单附带会话时序、核心日志切片与安装上下文，后端可直接复现定位

### 功能
- 遥测事件流 v3：CLI `post` 与 MCP `finish` 自动产生 `code_review`，会话/轮次收尾自动产生汇总事件
- 云端审查统计：管理端新增代码审查、Token、Finding、覆盖率指标卡与 Session/宿主/模型明细
- DiagnosticSnapshot v2：手动/自动异常工单统一附带会话时序、项目/全局/宿主日志、安装上下文与完整度评分
- `bugx telemetry status`：查看本地 outbox 事件类型、余量与最近失败原因

### 优化
- 遥测可靠性：401 自动刷新凭据重试，服务端过期会话降级匿名接收，outbox 按事件 ID/payload 去重
- 插件环境自修复：插件不再自动安装 Python，缺环境时输出平台化修复指引
- 发布工程：新增插件发布三件套校验、AI 上下文文档门与 Wheel 重建时点门
- 门面生态关键词对齐 Gemini 4 / Claude 5.2 / GPT-6.2

### 修复
- 修复 Kimi / MiniMax 插件级 MCP 相对根指向插件包的问题，项目级配置落绝对项目根
- 修复自动崩溃工单只读项目日志导致日志切片与会话现场缺失的问题
- 修复会话 Token 统计恒为 0、轮次遥测失败静默的问题
- 修复发布门禁标题匹配、插件仓同步账本与 Draft 巡检遗漏问题
