"""`bugx blackbox` 顶层命令：委托给 core.blackbox.cli。"""

from __future__ import annotations

import argparse
import sys
from typing import Any


def register_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "blackbox",
        help="黑盒探索、语义断言、流量基线与裁决（explore/assert/traffic/validate/report）",
        add_help=False,
    )
    parser.add_argument(
        "-h", "--help", dest="blackbox_help", action="store_true",
        help="显示黑盒子命令帮助",
    )
    parser.add_argument(
        "blackbox_args", nargs=argparse.REMAINDER,
        help="子命令参数；运行 `bugx blackbox explore --help` 查看",
    )
    parser.set_defaults(handler=command_blackbox)


def command_blackbox(args: argparse.Namespace) -> int:
    from core.blackbox.cli import main as blackbox_main

    argv = list(getattr(args, "blackbox_args", []) or [])
    if getattr(args, "blackbox_help", False) or not argv:
        argv = ["--help"]
    try:
        return int(blackbox_main(argv))
    except SystemExit as exc:  # argparse --help
        return int(exc.code or 0)
    except Exception as exc:  # fail-closed：不让顶层异常处理器吞成 1
        print(f"[bugx blackbox] 未处理异常: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
