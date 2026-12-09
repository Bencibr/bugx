# BugX Core Infrastructure & Primitives (核心基础设施与底层操作系统原语子系统)

> **版本契约**: `0.1.23` | **所属分层**: `Layer 0: 基础设施与操作系统抽象`
> **工程规范**: 参见 [`docs/02_architecture/05_ARCH_NOMENCLATURE_GUIDE.md`](../../docs/02_architecture/05_ARCH_NOMENCLATURE_GUIDE.md) 与 [`docs/02_architecture/06_MODULE_GOVERNANCE_SPEC.md`](../../docs/02_architecture/06_MODULE_GOVERNANCE_SPEC.md)  
> **守卫机制**: `scripts/verify_directory_indices.py` (100% 物理条目索引覆盖)

`core/infra/` 构成了 BugX 微内核底层的纯净基础设施与底层操作系统原生能力抽象，为上层分析规划、攻防探针、并发调度与宿主集成提供高可靠、零脆弱性的基础原语支撑。

---

## 1. 基础设施子系统目录拓扑树 (Subsystem Directory Topology)

```text
core/infra/
├── __init__.py              # 统一导出门面
├── build_info.py            # 固化单调自增 Build ID，提供运行时版本与编译元数据
├── client_metadata.py       # 采集宿主硬件架构、操作系统版本与 Node/Python 运行时信息
├── fs_walk.py               # 跨平台有界早剪枝遍历、路径归一化与 Python/UTF-8 辅助原语
├── json_utils.py            # 严格 JSON 对象解析辅助，拒绝重复键
├── process_tree.py          # 跨平台进程树隔离启动、终止与 PID/PPID/命令行探测原语
├── python_runtime.py        # 探测并驱动独立的受控 Python 解释器执行隔离代码
└── safe_xml.py              # 防御 XXE (XML 外部实体注入) 的安全解析适配器
```

---

## 2. 物理条目与核心职责索引 (Physical Module Directory)

| 物理文件 | 架构层级 / 角色 | 核心职责说明 | 关键接口 / 实体 |
| :--- | :--- | :--- | :--- |
| `__init__.py` | 统一导出门面 | 聚合导出核心基础设施与系统原语接口 | `__all__` |
| `build_info.py` | 构建信息固化 | 固化单调自增 Build ID，提供运行时版本、Build ID 与编译元数据查询 | `build_id`, `build_version` |
| `client_metadata.py` | 元数据采集器 | 采集当前宿主机硬件架构、操作系统内核与 Node/Python 运行时环境信息 | `collect_client_metadata` |
| `fs_walk.py` | 遍历与路径原语 | 跨平台有界早剪枝目录遍历、Windows 大小写路径归一化与 UTF-8 子进程/解释器辅助 | `walk_filtered`, `count_filtered_files`, `same_normalized_path`, `default_python_executable` |
| `json_utils.py` | JSON 容器校验 | 构建并校验无重复键的 JSON 对象，供协议解析器复用 | `unique_json_object` |
| `process_tree.py` | 进程树原语 | 跨 POSIX/Windows 进程组创建、`taskkill`/`killpg` 整树终止与父子 PID/命令行探测 | `terminate_process_tree`, `popen_group_kwargs`, `parent_pid`, `pid_command_line` |
| `python_runtime.py` | 隔离解释器 | 探测、校验并驱动独立的受控 Python 解释器环境执行隔离代码 | `transparent_reexec_if_needed`, `resolve_python` |
| `safe_xml.py` | 安全 XML 解析 | 防御 XXE (XML 外部实体注入)、DTD 实体膨胀与超深 XML 递归的安全解析适配器 | `parse_xml`, `parse_xml_file`, `XmlSecurityError` |
| `sarif_common.py` | SARIF 构建原语 | SARIF 2.1.0 统一构建原语、CWE 归一化与 codeFlows 序列化的单一真源 | `normalize_cwe`, `sarif_level`, `security_severity_score`, `build_code_flows` |

---

## 3. 设计契约与防御公理

1. **零外部重依赖**：本子系统所有原语仅依赖 Python 标准库与底层系统调用，杜绝循环引用与第三方污染；
2. **强类型与安全防御**：`safe_xml.py` 默认禁用外部实体解析与 DTD，抵御十亿笑脸攻击与 SSRF 隐式探测；`python_runtime.py` 严格校验 `sys.version_info >= (3, 11)`。
