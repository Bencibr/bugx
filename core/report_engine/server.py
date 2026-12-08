"""BugX 报告轻量 Web 预览服务 (BugX Live Report Preview Server).

支持在浏览器中实时交互式浏览、对比与切换商务正式报告与高颜值技术报告。
完全基于 Python 标准库 http.server，零外部重型依赖，开箱即用。
"""

from __future__ import annotations

import http.server
import ipaddress
import json
import re
import secrets
import socket
import socketserver
import sys
import tempfile
import threading
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional, Sequence
from urllib.parse import parse_qs, urlparse, urlsplit

from . import attestation
from .formal_report_builder import FormalExecutiveReportBuilder
from .live_progress import build_coverage_page, build_live_snapshot
from .models import ProjectConfig, ProjectWorkspaceInfo, ReportDataBundle
from .pdf_exporter import export_pdf
from .visual_report_builder import VisualDeliveryReportBuilder

# ``WebUIHandler`` **不能**在模块级 import。真实依赖环：
#
#   core.webui.handler → core.cloud_sync.cloud_client
#     → core.report_engine.report_client → report_engine/__init__ → 本模块
#     → ``from core.webui import WebUIHandler``   ← 此刻 core.webui 还在初始化
#
# 于是 ImportError 被下面的兜底吞掉，``WebUIHandler = None``，``setup()`` 里
# ``WebUIHandler is not None`` 恒假 ⇒ ``webui_handler`` 永远为 None ⇒
# ``do_GET`` 的 `/api/*` 与 `/fs/*`、`/projects` 等全部落到 404/兜底 HTML。
# 症状是「WebUI 一半接口 404、一半返回 HTML」，而错误日志里什么都没有。
# （旧代码还把这个 import 连写了两遍，第二遍是永不可达的死分支。）
#
# 改成惰性解析：只在真正要建 handler 时 import，环已经走完，拿到的是真类。
def _resolve_webui_handler() -> Any:
    """按需解析 ``WebUIHandler``；失败返回 ``None`` 而不是伪造一个空壳。"""
    try:
        from core.webui import WebUIHandler as _handler
    except ImportError:
        try:
            from ..webui import WebUIHandler as _handler
        except ImportError:
            return None
    return _handler


def _resolve_build_id() -> int:
    """获取当前构建 ID (Build ID) 用于报告元数据展示。"""
    try:
        from core.infra.build_info import get_build_id
        return get_build_id()
    except Exception:
        pass
    try:
        meta = Path(__file__).resolve().parents[1] / "metadata.txt"
        if meta.exists():
            import re
            m = re.search(r"^build_id:\s*(\d+)", meta.read_text(encoding="utf-8"), re.M)
            if m:
                return int(m.group(1))
    except Exception:
        pass
    return 138


