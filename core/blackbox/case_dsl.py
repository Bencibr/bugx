#!/usr/bin/env python3
"""`bugx.case.v1` 用例加载与编译。

JSON 是默认格式（零额外依赖）；`.yaml/.yml` 仅在环境已安装 PyYAML 时接受。
用例本身不读目标源码，只描述操作、断言与显式备选定位器。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.blackbox.contracts import BlackboxError, validate_case


def load_case(path: str | Path) -> dict[str, Any]:
    target = Path(path).expanduser().resolve()
    if not target.is_file():
        raise BlackboxError(f"case file not found: {target}")
    text = target.read_text(encoding="utf-8")
    if target.suffix.lower() in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - environment dependent
            raise BlackboxError("YAML cases require PyYAML; use JSON instead") from exc
        try:
            payload = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise BlackboxError(f"invalid YAML case: {exc}") from exc
    else:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise BlackboxError(f"invalid JSON case: {exc}") from exc
    return validate_case(payload)


def dump_case(case: dict[str, Any], path: str | Path) -> Path:
    case = validate_case(case)
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(case, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target
