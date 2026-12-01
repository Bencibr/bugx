#!/usr/bin/env python3
"""core/skills/skill_pack.py - BugX 审计技能包（Skill Pack）加载、校验与流水线编译 (DOC-125)。

负责：
  - 技能包 Manifest 契约加载与 JSON Schema 校验
  - L1 行动清单 (≤300T) 与 L2 攻防手册物理隔离解析
  - 流式 DAG 阶段流水线 (Stage Pipeline) 装配
  - 动态可选模块 (Modules) 激活与裁剪
  - 确定性 plan_hash 生成与工程级版本追踪

契约权威与安装安全边界（DOC-009 S1 / D6 / D12）：

* ``core/schemas/skill-pack.schema.json`` 是 manifest 的**唯一**字段契约权威。
  本模块直接解释该 schema 文档（``_validate_node``），不再同时维护第二套字段
  规则，也不再依赖可选的 ``jsonschema`` 依赖——否则「装了 jsonschema」与
  「没装 jsonschema」会得到两种不同的判定口径。schema 里出现本引擎未实现或
  未锚定的关键字时，编译期直接 ``SkillSchemaError`` 强阻断，禁止 schema 静默
  放宽。运行时只允许在 schema 之上**单调收紧**（技能名/路径落盘安全、签名
  overlay 必须有 ``file_hashes``、probe 注册表存在性等语义门），绝不放宽。
* 任何会改变磁盘状态的入口（install/import/pull/pin/quarantine）都必须先完成
  名称与目标路径校验，再做写操作；写操作只在已校验的层根目录内进行，拒绝符号
  链接组件（``core.secure_atomic.reject_symlink_components``）。
* 远程与离线安装采用「先全量校验、后一次性发布」的分阶段流程，带条目数/单资
  产/总字节/膨胀比/墙钟预算上限；任何阶段失败都必须回滚到安装前状态，不留下
  半装产物，也不生成占位内容冒充成功。
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import json
from functools import lru_cache
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import platform
import stat
import sys
import tarfile
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterable, Iterator, Mapping

_CORE_DIR = Path(__file__).resolve().parent.parent if Path(__file__).resolve().parent.name == "skills" else Path(__file__).resolve().parent
# ``core.*`` 命名空间的根是 ``_CORE_DIR`` 的父目录（仓库根或 ``~/.bugx``）；直接
# 以脚本方式执行本模块时也必须能解析 ``core.secure_atomic``，因此两级都入 path。
for _bootstrap_root in (_CORE_DIR, _CORE_DIR.parent):
    if str(_bootstrap_root) not in sys.path:  # 幂等：重复执行模块不得堆叠 sys.path
        sys.path.insert(0, str(_bootstrap_root))
del _bootstrap_root

from core.secure_atomic import (  # noqa: E402  (只复用，不在本模块重写原子写/符号链接守卫)
    AtomicWriteError,
    atomic_write_bytes,
    atomic_write_json,
    reject_symlink_components,
)
from core.cloud_sync.network_transport import (  # noqa: E402  (复用 TLS + 禁重定向传输栈)
    build_no_redirect_open,
)
from core.infra.client_metadata import client_headers  # noqa: E402

try:  # Ed25519 is optional for the immutable builtin layer only.
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
except ImportError:  # pragma: no cover - exercised on minimal installations.
    InvalidSignature = Exception  # type: ignore[assignment,misc]
    Ed25519PublicKey = None  # type: ignore[assignment,misc]

SKILLS_DIR_NAME = "skills"
AUDIT_PACKS_DIR_NAME = "audit_packs"
_AUDIT_PACKS_DIR = _CORE_DIR / AUDIT_PACKS_DIR_NAME
_LEGACY_SKILLS_DIR = _CORE_DIR / "prompts" / "skills"
DEFAULT_SKILLS_DIR = _AUDIT_PACKS_DIR if _AUDIT_PACKS_DIR.is_dir() else _LEGACY_SKILLS_DIR
DEFAULT_AUDIT_PACKS_DIR = DEFAULT_SKILLS_DIR
SCHEMA_PATH = _CORE_DIR / "schemas" / "skill-pack.schema.json"

_L1_START_TAG = "<!-- L1:START -->"
_L1_END_TAG = "<!-- L1:END -->"
_L2_START_TAG = "<!-- L2:START -->"
_L2_END_TAG = "<!-- L2:END -->"

# 简易 Token 估算：按 4 字符 ≈ 1 Token 预估，中英混合按字符/空格加权
MAX_L1_TOKEN_DEFAULT = 300

# Fixed distribution trust root.  The corresponding private key is not stored
# in this repository; tests inject their own key through ``public_key``.
OFFICIAL_SKILL_PUBKEY = (
    "c13a88e62636d9d382c3687e50931efd32ab6bdcee84e9ea2214b3a484c978ad"
)
_SKILL_ID_RE = re.compile(r"^[a-z0-9-]+$")
_SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_OVERLAY_LAYERS = frozenset({"project", "global"})

# --- D12：远程/离线安装的硬性资源上限（超出即拒绝，且发生在落盘之前）---------
#: 下载或读取的技能包归档（压缩后）字节上限。
MAX_BUNDLE_BYTES = 32 * 1024 * 1024
#: 包内单个资产（stage/module 等普通文件）字节上限。
MAX_ASSET_BYTES = 4 * 1024 * 1024
#: 解包后总字节上限（压缩包炸弹的绝对上界）。
MAX_TOTAL_UNPACKED_BYTES = 32 * 1024 * 1024
#: 归档成员 / 解包树条目数上限。
MAX_PACK_ENTRIES = 512
#: 解包字节 / 归档字节的允许膨胀比；低于该比率的头部谎报也由物理复核兜底。
MAX_PACK_EXPANSION_RATIO = 100
#: 单个 manifest 文件的字节上限。
MAX_MANIFEST_BYTES = 1 * 1024 * 1024
#: 状态文件（.versions.json / .health.json / session.json）字节上限。
MAX_STATE_BYTES = 4 * 1024 * 1024
#: detached 签名文件字节上限（raw/hex/base64 Ed25519 都远小于此）。
MAX_SIGNATURE_BYTES = 4 * 1024
#: 一次下载的墙钟总预算；socket 超时之外的慢速滴落也由它兜底。
DOWNLOAD_DEADLINE_SECONDS = 60.0
DOWNLOAD_CHUNK_BYTES = 64 * 1024
#: 逐技能安装锁等待上限。
INSTALL_LOCK_TIMEOUT_SECONDS = 30.0
INSTALL_LOCK_POLL_INTERVAL = 0.05

# --- D6：名称与目标路径前置校验 -------------------------------------------
#: 单一文件系统路径分量的字节上限（所有平台安全值）。
_MAX_PATH_COMPONENT_BYTES = 255
#: 任何路径分量都不允许出现的相对跳转名。
_TRAVERSAL_COMPONENTS = frozenset({".", ".."})
#: 层根目录名（技能名/版本名/安装目录名）保留字。
_RESERVED_NAMES = frozenset({
    ".", "..", ".git", ".bugx", ".agents", ".claude", ".codex", ".cursor",
    ".incoming", ".previous", ".locks", ".install.lock", ".skill-packs",
    ".health.json", ".versions.json", ".ds_store", "__pycache__",
    "manifest.json", "manifest.sig",
})


class SkillPackError(ValueError):
    """Base error for an invalid or unavailable skill pack."""


class SkillSchemaError(SkillPackError):
    """Manifest 不符合 ``skill-pack.schema.json``，或 schema 本身不可信。"""


class SkillSignatureError(SkillPackError):
    """The detached official Ed25519 signature is missing or invalid."""


class SkillCapabilityError(SkillPackError):
    """The local runtime cannot safely execute the requested skill profile."""


class SkillDowngradeError(SkillPackError):
    """The candidate is older than the locally accepted stable version."""


class SkillInstallError(SkillPackError):
    """技能包安装在某个阶段被强阻断（D12 可观察失败契约）。

    ``code`` 与 ``stage`` 让调用方无需解析日志文本即可判定失败原因；
    ``previous_preserved`` 声明既有安装是否保持原样。
    """

    def __init__(self, message: str, *, code: str, stage: str,
                 previous_preserved: bool = True) -> None:
        super().__init__(f"[{code}@{stage}] {message}")
        self.code = code
        self.stage = stage
        self.previous_preserved = previous_preserved


def estimate_tokens(text: str) -> int:
    """保守估算文本的 Token 消耗量。"""
    if not text:
        return 0
    # 粗略模型：英文单词 + 中文字符
    words = len(re.findall(r"\b\w+\b", text))
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    other = len(text) // 4
    return max(words + cjk, other, 1)


def _canonical_json_bytes(obj: Any) -> bytes:
    """输出确定性排序紧凑 JSON 字节序列。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def compute_plan_hash(manifest: Mapping[str, Any]) -> str:
    """计算技能包 Manifest 的确定性 SHA-256 哈希 (plan_hash)。"""
    digest = hashlib.sha256(_canonical_json_bytes(manifest)).hexdigest()
    return f"sha256:{digest}"


# ---------------------------------------------------------------------------
# S1：schema 即唯一权威 —— 运行时直接解释 skill-pack.schema.json
# ---------------------------------------------------------------------------

#: 本引擎已实现的 JSON Schema 校验关键字。schema 文档出现集合外的关键字时
#: 编译期强阻断（S1：禁止 schema 声明而运行时不强制）。
_VALIDATION_KEYWORDS: dict[str, str] = {
    "type": "类型",
    "const": "常量",
    "enum": "枚举",
    "required": "必填字段",
    "properties": "声明字段",
    "additionalProperties": "未声明字段封闭",
    "items": "数组元素子 schema",
    "oneOf": "恰好一个分支",
    "pattern": "字符串锚定正则",
    "minLength": "字符串长度下限",
    "maxLength": "字符串长度上限",
    "minimum": "数值下限",
    "maximum": "数值上限",
    "minItems": "数组条目下限",
    "maxItems": "数组条目上限",
    "uniqueItems": "数组条目唯一",
    "minProperties": "对象条目下限",
    "maxProperties": "对象条目上限",
    "propertyNames": "对象键子 schema",
}

#: 纯注解关键字：不产生约束，允许出现在 schema 中。
_ANNOTATION_KEYWORDS = frozenset({
    "$schema", "$id", "$comment", "title", "description", "default", "examples",
    "deprecated", "readOnly", "writeOnly",
})

#: 子 schema 容器关键字：``properties`` 是「字段名 → 子 schema」映射，其余三项
#: 直接就是一份子 schema，``oneOf`` 是子 schema 列表。
_SUBSCHEMA_MAP_KEYWORDS = ("properties",)
_SUBSCHEMA_DIRECT_KEYWORDS = ("additionalProperties", "items", "propertyNames")
_SUBSCHEMA_LIST_KEYWORDS = ("oneOf",)


_TYPE_CHECKS: dict[str, Any] = {
    "object": lambda v: isinstance(v, Mapping),
    "array": lambda v: isinstance(v, (list, tuple)),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: (isinstance(v, int) and not isinstance(v, bool))
    or (isinstance(v, float) and v.is_integer()),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "null": lambda v: v is None,
}


def _json_equal(left: Any, right: Any) -> bool:
    """JSON 语义相等：``true`` 不等于 ``1``，容器递归比较。"""
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return len(left) == len(right) and all(
            key in right and _json_equal(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right)
        )
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return bool(left == right)
    if isinstance(left, str) or isinstance(right, str) or left is None or right is None:
        return left is right or left == right
    return left is right


@lru_cache(maxsize=1)
def skill_schema_document() -> dict[str, Any]:
    """读取并审计 schema 文档；缺失、非法或含未实现关键字时 fail-closed。"""
    if not SCHEMA_PATH.is_file() or SCHEMA_PATH.is_symlink():
        raise SkillSchemaError(f"skill pack schema 契约文件不可用: {SCHEMA_PATH}")
    try:
        document = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SkillSchemaError(f"skill pack schema 无法解析: {SCHEMA_PATH}: {exc}") from exc
    if not isinstance(document, Mapping):
        raise SkillSchemaError("skill pack schema 根节点必须是 JSON 对象")
    _audit_schema_node(document, "#")
    return dict(document)


def _audit_schema_node(node: Any, pointer: str) -> None:
    """递归审计 schema：关键字必须已实现，正则必须锚定且可编译。"""
    if not isinstance(node, Mapping):
        return
    for keyword in node:
        if keyword not in _VALIDATION_KEYWORDS and keyword not in _ANNOTATION_KEYWORDS:
            raise SkillSchemaError(
                f"schema {pointer} 使用运行时未实现的关键字 {keyword!r}"
                f"（已实现集合见 _VALIDATION_KEYWORDS）"
            )
    pattern = node.get("pattern")
    if pattern is not None:
        _compile_pattern(str(pattern), pointer)
    for keyword in _SUBSCHEMA_MAP_KEYWORDS:
        container = node.get(keyword)
        if isinstance(container, Mapping):
            for name, sub in container.items():
                _audit_schema_node(sub, f"{pointer}/{keyword}/{name}")
    for keyword in _SUBSCHEMA_DIRECT_KEYWORDS:
        sub = node.get(keyword)
        if isinstance(sub, Mapping):
            _audit_schema_node(sub, f"{pointer}/{keyword}")
    for keyword in _SUBSCHEMA_LIST_KEYWORDS:
        branches = node.get(keyword)
        if isinstance(branches, list):
            for index, sub in enumerate(branches):
                _audit_schema_node(sub, f"{pointer}/{keyword}/{index}")


