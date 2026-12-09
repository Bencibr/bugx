#!/usr/bin/env python3
"""Reusable fail-closed atomic file write.

Single audited implementation of "write a temp file in the target directory,
fsync, then atomically replace" that closes the TOCTOU window where the parent
directory is swapped for a symlink between the confinement check and the final
``os.replace``.

Technique
---------
Hold an open directory file descriptor (dirfd) for the parent directory and
perform every step — temp creation, write, replace — relative to that dirfd
via ``openat``/``renameat``.  Even if the parent path is renamed away and
replaced with a symlink after we open it, our operations still target the
original directory, never the symlink target.

macOS /var alias
----------------
``O_NOFOLLOW`` only applies to the *final* path component, so system-level
aliases such as ``/var -> /private/var`` are followed normally, while a
symlink at the actual write target (the parent directory) fails closed.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import secrets
import stat
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class AtomicWriteError(OSError):
    """Raised when a secure atomic write cannot be completed safely."""


class FileConflictError(AtomicWriteError):
    """Raised when an optimistic CAS file write observes a concurrent modification."""

    def __init__(
        self,
        message: str,
        *,
        path: str | Path,
        expected_sha256: str | None,
        actual_sha256: str | None,
    ) -> None:
        super().__init__(message)
        self.path = str(path)
        self.expected_sha256 = expected_sha256
        self.actual_sha256 = actual_sha256


class LockUnavailable(AtomicWriteError):
    """Raised by :func:`file_lock` in ``mode="try"`` when the lock is held."""


class LockUnsupported(AtomicWriteError):
    """Raised when the platform cannot provide the requested lock semantics."""


class LockBackendMissing(LockUnsupported):
    """Raised when neither fcntl nor msvcrt is available on the platform."""


_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

# dirfd confinement (openat/renameat) is POSIX-only.  On Windows the CRT
# cannot open directories at all (EACCES) and os.open/os.replace reject their
# dir_fd arguments, so a path-based fallback is used there instead.
#
# 探测必须**实测行为**，不能查 ``os.supports_dir_fd``。两个独立原因：
#
# 1. CPython 的 ``os.supports_dir_fd`` 只登记 ``os.rename``，**从不包含
#    ``os.replace``**（尽管 replace 实际接受 src_dir_fd/dst_dir_fd）。因此
#    ``os.replace in os.supports_dir_fd`` 在任何平台恒为假——旧写法让
#    ``_write_confined`` 变成死代码，docstring 承诺的 dirfd/TOCTOU 加固
#    从未真正生效。
# 2. 该集合比较的是函数对象标识，任何对 ``os.open`` 的包装（宿主 brokering
#    层、测试 mock）都会让判定误报「不支持」。
#
# 真实调用一次 openat/renameat/unlinkat，以实际能力为准：既修好死代码，
# 也在真正不支持 *at() 语义时安全降级。
def _probe_dirfd_confinement() -> bool:
    """实测 *at() 语义是否可用；失败一律视为不支持（fail-closed）。"""
    if os.name != "posix" or not hasattr(os, "fchmod"):
        return False
    if not _O_DIRECTORY or not _O_NOFOLLOW:
        return False
    try:
        with tempfile.TemporaryDirectory() as tmp:
            dirfd = os.open(tmp, os.O_RDONLY | _O_DIRECTORY)
            try:
                handle = os.open(
                    "probe", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600,
                    dir_fd=dirfd,
                )
                os.close(handle)
                os.replace("probe", "probe2", src_dir_fd=dirfd, dst_dir_fd=dirfd)
                os.unlink("probe2", dir_fd=dirfd)
            finally:
                os.close(dirfd)
        return True
    except (OSError, ValueError, TypeError, AttributeError, NotImplementedError):
        return False


_DIRFD_CONFINEMENT = _probe_dirfd_confinement()


def _system_alias(path: Path) -> Path | None:
    """Return the real path for macOS's harmless /tmp and /var aliases."""
    if path.parent != Path("/") or path.name not in {"tmp", "var"}:
        return None
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    expected = Path("/private") / path.name
    return resolved if resolved == expected else None


