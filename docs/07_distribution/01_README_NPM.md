<p align="center">
  <img src="https://raw.githubusercontent.com/Bencibr/bugx/main/core/assets/bugx-hero-en.svg" alt="BugX — effortless audits of AI-written code" width="1000">
</p>

# BugX — Autonomous Code Review & Automated Testing Agent

BugX is an **autonomous code review and automated testing agent** that runs inside AI coding assistants and CLI workflows.

It partitions codebases into deterministic audit units, orchestrates concurrent Workers to explore complex logic branches and edge cases, and deploys isolated verifiers to **execute sandboxed PoCs for real bug confirmation**. It eliminates AI hallucinations, premature "all good" claims, and false alarms, ensuring robust, crash-free software releases.

<p align="center">
  <a href="https://www.npmjs.com/package/bugx-cli"><img src="https://img.shields.io/npm/v/bugx-cli.svg?style=flat&color=0284c7&label=npm%20version" alt="npm version"></a>
  <a href="https://nodejs.org/"><img src="https://img.shields.io/badge/node-%3E%3D18.0.0-334155.svg?style=flat" alt="Node.js"></a>
  <a href="https://github.com/Bencibr/bugx/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-BSL--1.1-334155.svg?style=flat" alt="License: BSL-1.1"></a>
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux%20%7C%20Windows-334155.svg?style=flat" alt="Platform">
</p>

🌐 Website · 官网：**https://bugx.dev** · GitHub：**https://github.com/Bencibr/bugx**

<p align="center">
  <a href="#-english-documentation">English</a> •
  <a href="#简体中文说明">简体中文</a>
</p>

---

## English Documentation

### ✨ Key Features

- 🛡️ **Real Execution Verification (Zero False Alarms)**: Suspected flaws are verified via isolated sandbox PoCs, compiler-backed TypeScript/Rust diagnostics, and authorized black-box red-team tests. Every finding carries executable commands, exit codes, and output hashes.
- 📋 **Ledger-Tracked Coverage & Multi-Device Campaigns**: Decomposes targets into atomic units (covered / blocked / pending), supports cross-session resume, `bugx campaign` multi-device sharding, and calibrated `judge --relay` verdict relay.
- 🔌 **Universal Host Integration via MCP / ACP**: Out-of-the-box plugins and CLI (auto-provisions standalone Python when missing and silently wires MCP) for Google Antigravity, Claude Code, Codex, OpenCode, Cline, Qoder, Trae, DSH, Kimi Code, MiniMax Code, ZCode, Agnes Code, Pi, CatPawAI, WorkBuddy, and GitHub Copilot. Supports Gemini 4 (Hydrogen / Carbon / Neon), Claude 5.2 / 5.5, GPT-6.2 Astra / Sol, and DeepSeek-V4 Pro / V4.1 models.
- 📊 **Built-in Web Studio Dashboard**: Live interactive web interface (`bugx report serve`) visualizing coverage status, call chains, PoC proof artifacts, and `/?view=live` real-time round progress.

### 🚀 Quick Start

#### 1. Installation

Requires Node.js `>=18`. Python `>=3.11` is detected and managed automatically by the wrapper.

```bash
# Global install (choose your preferred package manager):
npm install -g bugx-cli
# pnpm add -g bugx-cli
# yarn global add bugx-cli
# bun add -g bugx-cli

# Or check version directly via npx:
npx bugx-cli --version
```

#### 2. Configure Your AI Host

Run this command once in your user home directory or target project root:

```bash
bugx install
```

> 💡 **Tip**: After installation, **completely restart your host IDE / AI assistant** (Cursor, Claude Code, Antigravity, etc.).

### 💬 How to Use

- **Inside your AI assistant (Recommended)**: Open Cursor, Claude Code, Antigravity, or ZCode, and prompt:
  > "Audit this project"  
  > "Check the authentication service for concurrency issues and exception leaks"
- **Autonomous CLI execution**:
  ```bash
  bugx autonomous --host opencode   # Autonomous audit
  bugx report serve                 # Live web dashboard at http://127.0.0.1:8080
  bugx blackbox --help              # Web/UI black-box: explore / assert / traffic replay & red-team
  bugx campaign status              # Multi-device cloud campaign sharding & sync
  bugx probe ui --help              # UI design audit: token/contrast/axe/visual checks
  ```

### 🖥️ BugX Studio Web Dashboard

Run `bugx report serve` to inspect audit topology, evidence chains, and verified findings. While an audit is running, open `http://127.0.0.1:8080/?view=live` for a read-only live view of the current round, coverage matrix, worker/checkpoint timeline, budget usage, and unattested blockers (clearly watermarked and separate from the final signed report):

<p align="center">
  <img src="https://raw.githubusercontent.com/Bencibr/bugx/main/core/assets/webui-studio.jpg" alt="BugX Studio workbench" width="860">
