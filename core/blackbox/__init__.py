#!/usr/bin/env python3
"""core/blackbox - 黑盒探索、语义断言、流量基线与裁决能力。

本包不导入任何重型依赖：Playwright 相关模块在函数内部惰性导入，
保证 `core.blackbox` 可以被探针注册面与 CLI 轻量引用。
"""
