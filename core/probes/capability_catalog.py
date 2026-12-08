#!/usr/bin/env python3
"""探针能力目录：能力名、注册名、脚本与目标形态的单一真源。

历史缺陷：`domain_router` 产出的 ``web_dynamic_probe`` / ``miniprogram_probe``
等名字在 ``probe_registry`` 中不存在，注册面与提示词面各自维护字面量。
本目录把三者绑定为一条记录，导入期做一致性校验；路由、提示词与 CLI
都从目录派生，禁止再新增散落字面量。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class Capability:
    """一条探针能力记录。"""

    name: str
    registry: str
    script: str
    target_forms: tuple[str, ...]
    description: str


CAPABILITIES: dict[str, Capability] = {
    item.name: item
    for item in (
        Capability(
            name="web_dynamic_probe",
            registry="web_dynamic",
            script="web_probe.py",
            target_forms=("web",),
            description="Web 黑盒动态探针：原始 HTTP 发包 + Playwright 无头浏览器证据",
        ),
        Capability(
            name="android_probe",
            registry="android",
            script="android_probe.py",
            target_forms=("mobile_android",),
            description="Android 探针：Manifest 静态语义 + adb Intent 动态触发",
        ),
        Capability(
            name="miniprogram_probe",
            registry="miniprogram",
            script="miniprogram_probe.py",
            target_forms=("miniprogram",),
            description="小程序探针：路由枚举 + 云函数信任边界静态/动态检查",
        ),
        Capability(
            name="ios_binary",
            registry="ios_binary",
            script="ios_binary_probe.py",
            target_forms=("mobile_ios",),
            description="iOS 二进制探针：Mach-O 加固、签名、entitlements 与 ATS",
        ),
        Capability(
            name="binary_probe",
            registry="native",
            script="native_probe.py",
            target_forms=("binary",),
            description="原生/嵌入式探针：工具链、构建与 sanitizer 插桩能力",
        ),
        Capability(
            name="ui_probe",
            registry="ui",
            script="ui_audit.py",
            target_forms=("web",),
            description="UI 审计探针：断点/基线、WCAG 测量、axe 无障碍、journeys、crawl/fuzz 与视觉证据",
        ),
    )
}

# 目标形态 → 默认能力（与历史路由语义一致，UI 审计按需显式追加）。
FORM_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "web": ("web_dynamic_probe",),
    "mobile_android": ("android_probe",),
    "mobile_ios": ("ios_binary",),
    "miniprogram": ("miniprogram_probe",),
    "binary": ("binary_probe",),
    "backend": (),
}


def resolve(name: str) -> Capability:
    try:
        return CAPABILITIES[name]
    except KeyError as exc:
        raise KeyError(f"unknown probe capability: {name}") from exc


def capabilities_for_form(target_form: str) -> tuple[str, ...]:
    return FORM_CAPABILITIES.get(target_form, ())


def registry_names() -> set[str]:
    return {item.registry for item in CAPABILITIES.values()}


def scripts() -> dict[str, str]:
    """能力名 → 引擎脚本名（供 CLI 与执行器解析）。"""
    return {name: item.script for name, item in CAPABILITIES.items()}


def assert_registry_consistent(registered: Iterable[str]) -> None:
    """导入期强阻断：目录声明的注册名必须存在于探针注册表。"""
    available = set(registered)
    missing = sorted(registry_names() - available)
    if missing:
        raise RuntimeError(f"capability catalog references unregistered probes: {missing}")