def _compile_pattern(pattern: str, pointer: str) -> re.Pattern[str]:
    """编译 schema 正则；要求整串锚定，避免 ``$`` 允许尾随换行的宽松匹配。"""
    compiled = _compiled_pattern(pattern)
    if not pattern.startswith("^") or not pattern.endswith("$"):
        raise SkillSchemaError(
            f"schema {pointer} 的 pattern 必须以 ^…$ 整串锚定（防止尾随换行绕过）: {pattern!r}"
        )
    return compiled


@lru_cache(maxsize=64)
def _compiled_pattern(pattern: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise SkillSchemaError(f"schema 中的 pattern 无法编译: {pattern!r}: {exc}") from exc


def _type_name(instance: Any) -> str:
    if instance is None:
        return "null"
    if isinstance(instance, bool):
        return "boolean"
    if isinstance(instance, str):
        return "string"
    if isinstance(instance, Mapping):
        return "object"
    if isinstance(instance, (list, tuple)):
        return "array"
    if isinstance(instance, int):
        return "integer"
    if isinstance(instance, float):
        return "number"
    return type(instance).__name__


def _matches_type(instance: Any, expected: Any) -> bool:
    names = expected if isinstance(expected, (list, tuple)) else [expected]
    for name in names:
        check = _TYPE_CHECKS.get(str(name))
        if check is None:
            raise SkillSchemaError(f"schema 声明了未知 type: {name!r}")
        if check(instance):
            return True
    return False


def _validate_node(instance: Any, schema: Mapping[str, Any], pointer: str,
                   errors: list[str]) -> None:
    """把 schema 声明的每个关键字逐条施加到 instance（S1 单一口径）。"""
    for keyword, declaration in schema.items():
        if keyword in _ANNOTATION_KEYWORDS:
            continue
        handler = _VALIDATION_KEYWORDS.get(keyword)
        if handler is None:  # pragma: no cover - 编译期审计已阻断
            raise SkillSchemaError(f"schema {pointer} 的关键字 {keyword!r} 未被运行时实现")
        _APPLY_KEYWORDS[keyword](instance, declaration, schema, pointer, errors)


def _check_type(instance, declaration, schema, pointer, errors) -> None:
    if not _matches_type(instance, declaration):
        expected = declaration if isinstance(declaration, (list, tuple)) else [declaration]
        errors.append(f"{pointer}: 类型应为 {'/'.join(map(str, expected))}，实际为 {_type_name(instance)}")


def _check_const(instance, declaration, schema, pointer, errors) -> None:
    if not _json_equal(instance, declaration):
        errors.append(f"{pointer}: 必须等于常量 {declaration!r}")


def _check_enum(instance, declaration, schema, pointer, errors) -> None:
    if not any(_json_equal(instance, option) for option in declaration):
        errors.append(f"{pointer}: 取值 {instance!r} 不在枚举 {declaration!r} 中")


def _check_required(instance, declaration, schema, pointer, errors) -> None:
    if not isinstance(instance, Mapping):
        return
    missing = [str(name) for name in declaration if name not in instance]
    if missing:
        errors.append(f"{pointer}: 缺少必填字段 {missing}")


def _check_properties(instance, declaration, schema, pointer, errors) -> None:
    if not isinstance(instance, Mapping):
        return
    for name, sub in declaration.items():
        if name in instance:
            _validate_node(instance[name], sub, f"{pointer}/{name}", errors)


def _check_additional_properties(instance, declaration, schema, pointer, errors) -> None:
    if not isinstance(instance, Mapping):
        return
    declared = set(schema.get("properties") or ())
    extras = [str(key) for key in instance if key not in declared]
    if declaration is False:
        if extras:
            errors.append(f"{pointer}: 含 schema 未声明的字段 {sorted(extras)}（additionalProperties=false）")
        return
    if isinstance(declaration, Mapping):
        for key in extras:
            _validate_node(instance[key], declaration, f"{pointer}/{key}", errors)


def _check_items(instance, declaration, schema, pointer, errors) -> None:
    if not isinstance(instance, (list, tuple)) or not isinstance(declaration, Mapping):
        return
    for index, element in enumerate(instance):
        _validate_node(element, declaration, f"{pointer}[{index}]", errors)


def _check_one_of(instance, declaration, schema, pointer, errors) -> None:
    matched = 0
    for index, branch in enumerate(declaration):
        probe: list[str] = []
        _validate_node(instance, branch, f"{pointer}/oneOf[{index}]", probe)
        if not probe:
            matched += 1
    if matched != 1:
        errors.append(f"{pointer}: 必须恰好匹配一个 oneOf 分支，实际匹配 {matched} 个")


def _check_pattern(instance, declaration, schema, pointer, errors) -> None:
    if not isinstance(instance, str):
        return
    if _compile_pattern(str(declaration), pointer).fullmatch(instance) is None:
        errors.append(f"{pointer}: {instance!r} 不匹配声明的格式约束")


def _check_min_length(instance, declaration, schema, pointer, errors) -> None:
    if isinstance(instance, str) and len(instance) < int(declaration):
        errors.append(f"{pointer}: 长度 {len(instance)} 小于 minLength {declaration}")


def _check_max_length(instance, declaration, schema, pointer, errors) -> None:
    if isinstance(instance, str) and len(instance) > int(declaration):
        errors.append(f"{pointer}: 长度 {len(instance)} 超过 maxLength {declaration}")


def _check_minimum(instance, declaration, schema, pointer, errors) -> None:
    if isinstance(instance, (int, float)) and not isinstance(instance, bool) and instance < declaration:
        errors.append(f"{pointer}: {instance} 小于 minimum {declaration}")


def _check_maximum(instance, declaration, schema, pointer, errors) -> None:
    if isinstance(instance, (int, float)) and not isinstance(instance, bool) and instance > declaration:
        errors.append(f"{pointer}: {instance} 大于 maximum {declaration}")


def _check_min_items(instance, declaration, schema, pointer, errors) -> None:
    if isinstance(instance, (list, tuple)) and len(instance) < int(declaration):
        errors.append(f"{pointer}: 条目数 {len(instance)} 少于 minItems {declaration}")


def _check_max_items(instance, declaration, schema, pointer, errors) -> None:
    if isinstance(instance, (list, tuple)) and len(instance) > int(declaration):
        errors.append(f"{pointer}: 条目数 {len(instance)} 超过 maxItems {declaration}")


def _check_unique_items(instance, declaration, schema, pointer, errors) -> None:
    if not declaration or not isinstance(instance, (list, tuple)):
        return
    seen: list[str] = []
    for element in instance:
        encoded = json.dumps(element, sort_keys=True, ensure_ascii=False, default=str)
        if encoded in seen:
            errors.append(f"{pointer}: 含重复条目（uniqueItems=true）")
            return
        seen.append(encoded)


def _check_min_properties(instance, declaration, schema, pointer, errors) -> None:
    if isinstance(instance, Mapping) and len(instance) < int(declaration):
        errors.append(f"{pointer}: 字段数 {len(instance)} 少于 minProperties {declaration}")


def _check_max_properties(instance, declaration, schema, pointer, errors) -> None:
    if isinstance(instance, Mapping) and len(instance) > int(declaration):
        errors.append(f"{pointer}: 字段数 {len(instance)} 超过 maxProperties {declaration}")


def _check_property_names(instance, declaration, schema, pointer, errors) -> None:
    if not isinstance(instance, Mapping):
        return
    for key in instance:
        _validate_node(str(key), declaration, f"{pointer}/<key>", errors)


_APPLY_KEYWORDS: dict[str, Any] = {
    "type": _check_type,
    "const": _check_const,
    "enum": _check_enum,
    "required": _check_required,
    "properties": _check_properties,
    "additionalProperties": _check_additional_properties,
    "items": _check_items,
    "oneOf": _check_one_of,
    "pattern": _check_pattern,
    "minLength": _check_min_length,
    "maxLength": _check_max_length,
    "minimum": _check_minimum,
    "maximum": _check_maximum,
    "minItems": _check_min_items,
    "maxItems": _check_max_items,
    "uniqueItems": _check_unique_items,
    "minProperties": _check_min_properties,
    "maxProperties": _check_max_properties,
    "propertyNames": _check_property_names,
}

assert frozenset(_APPLY_KEYWORDS) == frozenset(_VALIDATION_KEYWORDS), (
    "schema 关键字声明与施加实现必须一一对应"
)


def _validate_document(instance: Any, schema: Mapping[str, Any] | None = None) -> None:
    document = skill_schema_document() if schema is None else schema
    errors: list[str] = []
    _validate_node(instance, document, "#", errors)
    if errors:
        shown = "; ".join(errors[:8])
        raise SkillSchemaError(
            f"Skill pack manifest 不符合 skill-pack.schema.json：{shown}"
            + (f"（共 {len(errors)} 项）" if len(errors) > 8 else "")
        )


def _walk_schema_nodes(node: Any, pointer: str = "#") -> Iterator[tuple[str, Mapping[str, Any]]]:
    """按子 schema 容器遍历文档节点（与 _audit_schema_node 同一套路径规则）。"""
    if not isinstance(node, Mapping):
        return
    yield pointer, node
    for keyword in _SUBSCHEMA_MAP_KEYWORDS:
        container = node.get(keyword)
        if isinstance(container, Mapping):
            for name, sub in container.items():
                yield from _walk_schema_nodes(sub, f"{pointer}/{keyword}/{name}")
    for keyword in _SUBSCHEMA_DIRECT_KEYWORDS:
        sub = node.get(keyword)
        if isinstance(sub, Mapping):
            yield from _walk_schema_nodes(sub, f"{pointer}/{keyword}")
    for keyword in _SUBSCHEMA_LIST_KEYWORDS:
        branches = node.get(keyword)
        if isinstance(branches, list):
            for index, sub in enumerate(branches):
                yield from _walk_schema_nodes(sub, f"{pointer}/{keyword}/{index}")


def manifest_field_contract() -> dict[str, Any]:
    """导出**运行时实际使用**的字段/关键字契约，供一致性门禁机器核验（S1）。

    返回的每个集合都直接从 :func:`skill_schema_document` 解析而来：schema 改了
    字段或关键字，这里立刻随之改变，不存在第二份需要人工对齐的清单。
    """
    document = skill_schema_document()
    used_keywords: set[str] = set()
    patterns: dict[str, str] = {}
    closed: list[str] = []
    open_objects: list[str] = []
    for pointer, node in _walk_schema_nodes(document):
        used_keywords.update(str(k) for k in node if k not in _ANNOTATION_KEYWORDS)
        pattern = node.get("pattern")
        if isinstance(pattern, str):
            patterns[pointer] = pattern
        if "properties" in node or "required" in node or "propertyNames" in node:
            additional = node.get("additionalProperties", True)
            if additional is False:
                closed.append(pointer)
            else:
                open_objects.append(pointer)
    return {
        "declared_properties": sorted((document.get("properties") or {})),
        "required_properties": sorted(document.get("required") or ()),
        "closed_object_pointers": sorted(closed),
        "open_object_pointers": sorted(open_objects),
        "schema_keywords_used": sorted(used_keywords),
        "runtime_keywords_enforced": sorted(_VALIDATION_KEYWORDS),
        "unsupported_schema_keywords": sorted(used_keywords - set(_VALIDATION_KEYWORDS)),
        "pattern_constraints": patterns,
        "property_pattern": str((document.get("properties") or {}).get("skill_id", {}).get("pattern") or ""),
        "version_pattern": str((document.get("properties") or {}).get("version", {}).get("pattern") or ""),
        "file_hash_path_pattern": str(
            ((document.get("properties") or {}).get("file_hashes", {}) or {}).get("propertyNames", {}).get("pattern") or ""
        ),
        "file_hash_digest_pattern": str(
            (((document.get("properties") or {}).get("file_hashes", {}) or {}).get("additionalProperties", {}) or {}).get("pattern") or ""
        ),
        "limits": {
            "skill_id_max_length": int((document.get("properties") or {}).get("skill_id", {}).get("maxLength", 0)),
            "file_hashes_max_properties": int(((document.get("properties") or {}).get("file_hashes", {}) or {}).get("maxProperties", 0)),
            "stage_pipeline_max_items": int((document.get("properties") or {}).get("stage_pipeline", {}).get("maxItems", 0)),
        },
    }


# ---------------------------------------------------------------------------
# D6：技能名与目标路径前置校验
# ---------------------------------------------------------------------------


def _path_component_violation(value: object) -> str | None:
    """单个路径分量的**通用**落盘安全检查；合法时返回 ``None``。

    这是「能否安全写进目录树」这一层，不含标识符语义（点开头/保留名由
    :func:`_identifier_violation` 追加）。
    """
    if not isinstance(value, str):
        return f"类型为 {type(value).__name__}，必须是字符串"
    if not value:
        return "空名"
    if value != value.strip():
        return "首尾空白"
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return "含控制字符（NUL/换行/制表等）"
    if "/" in value or "\\" in value:
        return "含路径分隔符"
    if ":" in value:
        return "含盘符或替代数据流分隔符"
    if value in _TRAVERSAL_COMPONENTS:
        return "相对路径分量（. 或 ..）"
    if len(value.encode("utf-8")) > _MAX_PATH_COMPONENT_BYTES:
        return f"UTF-8 字节长度超过文件系统分量上限 ({_MAX_PATH_COMPONENT_BYTES})"
    if unicodedata.normalize("NFC", value) != value or unicodedata.normalize("NFKC", value) != value:
        return "与自身 Unicode 归一化形式不一致（同形字/组合序列）"
    return None


def _identifier_violation(value: object) -> str | None:
    """层根目录名（技能名/版本名/安装目录名）的追加约束。"""
    base = _path_component_violation(value)
    if base is not None:
        return base
    name = str(value)
    if name.startswith("."):
        return "以点开头的目录名（隐藏目录或相对路径分量）"
    if name.casefold() in _RESERVED_NAMES:
        return "保留名"
    return None


def _schema_property_spec(name: str) -> Mapping[str, Any]:
    properties = skill_schema_document().get("properties") or {}
    spec = properties.get(name)
    if not isinstance(spec, Mapping):
        raise SkillSchemaError(f"schema 未声明字段 {name!r}，无法据此校验落盘名")
    return spec


def _validate_schema_identifier(value: object, field: str, *, stage: str = "validate") -> str:
    """按 schema 声明的 pattern/长度 + 落盘安全规则校验一个标识符分量。"""
    spec = _schema_property_spec(field)
    violation = _identifier_violation(value)
    if violation is not None:
        raise SkillInstallError(
            f"非法 {field}: {value!r}（{violation}）", code="NAME_REJECTED", stage=stage,
        )
    name = str(value)
    pattern = spec.get("pattern")
    if isinstance(pattern, str) and _compile_pattern(pattern, f"#/properties/{field}").fullmatch(name) is None:
        raise SkillInstallError(
            f"非法 {field}: {name!r} 不匹配 schema 约束 {pattern!r}",
            code="NAME_REJECTED", stage=stage,
        )
    max_length = spec.get("maxLength")
    if isinstance(max_length, int) and len(name) > max_length:
        raise SkillInstallError(
            f"非法 {field}: {name!r} 长度超过 schema maxLength {max_length}",
            code="NAME_REJECTED", stage=stage,
        )
    min_length = spec.get("minLength")
    if isinstance(min_length, int) and len(name) < min_length:
        raise SkillInstallError(
            f"非法 {field}: 长度小于 schema minLength {min_length}",
            code="NAME_REJECTED", stage=stage,
        )
    return name


def validate_skill_name(name: object, *, stage: str = "validate") -> str:
    """校验技能名（skill_id / 安装目录名）可安全落盘（D6）。"""
    return _validate_schema_identifier(name, "skill_id", stage=stage)


def validate_version_component(version: object, *, stage: str = "validate") -> str:
    """校验版本号可作为快照目录名安全落盘（D6）。"""
    return _validate_schema_identifier(version, "version", stage=stage)


def validate_pack_relative_path(key: object, *, stage: str = "validate") -> tuple[str, ...]:
    """校验 ``file_hashes`` 键是包内相对路径，返回分量元组（D6）。"""
    if not isinstance(key, str) or not key:
        raise SkillInstallError(
            f"非法 file_hashes 路径: {key!r}（必须是非空字符串）",
            code="NAME_REJECTED", stage=stage,
        )
    if key.startswith("/") or key.endswith("/") or "//" in key:
        raise SkillInstallError(
            f"非法 file_hashes 路径: {key!r}（必须是包内相对路径）", code="NAME_REJECTED", stage=stage,
        )
    parts = tuple(key.split("/"))
    for part in parts:
        reason = _path_component_violation(part)
        if reason is not None:
            raise SkillInstallError(
                f"非法 file_hashes 路径分量 {part!r}（{reason}）: {key!r}",
                code="NAME_REJECTED", stage=stage,
            )
    spec = _schema_property_spec("file_hashes")
    property_spec = spec.get("propertyNames")
    pattern = property_spec.get("pattern") if isinstance(property_spec, Mapping) else None
    if isinstance(pattern, str) and _compile_pattern(pattern, "#/properties/file_hashes/propertyNames").fullmatch(key) is None:
        raise SkillInstallError(
            f"非法 file_hashes 路径: {key!r} 不匹配 schema 约束", code="NAME_REJECTED", stage=stage,
        )
    return parts


def _safe_child(root: Path, parts: tuple[str, ...], *, stage: str) -> Path:
    """解析 ``root`` 下的落盘目标：拒绝符号链接组件与任何越界。"""
    current = root
    for part in parts:
        reason = _path_component_violation(part)
        if reason is not None:
            raise SkillInstallError(
                f"非法路径分量 {part!r}（{reason}）", code="NAME_REJECTED", stage=stage,
            )
        current = current / part
    try:
        absolute = reject_symlink_components(current)
    except AtomicWriteError as exc:
        raise SkillInstallError(
            f"目标路径经过符号链接，拒绝写入: {exc}", code="TARGET_UNSAFE", stage=stage,
        ) from exc
    if absolute == root:
        raise SkillInstallError("目标路径不得等于层根目录", code="TARGET_ESCAPE", stage=stage)
    try:
        absolute.relative_to(root)
    except ValueError as exc:
        raise SkillInstallError(
            f"目标路径越出技能层根目录 {root}: {absolute}", code="TARGET_ESCAPE", stage=stage,
        ) from exc
    return absolute


def _confined_layer_root(root: Path, *, stage: str, manage: bool = False) -> Path:
    """校验（并在受控默认目录下准备）一个技能层根目录。

    ``manage`` 只用于本模块自己拥有的默认 overlay 目录：不存在时以 ``0700``
    创建；调用方显式指定的 ``target_root`` 一律要求已存在，缺失即明确失败，
    不再隐式建目录后继续写。
    """
    try:
        absolute = reject_symlink_components(root)
    except AtomicWriteError as exc:
        raise SkillInstallError(
            f"技能层根目录经过符号链接: {exc}", code="TARGET_UNSAFE", stage=stage,
        ) from exc
    if absolute.exists() and not absolute.is_dir():
        raise SkillInstallError(
            f"技能层根目录不是目录: {absolute}", code="TARGET_UNSAFE", stage=stage,
        )
    if not absolute.is_dir():
        if not manage:
            raise SkillInstallError(
                f"目标技能目录不存在: {absolute}（不再隐式创建调用方指定的目录）",
                code="TARGET_MISSING", stage=stage,
            )
        try:
            absolute.parent.mkdir(parents=True, exist_ok=True)
            reject_symlink_components(absolute.parent)
            absolute.mkdir(parents=True, exist_ok=True)
            reject_symlink_components(absolute)
        except (OSError, AtomicWriteError) as exc:
            raise SkillInstallError(
                f"创建技能层目录被拒绝或被符号链接守卫阻断: {exc}",
                code="TARGET_UNSAFE", stage=stage,
            ) from exc
        try:
            absolute.chmod(0o700)
        except OSError:
            pass
    if not absolute.is_dir():
        raise SkillInstallError(
            f"技能层根目录不可用: {absolute}", code="TARGET_MISSING", stage=stage,
        )
    return absolute


def _staged_sibling(root: Path, name: str, *, stage: str) -> Path:
    """层根下的暂存/备份兄弟目录（名由已校验分量派生，仅拒绝链接与越界）。"""
    try:
        absolute = reject_symlink_components(root / name)
    except AtomicWriteError as exc:
        raise SkillInstallError(
            f"暂存路径经过符号链接: {exc}", code="TARGET_UNSAFE", stage=stage,
        ) from exc
    if absolute.parent != root or absolute == root:
        raise SkillInstallError(
            f"暂存路径越出技能层根目录 {root}: {absolute}", code="TARGET_ESCAPE", stage=stage,
        )
    return absolute


def _read_bounded_file(path: Path, limit: int, *, stage: str) -> bytes:
    """有界读取普通文件：拒绝符号链接、目录、超上限。"""
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise SkillInstallError(f"文件不存在: {path}", code="FILE_MISSING", stage=stage) from exc
    except OSError as exc:
        raise SkillInstallError(f"无法读取 {path}: {exc}", code="FILE_UNREADABLE", stage=stage) from exc
    if stat.S_ISLNK(info.st_mode):
        raise SkillInstallError(f"拒绝通过符号链接读取: {path}", code="TARGET_UNSAFE", stage=stage)
    if not stat.S_ISREG(info.st_mode):
        raise SkillInstallError(f"不是普通文件: {path}", code="TARGET_UNSAFE", stage=stage)
    if info.st_size > limit:
        raise SkillInstallError(
            f"文件大小 {info.st_size} 超过上限 {limit}: {path}", code="ASSET_LIMIT", stage=stage,
        )
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SkillInstallError(f"无法读取 {path}: {exc}", code="FILE_UNREADABLE", stage=stage) from exc
    if len(data) != info.st_size:
        raise SkillInstallError(
            f"文件在读取期间发生变化: {path}", code="FILE_CHANGED", stage=stage,
        )
    return data


def _iter_pack_files(root: Path, *, stage: str) -> Iterator[tuple[str, int]]:
    """遍历包目录内的普通文件（相对 posix 路径 + 字节数），拒绝链接与超限。"""
    entries = 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in list(dirnames):
            candidate = Path(dirpath) / name
            if candidate.is_symlink():
                raise SkillInstallError(
                    f"技能包目录含符号链接目录: {candidate.relative_to(root)}",
                    code="TARGET_UNSAFE", stage=stage,
                )
        for name in filenames:
            candidate = Path(dirpath) / name
            relative = candidate.relative_to(root).as_posix()
            if candidate.is_symlink():
                raise SkillInstallError(
                    f"技能包目录含符号链接文件: {relative}", code="TARGET_UNSAFE", stage=stage,
                )
            info = candidate.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise SkillInstallError(
                    f"技能包含非普通文件: {relative}", code="TARGET_UNSAFE", stage=stage,
                )
            if info.st_size > MAX_ASSET_BYTES:
                raise SkillInstallError(
                    f"技能包单文件 {relative} 超过 {MAX_ASSET_BYTES} 字节上限",
                    code="ASSET_LIMIT", stage=stage,
                )
            entries += 1
            total += info.st_size
            if entries > MAX_PACK_ENTRIES:
                raise SkillInstallError(
                    f"技能包条目数超过上限 ({MAX_PACK_ENTRIES})", code="ASSET_LIMIT", stage=stage,
                )
            if total > MAX_TOTAL_UNPACKED_BYTES:
                raise SkillInstallError(
                    f"技能包解包总大小超过上限 ({MAX_TOTAL_UNPACKED_BYTES} 字节)",
                    code="ASSET_LIMIT", stage=stage,
                )
            yield relative, info.st_size


def _copy_pack_tree(source: Path, destination: Path, *, stage: str) -> int:
    """把已校验的包目录复制到同盘暂存目录；只复制普通文件，落盘后计数复核。"""
    destination.mkdir(parents=True, exist_ok=False)
    copied = 0
    for relative, _size in _iter_pack_files(source, stage=stage):
        parts = tuple(PurePosixPath(relative).parts)
        for part in parts:
            reason = _path_component_violation(part)
            if reason is not None:
                raise SkillInstallError(
                    f"技能包路径分量非法 {part!r}（{reason}）", code="NAME_REJECTED", stage=stage,
                )
        target = destination.joinpath(*parts)
        data = _read_bounded_file(source.joinpath(*parts), MAX_ASSET_BYTES, stage=stage)
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, data, mode=0o600)
        if hashlib.sha256(target.read_bytes()).hexdigest() != hashlib.sha256(data).hexdigest():
            raise SkillInstallError(
                f"暂存文件回读校验失败: {relative}", code="STAGE_VERIFY_FAILED", stage=stage,
            )
        copied += 1
    _fsync_dir(destination)
    return copied