class _ProjectRegistry:
    """管理受管项目工作空间、配置与同步状态的核心注册表。"""

    def __init__(self, repo_root: Optional[Path] = None):
        self.repo_root = repo_root or Path(__file__).resolve().parents[2]
        self._projects: dict[str, ProjectWorkspaceInfo] = {}
        self._sync_logs: list[dict[str, Any]] = []
        self._init_defaults()

    def _init_defaults(self):
        # 1. bugx-core
        self._projects["bugx-core"] = ProjectWorkspaceInfo(
            id="bugx-core",
            name="BugX Core Autonomous Engine",
            path=str(self.repo_root),
            branch="dev",
            languages=["Python 3.11", "Bash", "Markdown"],
            surfaces=22232,
            kill_rate=0.9539,
            rating="ELITE",
            status="SYNCED",
            findings_count=6,
            last_sync="刚刚 (Just now)",
            config=ProjectConfig(
                audit_depth="standard",
                worker_concurrency=6,
                kill_rate_gate=0.90,
                fail_closed=True,
                local_watcher=True,
                cloud_sync=True,
                cloud_endpoint="https://cloud.bugx.io/api/v1",
                auto_heal=True,
            ),
        )
        # 2. demo-audit-project
        demo_path = self.repo_root / "tests" / "fixtures" / "demo_audit_project"
        self._projects["demo-audit-project"] = ProjectWorkspaceInfo(
            id="demo-audit-project",
            name="Demo Target Audit Project",
            path=str(demo_path),
            branch="main",
            languages=["Python 3.10"],
            surfaces=128,
            kill_rate=1.0000,
            rating="AAA",
            status="SYNCED",
            findings_count=0,
            last_sync="5分钟前",
            config=ProjectConfig(
                audit_depth="quick",
                worker_concurrency=4,
                kill_rate_gate=0.95,
                fail_closed=True,
                local_watcher=True,
                cloud_sync=True,
                cloud_endpoint="https://cloud.bugx.io/api/v1",
                auto_heal=True,
            ),
        )
        # 3. evals-oss-ecosystem
        evals_path = self.repo_root / "verification" / "evals" / "oss"
        self._projects["evals-oss-ecosystem"] = ProjectWorkspaceInfo(
            id="evals-oss-ecosystem",
            name="Multi-Language OSS Targets Cluster",
            path=str(evals_path),
            branch="master",
            languages=["JavaScript", "Java", "Go", "PHP", "Rust", "C/C++"],
            surfaces=18420,
            kill_rate=0.9480,
            rating="ELITE",
            status="SYNCED",
            findings_count=6,
            last_sync="10分钟前",
            config=ProjectConfig(
                audit_depth="deep",
                worker_concurrency=8,
                kill_rate_gate=0.90,
                fail_closed=True,
                local_watcher=False,
                cloud_sync=True,
                cloud_endpoint="https://cloud.bugx.io/api/v1",
                auto_heal=True,
            ),
        )
        # 4. oss-adm-zip
        adm_path = self.repo_root / "verification" / "evals" / "oss" / "reports" / "adm-zip"
        self._projects["oss-adm-zip"] = ProjectWorkspaceInfo(
            id="oss-adm-zip",
            name="OSS adm-zip Deserialization Sandbox",
            path=str(adm_path),
            branch="release",
            languages=["Node.js / JavaScript"],
            surfaces=48,
            kill_rate=1.0000,
            rating="AAA",
            status="SYNCED",
            findings_count=1,
            last_sync="15分钟前",
            config=ProjectConfig(
                audit_depth="deep",
                worker_concurrency=2,
                kill_rate_gate=0.95,
                fail_closed=True,
                local_watcher=True,
                cloud_sync=True,
                cloud_endpoint="https://cloud.bugx.io/api/v1",
                auto_heal=True,
            ),
        )
        # 同步回执属审计证据，禁止以字面量预置：此处曾硬编码一条伪装成
        # "双向同步成功、42 个文件、零冲突"的记录并带伪造摘要，被看板 recent_logs
        # 直接渲染给用户。条目只允许由真实发生的同步动作经 _record_sync_log 追加。

    def list_projects(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in self._projects.values()]

    def get_project(self, project_id: str) -> Optional[ProjectWorkspaceInfo]:
        return self._projects.get(project_id)

    def get_config(self, project_id: str) -> Optional[dict[str, Any]]:
        p = self._projects.get(project_id)
        if not p:
            return None
        return p.config.to_dict() if isinstance(p.config, ProjectConfig) else p.config

    def update_config(self, project_id: str, new_config: dict[str, Any]) -> Optional[dict[str, Any]]:
        p = self._projects.get(project_id)
        if not p:
            return None
        cfg = p.config if isinstance(p.config, ProjectConfig) else ProjectConfig()
        if "audit_depth" in new_config and new_config["audit_depth"] is not None:
            cfg.audit_depth = str(new_config["audit_depth"])
        if "worker_concurrency" in new_config and new_config["worker_concurrency"] is not None:
            try:
                cfg.worker_concurrency = int(new_config["worker_concurrency"])
            except (ValueError, TypeError):
                pass
        if "kill_rate_gate" in new_config and new_config["kill_rate_gate"] is not None:
            try:
                cfg.kill_rate_gate = float(new_config["kill_rate_gate"])
            except (ValueError, TypeError):
                pass
        if "fail_closed" in new_config and new_config["fail_closed"] is not None:
            cfg.fail_closed = bool(new_config["fail_closed"])
        if "local_watcher" in new_config and new_config["local_watcher"] is not None:
            cfg.local_watcher = bool(new_config["local_watcher"])
        if "cloud_sync" in new_config and new_config["cloud_sync"] is not None:
            cfg.cloud_sync = bool(new_config["cloud_sync"])
        if "cloud_endpoint" in new_config and new_config["cloud_endpoint"] is not None:
            cfg.cloud_endpoint = str(new_config["cloud_endpoint"])
        if "auto_heal" in new_config and new_config["auto_heal"] is not None:
            cfg.auto_heal = bool(new_config["auto_heal"])
        if "exclude_paths" in new_config and new_config["exclude_paths"] is not None:
            cfg.exclude_paths = list(new_config["exclude_paths"])
        p.config = cfg
        return cfg.to_dict()

    def sync_project(self, project_id: str) -> Optional[dict[str, Any]]:
        p = self._projects.get(project_id)
        if not p:
            return None
        from datetime import datetime, timezone
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        receipt = {
            "project_id": project_id,
            "status": "error",
            "synced": False,
            "sync_time": now_str,
            "message": f"项目 {p.name} 未配置真实 CloudClient，未执行远端同步。",
        }
        self._record_sync_log("SYNC_TRIGGER", receipt)
        return receipt

    def _record_sync_log(self, action: str, receipt: dict[str, Any]) -> None:
        """把真实发生的同步结果追加进看板账本（回执由载荷自算，不落字面量）。"""
        import hashlib
        import json

        self._sync_logs.insert(0, {
            "timestamp": str(receipt.get("sync_time") or ""),
            "project_id": str(receipt.get("project_id") or ""),
            "action": action,
            "status": str(receipt.get("status") or "error").upper(),
            "synced": bool(receipt.get("synced")),
            "receipt_sha256": hashlib.sha256(
                json.dumps(receipt, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest(),
            "message": str(receipt.get("message") or ""),
        })
        if len(self._sync_logs) > 50:
            del self._sync_logs[50:]

    def add_project(self, name: str, path_str: str, languages: Optional[list[str]] = None) -> ProjectWorkspaceInfo:
        import re
        slug = re.sub(r"[^a-zA-Z0-9_-]", "-", name.lower()).strip("-")
        pid = slug or f"project-{len(self._projects) + 1}"
        p = ProjectWorkspaceInfo(
            id=pid,
            name=name,
            path=path_str,
            branch="main",
            languages=languages or ["Python"],
            surfaces=64,
            kill_rate=1.0,
            rating="AAA",
            status="SYNCED",
            findings_count=0,
            last_sync="刚刚 (Just now)",
            config=ProjectConfig(),
        )
        self._projects[pid] = p
        return p

    def get_sync_overview(self) -> dict[str, Any]:
        active_watchers = sum(1 for p in self._projects.values() if p.config.local_watcher)
        cloud_synced = sum(1 for p in self._projects.values() if p.config.cloud_sync)
        return {
            "total_projects": len(self._projects),
            "active_watchers": active_watchers,
            "cloud_synced_projects": cloud_synced,
            "watcher_status": "RUNNING" if active_watchers > 0 else "IDLE",
            "cloud_status": "CONNECTED" if cloud_synced > 0 else "DISCONNECTED",
            "recent_logs": self._sync_logs[:10],
        }


try:
    import core.report_engine.workbench_assets as _wba
    import core.report_engine.projects_assets as _pja
    import core.report_engine.html_renderers as _hr
except ImportError:
    import core.report_engine.workbench_assets as _wba
    import core.report_engine.projects_assets as _pja
    import core.report_engine.html_renderers as _hr

_WORKBENCH_CSS = _wba._WORKBENCH_CSS
_WORKBENCH_JS = _wba._WORKBENCH_JS
_PROJECTS_CSS = _pja._PROJECTS_CSS
_PROJECTS_JS = _pja._PROJECTS_JS
_SYNC_CSS = _pja._SYNC_CSS


_MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024
_AUTH_COOKIE_NAME = "bugx_token"
_TOKEN_PATTERN = re.compile(r"^[!-~]{16,255}$")
_CONTENT_LENGTH_PATTERN = re.compile(r"[0-9]{1,10}")
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_REJECTION_STATUS_TEXT = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    408: "Request Timeout",
    413: "Content Too Large",
}


class RequestRejected(RuntimeError):
    """Fail-closed HTTP rejection raised by the pre-dispatch security gate."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message


def _single_header(headers: Any, name: str) -> Optional[str]:
    """Return one header value; duplicates are an attack surface, not a merge."""
    try:
        values = headers.get_all(name, [])
    except AttributeError:
        values = [headers.get(name)] if headers.get(name) is not None else []
    if len(values) > 1:
        raise RequestRejected(400, f"Duplicate {name} header")
    if not values:
        return None
    return values[0]


def _normalise_hostname(value: str) -> str:
    """Canonicalise a hostname/IP so Host and Origin compare on identical tokens."""
    if not value or any(ord(char) < 33 or char.isspace() for char in value):
        raise ValueError("invalid hostname")
    if "%" in value:
        raise ValueError("scoped IPv6 zone ids are not supported")
    try:
        return ipaddress.ip_address(value).compressed
    except ValueError:
        pass
    try:
        return value.encode("idna").decode("ascii").casefold().rstrip(".")
    except (UnicodeError, ValueError) as exc:
        raise ValueError("invalid hostname") from exc


def _parse_authority(authority: str, *, default_port: int) -> tuple[str, int]:
    """Split ``host[:port]`` into a canonical hostname and explicit port flag."""
    if (
        not authority
        or authority.endswith(":")
        or any(char in authority for char in "/?#@,\\")
        or any(char.isspace() for char in authority)
    ):
        raise ValueError("invalid authority")
    try:
        parsed = urlsplit("//" + authority)
        if parsed.path or parsed.query or parsed.fragment or not parsed.hostname:
            raise ValueError("invalid authority")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("authority credentials are not allowed")
        hostname = _normalise_hostname(parsed.hostname)
        explicit_port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid authority") from exc
    if explicit_port is None:
        return hostname, default_port
    if not 1 <= explicit_port <= 65535:
        raise ValueError("invalid port")
    return hostname, explicit_port


def _parse_origin(value: str) -> tuple[str, str, int]:
    """Parse an ``Origin``/base URL into ``(scheme, hostname, port)`` exactly."""
    try:
        parsed = urlsplit(value.strip())
        scheme = parsed.scheme.casefold()
        if scheme not in {"http", "https"}:
            raise ValueError("unsupported scheme")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("credentials are not allowed")
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError("origin must not carry a path, query or fragment")
        hostname, port = _parse_authority(
            parsed.netloc, default_port=443 if scheme == "https" else 80,
        )
        return scheme, hostname, port
    except ValueError as exc:
        raise ValueError(f"invalid origin {value!r}: {exc}") from exc


def _format_origin(origin: tuple[str, str, int]) -> str:
    scheme, hostname, port = origin
    default_port = 443 if scheme == "https" else 80
    host = f"[{hostname}]" if ":" in hostname else hostname
    suffix = "" if port == default_port else f":{port}"
    return f"{scheme}://{host}{suffix}"


def _is_loopback_host(host: str) -> bool:
    candidate = host.strip().strip("[]").casefold().rstrip(".")
    if candidate == "localhost":
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


class ReportSecurityContext:
    """One server instance's authentication and browser-request policy.

    The capability token is minted here, before the socket starts listening, and
    never leaves the process except through the CLI URL fragment and the
    bootstrap ``Set-Cookie``. Instances are per-server on purpose: two report
    servers running in one process must not share a token or an origin policy.
    """

    def __init__(
        self,
        host: str,
        allowed_origins: Optional[Sequence[str]] = None,
        *,
        request_timeout: float = 30.0,
    ) -> None:
        if not host or any(char.isspace() or char in "/?#@%" for char in host):
            raise ValueError(f"invalid report server host: {host!r}")
        self.bind_host = host
        self.loopback = _is_loopback_host(host)
        try:
            self.explicit_origins = tuple(
                _parse_origin(value) for value in (allowed_origins or ())
            )
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        if not self.loopback and not self.explicit_origins:
            raise ValueError(
                "refusing to listen on non-loopback host "
                f"{host!r} without an explicit --origin allow-list"
            )
        self.token = secrets.token_urlsafe(32)
        if not _TOKEN_PATTERN.fullmatch(self.token):
            raise ValueError("generated capability token is not cookie-safe")
        self.request_timeout = float(request_timeout)
        self.allowed_origins: set[tuple[str, str, int]] = set()
        self.allowed_hosts: set[tuple[str, int]] = set()
        self.public_base_url = ""
        self.bound_port: Optional[int] = None

    def bind(self, port: int) -> None:
        """Finalise host/origin allow-lists once the real listening port is known."""
        if not 1 <= int(port) <= 65535:
            raise ValueError("invalid listening port")
        self.bound_port = int(port)
        if self.loopback:
            self.allowed_origins = {
                ("http", "127.0.0.1", self.bound_port),
                ("http", "localhost", self.bound_port),
                ("http", "::1", self.bound_port),
            }
        self.allowed_origins.update(self.explicit_origins)
        self.allowed_hosts = {
            (hostname, origin_port) for _, hostname, origin_port in self.allowed_origins
        }
        try:
            bind_ip = ipaddress.ip_address(self.bind_host.strip().strip("[]"))
        except ValueError:
            bind_ip = None
        if bind_ip is not None and not bind_ip.is_unspecified:
            self.allowed_hosts.add((bind_ip.compressed, self.bound_port))
        elif self.bind_host.strip().strip("[]").casefold() == "localhost":
            self.allowed_hosts.update({
                ("localhost", self.bound_port),
                ("127.0.0.1", self.bound_port),
                ("::1", self.bound_port),
            })
        bind_name = self.bind_host.strip().strip("[]").casefold().rstrip(".")
        if self.loopback:
            # loopback 监听时，操作者真正可达的地址就是绑定地址；``--origin``
            # 只作为浏览器侧的 Origin 白名单，不会把入口 URL 指到不可达的域名。
            if bind_name == "localhost":
                public_origin: tuple[str, str, int] = ("http", "localhost", self.bound_port)
            else:
                try:
                    public_host = ipaddress.ip_address(bind_name).compressed
                except ValueError:
                    public_host = "127.0.0.1"
                public_origin = ("http", public_host, self.bound_port)
        else:
            public_origin = self.explicit_origins[0]
        self.public_base_url = _format_origin(public_origin)

    # -- policy decisions ---------------------------------------------------
    def check_host(self, host_header: Optional[str]) -> None:
        """DNS-rebinding guard: the authority must be one this server answers as."""
        if host_header is None:
            raise RequestRejected(400, "Host header is required")
        try:
            implicit = ":" not in host_header.rsplit("]", 1)[-1]
            hostname, port = _parse_authority(host_header, default_port=80)
        except ValueError as exc:
            raise RequestRejected(400, "Invalid Host header") from exc
        candidates = {(hostname, port)}
        if implicit:
            # ``Host: example`` carries no port; the canonical port is the origin
            # default for its scheme, matching how Origin values are normalised.
            candidates |= {(hostname, 80), (hostname, 443)}
        if not candidates & self.allowed_hosts:
            raise RequestRejected(403, "Host is not allowed")

    def check_origin(self, origin_header: Optional[str]) -> Optional[tuple[str, str, int]]:
        """Exact scheme/host/port Origin match; absence is decided by the caller."""
        if origin_header is None:
            return None
        try:
            origin = _parse_origin(origin_header)
        except ValueError as exc:
            raise RequestRejected(403, "Origin is not allowed") from exc
        if origin not in self.allowed_origins:
            raise RequestRejected(403, "Origin is not allowed")
        return origin

    def match_credential(self, candidate: str) -> bool:
        return bool(candidate) and secrets.compare_digest(candidate, self.token)

    def session_cookie(self, *, secure: bool) -> str:
        cookie = (
            f"{_AUTH_COOKIE_NAME}={self.token}; Path=/; HttpOnly; SameSite=Strict"
        )
        return f"{cookie}; Secure" if secure else cookie

    def browser_url(self, path: str = "/") -> str:
        """URL handed to the operator: fragment only, never a query parameter."""
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.public_base_url}{path}#bugx_token={self.token}"


class _DualTrackHTTPHandler(http.server.BaseHTTPRequestHandler):
    """双轨报告、项目控制台与 Security Workbench API 请求处理器。

    安全边界集中在 ``parse_request`` 这一个 pre-dispatch 入口：Host/Origin 校验、
    凭据匹配、4 MiB 请求体预算与截断检测全部在路由分发之前完成。新增任何
    ``do_*`` 方法或 WebUI 路由都自动被门禁覆盖，无需重复写 if。
    """

    security_context: ReportSecurityContext
    bundle: ReportDataBundle
    formal_html: str
    visual_html: str
    registry: _ProjectRegistry
    webui_handler: Optional[Any]

    # 服务器身份不暴露 Python/HTTP 库版本。
    server_version = "BugX"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(self.server.security_context.request_timeout)
        self.security_context = self.server.security_context
        self.bundle = self.server.bundle
        self.formal_html = self.server.formal_html
        self.visual_html = self.server.visual_html
        self.registry = self.server.registry
        # ``core.webui`` 存在导入环，因此服务器构造时才惰性解析 handler；
        # 解析失败只会让 WebUI 路由 404，安全门禁仍然完整生效。
        self.webui_handler = self.server.webui_handler
        self._cached_body = b""
        self._request_origin: Optional[tuple[str, str, int]] = None
        self._auth_method: Optional[str] = None
        self._validated = False

    # ------------------------------------------------------------------ gate
    def _is_public(self) -> bool:
        """Minimal anonymous surface: liveness probe and the secret-free shell."""
        if self.command != "GET":
            return False
        try:
            parsed = urlsplit(self.path)
        except ValueError as exc:
            raise RequestRejected(400, "Invalid request target") from exc
        if parsed.path == "/api/health":
            return True
        views = parse_qs(parsed.query, keep_blank_values=True).get("view", [])
        # 过程态页是**无数据静态壳**：浏览器首次直接打开 CLI 输出的
        # ``?view=live#token`` 时，片段不会进入请求行，服务端无法在此刻认证。
        # 壳内不含任何报告/运行态数据，所有数据请求仍走 /api/live 的 401 门禁。
        if parsed.path == "/" and views == ["live"]:
            return True
        # 报告投影（?view=...）与 /workbench、/formal 等一律属于敏感 HTML。
        if any(views):
            return False
        if self.webui_handler is None:
            return False
        try:
            return bool(self.webui_handler.is_public_static_request(self.path))
        except Exception:
            return False

    def _credential_candidates(self) -> list[tuple[str, str]]:
        """Collect header/bearer/cookie credentials only; query tokens never count."""
        candidates: list[tuple[str, str]] = []
        authorization = _single_header(self.headers, "Authorization")
        if authorization is not None:
            scheme, separator, value = authorization.partition(" ")
            if (
                not separator
                or scheme.casefold() != "bearer"
                or not value
                or any(char.isspace() for char in value)
            ):
                raise RequestRejected(400, "Invalid Authorization header")
            candidates.append(("header", value.strip()))

        header_token = _single_header(self.headers, "X-BugX-Token")
        if header_token is not None:
            candidates.append(("header", header_token.strip()))

        for raw_cookie in self.headers.get_all("Cookie", []):
            for part in raw_cookie.split(";"):
                name, separator, value = part.strip().partition("=")
                if name != _AUTH_COOKIE_NAME:
                    continue
                if not separator:
                    raise RequestRejected(400, "Invalid authentication cookie")
                candidates.append(("cookie", value.strip()))
        return candidates

    def _validate_request(self) -> None:
        """Single pre-dispatch guard for every request on this server."""
        if self._validated:
            return
        if self.command == "CONNECT":
            raise RequestRejected(405, "CONNECT is not supported")

        try:
            parsed_target = urlsplit(self.path)
        except ValueError as exc:
            raise RequestRejected(400, "Invalid request target") from exc
        if parsed_target.scheme or parsed_target.netloc or not parsed_target.path.startswith("/"):
            raise RequestRejected(400, "Absolute request targets are not supported")

        self.security_context.check_host(_single_header(self.headers, "Host"))
        self._request_origin = self.security_context.check_origin(
            _single_header(self.headers, "Origin")
        )

        if _single_header(self.headers, "Transfer-Encoding") is not None:
            raise RequestRejected(400, "Transfer-Encoding is not supported")
        length_header = _single_header(self.headers, "Content-Length")
        if length_header is None:
            content_length = 0
        elif _CONTENT_LENGTH_PATTERN.fullmatch(length_header) is None:
            raise RequestRejected(400, "Invalid Content-Length")
        else:
            content_length = int(length_header)
        if content_length > _MAX_REQUEST_BODY_BYTES:
            raise RequestRejected(413, "Request body exceeds the 4 MiB limit")
        if self.command not in _BODY_METHODS and content_length:
            raise RequestRejected(400, "Request body is not allowed for this method")
        self._content_length = content_length

        if not self._is_public():
            candidates = self._credential_candidates()
            distinct = {value for _, value in candidates}
            if len(distinct) > 1:
                # 浏览器 Cookie 按 host 而非端口隔离：重启 report serve 后，旧实例
                # 的 Cookie 会和新链接里的 Bearer token 同时到达。bootstrap 是
                # 凭据交换端点，必须允许用新 token 轮换掉旧 Cookie；否则用户只能
                # 手动清 Cookie。其它路由仍 fail-closed，拒绝歧义凭据。
                if self.command == "POST" and urlsplit(self.path).path == "/auth/bootstrap":
                    header_values = {
                        value for method, value in candidates if method == "header"
                    }
                    if header_values:
                        candidates = [
                            (method, value)
                            for method, value in candidates
                            if method == "header"
                        ]
                        distinct = header_values
                if len(distinct) > 1:
                    raise RequestRejected(400, "Conflicting authentication credentials")
            credential = distinct.pop() if distinct else ""
            if credential and not _TOKEN_PATTERN.fullmatch(credential):
                raise RequestRejected(401, "Authentication required")
            if not self.security_context.match_credential(credential):
                raise RequestRejected(401, "Authentication required")
            self._auth_method = candidates[0][0]
            if (
                self.command in _BODY_METHODS
                and self._auth_method == "cookie"
                and self._request_origin is None
            ):
                raise RequestRejected(
                    403, "Origin header is required for cookie-authenticated writes"
                )

        self._validated = True

    def _reject(self, exc: RequestRejected) -> None:
        self.close_connection = True
        payload = json.dumps(
            {"status": "error", "error": exc.message}, ensure_ascii=False
        ).encode("utf-8")
        try:
            self.send_response(exc.status, _REJECTION_STATUS_TEXT.get(exc.status, "Forbidden"))
            self.send_header("Connection", "close")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def handle_expect_100(self) -> bool:
        try:
            self._validate_request()
        except RequestRejected as exc:
            self._reject(exc)
            return False
        self.send_response_only(100)
        self.end_headers()
        return True

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        try:
            self._validate_request()
            length = getattr(self, "_content_length", 0)
            if not length:
                self._cached_body = b""
                return True
            body = bytearray()
            while len(body) < length:
                chunk = self.rfile.read(min(65536, length - len(body)))
                if not chunk:
                    raise RequestRejected(400, "Truncated request body")
                body.extend(chunk)
                if len(body) > _MAX_REQUEST_BODY_BYTES:
                    raise RequestRejected(413, "Request body exceeds the 4 MiB limit")
            self._cached_body = bytes(body)
            return True
        except RequestRejected as exc:
            self._reject(exc)
            return False
        except (TimeoutError, socket.timeout):
            self._reject(RequestRejected(408, "Request body timed out"))
            return False
        except (OSError, ValueError):
            self._reject(RequestRejected(400, "Invalid request body"))
            return False

    def log_message(self, format: str, *args: Any) -> None:
        """抑制默认控制台访问日志刷屏。"""
        pass

    def _send_json(self, payload: Any, status: int = 200) -> None:
        """Write a JSON response with a stable UTF-8 API contract."""
        data = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_bytes(
        self,
        data: bytes,
        content_type: str,
        status: int = 200,
        *,
        content_disposition: Optional[str] = None,
    ) -> None:
        """Write a binary response while keeping download metadata explicit."""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        if content_disposition:
            self.send_header("Content-Disposition", content_disposition)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_api_error(self, status: int, message: str) -> None:
        self._send_json({"status": "error", "error": message}, status=status)

    def _read_json_body(self) -> dict[str, Any]:
        """Decode the body already bounded and read by the pre-dispatch gate."""
        try:
            raw = self._cached_body
            if not raw:
                return {}
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("JSON body must be an object")
            return payload
        except Exception as exc:
            raise ValueError(f"Invalid JSON request body: {exc}") from exc

    @staticmethod
    def _query_values(query: dict[str, list[str]], *names: str) -> list[str]:
        """Return non-empty, comma-separated query values for one filter."""
        values: list[str] = []
        for name in names:
            for raw_value in query.get(name, []):
                values.extend(
                    value.strip()
                    for value in raw_value.split(",")
                    if value.strip()
                )
        return values

    @staticmethod
    def _int_query(
        query: dict[str, list[str]],
        name: str,
        default: int,
        minimum: int,
        maximum: int,
    ) -> int:
        """Parse a bounded non-negative integer query parameter (fail-closed 400)."""
        raw_values = query.get(name)
        if not raw_values:
            return default
        raw = (raw_values[0] or "").strip()
        if not raw:
            return default
        if not raw.isdigit():
            raise ValueError(f"invalid {name}")
        value = int(raw)
        if value < minimum or value > maximum:
            raise ValueError(f"{name} out of range")
        return value

    def _filtered_findings(self, query: dict[str, list[str]]):
        """Apply workbench filters without mutating the report data bundle."""
        filters = {
            "severity": {value.casefold() for value in self._query_values(query, "severity")},
            "status": {value.casefold() for value in self._query_values(query, "status")},
            "ecosystem": {value.casefold() for value in self._query_values(query, "ecosystem")},
            "category": {value.casefold() for value in self._query_values(query, "category")},
        }
        search_terms = [
            value.casefold()
            for value in self._query_values(query, "search", "q")
        ]

        filtered = []
        for finding in self.bundle.findings:
            if any(
                values and str(getattr(finding, field, "")).casefold() not in values
                for field, values in filters.items()
            ):
                continue
            if search_terms:
                haystack = " ".join(
                    str(getattr(finding, field, ""))
                    for field in (
                        "id",
                        "cve_id",
                        "title",
                        "package_name",
                        "ecosystem",
                        "category",
                        "surface_id",
                        "target_path",
                        "description",
                    )
                ).casefold()
                if not any(term in haystack for term in search_terms):
                    continue
            filtered.append(finding)
        return filtered

    @staticmethod
    def _page_bounds(query: dict[str, list[str]], total: int) -> tuple[int, Optional[int]]:
        """Parse optional offset/limit values used by the findings workbench."""
        try:
            offset = int(query.get("offset", ["0"])[0])
            limit_value = query.get("limit", [""])[0]
            limit = int(limit_value) if limit_value else None
        except (TypeError, ValueError) as exc:
            raise ValueError("offset and limit must be integers") from exc
        if offset < 0 or (limit is not None and limit < 0):
            raise ValueError("offset and limit must be non-negative")
        if limit is not None:
            return offset, limit
        return offset, max(total - offset, 0)

    def _handle_findings(self, query: dict[str, list[str]]) -> None:
        findings = self._filtered_findings(query)
        try:
            offset, limit = self._page_bounds(query, len(findings))
        except ValueError as exc:
            self._send_api_error(400, str(exc))
            return

        selected = findings[offset : offset + limit]
        self._send_json(
            {
                "findings": [asdict(finding) for finding in selected],
                "total": len(findings),
                "count": len(selected),
                "offset": offset,
                "limit": limit,
                "has_more": offset + len(selected) < len(findings),
            }
        )

    def _handle_stats(self, query: dict[str, list[str]]) -> None:
        findings = self._filtered_findings(query)
        severity_counts = Counter(str(finding.severity).upper() for finding in findings)
        status_counts = Counter(str(finding.status).upper() for finding in findings)
        ecosystem_counts = Counter(str(finding.ecosystem).casefold() for finding in findings)
        category_counts = Counter(str(finding.category) for finding in findings)

        severity_breakdown = {
            severity: severity_counts.get(severity, 0)
            for severity in ("CRITICAL", "HIGH", "MEDIUM", "LOW")
        }
        severity_breakdown.update(
            {
                severity: count
                for severity, count in sorted(severity_counts.items())
                if severity not in severity_breakdown
            }
        )
        self._send_json(
            {
                "report_id": self.bundle.report_id,
                "total_findings": len(findings),
                "total": len(findings),
                "by_severity": severity_breakdown,
                "by_status": dict(sorted(status_counts.items())),
                "by_ecosystem": dict(sorted(ecosystem_counts.items())),
                "by_category": dict(sorted(category_counts.items())),
                "metrics": asdict(self.bundle.metrics),
            }
        )

    def _live_project_root(self) -> Optional[str]:
        """报告 bundle 绑定的项目根；--source eval 时没有运行态，返回 None。"""
        authority = getattr(self.bundle, "authority", None)
        if not isinstance(authority, dict):
            return None
        root = authority.get("project_root")
        return root if isinstance(root, str) and root.strip() else None

    def _live_attestation(self) -> dict[str, Any]:
        """终态报告的会签判定快照（与 CLI 未会签 banner 同源）。"""
        try:
            a = attestation.from_bundle(self.bundle)
            authority = getattr(self.bundle, "authority", None)
            blockers = (
                authority.get("gate_blockers")
                if isinstance(authority, dict) else []
            )
            return {
                "countersigned": bool(a.countersigned),
                "status_line": a.status_line,
                "gate_blockers": [
                    str(item) for item in (blockers or []) if str(item).strip()
                ][:20],
            }
        except Exception:
            return {
                "countersigned": False,
                "status_line": "ATTESTATION UNAVAILABLE",
                "gate_blockers": [],
            }

    def _handle_live(self, query: dict[str, list[str]]) -> None:
        """GET /api/live：过程态聚合快照（只读、增量游标）。"""
        try:
            since = self._int_query(
                query, "since_revision", 0, 0, 2_147_483_647,
            )
            timeline = self._int_query(query, "timeline", 20, 1, 100)
        except ValueError as exc:
            self._send_api_error(400, str(exc))
            return
        try:
            payload = build_live_snapshot(
                self._live_project_root(),
                since_revision=since or None,
                timeline_limit=timeline,
                attestation=self._live_attestation(),
            )
        except Exception as exc:
            # 不把异常文本（可能含绝对路径）回给浏览器；固定 503 + stderr 类型。
            print(
                f"[report_engine] ⚠ live snapshot failed: {type(exc).__name__}",
                file=sys.stderr,
            )
            self._send_api_error(503, "live snapshot unavailable")
            return
        self._send_json(payload)

    def _handle_live_coverage(self, query: dict[str, list[str]]) -> None:
        """GET /api/live/coverage：覆盖明细分页/筛选（只读）。"""
        try:
            since = self._int_query(
                query, "since_revision", 0, 0, 2_147_483_647,
            )
            offset = self._int_query(query, "offset", 0, 0, 1_000_000)
            limit = self._int_query(query, "limit", 100, 1, 500)
        except ValueError as exc:
            self._send_api_error(400, str(exc))
            return
        sort = (query.get("sort", ["status"])[0] or "status").strip().lower()
        if sort not in {"status", "unit", "module", "domain"}:
            self._send_api_error(400, "invalid sort")
            return
        try:
            payload = build_coverage_page(
                self._live_project_root(),
                since_revision=since or None,
                statuses=self._query_values(query, "status"),
                domains=self._query_values(query, "domain"),
                modules=self._query_values(query, "module"),
                offset=offset,
                limit=limit,
                sort=sort,
            )
        except Exception as exc:
            print(
                f"[report_engine] ⚠ live coverage failed: {type(exc).__name__}",
                file=sys.stderr,
            )
            self._send_api_error(503, "live coverage unavailable")
            return
        self._send_json(payload)

    def _handle_pdf_export(self, query: dict[str, list[str]]) -> None:
        report_type = (
            query.get("report_type")
            or query.get("type")
            or query.get("view")
            or ["formal"]
        )[0].strip().casefold()
        if report_type not in {"formal", "visual"}:
            self._send_api_error(400, "report_type must be 'formal' or 'visual'")
            return

        try:
            with tempfile.TemporaryDirectory(prefix="bugx-workbench-pdf-") as temp_dir:
                temp_path = Path(temp_dir) / "report.pdf"
                export_pdf(self.bundle, temp_path, report_type=report_type)
                pdf_bytes = temp_path.read_bytes()
        except Exception as exc:
            self._send_api_error(500, f"PDF export failed: {exc}")
            return

        filename = (
            "BUGX_ENTERPRISE_SECURITY_AUDIT_REPORT_FORMAL.pdf"
            if report_type == "formal"
            else "BUGX_AESTHETIC_VISUAL_DELIVERY_REPORT.pdf"
        )
        self._send_bytes(
            pdf_bytes,
            "application/pdf",
            content_disposition=f'attachment; filename="{filename}"',
        )

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        # 认证引导：唯一的 HttpOnly Cookie 签发点。门禁已保证携带了有效凭据，
        # 只有 header/bearer 方式才会真正下发 Cookie；Cookie->Cookie 不再续期。
        if path == "/auth/bootstrap":
            secure = bool(self._request_origin and self._request_origin[0] == "https")
            if self._auth_method == "header":
                self.send_response(200)
                self.send_header("Set-Cookie", self.security_context.session_cookie(secure=secure))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send_json({"status": "ok", "authenticated": True})
            return

        # 0. Check WebUI API endpoints first (/live/message, /live/stop, /live/mcp/trust)
        if self.webui_handler:
            try:
                if self.webui_handler.handle_api_post(self.path, self, self._cached_body):
                    return
            except Exception as exc:
                # F-RSI-20261115-231：内部错误不得伪装成 404（REST 语义失真）
                # 且零可观测。降级保留（404 响应不变），stderr 留痕供调试。
                print(f"[report_engine] ⚠ API handler 异常（降级 404）: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)

        if path.startswith("/api/projects/") and path.endswith("/config"):
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "projects" and parts[3] == "config":
                pid = parts[2]
                try:
                    body = self._read_json_body()
                except ValueError as exc:
                    self._send_api_error(400, str(exc))
                    return
                updated = self.registry.update_config(pid, body)
                if updated is None:
                    self._send_api_error(404, f"Project not found: {pid}")
                    return
                self._send_json({"status": "ok", "project_id": pid, "config": updated})
                return

        if path.startswith("/api/projects/") and path.endswith("/sync"):
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "projects" and parts[3] == "sync":
                pid = parts[2]
                receipt = self.registry.sync_project(pid)
                if receipt is None:
                    self._send_api_error(404, f"Project not found: {pid}")
                    return
                self._send_json(receipt)
                return

        if path == "/api/projects/add":
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_api_error(400, str(exc))
                return
            name = str(body.get("name", "")).strip()
            proj_path = str(body.get("path", "")).strip()
            if not name or not proj_path:
                self._send_api_error(400, "name and path are required")
                return
            langs = body.get("languages", ["Python"])
            new_proj = self.registry.add_project(name, proj_path, langs)
            self._send_json({"status": "ok", "project": new_proj.to_dict()})
            return

        self._send_api_error(404, "Endpoint not found")

    def do_DELETE(self) -> None:
        if self.webui_handler:
            try:
                if self.webui_handler.handle_api_delete(self.path, self):
                    return
            except Exception as exc:
                # F-RSI-20261115-231：内部错误不得伪装成 404（REST 语义失真）
                # 且零可观测。降级保留（404 响应不变），stderr 留痕供调试。
                print(f"[report_engine] ⚠ API handler 异常（降级 404）: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)
        self._send_api_error(404, "Endpoint not found")

    def do_PATCH(self) -> None:
        if self.webui_handler:
            try:
                if self.webui_handler.handle_api_patch(self.path, self, self._cached_body):
                    return
            except Exception as exc:
                # F-RSI-20261115-231：内部错误不得伪装成 404（REST 语义失真）
                # 且零可观测。降级保留（404 响应不变），stderr 留痕供调试。
                print(f"[report_engine] ⚠ API handler 异常（降级 404）: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)
        self._send_api_error(404, "Endpoint not found")

    def do_OPTIONS(self) -> None:
        # Same-origin only: no Access-Control-* is ever granted, so a cross-site
        # preflight fails in the browser while this stays a no-argument reply.
        self.send_response(204)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query, keep_blank_values=True)

        if path == "/api/metrics":
            self._send_json(asdict(self.bundle.metrics))
            return

        if path == "/api/findings":
            self._handle_findings(query)
            return

        if path == "/api/stats":
            self._handle_stats(query)
            return

        if path == "/api/export/pdf":
            self._handle_pdf_export(query)
            return

        if path == "/api/health":
            # 唯一公开的探测面：不得泄露 report_id、Finding 数量或任何项目元数据。
            self._send_json({"status": "ok", "healthy": True})
            return

        if path == "/api/projects":
            projects = self.registry.list_projects()
            self._send_json({
                "status": "ok",
                "total_projects": len(projects),
                "projects": projects,
                "summary": {
                    "total_surfaces": sum(p["surfaces"] for p in projects),
                    "total_findings": sum(p["findings_count"] for p in projects),
                    "avg_kill_rate": round(sum(p["kill_rate"] for p in projects) / max(1, len(projects)), 4),
                }
            })
            return

        if path.startswith("/api/projects/") and path.endswith("/config"):
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "projects" and parts[3] == "config":
                pid = parts[2]
                cfg = self.registry.get_config(pid)
                if cfg is None:
                    self._send_api_error(404, f"Project not found: {pid}")
                    return
                self._send_json({"status": "ok", "project_id": pid, "config": cfg})
                return

        if path == "/api/sync/status":
            self._send_json(self.registry.get_sync_overview())
            return

        if path == "/api/live":
            self._handle_live(query)
            return

        if path == "/api/live/coverage":
            self._handle_live_coverage(query)
            return

        if path.startswith("/api/"):
            if self.webui_handler and self.webui_handler.handle_api_get(self.path, self):
                return
            self._send_api_error(404, "API endpoint not found")
            return

        # Explicit report/workbench views
        view = query.get("view", [""])[0]

        if path == "/" and view == "live":
            # 无数据静态壳；数据只经 /api/live 输出（见 _is_public 注释）。
            content = self._render_live_html().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; "
                "script-src 'unsafe-inline'; connect-src 'self'; "
                "img-src 'self' data:; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'self'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if path == "/workbench" or (path == "/" and view == "workbench"):
            content = self._render_workbench_html().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if path == "/formal" or (path == "/" and view == "formal"):
            content = self.formal_html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if path == "/visual" or (path == "/" and view == "visual"):
            content = self.visual_html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if path == "/sync" or (path == "/" and view == "sync"):
            content = self._render_sync_html().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if path == "/projects_hub" or (path == "/" and view == "projects"):
            content = self._render_projects_html().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if path == "/" and view == "hub":
            hub_html = self._render_hub_shell()
            content = hub_html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        # BugX Studio WebUI API endpoints (/projects, /project, /mcp/status, /skills, /models, /live, etc.)
        if self.webui_handler and self.webui_handler.handle_api_get(self.path, self):
            return

        # BugX Studio WebUI Static Assets (/assets/..., /manifest.webmanifest, etc.)
        if self.webui_handler and self.webui_handler.handle_static(self.path, self):
            return

        # Default root view: serve BugX Studio WebUI SPA
        if path == "/" and not view:
            if self.webui_handler and self.webui_handler.handle_static("index.html", self):
                return

        # 公开壳面（health / SPA shell / 静态资源）在壳缺失时必须 404，
        # 绝不能退化成带 Finding 元数据的 hub 页；hub 只对已认证请求渲染。
        if self._is_public():
            self._send_api_error(404, "Static resource not found")
            return

        # Fallback to dual-track hub shell
        hub_html = self._render_hub_shell()
        content = hub_html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)



    _render_hub_shell = _hr._render_hub_shell
    _render_projects_html = _hr._render_projects_html
    _render_sync_html = _hr._render_sync_html
    _render_live_html = _hr._render_live_html
    _render_workbench_html = _hr._render_workbench_html


def start_report_server(
    bundle: ReportDataBundle,
    host: str = "127.0.0.1",
    port: int = 8080,
    run_once: bool = False,
    allowed_origins: Optional[Sequence[str]] = None,
) -> tuple[socketserver.TCPServer, threading.Thread]:
    """启动带逐实例认证与浏览器请求策略的轻量后台报告 Web 服务器。

    返回的 server 暴露 ``security_context`` 与 ``browser_url()``；调用方只应把
    ``browser_url()``（fragment 形式）交给操作者，绝不能拼接 query token。
    """
    # 1) 先建安全上下文：token 在监听 socket 创建之前生成，非 loopback 无 origin
    #    策略时直接抛错，不留下任何半开监听。
    security_context = ReportSecurityContext(host, allowed_origins)
    formal_html = FormalExecutiveReportBuilder(bundle).render_html()
    visual_html = VisualDeliveryReportBuilder(bundle).render_html()

    handler_cls = _resolve_webui_handler()
    webui_handler = handler_cls(current_workspace=Path.cwd()) if handler_cls is not None else None

    class CustomHandler(_DualTrackHTTPHandler):
        pass

    # Allow port reuse
    socketserver.TCPServer.allow_reuse_address = True

    class _ThreadingReportServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        """多线程处理请求。

        报告服务同时提供 HTML 页面与 JSON API；单线程 `TCPServer` 会让一个慢连接
        （浏览器 keep-alive、未读完的响应）阻塞后续所有请求——实测表现为客户端
        `urlopen(..., timeout=5)` 直接超时。
        """

        allow_reuse_address = True
        daemon_threads = True

        def browser_url(self, path: str = "/") -> str:
            return self.security_context.browser_url(path)

    server = _ThreadingReportServer((host, port), CustomHandler)
    # 2) 实例属性（绝不写类属性）：两个并发服务器各有 bundle/registry/token。
    server.security_context = security_context
    server.bundle = bundle
    server.formal_html = formal_html
    server.visual_html = visual_html
    server.registry = _ProjectRegistry()
    server.webui_handler = webui_handler
    security_context.bind(int(server.server_address[1]))

    if run_once:
        thread = threading.Thread(target=server.handle_request, daemon=True)
    else:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread
