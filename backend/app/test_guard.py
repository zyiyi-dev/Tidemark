from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import socket

_network_guard_installed = False
_original_connect = socket.socket.connect
_original_connect_ex = socket.socket.connect_ex


def _forbidden_isolation_roots() -> set[Path]:
    home = Path.home().resolve()
    candidates = [
        Path("/"),
        Path("/tmp"),
        Path("/private/tmp"),
        Path("/var"),
        Path("/private/var"),
        Path("/Users"),
        Path("/etc"),
        Path("/private/etc"),
        home,
        home / "Library",
        home / "Library" / "Application Support",
        home / "Library" / "Logs",
    ]
    roots: set[Path] = set()
    for item in candidates:
        try:
            roots.add(item.resolve())
        except OSError:
            roots.add(item)
    return roots


def require_isolated_path(path: Path) -> Path:
    """测试模式下拒绝访问本次测试根目录之外的路径。"""
    if os.environ.get("TIDEMARK_TEST_MODE", "").strip() != "1":
        return path
    raw_root = os.environ.get("TIDEMARK_TEST_ROOT", "").strip()
    if not raw_root:
        raise RuntimeError("测试模式缺少 TIDEMARK_TEST_ROOT")
    root = Path(raw_root).resolve(strict=True)
    if root == root.parent or root in _forbidden_isolation_roots():
        raise RuntimeError("测试隔离根目录不能是文件系统根、共享临时目录或用户主目录")
    candidate = path.resolve(strict=False)
    if candidate != root and root not in candidate.parents:
        raise RuntimeError(f"测试路径越过隔离根目录：{candidate}")
    return candidate


def _is_loopback_connect_target(address: object) -> bool:
    host = address[0] if isinstance(address, tuple) and address else address
    try:
        return ipaddress.ip_address(str(host)).is_loopback
    except ValueError:
        return str(host).lower() in {"localhost"}


def _guarded_connect(original):
    def connect(self, address):
        if self.family == socket.AF_UNIX or _is_loopback_connect_target(address):
            return original(self, address)
        host = address[0] if isinstance(address, tuple) and address else address
        raise RuntimeError(f"测试模式禁止真实网络：{host}")

    return connect


def install_test_network_guard() -> None:
    """Block non-loopback TCP when tests request network isolation."""
    global _network_guard_installed
    if _network_guard_installed:
        return
    if os.environ.get("TIDEMARK_TEST_MODE", "").strip() != "1":
        return
    if os.environ.get("TIDEMARK_DISABLE_NETWORK", "").strip() != "1":
        return

    socket.socket.connect = _guarded_connect(_original_connect)  # type: ignore[method-assign]
    socket.socket.connect_ex = _guarded_connect(_original_connect_ex)  # type: ignore[method-assign]
    _network_guard_installed = True