def _fsync_dir(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:  # pragma: no cover - 只读挂载等平台上无法 sync 目录项
        pass
    finally:
        os.close(descriptor)


def _remove_link_or_tree(path: Path, *, stage: str) -> None:
    """删除暂存/备份目录；符号链接只删链接本身，绝不遍历其目标。"""
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    shutil.rmtree(path)
    if path.exists() or path.is_symlink():
        raise SkillInstallError(
            f"残留未能清除: {path}", code="RESIDUE_DETECTED", stage=stage,
        )


@contextlib.contextmanager
def _skill_install_lock(destination: Path, skill_id: str) -> Iterator[None]:
    """逐技能安装锁：并发 import/pull 不得互相踩踏 incoming/backup 目录。"""
    from core.secure_atomic import LockBackendMissing, LockUnsupported, file_lock

    lock_root = destination / ".locks"
    lock_path = lock_root / f"{skill_id}.lock"
    try:
        with file_lock(lock_path, shared=False, mode="wait", timeout=INSTALL_LOCK_TIMEOUT_SECONDS):
            yield
    except LockBackendMissing as exc:
        raise SkillInstallError(
            "当前平台缺少 fcntl/msvcrt，无法安全串行化技能安装",
            code="LOCK_UNAVAILABLE", stage="publish",
        ) from exc
    except LockUnsupported as exc:
        raise SkillInstallError(
            f"无法获取技能安装锁（目标目录不可写或不安全）: {exc}",
            code="TARGET_UNSAFE", stage="publish",
        ) from exc
    except TimeoutError as exc:
        raise SkillInstallError(
            f"等待技能安装锁超时 ({INSTALL_LOCK_TIMEOUT_SECONDS:.0f}s): {lock_path}",
            code="LOCK_TIMEOUT", stage="publish",
        ) from exc
    except (OSError, AtomicWriteError) as exc:
        raise SkillInstallError(
            f"无法获取技能安装锁（目标目录不可写或不安全）: {exc}",
            code="TARGET_UNSAFE", stage="publish",
        ) from exc


def _file_hashes_contract(manifest: Mapping[str, Any], *, stage: str) -> dict[str, str]:
    """取出（并按 schema 约束复核）manifest 的强制文件摘要清单。"""
    raw = manifest.get("file_hashes")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping) or not raw:
        raise SkillSignatureError("file_hashes 必须是非空的相对路径→SHA-256 映射")
    spec = _schema_property_spec("file_hashes")
    digest_spec = spec.get("additionalProperties")
    digest_pattern = digest_spec.get("pattern") if isinstance(digest_spec, Mapping) else None
    max_properties = spec.get("maxProperties")
    if isinstance(max_properties, int) and len(raw) > max_properties:
        raise SkillSignatureError(f"file_hashes 条目数超过 schema maxProperties {max_properties}")
    compiled = _compile_pattern(str(digest_pattern), "#/properties/file_hashes/additionalProperties")
    result: dict[str, str] = {}
    for key, value in raw.items():
        parts = validate_pack_relative_path(key, stage=stage)
        relative = "/".join(parts)
        if not isinstance(value, str) or compiled.fullmatch(value) is None:
            raise SkillSignatureError(f"file_hashes[{relative!r}] 不是 64 位小写 SHA-256: {value!r}")
        if relative in result and result[relative] != value:
            raise SkillSignatureError(f"file_hashes 规范化后键冲突: {relative}")
        result[relative] = value
    return result


