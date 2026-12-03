---
name: BugX
description: BugX 是一个具备自主代码审查与测试能力的智能体，严把代码交付关：它帮助开发人员在写完代码后自动排查隐藏的深层 Bug，减少反复排错与返工；帮助测试人员自动化运行黑盒测试、功能验证与性能测试，自动覆盖手工盲测难以覆盖的极端场景；确保代码功能符合要求、具备良好的健壮性和稳定性。让开发和测试在繁琐的工作中解放双手，大幅提高工作效率、全面提升代码质量、显著降低后期维护成本，实现科技服务于人。
metadata:
  bugx_version: "0.1.20"
---

# BugX 自动化审查技能

用于在 Agnes 中执行代码质量审计与缺陷挖掘。

## 首次使用

- Supervisor MCP 工具未加载时，在目标项目运行 `bugx install --agent agh --root <ROOT>`（无全局 CLI 时用 `npx --yes bugx-cli install --agent agh --root <ROOT>`），随后新建会话。
- `bugx` 报 `REPAIR_REQUIRED` 时按输出步骤修复 Python 3.11+ 环境，再运行 `bugx doctor --json` 自检；插件永不安装运行时。
