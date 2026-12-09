# BugX Runtime Probes (多形态目标运行时探针)

`core/probes/` 为 BugX 提供了深入运行中应用内部的主动探针能力，支持对 Android 进程、微信小程序沙箱以及 Web 浏览器的运行态上下文、日志、网络请求与 DOM/视图树进行实时探测。

---

## 1. 架构拓扑 (Probe Matrix)

```mermaid
flowchart TD
    BP["base.py<br/>BaseRuntimeProbe 抽象基类<br/>统一探针连接/心跳/指标拉取"]
    BP --> AP["android_probe.py<br/>Android ADB / Logcat / dumpsys 运行时探针"]
    BP --> MP["miniprogram_probe.py<br/>微信小程序开发者工具 / CLI 运行时探针"]
    BP --> WP["web_probe.py<br/>CDP / Chrome DevTools 协议浏览器探针"]
```

---

## 2. 模块文件物理索引与职责清单 (File Inventory)

| 文件名 | 职责与功能定位 | 关键类 / 函数 |
| :--- | :--- | :--- |
| `__init__.py` | Python 包初始化与核心模块符号导出 | `__all__` |
| `android_probe.py` | Android 真实设备或模拟器探针，提取 Logcat 崩溃栈、当前顶层 Activity 与 IPC 交互 | `AndroidRuntimeProbe` |
| `base.py` | 运行时探针统一抽象基类，规范探针连接、数据流监听与平稳断开逻辑 | `BaseRuntimeProbe` |
| `capability_catalog.py` | 探针能力目录：能力名、注册名、脚本与目标形态映射的单一真源，消除规划面与注册面各自维护字面量的漂移 | `Capability`, `resolve`, `capabilities_for_form`, `assert_registry_consistent` |
| `codebase_memory_probe.py` | Codebase Memory MCP 知识图谱与语义索引探针（支持 1800s 上限与 `SOURCE_COUNT_CAP=250_000` 截断标示，DOC-025） | `CodebaseMemoryProbe`, `CLI_TIMEOUT_MAX_SECONDS`, `SOURCE_COUNT_CAP` |
| `desktop_probe.py` | 桌面端应用（Electron/Qt/Native）运行环境与安全配置探针 | `DesktopProbe` |
| `differential_probe.py` | 差分黑盒执行探针，对比不同版本或环境的行为差异 | `DifferentialProbe` |
| `efficiency_probe.py` | 系统基准算力与环境执行效率评测探针 | `EfficiencyProbe` |
| `INTERFACE.md` | 探针对外暴露的事件与指标契约规范文档 | 探针接口定义 |
| `ios_binary_probe.py` | iOS 二进制包（IPA/Mach-O）安全特征与签名结构探针 | `IOSBinaryProbe` |
| `java_deps_probe.py` | Java 按需 JAR ZIP 中央目录类索引与 CFR/javap 单类反编译探针 | `index_jars`, `search_classes`, `decompile_class`, `inspect` |
| `memory_probe.py` | 运行时内存画像、泄漏检测与对象分布探针 | `MemoryProbe` |
| `miniprogram_probe.py` | 微信小程序专用探针，读取编译态产物、配置、路由表以及运行时网络请求 | `MiniProgramRuntimeProbe` |
| `mobile_probe.py` | 移动端（Android/iOS）自动化测试环境与设备可用性探针 | `MobileProbe` |
| `native_probe.py` | 原生 C/C++/Rust 工程编译工具链与 Sanitizer 能力探针 | `NativeProbe` |
| `openwiki_probe.py` | 开源知识库与外部漏洞情报检索探针 | `OpenWikiProbe` |
| `pattern_probe.py` | 历史高频缺陷模式与规则违规特征扫描探针 | `PatternProbe` |
| `platform_probe.py` | 跨平台操作系统工具链与依赖环境适配探针 | `PlatformProbe` |
| `probe_registry.py` | 探针插件注册中心，统一管理探针生命周期与 1800s 弹性预算调度（DOC-025） | `ProbeRegistry`, `run_preflight_probes`, `PROBE_TIMEOUT_MAX_SECONDS` |
| `sast_probe.py` | 多引擎静态代码安全扫描（单趟早剪枝、`BUGX_SAST_MAX_FILE_BYTES=2 MiB` 防卡死与 `file_too_large` 记录，DOC-024/DOC-025） | `SASTProbe`, `run_scan` |
| `sast_rules.py` | 内置 SAST AST 规则集与轻量模式匹配引擎 | `SASTRuleMatcher`, `BUILTIN_RULES` |
| `sca_scanner.py` | 依赖软件成分分析（SCA）与已知脆弱性依赖检测器 | `SCAScanner` |
| `SPEC.md` | 探针系统技术设计规范，阐述无侵入性检测与性能损耗边界 | 探针规范标准 |
| `ui_census.py` | Web UI 审计的渲染态样式普查脚本：浏览器侧限定闭集，核对可见元素只使用允许的字体、颜色与间距取值 | `MEASURE_CENSUS` |
| `web_probe.py` | 现代浏览器 Web 探针，通过 Chrome DevTools Protocol 捕获 Console 报错与 Network 异常 | `WebRuntimeProbe` |
| `sast_fixture_corpus.py` | SAST 探针内置测试夹具语料库 | `SAST_FIXTURE_CORPUS` |
| `ui_accessibility.py` | Web UI 无障碍（axe-core / ARIA，含 `target-size` 显式启用）探针 | `scan_accessibility` |
| `ui_audit.py` | Web UI 综合视觉与结构审计编排（视口/断点/基线/crawl/fuzz/修复） | `run_ui_audit` |
| `ui_baseline.py` | 截图与 ARIA 快照基线的保存、审批与差异比较 | `write_baseline` / `compare_baseline` |
| `ui_contract.py` | Web UI 契约与布局断言规范（含 `checks` 预算与开关） | `UIContract` / `load_ui_contract` |
| `ui_discovery.py` | 运行时 `@media` 断点与同源有界路由发现 | `discover_breakpoints` / `discover_routes` |
| `ui_evidence.py` | UI 收据汇总、哈希校验与动态证据重算 | `summarize_ui` / `load_ui_evidence` |
| `ui_fuzz.py` | 种子化、有界、带不变量的 UI monkey 交互 | `run_ui_fuzz` |
| `ui_layout.py` | WCAG 文本间距/放大/强制色彩/运动隔离探针 | `measure_extras` |
| `ui_measurements.py` | Web UI 几何、对比度、裁切与重叠测量器 | `MEASURE_UI` |
| `ui_repair.py` | Web UI CSS 修复与文件锁受控写回模块 | `repair_tokens` |
| `ui_review.py` | Web UI 视觉点评（bbox/置信度/几何交叉校验） | `review_ui` |
| `ui_signals.py` | CLS/LCP/long task UX 信号采集 | `collect_signals` |
| `ui_static.py` | CSS 设计系统度量（调色板/字号/`!important`/逻辑属性） | `audit_static_design` |
| `ui_storybook.py` | Storybook 组件探针与快照采集器 | `probe_storybook` |
| `ui_tokens.py` | Web UI 设计 Token 一致性校验器 | `audit_ui_tokens` |
| `ui_visual_diff.py` | Web UI 视觉回归像素对比探针 | `compare_visual` |

---

## 3. 核心设计契约与公理 (Design Axioms)

1. **非侵入与低损耗公理**：探针运行对目标应用主线程性能损耗必须小于 3%，严禁因探针自身异常导致被测宿主崩溃。
2. **连接断开物理自愈**：当审计结束或被测进程退出时，探针必须无残留平稳断开，清理临时转发端口（如 `adb forward`）。
