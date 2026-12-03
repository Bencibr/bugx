# Changelog

All notable changes to the **BugX** project will be documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

> **Note for Users**: For granular internal commit notes from previous alpha/patch development cycles, see the internal development records in `docs/08_internal/`.

## [0.1.20] - 2026-12-03

### ✨ 本次亮点
1. **证据链可信化**：长日志保留中段关键错误并支持归档引用；验收收据绑定源码 HEAD 与未提交改动
2. **发布产物完整性**：wheel / sdist / npm 包与 SBOM 全量生成 SHA-256 sidecar，发布门禁缺一即阻断
3. **只读注解与双口径耗时**：14 个查询工具标记只读；效率卡区分有效墙钟与并行有效时间

### 功能
- 证据蒸馏与归档引用：Head–Middle–Tail 保留中段方向变更，页脚给出完整输出路径与 SHA-256
- 验收收据 1.1：源码起点/终点 HEAD、dirty 路径与有界摘要，支持 `expected_head`；旧 1.0 收据需重建
- MCP 安全注解：75 个工具补齐 `annotations`，14 个查询工具标记只读
- 双口径耗时：效率卡同时给出有效墙钟、并行有效时间与并行度
- 发布产物：SBOM 与 wheel/sdist/tgz/SBOM 的 SHA-256 sidecar 随 Release 全量挂载
- 代码图谱与记忆分层：解析缺口/外部调用分账，preflight 返回模块摘要与本地心智模型，经验卡带新鲜度
- 大项目画像：超大仓库扫描按预算分片，支持截断恢复与跨设备降级

### 优化
- 发布门禁统一校验 SBOM、sidecar 与 Release 资产，缺失即 fail-closed
- 插件发布版本与 CLI 版本解耦，插件漂移按策略规划
- 画像扫描分片/预算/恢复路径统一，超大项目更稳定
- 新增文档链接门，发布前自动检查断链

### 修复
- 修复 pattern 投影未声明 `source_fingerprint` 导致 L5 协议闭环 fail-closed
- 修复 `bugx_inspect_source`、`bugx_scheduling_telemetry` 被误标只读
- 修复超大项目扫描截断、跨设备降级与画像缓存不一致
- 修复插件发布门禁标题匹配、同步账本与 Draft 巡检遗漏