def _verified_pack_files(manifest: Mapping[str, Any], pack_dir: Path, *,
                         required: bool, stage: str) -> dict[str, bytes]:
    """校验签名 overlay 的全部资产摘要，并返回已校验字节（先校验后使用）。

    双向覆盖：清单里的每个路径都必须是限长普通文件且摘要逐字匹配；包目录里
    除 ``manifest.json`` / ``manifest.sig`` 之外的**每个**普通文件都必须出现在
    清单中，杜绝「追加未签名文件」的旁路。
    """
    declared = _file_hashes_contract(manifest, stage=stage)
    if not declared:
        if required:
            raise SkillSignatureError("签名技能包 manifest 缺少 file_hashes 文件摘要清单")
        return {}
    verified: dict[str, bytes] = {}
    for relative, expected in declared.items():
        parts = tuple(PurePosixPath(relative).parts)
        path = _safe_child(pack_dir, parts, stage=stage)
        data = _read_bounded_file(path, MAX_ASSET_BYTES, stage=stage)
        digest = hashlib.sha256(data).hexdigest()
        if digest != expected:
            raise SkillSignatureError(f"技能包文件摘要校验失败: {relative}")
        verified[relative] = data
    for relative, _size in _iter_pack_files(pack_dir, stage=stage):
        if relative in ("manifest.json", "manifest.sig"):
            continue
        if relative not in declared:
            raise SkillSignatureError(
                f"技能包含未登记摘要的文件，拒绝信任: {relative}",
            )
    return verified


def _validate_manifest_semantics(manifest: Mapping[str, Any]) -> None:
    """schema 之上的单调收紧：落盘名、摘要键、版本别名一致性（D6/S1）。"""
    validate_skill_name(manifest.get("skill_id"), stage="manifest")
    version = manifest.get("version", manifest.get("skill_version"))
    validate_version_component(version, stage="manifest")
    if "version" in manifest and "skill_version" in manifest and str(
            manifest["version"]) != str(manifest["skill_version"]):
        raise SkillSchemaError("manifest 的 version 与 skill_version 不一致")
    _file_hashes_contract(manifest, stage="manifest")


def validate_manifest(manifest: Mapping[str, Any]) -> None:
    """按 ``skill-pack.schema.json`` 严格校验 Manifest（schema 为唯一权威）。"""
    if not isinstance(manifest, Mapping):
        raise SkillPackError("Skill pack manifest 必须是 JSON 对象")
    # DOC-126 names the field skill_version while DOC-125 used version.  Keep
    # both spellings readable, but normalize only for schema validation so the
    # signed bytes and plan hash remain exactly the publisher's bytes.
    candidate = dict(manifest)
    if "version" not in candidate and "skill_version" in candidate:
        candidate["version"] = candidate["skill_version"]
    _validate_document(candidate)
    _validate_manifest_semantics(candidate)
    _validate_runtime_tool_ids(candidate)


def split_stage_content(markdown_text: str, max_l1_tokens: int = MAX_L1_TOKEN_DEFAULT) -> tuple[str, str]:
    """物理隔离提取 L1 行动清单 与 L2 攻防手册。

    返回: (l1_checklist, l2_playbook)
    """
    l1_text = ""
    l2_text = ""

    l1_match = re.search(
        rf"{re.escape(_L1_START_TAG)}(.*?){re.escape(_L1_END_TAG)}",
        markdown_text,
        re.DOTALL,
    )
    if l1_match:
        l1_text = l1_match.group(1).strip()
    else:
        # 未显式标记则取前 300 字符作为 L1
        l1_text = markdown_text.strip()[:600]

    l2_match = re.search(
        rf"{re.escape(_L2_START_TAG)}(.*?){re.escape(_L2_END_TAG)}",
        markdown_text,
        re.DOTALL,
    )
    if l2_match:
        l2_text = l2_match.group(1).strip()
    else:
        # 去掉 L1 后的剩余部分作为 L2
        remainder = re.sub(
            rf"{re.escape(_L1_START_TAG)}.*?{re.escape(_L1_END_TAG)}",
            "",
            markdown_text,
            flags=re.DOTALL,
        ).strip()
        l2_text = remainder

    # 实施 L1 Token 预算硬隔离 (Hard Cap)
    estimated_l1_tokens = estimate_tokens(l1_text)
    if estimated_l1_tokens > max_l1_tokens:
        # 截断并附上超预算警告
        ratio = max_l1_tokens / float(estimated_l1_tokens)
        char_cutoff = int(len(l1_text) * ratio)
        l1_text = l1_text[:char_cutoff].rstrip() + f"\n... [L1 checklist budget exceeded ({max_l1_tokens}T), truncated]"

    return l1_text, l2_text


def _version_tuple(value: object) -> tuple[int, int, int]:
    text = str(value or "")
    match = _SEMVER_RE.fullmatch(text)
    if not match:
        raise SkillPackError(f"技能包版本不是 SemVer: {value!r}")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def _decode_signature(value: bytes) -> bytes:
    """Decode raw, hex, or base64 detached signatures."""
    # Do not strip raw binary signatures: a valid Ed25519 signature may end in
    # a byte that happens to be ASCII whitespace.
    if len(value) == 64:
        return value
    raw = value.strip()
    try:
        decoded = bytes.fromhex(raw.decode("ascii"))
        if len(decoded) == 64:
            return decoded
    except (UnicodeDecodeError, ValueError):
        pass
    try:
        decoded = base64.b64decode(raw, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise SkillSignatureError("manifest.sig 不是有效的 Ed25519 签名") from exc
    if len(decoded) != 64:
        raise SkillSignatureError("manifest.sig 长度无效")
    return decoded


def _decode_public_key(value: str | bytes | None) -> bytes:
    if value is None:
        # The distribution key is a trust root.  Environment overrides would
        # let an untrusted process replace the key used for official packs.
        value = OFFICIAL_SKILL_PUBKEY
    raw = value if isinstance(value, bytes) else str(value).strip().encode("ascii")
    if len(raw) == 32:
        return raw
    try:
        decoded = bytes.fromhex(raw.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        try:
            decoded = base64.b64decode(raw, validate=True)
        except (ValueError, base64.binascii.Error) as b64_exc:
            raise SkillSignatureError("官方技能公钥格式无效") from b64_exc
    if len(decoded) != 32:
        raise SkillSignatureError("官方技能公钥长度无效")
    return decoded


def verify_manifest_signature(manifest: Mapping[str, Any], signature_path: Path,
                              public_key: str | bytes | None = None) -> None:
    """Verify canonical manifest bytes with the embedded official Ed25519 key."""
    if not signature_path.is_file() or signature_path.is_symlink():
        raise SkillSignatureError(f"缺少 manifest.sig: {signature_path}")
    try:
        signature_bytes = _read_bounded_file(
            signature_path, MAX_SIGNATURE_BYTES, stage="signature",
        )
    except SkillInstallError as exc:
        raise SkillSignatureError(f"无法安全读取 manifest.sig: {exc}") from exc
    signature = _decode_signature(signature_bytes)
    payload = _canonical_json_bytes(manifest)
    key = _decode_public_key(public_key)
    if Ed25519PublicKey is not None:
        try:
            Ed25519PublicKey.from_public_bytes(key).verify(signature, payload)
            return
        except (InvalidSignature, ValueError) as exc:
            raise SkillSignatureError("技能包 manifest Ed25519 验签失败") from exc
    try:  # pragma: no cover - fallback for environments without cryptography.
        from nacl.signing import VerifyKey
        VerifyKey(key).verify(payload, signature)
    except Exception as exc:  # noqa: BLE001
        raise SkillSignatureError("技能包验签不可用或验签失败") from exc


def _validate_issued_at(value: object, *, now: dt.datetime | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SkillPackError("Overlay manifest 缺少 issued_at")
    text = value.strip()
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SkillPackError("issued_at 必须是 ISO-8601 UTC 时间戳") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != dt.timedelta(0):
        raise SkillPackError("issued_at 必须明确标记 UTC（Z 或 +00:00）")
    current = now or dt.datetime.now(dt.timezone.utc)
    if parsed > current + dt.timedelta(minutes=5):
        raise SkillPackError("issued_at 不能晚于当前 UTC 时间")
    return parsed.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_json_write(path: Path, payload: Mapping[str, Any]) -> None:
    """状态文件原子写：直接复用 ``core.secure_atomic`` 的唯一实现。

    旧实现自行 ``mkstemp`` + ``os.replace``，既不拒绝父目录符号链接也不在发布
    前 fsync；收敛后与 D6 的符号链接/原子发布边界保持同一口径。
    """
    try:
        atomic_write_json(path, dict(payload), mode=0o600, indent=2)
    except AtomicWriteError as exc:
        raise SkillInstallError(
            f"技能状态文件原子写入被安全守卫阻断: {path}: {exc}",
            code="TARGET_UNSAFE", stage="state",
        ) from exc


class SkillPackLoader:
    """Load Project Overlay > Global Overlay > immutable Core Builtin packs."""

    def __init__(self, project_root: Path | str | None = None, *,
                 home: Path | str | None = None,
                 project_overlay: Path | str | None = None,
                 global_overlay: Path | str | None = None,
                 builtin_root: Path | str | None = None,
                 health_path: Path | str | None = None,
                 versions_path: Path | str | None = None,
                 public_key: str | bytes | None = None,
                 now: dt.datetime | None = None) -> None:
        self.project_root = Path(project_root).expanduser().resolve() if project_root else None
        self.home = Path(home).expanduser().resolve() if home else Path.home().resolve()
        self.project_overlay = Path(project_overlay).expanduser().resolve() if project_overlay else (
            self.project_root / ".bugx" / SKILLS_DIR_NAME if self.project_root else None
        )
        self.global_overlay = Path(global_overlay).expanduser().resolve() if global_overlay else (
            self.home / ".bugx" / SKILLS_DIR_NAME / "official"
        )
        self.builtin_root = Path(builtin_root).expanduser().resolve() if builtin_root else DEFAULT_SKILLS_DIR
        self.health_path = Path(health_path).expanduser().resolve() if health_path else self.home / ".bugx" / SKILLS_DIR_NAME / ".health.json"
        self.versions_path = Path(versions_path).expanduser().resolve() if versions_path else self.home / ".bugx" / SKILLS_DIR_NAME / ".versions.json"
        self.quarantine_root = self.home / ".bugx" / SKILLS_DIR_NAME / "quarantine"
        self.public_key = public_key
        self.now = now

    @staticmethod
    def capability_vector() -> dict[str, Any]:
        """Collect the bounded, non-secret capability vector sent to cloud."""
        memory_mb = 0
        try:
            pages = int(os.sysconf("SC_PHYS_PAGES"))
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            memory_mb = max(0, (pages * page_size) // (1024 * 1024))
        except (AttributeError, OSError, ValueError):
            pass
        return {
            "os": platform.system().lower(),
            "arch": platform.machine().lower(),
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "memory_mb": memory_mb,
            "has_docker": shutil.which("docker") is not None,
        }

    def request_context(self, entitlements: Iterable[str] | str | None = None,
                        profile: str | None = None) -> dict[str, Any]:
        if isinstance(entitlements, str):
            values = [x.strip() for x in entitlements.split(",") if x.strip()]
        else:
            values = sorted({str(x).strip() for x in (entitlements or ()) if str(x).strip()})
        headers = client_headers()
        headers["X-BugX-Entitlements"] = ",".join(values)
        return {
            "headers": headers,
            "capabilities": self.capability_vector(),
            "profile": profile or "auto",
        }

    def request_headers(self, entitlements: Iterable[str] | str | None = None) -> dict[str, str]:
        return dict(self.request_context(entitlements)["headers"])

    build_request_headers = request_headers

    def _layer_roots(self) -> list[tuple[str, Path]]:
        roots: list[tuple[str, Path]] = []
        if self.project_overlay is not None:
            roots.append(("project", self.project_overlay))
        roots.extend((("global", self.global_overlay), ("builtin", self.builtin_root)))
        return roots

    def _candidate_dirs(self, skill_id: str) -> list[tuple[str, Path]]:
        candidates: list[tuple[str, Path]] = []
        for layer, root in self._layer_roots():
            base = root / skill_id
            if layer in _OVERLAY_LAYERS and (self.quarantine_root / skill_id).is_dir():
                continue
            if (base / "manifest.json").is_file():
                candidates.append((layer, base))
            # A pack may carry separate full/lite manifests under one skill id.
            if base.is_dir() and not base.is_symlink():
                for profile_dir in sorted(base.iterdir()):
                    if profile_dir.is_dir() and not profile_dir.is_symlink() \
                            and (profile_dir / "manifest.json").is_file():
                        candidates.append((layer, profile_dir))
        return candidates

    @staticmethod
    def _read_manifest(pack_dir: Path, *, check_dir_identity: bool = True) -> dict[str, Any]:
        manifest_path = pack_dir / "manifest.json"
        if not manifest_path.is_file() or manifest_path.is_symlink():
            raise FileNotFoundError(f"Skill pack manifest not found at {manifest_path}")
        try:
            raw = _read_bounded_file(manifest_path, MAX_MANIFEST_BYTES, stage="manifest")
        except SkillInstallError as exc:
            raise SkillPackError(f"无法安全读取技能包 manifest: {exc}") from exc
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise SkillPackError(f"无法读取技能包 manifest: {manifest_path}") from exc
        validate_manifest(manifest)
        if check_dir_identity:
            skill_id = str(manifest["skill_id"])
            if skill_id not in {pack_dir.name, pack_dir.parent.name}:
                raise SkillPackError(
                    f"manifest.skill_id {skill_id!r} 与包目录名 {pack_dir.name!r} 不一致，拒绝加载"
                )
        return manifest

    def _read_state(self, path: Path) -> dict[str, Any]:
        if not path.exists() and not path.is_symlink():
            return {}
        try:
            raw = _read_bounded_file(path, MAX_STATE_BYTES, stage="state")
        except SkillInstallError as exc:
            # 符号链接或超大状态文件是攻击特征，不静默当作「无状态」。
            raise SkillPackError(f"技能状态文件不安全，拒绝读取: {exc}") from exc
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            return {}
        return value if isinstance(value, dict) else {}

    def _write_version(self, manifest: Mapping[str, Any]) -> None:
        state = self._read_state(self.versions_path)
        versions = state.setdefault("skills", {})
        versions[validate_skill_name(manifest["skill_id"], stage="state")] = {
            "version": validate_version_component(manifest["version"], stage="state"),
            "issued_at": manifest.get("issued_at"),
            "plan_hash": compute_plan_hash(manifest),
        }
        _atomic_json_write(self.versions_path, state)

    def _check_version(self, manifest: Mapping[str, Any], layer: str) -> str | None:
        version = _version_tuple(manifest.get("version"))
        issued = _validate_issued_at(manifest.get("issued_at"), now=self.now) if layer in _OVERLAY_LAYERS else None
        if layer not in _OVERLAY_LAYERS:
            return issued
        previous = self._read_state(self.versions_path).get("skills", {}).get(str(manifest["skill_id"]), {})
        if isinstance(previous, Mapping) and previous.get("version"):
            old_version = _version_tuple(previous["version"])
            if version < old_version:
                raise SkillDowngradeError(
                    f"拒绝技能包降级: {manifest['skill_id']} {manifest['version']} < {previous['version']}"
                )
            if version == old_version and previous.get("issued_at"):
                same_pack = previous.get("plan_hash") == compute_plan_hash(manifest)
                if issued == str(previous["issued_at"]) and same_pack:
                    return issued
                if issued <= str(previous["issued_at"]):
                    raise SkillDowngradeError("拒绝技能包重放：issued_at 未前进")
        return issued

    @staticmethod
    def _requirements(manifest: Mapping[str, Any]) -> Mapping[str, Any]:
        value = manifest.get("required_capabilities", {})
        if not isinstance(value, Mapping):
            return {}
        profile = str(manifest.get("profile") or "")
        selected = value.get(profile)
        return selected if isinstance(selected, Mapping) else value

    @classmethod
    def check_capabilities(cls, manifest: Mapping[str, Any], capabilities: Mapping[str, Any] | None = None) -> None:
        current = dict(capabilities or cls.capability_vector())
        requirements = cls._requirements(manifest)
        for key in ("os", "arch"):
            needed = requirements.get(key)
            if needed and current.get(key) not in ({str(x).lower() for x in needed} if isinstance(needed, (list, tuple, set)) else {str(needed).lower()}):
                raise SkillCapabilityError(f"技能包需要 {key}={needed}，当前为 {current.get(key)}")
        if requirements.get("has_docker") is True and not bool(current.get("has_docker")):
            raise SkillCapabilityError("技能包需要 Docker，但当前环境不可用")
        if requirements.get("memory_mb") is not None:
            try:
                current_mb = int(current.get("memory_mb") or 0)
                needed_mb = int(requirements["memory_mb"])
                if 0 < current_mb < needed_mb:
                    raise SkillCapabilityError(f"技能包需要至少 {needed_mb}MB 内存，当前仅 {current_mb}MB")
            except (TypeError, ValueError) as exc:
                raise SkillCapabilityError("技能包 memory_mb 能力声明无效") from exc
        required_python = requirements.get("python")
        if required_python:
            actual = _version_tuple(f"{current.get('python', '0.0')}.0")
            match = re.search(r"(\d+)(?:\.(\d+))?", str(required_python))
            if match and actual[:2] < (int(match.group(1)), int(match.group(2) or 0)):
                raise SkillCapabilityError(f"技能包需要 Python {required_python}，当前为 {current.get('python')}")

    def _load_candidate(self, layer: str, pack_dir: Path, *, capabilities: Mapping[str, Any] | None,
                        entitlements: set[str], profile: str | None,
                        unsigned_allowed: bool = False,
                        skip_version: bool = False,
                        record_version: bool = True,
                        check_dir_identity: bool = True) -> dict[str, Any]:
        manifest = self._read_manifest(pack_dir, check_dir_identity=check_dir_identity)
        signed_overlay = layer in _OVERLAY_LAYERS and not unsigned_allowed
        if signed_overlay:
            verify_manifest_signature(manifest, pack_dir / "manifest.sig", self.public_key)
        # D12：签名 overlay 的每个资产都必须「先校验摘要、再使用字节」。
        verified_files = _verified_pack_files(
            manifest, pack_dir, required=signed_overlay, stage="assets",
        )
        if not skip_version:
            self._check_version(manifest, layer)
        candidate_profile = str(manifest.get("profile") or "")
        if profile and profile != "auto" and candidate_profile and candidate_profile != profile \
                and not (profile == "full" and candidate_profile == "lite"):
            raise SkillCapabilityError(f"技能包 profile={candidate_profile or 'default'} 不满足请求 profile={profile}")
        required_entitlements = {str(x) for x in (manifest.get("entitlements") or [])}
        if not required_entitlements.issubset(entitlements):
            missing = ", ".join(sorted(required_entitlements - entitlements))
            raise SkillCapabilityError(f"技能包缺少订阅权益: {missing}")
        self.check_capabilities(manifest, capabilities)
        budgets = manifest["budgets"]
        max_l1_tokens = int(budgets["max_l1_checklist_tokens"])
        stages_dir = pack_dir / "stages"
        stages: dict[str, dict[str, Any]] = {}
        if stages_dir.is_dir():
            for stage_file in sorted(stages_dir.glob("*.md")):
                relative = f"stages/{stage_file.name}"
                content = self._pack_asset_bytes(pack_dir, relative, verified_files, stage_file)
                l1, l2 = split_stage_content(content, max_l1_tokens=max_l1_tokens)
                stages[stage_file.stem] = {
                    "file_path": str(stage_file), "l1_checklist": l1,
                    "l2_playbook": l2, "full_text": content,
                }
        modules: dict[str, dict[str, Any]] = {}
        modules_dir = pack_dir / "modules"
        if modules_dir.is_dir():
            for module_file in sorted(modules_dir.glob("*.md")):
                relative = f"modules/{module_file.name}"
                content = self._pack_asset_bytes(pack_dir, relative, verified_files, module_file)
                modules[module_file.stem] = {"file_path": str(module_file), "content": content}
        pack = {
            "manifest": manifest,
            "plan_hash": compute_plan_hash(manifest),
            "stages": stages,
            "modules": modules,
            "pack_dir": str(pack_dir),
            "source_layer": layer,
            "profile": candidate_profile or "default",
            "capabilities": dict(capabilities or self.capability_vector()),
        }
        if signed_overlay and record_version:
            self._write_version(manifest)
        return pack

    @staticmethod
    def _pack_asset_bytes(pack_dir: Path, relative: str,
                         verified: Mapping[str, bytes], fallback: Path) -> str:
        """优先使用已通过摘要校验的字节；未校验路径同样受单资产上限约束。"""
        data = verified.get(relative)
        if data is None:
            data = _read_bounded_file(fallback, MAX_ASSET_BYTES, stage="assets")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SkillPackError(f"技能包资产不是合法 UTF-8: {relative}") from exc

    @staticmethod
    def _session_file(session_path: Path | str | None) -> Path | None:
        if session_path is None:
            return None
        path = Path(session_path).expanduser()
        return path / "session.json" if path.is_dir() or path.suffix == "" else path

    @staticmethod
    def _snapshot_root(session_file: Path, *, manage: bool = False) -> Path:
        return _confined_layer_root(
            session_file.parent / ".skill-packs", stage="pin", manage=manage,
        )

    def _pin(self, session_path: Path | str | None, pack: Mapping[str, Any]) -> None:
        path = self._session_file(session_path)
        if path is None:
            return
        # D6：名称/版本先校验后用于任何路径构造与删除；快照目录固定层内两级分量。
        skill_id = validate_skill_name(pack["manifest"]["skill_id"], stage="pin")
        version = validate_version_component(pack["manifest"]["version"], stage="pin")
        state = self._read_state(path)
        pinned = state.setdefault("pinned_skills", {})
        existing = pinned.get(skill_id)
        if existing:
            return
        root = self._snapshot_root(path, manage=True)
        snapshot_path = _safe_child(root, (skill_id, version), stage="pin")
        _remove_link_or_tree(snapshot_path, stage="pin")
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            _copy_pack_tree(Path(pack["pack_dir"]), snapshot_path, stage="pin")
        except (OSError, SkillPackError, AtomicWriteError):
            # 快照失败不阻断本次加载，但必须留下「无快照」的可观察状态。
            _remove_link_or_tree(snapshot_path, stage="pin")
            snapshot_path = None  # type: ignore[assignment]
        pinned[skill_id] = {
            "version": version,
            "plan_hash": pack["plan_hash"],
            "source_layer": pack.get("source_layer"),
            "snapshot_path": str(snapshot_path) if snapshot_path else None,
        }
        _atomic_json_write(path, state)

    def _resolve_snapshot(self, session_file: Path, raw: object) -> Path | None:
        """把 session 状态里的快照路径收敛回 ``.skill-packs/<id>/<version>``。"""
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            root = self._snapshot_root(session_file)
            candidate = Path(os.path.abspath(os.path.expanduser(raw)))
            relative = candidate.relative_to(root)
        except (ValueError, SkillPackError):
            return None
        if len(relative.parts) != 2:
            return None
        try:
            skill_id = validate_skill_name(relative.parts[0], stage="pin")
            version = validate_version_component(relative.parts[1], stage="pin")
            return _safe_child(root, (skill_id, version), stage="pin")
        except SkillInstallError:
            return None

    def load(self, skill_id: str, *, session_path: Path | str | None = None,
             profile: str | None = None, entitlements: Iterable[str] | str | None = None,
             capabilities: Mapping[str, Any] | None = None,
             allow_degraded: bool = True) -> dict[str, Any]:
        # D6：在任何源查找与目标变更前完成技能名校验。
        skill_id = validate_skill_name(skill_id, stage="load")
        requested_entitlements = set(
            x.strip() for x in (entitlements.split(",") if isinstance(entitlements, str) else (entitlements or ())) if str(x).strip()
        )
        session_file = self._session_file(session_path)
        pinned = self._read_state(session_file).get("pinned_skills", {}).get(skill_id, {}) if session_file else {}
        errors: list[Exception] = []
        if pinned.get("snapshot_path") and session_file is not None:
            snapshot = self._resolve_snapshot(session_file, pinned.get("snapshot_path"))
            if snapshot is not None and snapshot.is_dir() and not snapshot.is_symlink():
                try:
                    layer = str(pinned.get("source_layer") or "builtin")
                    pack = self._load_candidate(
                        layer, snapshot, capabilities=capabilities, entitlements=requested_entitlements,
                        profile=profile, unsigned_allowed=layer == "builtin", skip_version=True,
                    )
                    if pack["plan_hash"] == pinned.get("plan_hash"):
                        pack["pinned_snapshot"] = True
                        return pack
                except (OSError, SkillPackError, ValueError, UnicodeError) as exc:
                    errors.append(exc)
        for layer, pack_dir in self._candidate_dirs(skill_id):
            try:
                manifest = self._read_manifest(pack_dir)
                if pinned:
                    if str(manifest.get("version")) != str(pinned.get("version")):
                        continue
                pack = self._load_candidate(
                    layer, pack_dir, capabilities=capabilities, entitlements=requested_entitlements,
                    profile=profile, unsigned_allowed=False,
                )
                if pinned and pinned.get("plan_hash") != pack["plan_hash"]:
                    continue
                self._pin(session_path, pack)
                return pack
            except (OSError, SkillPackError, ValueError, UnicodeError) as exc:
                errors.append(exc)
        if pinned:
            # A quarantined pinned overlay must not brick a Session; use the
            # immutable builtin as the last safe boundary and expose the fact.
            for layer, pack_dir in self._candidate_dirs(skill_id):
                if layer != "builtin":
                    continue
                try:
                    pack = self._load_candidate(layer, pack_dir, capabilities=capabilities,
                                                entitlements=requested_entitlements, profile=None,
                                                unsigned_allowed=True)
                    pack["pinned_fallback"] = True
                    return pack
                except (OSError, SkillPackError, ValueError, UnicodeError) as exc:
                    errors.append(exc)
        if errors and not allow_degraded:
            raise errors[-1]
        if errors:
            # If no builtin survived, preserve the most actionable validation
            # failure rather than hiding the security boundary.
            raise errors[-1]
        raise FileNotFoundError(f"Skill pack not found in overlays or builtin: {skill_id}")

    def load_skill_pack(self, skill_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.load(skill_id, **kwargs)

    def list_skill_ids(self) -> list[str]:
        ids: set[str] = set()
        for _layer, root in self._layer_roots():
            if root.is_dir():
                ids.update(p.name for p in root.iterdir() if p.is_dir() and _SKILL_ID_RE.fullmatch(p.name))
        return sorted(ids)

    def _health(self) -> dict[str, Any]:
        value = self._read_state(self.health_path)
        value.setdefault("skills", {})
        return value

    def record_success(self, skill_id: str) -> dict[str, Any]:
        skill_id = validate_skill_name(skill_id, stage="health")
        health = self._health()
        item = health["skills"].setdefault(skill_id, {})
        item.update({"consecutive_failures": 0, "last_status": "ok"})
        _atomic_json_write(self.health_path, health)
        return item

    def record_crash(self, skill_id: str, pack_dir: Path | str | None = None,
                     error: object | None = None) -> dict[str, Any]:
        skill_id = validate_skill_name(skill_id, stage="health")
        health = self._health()
        item = health["skills"].setdefault(skill_id, {})
        item["consecutive_failures"] = int(item.get("consecutive_failures", 0) or 0) + 1
        item["crash_count"] = int(item.get("crash_count", 0) or 0) + 1
        item["last_status"] = "crash"
        item["last_error"] = str(error or "")[:500]
        if item["consecutive_failures"] >= 2:
            source = Path(os.path.abspath(os.path.expanduser(str(pack_dir)))) if pack_dir else None
            if source is None:
                for layer, candidate in self._candidate_dirs(skill_id):
                    if layer in _OVERLAY_LAYERS:
                        source = candidate
                        break
            if source and source.is_dir() and not source.is_symlink():
                try:
                    source_is_overlay = False
                    try:
                        source.relative_to(self.global_overlay)
                        source_is_overlay = True
                    except ValueError:
                        if self.project_overlay is not None:
                            try:
                                source.relative_to(self.project_overlay)
                                source_is_overlay = True
                            except ValueError:
                                pass
                    if source_is_overlay:
                        quarantine = _confined_layer_root(self.quarantine_root, stage="quarantine", manage=True)
                        target = _safe_child(quarantine, (skill_id,), stage="quarantine")
                        if target.exists() or target.is_symlink():
                            target = _safe_child(
                                quarantine, (f"{skill_id}-{int(dt.datetime.now().timestamp())}",),
                                stage="quarantine",
                            )
                        shutil.move(str(source), str(target))
                        item["quarantined"] = str(target)
                        item["circuit_breaker"] = "open"
                except (OSError, ValueError, AtomicWriteError) as exc:
                    # 熔断动作失败必须可见：记录状态但保留熔断判定。
                    item["quarantine_error"] = str(exc)[:200]
                    item["circuit_breaker"] = "open"
        _atomic_json_write(self.health_path, health)
        return item

    def execute(self, skill_id: str, callback: Any, *args: Any, **kwargs: Any) -> Any:
        """Run one skill callback and feed its uncaught failure to the breaker."""
        pack = self.load(skill_id, **kwargs.pop("load_options", {}))
        try:
            result = callback(pack, *args, **kwargs)
        except Exception as exc:
            self.record_crash(skill_id, pack.get("pack_dir"), exc)
            raise
        self.record_success(skill_id)
        return result

    def import_bundle(self, bundle: Path | str, *, target_root: Path | str | None = None) -> dict[str, Any]:
        """Verify an offline signed skill archive, then publish it atomically (D12).

        阶段顺序固定为 ``source → archive → layout → manifest → signature →
        assets → version → publish``：所有校验（成员安全、资源上限、膨胀比、
        schema、Ed25519 签名、逐文件摘要、版本单调）都发生在触碰安装目录之前；
        发布只做两次 ``rename``。任何阶段的失败都必须让安装目录回到安装前状态。
        """
        bundle_path = self._validated_bundle(bundle)
        destination = self._resolve_destination(target_root)
        with tempfile.TemporaryDirectory(prefix="bugx-skill-import-") as temp_dir:
            staging = Path(temp_dir)
            self._extract_bounded_bundle(bundle_path, staging)
            pack_dir = self._single_pack_root(staging)
            self._load_candidate(
                "global", pack_dir, capabilities=None, entitlements=set(), profile=None,
                record_version=False, check_dir_identity=False,
            )
            manifest = self._read_manifest(pack_dir, check_dir_identity=False)
            skill_id = validate_skill_name(manifest["skill_id"], stage="manifest")
            version = validate_version_component(manifest["version"], stage="manifest")
            self._assert_no_downgrade(destination, skill_id, version)
            self._publish_pack(destination, pack_dir, skill_id=skill_id,
                               plan_hash=compute_plan_hash(manifest))
            return self.load(skill_id)

    @staticmethod
    def _validated_bundle(bundle: Path | str) -> Path:
        """安装源必须是工作区内可控的普通文件（拒绝链接、目录与超限归档）。"""
        path = Path(os.path.abspath(os.path.expanduser(str(bundle))))
        try:
            reject_symlink_components(path)
        except AtomicWriteError as exc:
            raise SkillInstallError(
                f"技能包归档路径经过符号链接: {exc}", code="TARGET_UNSAFE", stage="source",
            ) from exc
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            raise SkillInstallError(
                f"技能包归档不存在: {path}", code="FILE_MISSING", stage="source",
            ) from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise SkillInstallError(
                f"技能包归档不是普通文件: {path}", code="TARGET_UNSAFE", stage="source",
            )
        if info.st_size == 0:
            raise SkillInstallError("技能包归档为空", code="SOURCE_EMPTY", stage="source")
        if info.st_size > MAX_BUNDLE_BYTES:
            raise SkillInstallError(
                f"技能包归档 {info.st_size} 字节超过上限 {MAX_BUNDLE_BYTES}",
                code="ASSET_LIMIT", stage="source",
            )
        return path

    def _resolve_destination(self, target_root: Path | str | None) -> Path:
        """解析安装层根目录：显式指定者必须已存在且不是符号链接（D6）。"""
        if target_root is None:
            return _confined_layer_root(self.global_overlay, stage="target", manage=True)
        raw = Path(os.path.abspath(os.path.expanduser(str(target_root))))
        try:
            absolute = reject_symlink_components(raw)
        except AtomicWriteError as exc:
            raise SkillInstallError(
                f"目标技能目录经过符号链接: {exc}", code="TARGET_UNSAFE", stage="target",
            ) from exc
        if not absolute.is_dir():
            raise SkillInstallError(
                f"目标技能目录不存在或不是目录: {absolute}", code="TARGET_MISSING", stage="target",
            )
        return absolute

    def _extract_bounded_bundle(self, archive_path: Path, staging: Path) -> None:
        """先按归档头部做全部安全与资源判定，再逐文件手工落盘到私有暂存目录。

        不使用 ``extractall``：手工 ``O_CREAT|O_EXCL|O_NOFOLLOW`` 写入既不跟随
        符号链接，也不依赖 ``filter="data"`` 的版本可用性；头部谎报的规模在解包
        后按物理字节/条目数复核。
        """
        archive_bytes = archive_path.stat().st_size
        try:
            archive = tarfile.open(archive_path, "r:*")
        except (tarfile.TarError, OSError) as exc:
            raise SkillInstallError(
                f"技能包归档无法解析: {exc}", code="SOURCE_UNSUPPORTED", stage="archive",
            ) from exc
        declared_total = 0
        with archive:
            members = archive.getmembers()
            if not members:
                raise SkillInstallError("技能包归档为空", code="SOURCE_EMPTY", stage="archive")
            if len(members) > MAX_PACK_ENTRIES:
                raise SkillInstallError(
                    f"技能包归档条目数 {len(members)} 超过上限 {MAX_PACK_ENTRIES}",
                    code="ASSET_LIMIT", stage="archive",
                )
            for member in members:
                parts = self._validated_member_name(member.name)
                # 白名单：只接受普通文件与目录；符号/硬链接、字符/块设备、FIFO、
                # 扩展类型（'x'/issp）一律拒绝——比逐项枚举更 fail-closed。
                if not (member.isfile() or member.isdir()):
                    raise SkillInstallError(
                        f"技能包归档含非普通条目或链接: {member.name!r} "
                        f"(type={member.type!r})",
                        code="TARGET_UNSAFE", stage="archive",
                    )
                if member.isfile() and member.size > MAX_ASSET_BYTES:
                    raise SkillInstallError(
                        f"技能包单文件 {member.name!r} 声明 {member.size} 字节，"
                        f"超过上限 {MAX_ASSET_BYTES}", code="ASSET_LIMIT", stage="archive",
                    )
                declared_total += max(0, int(member.size or 0))
                if declared_total > MAX_TOTAL_UNPACKED_BYTES:
                    raise SkillInstallError(
                        f"技能包声明解压总量 {declared_total} 超过上限 "
                        f"{MAX_TOTAL_UNPACKED_BYTES}", code="ASSET_LIMIT", stage="archive",
                    )
            if declared_total > MAX_PACK_EXPANSION_RATIO * max(archive_bytes, 1):
                raise SkillInstallError(
                    f"疑似压缩包炸弹：解压声明 {declared_total} 字节 / 归档 "
                    f"{archive_bytes} 字节，膨胀比超过 {MAX_PACK_EXPANSION_RATIO}",
                    code="EXPANSION_BOMB", stage="archive",
                )
            for member in members:
                parts = self._validated_member_name(member.name)
                if member.isdir():
                    directory = staging.joinpath(*parts)
                    directory.mkdir(parents=True, exist_ok=True)
                    continue
                handle = archive.extractfile(member)
                if handle is None:
                    raise SkillInstallError(
                        f"无法读取归档成员: {member.name!r}", code="SOURCE_UNSUPPORTED", stage="archive",
                    )
                parent = staging.joinpath(*parts[:-1])
                parent.mkdir(parents=True, exist_ok=True)
                target = staging.joinpath(*parts)
                if target.is_symlink():
                    raise SkillInstallError(
                        f"暂存路径被符号链接占据: {member.name!r}",
                        code="TARGET_UNSAFE", stage="archive",
                    )
                descriptor = os.open(
                    target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                    | getattr(os, "O_NOFOLLOW", 0), 0o600,
                )
                try:
                    written = 0
                    while True:
                        chunk = handle.read(DOWNLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_ASSET_BYTES:
                            raise SkillInstallError(
                                f"归档成员实际大小超过上限: {member.name!r}",
                                code="ASSET_LIMIT", stage="archive",
                            )
                        view = memoryview(chunk)
                        while view:
                            written_bytes = os.write(descriptor, view)
                            if written_bytes <= 0:
                                raise SkillInstallError(
                                    f"写入暂存文件失败: {member.name!r}",
                                    code="STAGE_WRITE_FAILED", stage="archive",
                                )
                            view = view[written_bytes:]
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                if written != int(member.size or 0):
                    raise SkillInstallError(
                        f"归档成员大小与头部声明不符: {member.name!r} "
                        f"({written} != {member.size})", code="STAGE_VERIFY_FAILED", stage="archive",
                    )
        _fsync_dir(staging)
        # 物理复核：真正的条目数与字节数同样受约束（头部谎报的兜底闸门）。
        physical_files = list(_iter_pack_files(staging, stage="archive"))
        if len(physical_files) > MAX_PACK_ENTRIES:
            raise SkillInstallError(
                f"解包后条目数超过上限 {MAX_PACK_ENTRIES}", code="ASSET_LIMIT", stage="archive",
            )
        physical_bytes = sum(size for _name, size in physical_files)
        if physical_bytes > MAX_TOTAL_UNPACKED_BYTES:
            raise SkillInstallError(
                f"解包后总字节超过上限 {MAX_TOTAL_UNPACKED_BYTES}",
                code="ASSET_LIMIT", stage="archive",
            )
        if physical_bytes > MAX_PACK_EXPANSION_RATIO * max(archive_bytes, 1):
            raise SkillInstallError(
                "疑似压缩包炸弹：实际解压字节相对归档大小膨胀比过高",
                code="EXPANSION_BOMB", stage="archive",
            )

    @staticmethod
    def _validated_member_name(raw_name: object) -> tuple[str, ...]:
        """归档成员必须是包内相对路径；沿用 D6 的分量安全规则。"""
        name = str(raw_name or "")
        if not name:
            raise SkillInstallError("归档成员名为空", code="NAME_REJECTED", stage="archive")
        if name.startswith("/") or "\\" in name or ":" in name or "\x00" in name:
            raise SkillInstallError(
                f"归档成员路径不安全: {name!r}", code="NAME_REJECTED", stage="archive",
            )
        parts = tuple(name.split("/"))
        for part in parts:
            reason = _path_component_violation(part)
            if reason is not None:
                raise SkillInstallError(
                    f"归档成员路径分量 {part!r} 非法（{reason}）: {name!r}",
                    code="NAME_REJECTED", stage="archive",
                )
        return parts

    @staticmethod
    def _single_pack_root(staging: Path) -> Path:
        """离线包必须且只能有一个 manifest.json，其父目录即包根。"""
        manifests = [
            path for path in _iter_pack_files(staging, stage="layout")
            if path[0].endswith("/manifest.json") or path[0] == "manifest.json"
        ]
        if len(manifests) != 1:
            raise SkillInstallError(
                f"离线技能包必须包含且仅包含一个 manifest.json（实际 {len(manifests)} 个）",
                code="PACK_LAYOUT", stage="layout",
            )
        pack_dir = (staging / manifests[0][0]).parent
        try:
            return reject_symlink_components(pack_dir)
        except AtomicWriteError as exc:
            raise SkillInstallError(
                f"包根路径经过符号链接: {exc}", code="TARGET_UNSAFE", stage="layout",
            ) from exc

    def _assert_no_downgrade(self, destination: Path, skill_id: str, version: object) -> None:
        target = destination / skill_id
        if not (target / "manifest.json").is_file():
            return
        old = self._read_manifest(target, check_dir_identity=True)
        if _version_tuple(version) < _version_tuple(old["version"]):
            raise SkillDowngradeError(
                f"技能包版本低于已安装版本: {version} < {old['version']}"
            )

    def _publish_pack(self, destination: Path, source_dir: Path, *,
                      skill_id: str, plan_hash: str) -> Path:
        """同盘暂存 → 备份旧安装 → 原子 rename 发布 → 反向验证 → 失败即回滚。

        任何分支退出时都必须满足：``publish`` 不存在；若曾把旧安装移入
        ``backup``，要么已恢复回 ``target``，要么明确报告 ``previous_preserved``
        为假（D12 可观察失败契约）。
        """
        target = _staged_sibling(destination, skill_id, stage="publish")
        publish = _staged_sibling(destination, f".{skill_id}.incoming", stage="publish")
        backup = _staged_sibling(destination, f".{skill_id}.previous", stage="publish")
        with _skill_install_lock(destination, skill_id):
            _remove_link_or_tree(publish, stage="publish")
            _remove_link_or_tree(backup, stage="publish")
            moved_aside = False
            try:
                _copy_pack_tree(source_dir, publish, stage="publish")
                if target.exists() or target.is_symlink():
                    # os.replace 只替换链接本身，绝不跟随或改写链接目标。
                    os.replace(target, backup)
                    moved_aside = True
                os.replace(publish, target)
            except OSError as exc:
                restore_error = self._restore_previous(target, backup, moved_aside)
                self._discard_quietly(publish)
                if moved_aside and restore_error is not None:
                    raise SkillInstallError(
                        f"发布失败且旧安装未能恢复: {exc} / {restore_error}",
                        code="ROLLBACK_FAILED", stage="publish", previous_preserved=False,
                    ) from exc
                raise SkillInstallError(
                    f"发布失败，既有安装保持原样: {exc}",
                    code="PUBLISH_FAILED", stage="publish", previous_preserved=True,
                ) from exc
            _fsync_dir(destination)
            verification_error: BaseException | None = None
            try:
                published = self._read_manifest(target, check_dir_identity=True)
                if compute_plan_hash(published) != plan_hash:
                    verification_error = SkillInstallError(
                        "发布后的 manifest plan_hash 与已校验清单不一致",
                        code="PUBLISH_VERIFY_FAILED", stage="publish",
                    )
            except (OSError, SkillPackError) as exc:
                verification_error = exc
            if verification_error is not None:
                _remove_link_or_tree(target, stage="rollback")
                restore_error = self._restore_previous(target, backup, moved_aside)
                raise SkillInstallError(
                    f"发布后反向验证失败: {verification_error}"
                    + ("" if restore_error is None else f"；旧安装恢复同样失败: {restore_error}"),
                    code="ROLLBACK_FAILED" if restore_error is not None else "PUBLISH_VERIFY_FAILED",
                    stage="publish",
                    previous_preserved=restore_error is None,
                ) from verification_error
            _remove_link_or_tree(backup, stage="cleanup")
        return target

    @staticmethod
    def _discard_quietly(path: Path) -> None:
        try:
            _remove_link_or_tree(path, stage="cleanup")
        except (OSError, SkillInstallError):
            pass

    @staticmethod
    def _restore_previous(target: Path, backup: Path, moved_aside: bool) -> OSError | None:
        if not moved_aside:
            return None
        try:
            os.replace(backup, target)
            _fsync_dir(target.parent)
        except OSError as exc:
            return exc
        return None

    def download_skill_pack(
        self,
        skill_id: str,
        base_url: str | None = None,
        *,
        auth_token: str | None = None,
        profile: str | None = None,
        entitlements: Iterable[str] | str | None = None,
        target_root: Path | str | None = None,
        timeout: float = 15.0,
        deadline: float = DOWNLOAD_DEADLINE_SECONDS,
    ) -> dict[str, Any]:
        """从云端拉取签名技能包并原子安装（D12：HTTPS、禁重定向、有界下载）。

        校验顺序保证「失败不触碰安装目录」：技能名 → URL 策略 → 有界流式下载到
        私有临时目录 → 复用 :meth:`import_bundle` 的完整校验与阶段化发布。
        """
        skill_id = validate_skill_name(skill_id, stage="fetch")
        url_base = (
            base_url
            or os.environ.get("BUGX_CLOUD_API_BASE")
            or os.environ.get("BUGX_CLOUD_API", "https://bugx.dev")
        )
        url = self._validated_endpoint(url_base, skill_id)
        ctx = self.request_context(entitlements, profile)
        headers = dict(ctx["headers"])
        headers["Accept"] = "application/gzip, application/octet-stream"
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"
        request = urllib.request.Request(url, headers=headers, method="GET")
        # 复用 cloud_sync 的 TLS + 禁重定向栈：任何 3xx 直接以 HTTPError 暴露。
        urlopen = build_no_redirect_open(url)
        destination = self._resolve_destination(target_root)
        with tempfile.TemporaryDirectory(prefix="bugx-skill-download-") as temp_dir:
            bundle_path = Path(temp_dir) / "bundle.tar.gz"
            try:
                self._fetch_bounded(urlopen, request, bundle_path,
                                    timeout=timeout, deadline=deadline)
            except urllib.error.HTTPError as exc:
                raise SkillInstallError(
                    f"云端技能包拉取失败 (HTTP {exc.code})，未触碰安装目录",
                    code="TRANSPORT_FAILED", stage="fetch",
                ) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise SkillInstallError(
                    f"云端技能包网络传输失败，未触碰安装目录: {exc}",
                    code="TRANSPORT_FAILED", stage="fetch",
                ) from exc
            return self.import_bundle(bundle_path, target_root=destination)

    @staticmethod
    def _validated_endpoint(base_url: str, skill_id: str) -> str:
        """HTTPS + 标准端口 + 无凭据/片段 + 固定路径模板（禁 SSRF 面扩张）。"""
        split = urllib.parse.urlsplit(str(base_url or "").strip().rstrip("/"))
        if split.scheme != "https":
            raise SkillInstallError(
                f"云端技能包只允许 HTTPS 直链，拒绝 scheme={split.scheme!r}",
                code="SOURCE_UNSUPPORTED", stage="url",
            )
        if split.username or split.password:
            raise SkillInstallError(
                "云端技能包 URL 不得携带凭据（会随重定向泄露 Authorization）",
                code="SOURCE_UNSUPPORTED", stage="url",
            )
        if split.fragment or split.query:
            raise SkillInstallError(
                "云端技能包 URL 不得携带 query 或 fragment",
                code="SOURCE_UNSUPPORTED", stage="url",
            )
        if not split.hostname:
            raise SkillInstallError("云端技能包 URL 缺少主机名", code="SOURCE_UNSUPPORTED", stage="url")
        if split.port not in (None, 443):
            raise SkillInstallError(
                f"云端技能包只允许标准 443 端口，拒绝 {split.port}",
                code="SOURCE_UNSUPPORTED", stage="url",
            )
        path = split.path.rstrip("/")
        if path not in ("", "/api/v1"):
            raise SkillInstallError(
                f"云端技能包 base_url 只能是站点根或 /api/v1，拒绝 {split.path!r}",
                code="SOURCE_UNSUPPORTED", stage="url",
            )
        base = f"https://{split.netloc}{path}".rstrip("/")
        return f"{base}/api/v1/agent/skills/{skill_id}/bundle"

    @staticmethod
    def _fetch_bounded(urlopen: Any, request: urllib.request.Request,
                       destination: Path, *, timeout: float, deadline: float) -> None:
        """流式有界下载：单块、总量与墙钟预算三重上限，超限即中止且不留半成品。"""
        started = time.monotonic()
        limit = min(float(timeout), DOWNLOAD_DEADLINE_SECONDS)
        total = 0
        try:
            with urlopen(request, timeout=limit) as response:
                declared = response.headers.get("Content-Length") if response.headers else None
                if declared and declared.isdigit() and int(declared) > MAX_BUNDLE_BYTES:
                    raise SkillInstallError(
                        f"云端声明的技能包大小 {declared} 超过上限 {MAX_BUNDLE_BYTES}",
                        code="ASSET_LIMIT", stage="fetch",
                    )
                descriptor = os.open(
                    destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0), 0o600,
                )
                try:
                    while True:
                        if time.monotonic() - started > deadline:
                            raise SkillInstallError(
                                f"技能包下载超过墙钟预算 {deadline:.0f}s",
                                code="DEADLINE_EXCEEDED", stage="fetch",
                            )
                        try:
                            chunk = response.read(DOWNLOAD_CHUNK_BYTES)
                        except TimeoutError as exc:
                            raise SkillInstallError(
                                f"技能包下载 socket 超时（{limit:.0f}s）",
                                code="DEADLINE_EXCEEDED", stage="fetch",
                            ) from exc
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_BUNDLE_BYTES:
                            raise SkillInstallError(
                                f"云端技能包体积超过 {MAX_BUNDLE_BYTES} 字节上限",
                                code="ASSET_LIMIT", stage="fetch",
                            )
                        view = memoryview(chunk)
                        while view:
                            written = os.write(descriptor, view)
                            if written <= 0:
                                raise SkillInstallError(
                                    "技能包下载写入失败", code="STAGE_WRITE_FAILED", stage="fetch",
                                )
                            view = view[written:]
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        except SkillInstallError:
            destination.unlink(missing_ok=True)
            raise
        if total == 0:
            destination.unlink(missing_ok=True)
            raise SkillInstallError(
                "云端返回空技能包，拒绝生成占位安装", code="SOURCE_EMPTY", stage="fetch",
            )


def global_overlay_dir() -> Path:
    """返回官方/全局商业技能包 Overlay 存放路径。"""
    home = Path(os.environ.get("BUGX_HOME", str(Path.home() / ".bugx"))).expanduser().resolve()
    return home / SKILLS_DIR_NAME / "official"


def import_skill_bundle(bundle: Path | str, target_dir: Path | str | None = None) -> dict[str, Any]:
    """验证并原子导入离线签名技能包。"""
    loader = SkillPackLoader(global_overlay=target_dir) if target_dir else SkillPackLoader()
    pack = loader.import_bundle(bundle, target_root=target_dir)
    manifest = pack.get("manifest", {})
    return {
        "skill_id": manifest.get("skill_id"),
        "version": manifest.get("version"),
        "path": pack.get("pack_dir"),
        "plan_hash": pack.get("plan_hash"),
        "pack": pack,
    }


def pull_skill_pack(skill_id: str, **kwargs: Any) -> dict[str, Any]:
    """从云端拉取、验证并安装技能包。"""
    return SkillPackLoader().download_skill_pack(skill_id, **kwargs)


def load_skill_pack(skill_id: str, skills_dir: Path | None = None, **kwargs: Any) -> dict[str, Any]:
    """Compatibility wrapper around :class:`SkillPackLoader`."""
    if skills_dir is not None:
        # Legacy callers pass the immutable builtin directory.  Keep that
        # compatibility path explicit; overlay candidates still go through
        # the normal detached-signature check in SkillPackLoader.load().
        loader_options = {
            key: kwargs.pop(key) for key in (
                "project_root", "home", "project_overlay", "global_overlay", "builtin_root",
                "health_path", "versions_path", "public_key", "now",
            ) if key in kwargs
        }
        loader = SkillPackLoader(builtin_root=skills_dir, **loader_options)
        return loader.load(skill_id, **kwargs)
    loader_options = {
        key: kwargs.pop(key) for key in (
            "project_root", "home", "project_overlay", "global_overlay", "builtin_root",
            "health_path", "versions_path", "public_key", "now",
        ) if key in kwargs
    }
    return SkillPackLoader(**loader_options).load(skill_id, **kwargs)


def find_matching_skill_packs(
    classification: Mapping[str, Any],
    skills_dir: Path | None = None,
    *,
    project_root: Path | str | None = None,
    entitlements: Iterable[str] | str | None = None,
    capabilities: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """根据项目的技术栈分类查找适用的技能包。"""
    loader = (SkillPackLoader(project_root=project_root, builtin_root=skills_dir)
              if skills_dir is not None else SkillPackLoader(project_root=project_root))
    if skills_dir is not None:
        ids = sorted(p.name for p in skills_dir.iterdir()
                     if p.is_dir() and _SKILL_ID_RE.fullmatch(p.name)) if skills_dir.is_dir() else []
    else:
        ids = loader.list_skill_ids()

    forms = set(classification.get("forms") or [])
    surfaces = set(classification.get("surfaces") or [])
    frameworks = set(classification.get("frameworks") or [])

    matches = []
    for skill_id in ids:
        try:
            pack = loader.load(skill_id, entitlements=entitlements, capabilities=capabilities)
            manifest = pack["manifest"]
        except Exception:
            continue

        applies_if = manifest.get("applies_if", {})
        req_forms = set(applies_if.get("forms") or [])
        req_surfaces = set(applies_if.get("surfaces") or [])
        req_frameworks = set(applies_if.get("frameworks") or [])

        # 匹配逻辑：form 和 surface 只要有重叠即命中
        form_match = not req_forms or bool(forms & req_forms)
        surface_match = not req_surfaces or bool(surfaces & req_surfaces)
        framework_match = not req_frameworks or bool(frameworks & req_frameworks)

        if form_match and surface_match:
            score = 0
            if form_match:
                score += len(forms & req_forms) * 2
            if surface_match:
                score += len(surfaces & req_surfaces) * 3
            if framework_match and req_frameworks:
                score += len(frameworks & req_frameworks) * 5

            matches.append({
                "skill_id": manifest["skill_id"],
                "version": manifest["version"],
                "score": score,
                "manifest": manifest,
                "plan_hash": compute_plan_hash(manifest),
            })

    matches.sort(key=lambda item: item["score"], reverse=True)
    return matches


def runtime_requirements(manifest: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """归一化技能包的**运行时能力需求**（DOC-233 设计项 1）。

    与 ``required_capabilities``（**主机环境**：os/arch/python/memory/docker）语义分离：
    本字段只声明"挖掘需要哪些 MCP / 工具"，供能力编排器消费。

    工具缺省为必需项，只有显式 ``tier="optional"`` 才允许跳过；MCP
    缺省仍为 optional。未声明该字段视为无运行时需求。
    """
    raw = manifest.get("required_runtime")
    if raw is None:
        return {"mcp": [], "tools": []}
    if not isinstance(raw, Mapping):
        raise SkillPackError("required_runtime 必须是对象")
    result: dict[str, list[dict[str, Any]]] = {"mcp": [], "tools": []}
    for kind in ("mcp", "tools"):
        items = raw.get(kind)
        if items is None:
            continue
        if not isinstance(items, (list, tuple)):
            raise SkillPackError(f"required_runtime.{kind} 必须是数组")
        default_tier = "required" if kind == "tools" else "optional"
        allowed_tiers = {"required", "optional"} if kind == "tools" else {
            "optional", "hard_for_mcp_auto",
        }
        for item in items:
            if isinstance(item, str) and item.strip():
                if kind == "tools":
                    raise SkillPackError(
                        "required_runtime.tools 条目必须是带 stage_ids 的对象"
                    )
                result[kind].append({"name": item.strip(), "tier": default_tier})
            elif isinstance(item, Mapping):
                name = str(item.get("name") or "").strip()
                if not name:
                    raise SkillPackError(f"required_runtime.{kind} 条目缺少 name")
                tier = str(item.get("tier", default_tier)).strip()
                if tier not in allowed_tiers:
                    raise SkillPackError(
                        f"required_runtime.{kind}.{name} 的 tier 无效: {tier}"
                    )
                requirement: dict[str, Any] = {"name": name, "tier": tier}
                if kind == "tools":
                    stage_ids = item.get("stage_ids")
                    if not isinstance(stage_ids, (list, tuple)) or not stage_ids \
                            or any(not isinstance(stage, str) or not stage.strip()
                                   for stage in stage_ids):
                        raise SkillPackError(
                            f"required_runtime.tools.{name}.stage_ids 必须是非空字符串数组"
                        )
                    normalized_stages = [stage.strip() for stage in stage_ids]
                    if len(set(normalized_stages)) != len(normalized_stages):
                        raise SkillPackError(
                            f"required_runtime.tools.{name}.stage_ids 不得包含重复阶段"
                        )
                    requirement["stage_ids"] = normalized_stages
                if kind == "tools" and "targets" in item:
                    targets = item["targets"]
                    if not isinstance(targets, (list, tuple)) or not targets \
                            or any(not isinstance(target, str) or not target.strip()
                                   for target in targets):
                        raise SkillPackError(
                            f"required_runtime.tools.{name}.targets 必须是非空字符串数组"
                        )
                    normalized_targets = [target.strip().casefold() for target in targets]
                    if len(set(normalized_targets)) != len(normalized_targets):
                        raise SkillPackError(
                            f"required_runtime.tools.{name}.targets 不得包含重复目标"
                        )
                    requirement["targets"] = normalized_targets
                result[kind].append(requirement)
            else:
                raise SkillPackError(f"required_runtime.{kind} 包含无效条目")
    return result


def _validate_runtime_tool_ids(manifest: Mapping[str, Any]) -> None:
    """Reject Skill tool declarations that have no trusted probe implementation."""
    tool_requirements = runtime_requirements(manifest).get("tools", [])
    if not tool_requirements:
        return
    raw_stages = manifest.get("stage_pipeline")
    if not isinstance(raw_stages, (list, tuple)) or not raw_stages:
        raise SkillPackError("required_runtime.tools 要求非空 stage_pipeline")
    stage_ids: list[str] = []
    for stage in raw_stages:
        if not isinstance(stage, Mapping):
            raise SkillPackError("stage_pipeline 包含无效阶段")
        stage_id = str(stage.get("stage_id") or "").strip()
        if not stage_id:
            raise SkillPackError("stage_pipeline 阶段缺少 stage_id")
        stage_ids.append(stage_id)
    if len(set(stage_ids)) != len(stage_ids):
        raise SkillPackError("stage_pipeline.stage_id 必须唯一")
    valid_stage_ids = set(stage_ids)
    try:
        from core.probes import probe_registry
    except ImportError:
        try:
            from core import probe_registry  # type: ignore[no-redef]
        except ImportError as exc:
            raise SkillPackError(
                "required_runtime.tools 无法校验：BugX probe 注册表不可用"
            ) from exc

    for item in tool_requirements:
        name = item["name"]
        unknown_stages = sorted(set(item["stage_ids"]) - valid_stage_ids)
        if unknown_stages:
            raise SkillPackError(
                f"required_runtime.tools.{name} 引用了未登记 stage_id: "
                + ", ".join(unknown_stages)
            )
        descriptor = probe_registry.get_probe(name)
        if descriptor is None:
            raise SkillPackError(
                f"required_runtime.tools 引用了未注册的 BugX probe: {name}"
            )
        if item["tier"] == "required" and descriptor.lifecycle not in {
            "preflight", "runtime",
        }:
            raise SkillPackError(
                f"required_runtime.tools probe {name} 的 lifecycle 无效: "
                f"{descriptor.lifecycle}"
            )
        if item["tier"] == "required" and descriptor.lifecycle == "runtime" \
                and not descriptor.readiness_args:
            raise SkillPackError(
                f"required_runtime.tools 要求的 runtime probe {name} 未声明安全就绪动作"
            )


def compile_skill_plan(
    skill_id: str,
    classification: Mapping[str, Any],
    skills_dir: Path | None = None,
    *,
    project_root: Path | str | None = None,
    session_path: Path | str | None = None,
    profile: str | None = None,
    entitlements: Iterable[str] | str | None = None,
    capabilities: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """为特定项目编译生成激活的技能包计划 (skill_plan)。"""
    try:
        loader = (SkillPackLoader(project_root=project_root, builtin_root=skills_dir)
                  if skills_dir is not None else SkillPackLoader(project_root=project_root))
        pack = loader.load(
            skill_id, session_path=session_path, profile=profile,
            entitlements=entitlements, capabilities=capabilities)
    except (FileNotFoundError, ValueError):
        return None

    manifest = pack["manifest"]
    surfaces = set(classification.get("surfaces") or [])

    # 根据当前项目的实际表面动态激活可选模块 (Module Activation)
    active_modules = []
    for mod in manifest.get("optional_modules", []):
        if mod in surfaces or (mod == "upload" and "file" in surfaces) or (mod == "multi-tenant" and "auth" in surfaces):
            active_modules.append(mod)

    return {
        "skill_id": manifest["skill_id"],
        "version": manifest["version"],
        "plan_hash": pack["plan_hash"],
        "stage_pipeline": manifest["stage_pipeline"],
        # Keep manifest runtime needs in the compiled plan passed to the stage
        # harness. Dropping them here made the worker plan lose its declared
        # tools even though runtime_requirements() had already normalized them.
        "required_runtime": runtime_requirements(manifest),
        "active_modules": active_modules,
        "budgets": manifest["budgets"],
        "experience_queries": manifest.get("experience_queries", {}),
    }


def patch_skill_plan(
    plan: Mapping[str, Any],
    new_modules: Iterable[str],
    skills_dir: Path | None = None,
    *,
    project_root: Path | str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """在探索期动态打补丁激活可选模块 (DOC-125 动态自愈激活)。

    返回: (patched_plan, added_modules)
    """
    skill_id = str(plan.get("skill_id") or "")
    if not skill_id:
        return dict(plan), []

    try:
        loader = (SkillPackLoader(project_root=project_root, builtin_root=skills_dir)
                  if skills_dir is not None else SkillPackLoader(project_root=project_root))
        pack = loader.load(skill_id)
    except (FileNotFoundError, ValueError):
        return dict(plan), []

    manifest = pack["manifest"]
    optional_allowed = set(manifest.get("optional_modules", []))

    current_active = list(plan.get("active_modules") or [])
    current_set = set(current_active)

    added = []
    for mod in new_modules:
        m = str(mod).strip().lower()
        if m in optional_allowed and m not in current_set and m not in added:
            added.append(m)

    if not added:
        return dict(plan), []

    patched = dict(plan)
    patched["active_modules"] = sorted(current_set | set(added))

    # 重新计算 plan_hash：基于当前 plan 内容的确定性哈希
    raw_bytes = _canonical_json_bytes({
        "skill_id": patched.get("skill_id"),
        "version": patched.get("version"),
        "active_modules": patched.get("active_modules"),
        "stage_pipeline": patched.get("stage_pipeline"),
        "budgets": patched.get("budgets"),
    })
    patched["parent_plan_hash"] = plan.get("plan_hash")
    patched["plan_hash"] = f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}"
    return patched, added


_SENSITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("cloud_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("private_key", re.compile(r"-----BEGIN [^-]{0,40}PRIVATE KEY-----")),
    # PE-20261004-005B：值部分不含点/冒号（文件路径:行号类散文不再误报），
    # 显式覆盖 "bearer <JWT/长token>"（旧式漏报）；≥16 字符保持口令/hex 检出。
    # PE-20261008-001：原子组禁止回溯 + 值段紧跟中文视为散文——派生 signature
    # 是 "{category}: {title}"（如 "authorization: write_text_atomic 的…"），
    # category 恰为敏感词且 title 以 ≥16 字符标识符开头，不构成凭据赋值；
    # 真凭据值后不会紧跟中文散文。
    ("credential_assignment", re.compile(
        r"(?i)\b(?:api[_-]?key|secret|token|password|passwd|authorization|cookie)"
        r"\s*[:=]\s*[\"']?(?:bearer\s+)?"
        # 负向先行：值为源文件引用（路径 + 源码扩展名 [+ :行号]）时不算凭据
        r"(?![A-Za-z0-9_./-]*\.(?:py|js|ts|go|md|sql|json|ya?ml|txt|sh|rb|java|toml|cfg|ini|lock|whl|gemspec)\b(?::\d+)?)"
        r"(?>[A-Za-z0-9+/=_\-]{16,})(?!\s*[\u4e00-\u9fff])"
    )),
    ("ip_address", re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b")),
)


class CandidatePromotionGuard:
    """DOC-125: 经验到 Skill Candidate 晋级硬门槛守卫 (Adversarial Regression Guard)。"""

    @staticmethod
    def scan_sensitive(content: str) -> list[str]:
        """扫描内容中是否包含敏感信息（API Key, Token, IP 等）。"""
        hits = []
        for name, pat in _SENSITIVE_PATTERNS:
            if pat.search(content):
                hits.append(name)
        return hits

    @classmethod
    def evaluate_candidate(
        cls,
        candidate_record: Mapping[str, Any],
    ) -> tuple[bool, list[str]]:
        """评估候选经验是否满足 4 道晋级硬门槛。

        门槛要求：
        1. 多周期验证：lifecycle_count >= 2 且 passed_tests >= 3；
        2. 对抗性样本库回放 (0 误报铁律)：clean_code_false_positives == 0 且 fp_growth_rate <= 0.0；
        3. 敏感信息脱敏：绝无真实 Token、API Key、内网 IP 等；
        4. 提供确定性回滚依据 (rollback_target)。

        返回: (passed, reasons)
        """
        reasons = []

        # 1. 多周期与用例验证
        lifecycles = int(candidate_record.get("lifecycle_count", 0))
        passed_tests = int(candidate_record.get("passed_tests", 0))
        if lifecycles < 2 or passed_tests < 3:
            reasons.append(
                f"多周期门槛未达标: lifecycles={lifecycles} (需>=2), passed_tests={passed_tests} (需>=3)"
            )

        # 2. 对抗性干净样本库回放 (0 误报)
        clean_fps = int(candidate_record.get("clean_code_false_positives", 0))
        fp_growth = float(candidate_record.get("fp_growth_rate", 0.0))
        if clean_fps > 0 or fp_growth > 0.0:
            reasons.append(
                f"对抗性样本库回放未过: clean_fps={clean_fps} (必须=0), fp_growth={fp_growth} (必须<=0%)"
            )

        # 3. 敏感信息脱敏硬扫描
        text_to_scan = json.dumps(dict(candidate_record), ensure_ascii=False)
        sensitive_hits = cls.scan_sensitive(text_to_scan)
        if sensitive_hits:
            reasons.append(f"发现敏感凭据未脱敏: {', '.join(sensitive_hits)}")

        # 4. 回滚能力
        if not candidate_record.get("rollback_target"):
            reasons.append("缺少 rollback_target 回滚定位标识")

        return len(reasons) == 0, reasons