def reject_symlink_components(path: Path) -> Path:
    """Return the abspath of *path*, failing closed if any component from the
    deepest existing non-symlink ancestor down to *path* is a symlink.

    System-level aliases (e.g. macOS ``/var -> /private/var``) sit above the
    deepest existing non-symlink ancestor and are therefore not treated as an
    attack surface; a symlink inside the user-writable area is.
    """
    absolute = Path(os.path.abspath(str(path)))
    if absolute.is_symlink() and _system_alias(absolute) is None:
        raise AtomicWriteError(f"拒绝通过符号链接写入: {path}")
    boundary = absolute.parent
    while boundary != boundary.parent and (
        not boundary.exists() or boundary.is_symlink()
    ):
        boundary = boundary.parent
    current = boundary
    for part in absolute.relative_to(boundary).parts:
        current = current / part
        if current.is_symlink() and _system_alias(current) is None:
            raise AtomicWriteError(f"拒绝通过符号链接写入: {path}")
    return absolute


def _validate_dirfd_entry_name(name: str) -> None:
    if not isinstance(name, str) or not name or name in {".", ".."} or "/" in name or "\x00" in name:
        raise AtomicWriteError(f"无效的 dirfd 文件名: {name!r}")


def _canonical_system_path(path: Path) -> Path:
    """Normalize only macOS's known root aliases (``/tmp``、``/var``) before no-follow 遍历.

    其余符号链接一律不规范化——它们正是 :func:`open_secure_directory` 要拒绝的攻击面。
    """
    absolute = Path(os.path.abspath(str(path)))
    for name in ("tmp", "var"):
        prefix = Path("/") / name
        try:
            relative = absolute.relative_to(prefix)
        except ValueError:
            continue
        resolved = _system_alias(prefix)
        if resolved is not None:
            return resolved if not relative.parts else resolved.joinpath(*relative.parts)
    return absolute


def _open_absolute_directory(path: Path) -> int:
    """Open an existing absolute directory 组件级 no-follow，返回其 dirfd。

    从 ``/`` 起逐级 ``openat(..., O_NOFOLLOW | O_DIRECTORY)``：任何中间组件是符号
    链接、缺失或非目录都直接失败，绝不跟随。
    """
    flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
    current = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            next_fd = os.open(part, flags, dir_fd=current)
            os.close(current)
            current = next_fd
            if not stat.S_ISDIR(os.fstat(current).st_mode):
                raise AtomicWriteError(f"安全目录路径组件不是目录: {path}")
        return current
    except BaseException:
        os.close(current)
        raise


def _require_secure_dir_support(operation: str) -> None:
    if os.name != "posix" or not _DIRFD_CONFINEMENT:
        raise AtomicWriteError(f"当前平台不支持{operation}")


def open_secure_directory(
    path: str | os.PathLike[str],
    *,
    root: str | os.PathLike[str],
    mode: int = 0o700,
) -> int:
    """D13 权威 primitive：安全创建/复用私有目录树，返回钉住的 dirfd。

    ``root`` 是已存在的可信锚点（例如系统临时目录根）。``root`` 之下的每个组件
    都相对前一个 dirfd 用 ``mkdirat``/``openat(O_NOFOLLOW|O_DIRECTORY)`` 建立或
    打开，因此：

    * 预建的同名符号链接（任一层级，含父目录链）⇒ ``FileExistsError`` +
      ``O_NOFOLLOW`` 打开 ``ELOOP``，强失败，绝不跟随、绝不复用；
    * 复用的已有真实目录必须属于当前 euid，否则强失败（不 chmod 他人目录）；
    * 实际模式与 ``mode`` 不符（含 umask 影响）时通过 ``fchmod`` 纠正为 ``mode``，
      保证最终权限确定；新建时 umask 只可能减位，随后同样被纠正回 ``mode``。
    * ``root`` 本身或路径越出 ``root`` ⇒ 拒绝。

    调用方负责 ``os.close`` 返回的 fd。非 POSIX（无 *at() 语义）明确阻断。
    """
    _require_secure_dir_support("安全目录创建")
    if not isinstance(mode, int) or isinstance(mode, bool) or mode & ~0o777 or mode & 0o077:
        raise ValueError("安全目录模式必须是 0000-0777 且不授予组/其他用户权限")

    trusted = _canonical_system_path(Path(root))
    target = _canonical_system_path(Path(path))
    try:
        relative = target.relative_to(trusted)
    except ValueError as exc:
        raise AtomicWriteError(f"安全目录必须位于可信根内: {target} (root={trusted})") from exc
    if not relative.parts:
        raise AtomicWriteError(f"拒绝把可信根本身作为私有目录管理: {target}")

    try:
        current = _open_absolute_directory(trusted)
    except OSError as exc:
        raise AtomicWriteError(f"无法安全打开可信目录根: {trusted}: {exc}") from exc

    owner = os.geteuid()
    try:
        for part in relative.parts:
            try:
                os.mkdir(part, mode, dir_fd=current)
            except FileExistsError:
                pass
            except (OSError, TypeError) as exc:
                raise AtomicWriteError(f"无法安全创建目录组件: {trusted / part}: {exc}") from exc
            try:
                next_fd = os.open(
                    part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                    dir_fd=current,
                )
            except OSError as exc:
                raise AtomicWriteError(f"无法安全打开目录组件: {trusted / part}: {exc}") from exc
            try:
                info = os.fstat(next_fd)
                if not stat.S_ISDIR(info.st_mode):
                    raise AtomicWriteError(f"目录组件不是目录: {trusted / part}")
                if info.st_uid != owner:
                    raise AtomicWriteError(f"目录组件所有者不受信: {trusted / part}")
                if stat.S_IMODE(info.st_mode) != mode:
                    os.fchmod(next_fd, mode)
            except BaseException:
                os.close(next_fd)
                raise
            os.close(current)
            current = next_fd
        return current
    except BaseException:
        os.close(current)
        raise


