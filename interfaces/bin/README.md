# BugX Interfaces: Executable Binary Wrappers (可执行二进制封装)

`interfaces/bin/` 包含了 BugX 面向 npm / npx / 全局命令行安装的跨平台可执行二进制脚本包装器。

---

## 1. 架构拓扑与自愈运行流 (Wrapper Execution Flow)

```mermaid
flowchart TD
    N["npx bugx-cli / npm install -g bugx-cli"] --> JS["interfaces/bin/bugx.js + scripts/python-bootstrap.mjs<br/>Node.js 跨平台自愈包装器"]
    JS --> P1{"1. 显式 BUGX_PYTHON 或缓存 manifest<br/>runtime/python-manifest.json"}
    P1 -- 可用 >=3.11 --> PY["执行 Python 运行时"]
    P1 -- 未命中 --> P2{"2. 探测全局独立运行时<br/>~/.bugx/python / BUGX_HOME/python"}
    P2 -- 可用 --> PY
    P2 -- 不存在 --> P3{"3. 扫描系统 PATH 候选<br/>python3.14 ~ 3.11"}
    P3 -- 命中 >=3.11 --> PY
    P3 -- 全缺失 --> P4["4. 加目录锁从 runtime.lock.json<br/>自动下载+SHA-256 校验安装独立 Python（失败尝试 uv）"]
    P4 -- 成功 --> PY
    P4 -- 离线/校验失败 --> ERR["输出离线兜底参数指引并退出 2"]
    PY --> CLI["interfaces/cli/bugx_cli/cli.py"]
```

---

## 2. 模块文件物理索引与职责清单 (File Inventory)

| 文件名 | 职责与功能定位 | 运行机制与契约 |
| :--- | :--- | :--- |
| `bugx.js` | npm / 全局 CLI 跨平台包装脚本 | 复用 `scripts/python-bootstrap.mjs` 自动解析并在缺失时下载校验独立 Python 3.11+（日志仅走 `stderr`），无损透传参数与退出码 |

---

## 3. 设计契约与公理

- **零侵入与开箱即用**：Node/插件用户无需预先手动安装 Python，首次运行在 `stderr` 自动完成独立便携 Python 校验部署（并发由 `.install.lock` 串行化）。
- **状态码透明转发**：底层 Python 进程的退出状态码（Exit Code）必须原样返回给操作系统，保证在 CI/CD 流水线中的判定准确。