</p>

### 🔌 Supported AI Coding Hosts

| Host Assistant | Integration Protocol | Setup Command |
| :--- | :--- | :--- |
| **Google Antigravity** | Native Agent/Worker, Skill, Project MCP | `bugx install --agent antigravity` |
| **Claude Code** | Native MCP / Autonomous Lifecycle | `bugx install --agent claude` |
| **OpenAI Codex** | Workspace Sub-Agent / Native Plugin | `bugx install --agent codex` |
| **OpenCode** | Native ACP / Multi-Agent Concurrency / Project MCP | `bugx install --agent opencode` |
| **Cline / Roo Code** | Isolated Data Sandbox / Project Agent / User MCP | `bugx install --agent cline` |
| **Qoder AI** | Native Agent/Worker, Subagent Concurrency, User/Project MCP | `bugx install --agent qoder` |
| **Trae / Trae CN** | Project Agent, Multi-variant MCP Sync Mirror | `bugx install --agent trae` |
| **DeepSeek Harness (DSH)** | Official marketplace plugin with built-in Skills, CLI & MCP ([Official Marketplace](https://github.com/awesome-dsh-plugin/awesome-dsh-plugin)) | `bugx install --agent dsh` |
| **Kimi Code** | Official marketplace plugin with BugX Agent & MCP ([Official Marketplace](https://github.com/MoonshotAI/kimi-code)) | `bugx install --agent kimi` |
| **MiniMax Code** | Official marketplace plugin with Agent, Skills & MCP ([Official Marketplace](https://github.com/MiniMax-AI/MiniMax-Code-Plugins)) | `bugx install --agent minimax` |
| **ZCode** | Official marketplace plugin with BugX Agent, Skills & MCP ([Official Marketplace](https://github.com/zai-org/zcode-plugins)) | `bugx install --agent zcode` |
| **Agnes Code** | Official marketplace plugin for terminal BugX reviews ([Official Marketplace](https://github.com/AgnesAI-Labs/agh-plugin-market)) | `bugx install --agent agnescode` |
| **WorkBuddy / CodeBuddy** | Native Skill, Desktop Multi-variant Mirror, Project MCP | `bugx install --agent workbuddy` |
| **Pi** | Native Extension & Skill, Project `.pi/mcp.json` | `bugx install --agent pi` |
| **CatPawAI** | User Skill, Custom Agent & Global MCP | `bugx install --agent catpaw` |
| **GitHub Copilot** | Project Agent/Instructions, User Agent, Project MCP | `bugx install --agent copilot` |
| **Cursor / Windsurf** | Standard MCP Integration (`mcpServers`) | `bugx mcp serve --root . --role host` |

### 🔍 Keywords

Google Antigravity · Gemini 4 · Gemini 4 Hydrogen · Gemini 4 Carbon · Gemini 4 Neon · Gemini 3.8 Flash · Gemini Code Assist · G4 Model · Claude 5.2 · Claude Fable 5.2 · Claude Mythos 5.2 · Claude Opus 5.5 · Claude Sonnet 5.5 · Claude Haiku 5.5 · Claude Code Audit · GPT-6.2 Astra · GPT-6.2 Sol · GPT-6.2 Code Review · DeepSeek-V4 Pro · DeepSeek-V4.1-Flash · Autonomous Code Review · Automated Code Audit · AI Code Review · Code Review Agent · AI Agent · Vibe Coding Security · PR Review · Zero False Positive · PoC Verification · Blind Verification · Security Audit · Vulnerability Scanner · Static Analysis · MCP Server · MCP Security · Cursor · Windsurf · Trae · OpenAI Codex · OpenCode · Cline · Qoder · Pi · CatPawAI · GitHub Copilot · DeepSeek Harness · Behavior Diff · Memory Leak Detection · Python Security · JavaScript Security · DevSecOps · Antigravity /swarm · multi-agent orchestration · background coding agents · Vibe Coding security · AI-generated code security audit · Cursor security audit · Trae security audit · Claude Code plugin · Qwen4 · DeepSeek V4 code audit · MCP security scanner · sandboxed PoC verification · AI coding agent vulnerability hunting

---

## 简体中文说明

BugX 可以装在你的 AI 编程工具或命令行里，专门用来**排查代码里的隐藏 Bug、自动补测试并跑通验证**。

它会把项目拆成小块逐一检查，发现可疑问题后不会只靠“嘴说”，而是**真的在本地跑一遍复现脚本或测试，确认能触发才上报**。这样既不容易漏掉长文件里的边界问题，也不会报一堆假漏洞浪费时间。

### ✨ 核心特点

- 🛡️ **真跑验证，少报假问题**：覆盖真实沙箱 PoC 复现、TypeScript/Rust 编译型诊断证据与授权黑盒红队主动验证，每条结论都附执行命令、退出码与输出指纹。
- 📋 **进度可追踪，支持多设备协同**：按模块和文件记录覆盖账本，支持断点续跑、`bugx campaign` 多设备拓扑分片接力与 `judge --relay` 云端判读校准。
- 🔌 **主流 AI 编程工具开箱即用**：官方插件与 CLI 即装即用（缺 Python 3.11+ 自动配置独立运行时，首轮静默接线），适配 Antigravity、Claude Code、Codex、OpenCode、Cline、Qoder、Trae、DSH、Kimi、MiniMax、ZCode、Agnes Code、Pi、CatPawAI、WorkBuddy、GitHub Copilot 等。
- 📊 **本地 Web 报告看板**：通过 `bugx report serve` 查看漏洞详情、调用路径、复现证据与 `/?view=live` 实时运行进度。

### 🚀 快速开始

#### 1. 安装 (Node.js >= 18)

```bash
npm install -g bugx-cli
# 或
npx bugx-cli --version
```

#### 2. 一键配置 AI 宿主

在用户主目录或目标仓库下运行，自动识别并配置本机已有的 AI 编程助手：

```bash
bugx install
```

> 💡 **提示**：安装完成后请**完全退出并重启你的 AI 编程助手/IDE**。

### 💬 使用方式

- **方式一：在 AI 助手里直接对话（推荐）**：打开 Cursor、Claude Code、Antigravity、ZCode 等，对它说：
  > “审计这个项目”  
  > “检查登录模块是否存在并发安全漏洞或异常吞噬”
- **方式二：命令行自主长跑**：
  ```bash
  bugx autonomous --host opencode   # 全自动闭环审计
  bugx report serve                 # 启动本地实时 Web 看板 (http://127.0.0.1:8080)
  bugx blackbox --help              # Web/UI 黑盒：探索 / 语义断言 / 流量回放与红队验证
  bugx campaign status              # 多设备云端协同战役：查看状态 / 同步账本
  bugx probe ui --help              # UI 设计审计：契约 token/对比度/axe/视觉对照
  ```

### 📚 文档与支持

- [用户完整指南](https://github.com/Bencibr/bugx/blob/main/docs/01_guides/01_USER_GUIDE.md)
- [命令手册 (CLI Reference)](https://github.com/Bencibr/bugx/blob/main/docs/01_guides/02_COMMANDS.md)
- [宿主矩阵与分发指南](https://github.com/Bencibr/bugx/blob/main/docs/01_guides/05_HOST_MATRIX_AND_DISPATCH.md)
- [故障排查手册](https://github.com/Bencibr/bugx/blob/main/docs/01_guides/03_TROUBLESHOOTING.md)

### 🔍 搜索关键词 (Keywords)

Google Antigravity · 反重力 · 反重力智能体 · Gemini 4 · Gemini 4 Hydrogen · Gemini 4 Carbon · Gemini 4 Neon · Gemini 3.8 Flash · Gemini · Gemini 编程助手 · Gemini Code Assist · G4 模型 · Claude 5.2 · Claude Fable 5.2 · Claude Mythos 5.2 · Claude Opus 5.5 · Claude Sonnet 5.5 · Claude Haiku 5.5 · Claude Code 审计 · GPT-6.2 Astra · GPT-6.2 Sol · GPT-6.2 代码审计 · DeepSeek-V4 Pro · DeepSeek-V4.1-Flash · 自动代码审计 · AI 代码审计 · 自动化 Code Review · Code Review · 代码审查 Agent · 代码审计智能体 · AI Agent · Vibe Coding 安全 · 氛围编程审计 · PR 自动审查 · 零误报 · 真实 PoC 复现 · 盲审验证 · 安全审计 · 漏洞扫描 · 漏洞挖掘 · 静态分析 · MCP 服务 · MCP 安全 · Cursor 审计 · Windsurf 审计 · Trae 审计 · Codex 审计 · OpenCode 审计 · Cline 审计 · Qoder 审计 · Pi 审计 · CatPawAI 审计 · GitHub Copilot 审计 · DeepSeek Harness 审计 · 编程助手安全 · 自主审计 · 行为差分 · 内存泄漏检测 · Python 安全 · JavaScript 安全 · DevSecOps · Antigravity /swarm 多智能体 · 多智能体编排 · 后台自主智能体 · AI 生成代码安全审计 · Cursor 安全审计 · Trae 安全审计 · Claude Code 插件 · Qwen4 · DeepSeek V4 代码审计 · MCP 安全扫描 · 沙箱 PoC 漏洞验证 · AI 编程助手漏洞挖掘

### 📄 License

Licensed under the [Business Source License 1.1](https://github.com/Bencibr/bugx/blob/main/LICENSE).