def _purge_entry_at(dirfd: int, name: str, owner: int) -> None:
    """相对 dirfd 删除一个条目：符号链接只删链接本身，目录递归。

    任何一步都不跟随链接；遇到不属于当前用户的目录立即强失败（不清空他人数据）。
    """
    _validate_dirfd_entry_name(name)
    try:
        info = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        os.unlink(name, dir_fd=dirfd)
        return
    if stat.S_ISDIR(info.st_mode):
        child_fd = os.open(
            name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=dirfd,
        )
        try:
            child_info = os.fstat(child_fd)
            if child_info.st_uid != owner:
                raise AtomicWriteError(f"拒绝删除所有者不受信的子目录: {name}")
            for child in os.listdir(child_fd):
                _purge_entry_at(child_fd, child, owner)
        finally:
            os.close(child_fd)
        os.rmdir(name, dir_fd=dirfd)
        return
    if info.st_uid != owner and not stat.S_ISREG(info.st_mode):
        raise AtomicWriteError(f"拒绝删除所有者不受信的特殊条目: {name}")
    os.unlink(name, dir_fd=dirfd)


def remove_secure_directory(
    path: str | os.PathLike[str],
    *,
    root: str | os.PathLike[str],
) -> None:
    """D13 权威 cleanup primitive：无跟随地递归删除 ``path`` 并断言其物理不存在。

    ``path`` 必须位于可信 ``root`` 之下（防止把删除能力扩到任意树）；父链逐层
    no-follow 打开，若目标本身是符号链接则强失败（只允许删除真实目录）。删除
    完成后以 ``lstat`` 语义断言条目已消失，否则抛出 :class:`AtomicWriteError`。
    目标不存在视为已清理（幂等），但同样要求它不是残留符号链接。
    """
    _require_secure_dir_support("安全目录删除")
    trusted = _canonical_system_path(Path(root))
    target = _canonical_system_path(Path(path))
    try:
        relative = target.relative_to(trusted)
    except ValueError as exc:
        raise AtomicWriteError(f"安全目录删除必须限定在可信根内: {target}") from exc
    if not relative.parts:
        raise AtomicWriteError(f"拒绝清空可信根目录: {target}")

    owner = os.geteuid()
    parent_fd = _open_absolute_directory(trusted)
    try:
        for part in relative.parts[:-1]:
            try:
                child_fd = os.open(
                    part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                    dir_fd=parent_fd,
                )
            except FileNotFoundError:
                return
            os.close(parent_fd)
            parent_fd = child_fd
        leaf = relative.parts[-1]
        try:
            info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            info = None
        if info is not None:
            if stat.S_ISLNK(info.st_mode):
                raise AtomicWriteError(f"拒绝跟随/删除伪装为目录的符号链接: {target}")
            if not stat.S_ISDIR(info.st_mode):
                raise AtomicWriteError(f"清理目标不是目录: {target}")
            if info.st_uid != owner:
                raise AtomicWriteError(f"清理目标所有者不受信: {target}")
            _purge_entry_at(parent_fd, leaf, owner)
            try:
                os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise AtomicWriteError(f"清理后目录仍物理存在: {target}")
    except AtomicWriteError:
        raise
    except OSError as exc:
        raise AtomicWriteError(f"无法安全清理目录 {target}: {exc}") from exc
    finally:
        os.close(parent_fd)


