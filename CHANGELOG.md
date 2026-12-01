# Changelog

All notable changes to the **BugX** project will be documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

> **Note for Users**: For granular internal commit notes from previous alpha/patch development cycles, see the internal development records in `docs/08_internal/`.

## [0.1.8] - 2026-12-01

### ✨ 本次亮点
1. **多宿主并发挖掘收口**：多台 AI 宿主可安全共挖同一账本（结算排干栅栏 + 全局并发容量门 + 宿主实况视图）
2. **审计状态存储重构 + 读写提速**：覆盖账本双代 sidecar 存储，主快照体积 -56%；revision 读缓存、无锁轮询、心跳合并写
3. **跨轮覆盖聚合**：进度统计支持多生命周期去重口径，告别「只看当前轮」盲区

### 功能
- 多宿主并发挖掘收口：结算排干栅栏、claim 全局并发容量门、`supervisor hosts` 实况视图、跨生命周期锁定文件过滤
- 跨轮覆盖聚合：`coverage status/check` 新增 `cross_round` 去重口径
- 审计状态存储重构：覆盖账本双代 sidecar，主快照体积下降约 56%，新增崩溃自愈语义
- Finding 顺延：候选缺陷支持 `--defer`，不阻塞轮次收官
- 凭据健康可见：损坏与未登录状态明确区分并告警；清单状态旁给出真源覆盖计数

### 优化
- Supervisor 读写性能：revision 读缓存、无锁轮询快照、心跳合并写
- 审计事件瘦身：超大事件字段自动摘要化
- opencode 装配健壮性：项目级 MCP 命令落盘绝对项目根，旧配置重装自动治愈
- 发布工程：新增 wheel 重建时点门与 AI 上下文文档更新门
- README 生态关键词对齐当前模型代次（Gemini 4 / Claude 5.5 / GPT-5.6）

### 修复
- 修复多台宿主争用同一租约时的注册覆盖、长调用掉线与超发拒止问题
- 修复带空 `resource_keys` 的 Worker 领取被误拒的问题
- 修复 opencode 项目配置写入相对路径导致宿主侧 MCP 解析错位的问题
- 修复分片快照下业务准入校验顺序导致读取失败的问题
- 修复状态恢复时孤立 revision 栅栏无法自愈、阻塞新轮启动的问题
- 修复自主 CVE 沙箱落在被测目标内时递归复制导致路径超长的问题