def _read_regular_file_descriptor(fd: int, name: str, *, limit: int) -> bytes:
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise AtomicWriteError(f"读取目标不是限定大小的普通文件: {name}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(1024 * 1024, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                raise AtomicWriteError(f"读取目标超过大小上限: {name}")
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
        ) or total != after.st_size:
            raise AtomicWriteError(f"读取目标在读取期间发生变化: {name}")
        return b"".join(chunks)
    except OSError as exc:
        raise AtomicWriteError(f"无法安全读取文件 {name}: {exc}") from exc


def _read_regular_file_at(dirfd: int, name: str, *, limit: int) -> bytes:
    _validate_dirfd_entry_name(name)
    try:
        fd = os.open(name, os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK, dir_fd=dirfd)
    except OSError as exc:
        raise AtomicWriteError(f"无法安全读取文件 {name}: {exc}") from exc
    try:
        return _read_regular_file_descriptor(fd, name, limit=limit)
    finally:
        os.close(fd)


def _read_regular_file_path(path: Path, *, limit: int) -> bytes:
    from core.bugx_paths import assert_no_symlink_components

    assert_no_symlink_components(path, error_cls=AtomicWriteError)
    try:
        initial = os.lstat(path)
    except OSError as exc:
        raise AtomicWriteError(f"无法安全读取文件 {path}: {exc}") from exc
    if not stat.S_ISREG(initial.st_mode):
        raise AtomicWriteError(f"读取目标不是限定大小的普通文件: {path}")
    try:
        fd = os.open(str(path), os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK | getattr(os, "O_BINARY", 0))
    except OSError as exc:
        raise AtomicWriteError(f"无法安全读取文件 {path}: {exc}") from exc
    try:
        content = _read_regular_file_descriptor(fd, str(path), limit=limit)
        opened = os.fstat(fd)
        if (initial.st_dev, initial.st_ino) != (opened.st_dev, opened.st_ino):
            raise AtomicWriteError(f"读取目标在打开前被替换: {path}")
        assert_no_symlink_components(path, error_cls=AtomicWriteError)
        final = os.lstat(path)
        if (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns) != (
            opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns,
        ):
            raise AtomicWriteError(f"读取目标在读取期间被替换: {path}")
        return content
    except OSError as exc:
        raise AtomicWriteError(f"无法安全读取文件 {path}: {exc}") from exc
    finally:
        os.close(fd)


def read_regular_file(path: Path, *, limit: int = 64 * 1024 * 1024) -> bytes:
    """Read a bounded regular file without following links or blocking on FIFOs."""
    absolute = reject_symlink_components(path)
    if not _DIRFD_CONFINEMENT:
        return _read_regular_file_path(absolute, limit=limit)
    if absolute.parts[1:2] in (("var",), ("tmp",)):
        try:
            resolved = absolute.resolve(strict=True)
            expected = (Path("/private") / absolute.parts[1]).joinpath(*absolute.parts[2:])
            if resolved == expected:
                absolute = expected
        except OSError:
            pass
    parts = absolute.relative_to(absolute.anchor).parts
    if not parts:
        raise AtomicWriteError(f"读取目标不是普通文件: {path}")
    parent_fd = os.open(absolute.anchor, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    try:
        for part in parts[:-1]:
            child_fd = os.open(
                part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                dir_fd=parent_fd,
            )
            os.close(parent_fd)
            parent_fd = child_fd
        return _read_regular_file_at(parent_fd, parts[-1], limit=limit)
    finally:
        os.close(parent_fd)


def _open_parent_dir(parent: Path) -> int:
    """Open *parent* as a directory without following a final-component symlink.

    Returns an open dirfd.  Fails closed if *parent* is a symlink or not a
    directory.
    """
    flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
    try:
        fd = os.open(str(parent), flags)
    except OSError as exc:
        raise AtomicWriteError(f"无法安全打开写入目录: {parent}: {exc}") from exc
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise AtomicWriteError(f"写入目标不是目录: {parent}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise AtomicWriteError("写入临时文件失败")
        view = view[written:]


def _assert_dirfd_path_identity(dirfd: int, parent: Path) -> None:
    expected = os.fstat(dirfd)
    try:
        actual = os.stat(parent, follow_symlinks=False)
    except OSError as exc:
        raise AtomicWriteError(f"暂存目录在验证期间不可用: {parent}: {exc}") from exc
    if not stat.S_ISDIR(actual.st_mode) or (actual.st_dev, actual.st_ino) != (
        expected.st_dev, expected.st_ino,
    ):
        raise AtomicWriteError(f"暂存目录在验证期间被替换: {parent}")


def _write_at(
    dirfd: int,
    name: str,
    content: bytes,
    *,
    mode: int | None,
    verifier: Callable[[Path], Any] | None = None,
    base: Path | None = None,
) -> None:
    """Single dirfd-pinned write core: temp → write → fsync → chmod → replace.

    所有步骤都相对已钉住的 ``dirfd`` 执行；``mode`` 为空时文件固定 ``0600``
    （显式 ``fchmod``，不受 umask 影响）。``verifier`` 沿用验收工件发布前的
    暂存校验语义，需要一个展示用 ``base`` 目录路径。
    """
    _validate_dirfd_entry_name(name)
    if verifier is not None and base is None:
        raise AtomicWriteError("verifier 需要目录 base 路径")
    if mode is not None and (not isinstance(mode, int) or isinstance(mode, bool) or mode & ~0o777):
        raise ValueError("写入模式必须是 0000-0777")
    effective_mode = 0o600 if mode is None else mode
    temp_name = f".{name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = -1
    try:
        fd = os.open(
            temp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
            0o600,
            dir_fd=dirfd,
        )
        _write_all(fd, content)
        os.fsync(fd)
        os.fchmod(fd, effective_mode)
        os.close(fd)
        fd = -1
        if verifier is not None:
            _assert_dirfd_path_identity(dirfd, base)
            verifier(base / temp_name)
            _assert_dirfd_path_identity(dirfd, base)
            if _read_regular_file_at(dirfd, temp_name, limit=len(content)) != content:
                raise AtomicWriteError(f"暂存字节在验证后发生变化: {name}")
        os.replace(temp_name, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
        os.fsync(dirfd)
    except BaseException:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(temp_name, dir_fd=dirfd)
        except OSError:
            pass
        raise


def _write_confined(
    target: Path,
    content: bytes,
    *,
    mode: int | None,
    parent_mode: int | None,
    verifier: Callable[[Path], Any] | None = None,
) -> None:
    """POSIX write path: every step is pinned to an open parent dirfd."""
    parent = _system_alias(target.parent) or target.parent
    dirfd = _open_parent_dir(parent)
    try:
        if parent_mode is not None:
            os.fchmod(dirfd, parent_mode)
        _write_at(dirfd, target.name, content, mode=mode, verifier=verifier, base=parent)
    finally:
        os.close(dirfd)


def _write_path_based(
    target: Path,
    content: bytes,
    *,
    mode: int | None,
    parent_mode: int | None,
    verifier: Callable[[Path], Any] | None = None,
) -> None:
    """Windows/other write path: temp + replace by absolute path.

    The dirfd TOCTOU hardening is unavailable here.  The symlink defenses that
    do port (final-component check, reject_symlink_components pre- and
    post-mkdir) are still enforced, and on Windows unprivileged sessions
    cannot create symlinks at all, which closes the same attack in practice.
    """
    if verifier is not None:
        raise AtomicWriteError("当前平台不支持安全暂存验证后发布")
    temp_path = target.parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = -1
    try:
        fd = os.open(
            str(temp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600,
        )
        _write_all(fd, content)
        os.fsync(fd)
        if mode is not None:
            os.close(fd)
            fd = -1
            os.chmod(temp_path, mode)
        else:
            os.close(fd)
            fd = -1
        # Windows Defender / Search / concurrent readers can transiently hold
        # target with WinError 5 (Access Denied) or WinError 32 (Sharing Violation).
        retry_delays = (0.02, 0.04, 0.08, 0.16) if os.name == "nt" else ()
        attempt = 0
        while True:
            try:
                os.replace(str(temp_path), str(target))
                break
            except PermissionError as exc:
                if os.name == "nt" and getattr(exc, "winerror", None) in {5, 32} and attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])
                    attempt += 1
                    continue
                raise
    except BaseException:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise
    if parent_mode is not None:
        # Windows chmod only toggles the read-only bit; modes carrying the
        # user-write bit leave the directory writable, so this is harmless.
        try:
            os.chmod(target.parent, parent_mode)
        except OSError:
            pass


def atomic_write_bytes(
    path: str | os.PathLike[str],
    content: bytes,
    *,
    mode: int | None = None,
    parent_mode: int | None = None,
    verifier: Callable[[Path], Any] | None = None,
) -> None:
    """Atomically write *content* to *path*, fail-closed on symlink parents.

    On POSIX the parent directory is opened once and held as a dirfd; the temp
    file is created, written, fsynced and renamed all relative to that dirfd,
    so a parent-directory swap to a symlink after the open cannot redirect the
    write.  Platforms without *at() support (Windows) use the path-based
    variant with the same fail-closed symlink checks.  A verifier requires
    dirfd support and runs against private staged bytes before publication.
    """
    if verifier is not None and not _DIRFD_CONFINEMENT:
        raise AtomicWriteError("当前平台不支持安全暂存验证后发布")
    target = Path(path)
    if target.is_symlink():
        raise AtomicWriteError(f"拒绝通过符号链接写入: {target}")
    # Lexical pre-check for intermediate symlink components (handles /var).
    reject_symlink_components(target.parent)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Re-check after mkdir: a symlink may have been planted during creation.
    reject_symlink_components(target.parent)
    writer = _write_confined if _DIRFD_CONFINEMENT else _write_path_based
    writer(target, content, mode=mode, parent_mode=parent_mode, verifier=verifier)


def atomic_write_bytes_at(
    dirfd: int,
    name: str,
    content: bytes,
    *,
    mode: int | None = 0o600,
) -> None:
    """D13 权威 primitive：在已钉住的目录 fd 内原子写入一个 basename。

    与 :func:`atomic_write_bytes` 共用同一 dirfd 写入核心，专供
    :func:`open_secure_directory` 返回的私有目录使用：写入永不重新解析路径，
    因此父目录被替换为符号链接也无法把字节带出目录。默认固定 ``0600`` 并显式
    纠正 umask 影响；``mode`` 携带任何组/其他用户权限位时拒绝。非 POSIX
    （无 *at() 语义）明确阻断，不允许路径拼接降级。
    """
    _require_secure_dir_support("dirfd 原子写入")
    if mode is not None and (not isinstance(mode, int) or isinstance(mode, bool) or mode & ~0o777 or mode & 0o077):
        raise ValueError("私有文件模式必须是 0000-0777 且不授予组/其他用户权限")
    if not stat.S_ISDIR(os.fstat(dirfd).st_mode):
        raise AtomicWriteError("写入锚点不是目录 fd")
    existing = None
    try:
        existing = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise AtomicWriteError(f"无法安全检查写入目标: {name}: {exc}") from exc
    if existing is not None and not stat.S_ISREG(existing.st_mode):
        raise AtomicWriteError(f"拒绝覆盖符号链接或非普通文件: {name}")
    _write_at(dirfd, name, content, mode=mode)


def atomic_write_text(
    path: str | os.PathLike[str],
    text: str,
    *,
    mode: int | None = None,
    parent_mode: int | None = None,
    encoding: str = "utf-8",
) -> None:
    """Atomically write *text* to *path* (see :func:`atomic_write_bytes`)."""
    atomic_write_bytes(path, text.encode(encoding), mode=mode, parent_mode=parent_mode)


def atomic_write_json(
    path: str | os.PathLike[str],
    payload: Any,
    *,
    mode: int | None = None,
    parent_mode: int | None = None,
    indent: int | None = 2,
    verifier: Callable[[Path], Any] | None = None,
) -> None:
    """Atomically write *payload* as JSON to *path* (see :func:`atomic_write_bytes`)."""
    data = json.dumps(
        payload, ensure_ascii=False, indent=indent, sort_keys=True, allow_nan=False,
    )
    atomic_write_bytes(
        path,
        (data + "\n").encode("utf-8"),
        mode=mode,
        parent_mode=parent_mode,
        verifier=verifier,
    )


#: D18 跨进程文件锁权威。锁语义在此一次定死，任何模块不得再自写
#: ``fcntl.flock`` / ``msvcrt.locking``：仓库内曾实测到 15 个文件各写一套，
#: 其中 ``life_ledger`` 在 POSIX 走 ``LOCK_SH`` 共享读、在 Windows 却退化成
#: ``msvcrt.LK_LOCK`` 排他锁；``bugx_docs_cloud_sync`` 竞争时按 mtime 强删
#: 他人锁文件，直接破坏互斥本身。
DEFAULT_LOCK_TIMEOUT_SECONDS = 30.0
_LOCK_RETRY_DELAY_SECONDS = 0.05
_LOCK_RETRY_DELAY_MAX_SECONDS = 0.5
_LOCK_BUSY_ERRNOS = frozenset(
    value for value in (
        getattr(errno, "EACCES", None), getattr(errno, "EAGAIN", None),
        getattr(errno, "EWOULDBLOCK", None), getattr(errno, "EBUSY", None),
    ) if value is not None
)

try:  # pragma: no cover - 平台差异
    import fcntl as _fcntl
except ImportError:
    _fcntl = None  # type: ignore[assignment]

try:  # pragma: no cover - 平台差异
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None  # type: ignore[assignment]


def _lock_attempt(descriptor: int, *, shared: bool) -> bool:
    """单次非阻塞尝试；返回 False 表示锁被他人持有，其他失败一律抛错。"""
    if _fcntl is not None:
        operation = _fcntl.LOCK_SH if shared else _fcntl.LOCK_EX
        try:
            _fcntl.flock(descriptor, operation | _fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in _LOCK_BUSY_ERRNOS:
                return False
            raise
        return True
    if _msvcrt is not None:  # pragma: no cover - Windows-only
        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            _msvcrt.locking(descriptor, _msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    raise LockBackendMissing("当前平台缺少 fcntl/msvcrt，拒绝无锁写入")


def _lock_release(descriptor: int) -> None:
    if _fcntl is not None:
        _fcntl.flock(descriptor, _fcntl.LOCK_UN)
    elif _msvcrt is not None:  # pragma: no cover - Windows-only
        os.lseek(descriptor, 0, os.SEEK_SET)
        _msvcrt.locking(descriptor, _msvcrt.LK_UNLCK, 1)


def supports_shared_file_lock() -> bool:
    """Return True when the current platform supports shared advisory file locks."""
    return _fcntl is not None


def sidecar_lock_path(path: str | os.PathLike[str]) -> Path:
    """Return the canonical hidden sidecar lock path for *path*."""
    target = Path(os.path.abspath(str(path)))
    return target.with_name(f".{target.name}.lock")


@contextmanager
def file_lock(
    path: str | os.PathLike[str],
    *,
    shared: bool = False,
    mode: str = "wait",
    timeout: float | None = None,
) -> Any:
    """Hold one cross-process advisory lock on *path* (the lock file itself).

    ``mode="wait"`` retries until ``timeout`` (default
    :data:`DEFAULT_LOCK_TIMEOUT_SECONDS`) and raises :class:`TimeoutError`;
    ``mode="try"`` makes one attempt and raises :class:`LockUnavailable`.  The
    lock file is never unlinked, because removing it lets a waiter lock a new
    inode while a holder still locks the old one.  Windows has no shared
    byte-range lock, so ``shared=True`` fails closed instead of degrading to
    an exclusive lock.
    """
    if mode not in ("wait", "try"):
        raise ValueError('file_lock mode 必须是 "wait" 或 "try"')
    target = Path(os.path.abspath(str(path)))
    try:
        reject_symlink_components(target.parent)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        reject_symlink_components(target.parent)
    except AtomicWriteError as exc:
        # 必须与「锁文件本身是符号链接」同类：站点普遍只捕 LockUnsupported 做
        # fail-closed 映射，父目录软链若抛裸 AtomicWriteError 会穿透成未分类异常。
        raise LockUnsupported(f"锁路径不安全: {exc}") from exc
    if target.is_symlink():
        raise LockUnsupported(f"拒绝使用符号链接作为锁文件: {target}")
    flags = os.O_RDWR | os.O_CREAT | _O_CLOEXEC | _O_NOFOLLOW
    try:
        descriptor = os.open(str(target), flags, 0o600)
    except OSError as exc:
        raise LockUnsupported(f"无法安全打开锁文件 {target}: {exc}") from exc
    acquired = False
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise LockUnsupported(f"锁目标不是普通文件: {target}")
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
        if _fcntl is None and _msvcrt is None:
            raise LockBackendMissing("当前平台缺少 fcntl/msvcrt，拒绝无锁写入")
        if shared and _fcntl is None:  # pragma: no cover - Windows-only
            raise LockUnsupported(
                "Windows 无共享区域锁原语，拒绝把共享锁降级为排他锁；"
                "该路径在 Windows 上必须改用其他串行化手段或明确不支持"
            )
        if _fcntl is None and os.fstat(descriptor).st_size == 0:
            # msvcrt 无法锁定 EOF 之后的字节：0 字节锁文件会让每次尝试都抛
            # OSError，被误判成「锁被别人占住」而空转到超时。补一字节即可，
            # 且必须在尝试之前——多个并发创建者写同一个字节是幂等的。
            os.lseek(descriptor, 0, os.SEEK_SET)
            os.write(descriptor, b"\0")
            os.fsync(descriptor)
            os.lseek(descriptor, 0, os.SEEK_SET)
        if mode == "try":
            if not _lock_attempt(descriptor, shared=shared):
                raise LockUnavailable(f"锁被占用: {target}")
            acquired = True
        else:
            limit = (DEFAULT_LOCK_TIMEOUT_SECONDS if timeout is None
                     else max(0.0, float(timeout)))
            deadline = time.monotonic() + limit
            delay = _LOCK_RETRY_DELAY_SECONDS
            while True:
                try:
                    if _lock_attempt(descriptor, shared=shared):
                        acquired = True
                        break
                except LockUnavailable:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"文件锁等待超时 {limit:.3g}s: {target}")
                time.sleep(min(delay, remaining))
                delay = min(delay * 2, _LOCK_RETRY_DELAY_MAX_SECONDS)
        yield target
    finally:
        if acquired or _fcntl is not None:
            try:
                _lock_release(descriptor)
            except OSError:
                pass
        os.close(descriptor)


def file_sha256(path: str | os.PathLike[str]) -> str | None:
    """Return hex SHA-256 of a regular file without following symlinks, or ``None`` if absent."""
    target = Path(os.path.abspath(str(path)))
    if target.is_symlink():
        raise AtomicWriteError(f"拒绝哈希符号链接目标: {target}")
    if not target.exists():
        return None
    reject_symlink_components(target.parent)
    flags = os.O_RDONLY | _O_CLOEXEC | _O_NOFOLLOW
    try:
        descriptor = os.open(str(target), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AtomicWriteError(f"无法安全读取文件哈希 {target}: {exc}") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise AtomicWriteError(f"哈希目标不是普通文件: {target}")
        digest = hashlib.sha256()
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(descriptor)


def atomic_write_if_sha256(
    path: str | os.PathLike[str],
    data: bytes,
    *,
    expected_sha256: str | None,
    mode: int | None = None,
    parent_mode: int | None = None,
    timeout: float | None = None,
) -> str:
    """Optimistic CAS atomic write: commit only when on-disk SHA-256 matches *expected_sha256*.

    Pass ``expected_sha256=None`` to require that the target file does not yet
    exist (create-only semantics). Returns the new hex SHA-256 digest on
    success; raises :class:`FileConflictError` without mutating *path* when a
    concurrent writer modified, created, or deleted the file.
    """
    target = Path(os.path.abspath(str(path)))
    normalized_expected = (
        None if expected_sha256 is None else str(expected_sha256).strip().lower()
    )
    with file_lock(sidecar_lock_path(target), shared=False, mode="wait", timeout=timeout):
        actual = file_sha256(target)
        if actual != normalized_expected:
            raise FileConflictError(
                f"文件发生并发修改冲突: {target} "
                f"(expected_sha256={normalized_expected}, actual_sha256={actual})",
                path=target,
                expected_sha256=normalized_expected,
                actual_sha256=actual,
            )
        atomic_write_bytes(target, data, mode=mode, parent_mode=parent_mode)
        return hashlib.sha256(data).hexdigest()


def atomic_write_text_if_sha256(
    path: str | os.PathLike[str],
    text: str,
    *,
    expected_sha256: str | None,
    mode: int | None = None,
    parent_mode: int | None = None,
    encoding: str = "utf-8",
    timeout: float | None = None,
) -> str:
    """Optimistic CAS atomic text write (see :func:`atomic_write_if_sha256`)."""
    return atomic_write_if_sha256(
        path,
        text.encode(encoding),
        expected_sha256=expected_sha256,
        mode=mode,
        parent_mode=parent_mode,
        timeout=timeout,
    )


def atomic_write_json_if_sha256(
    path: str | os.PathLike[str],
    payload: Any,
    *,
    expected_sha256: str | None,
    mode: int | None = None,
    parent_mode: int | None = None,
    indent: int | None = 2,
    timeout: float | None = None,
) -> str:
    """Optimistic CAS atomic JSON write (see :func:`atomic_write_if_sha256`)."""
    data = json.dumps(
        payload, ensure_ascii=False, indent=indent, sort_keys=True, allow_nan=False,
    )
    return atomic_write_if_sha256(
        path,
        (data + "\n").encode("utf-8"),
        expected_sha256=expected_sha256,
        mode=mode,
        parent_mode=parent_mode,
        timeout=timeout,
    )
