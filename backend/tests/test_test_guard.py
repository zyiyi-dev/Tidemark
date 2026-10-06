from pathlib import Path

import pytest

from app.test_guard import require_isolated_path


def test_guard_rejects_paths_outside_test_root(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TIDEMARK_TEST_MODE", "1")
    monkeypatch.setenv("TIDEMARK_TEST_ROOT", str(tmp_path))
    assert require_isolated_path(tmp_path / "data") == tmp_path / "data"
    with pytest.raises(RuntimeError, match="隔离根目录"):
        require_isolated_path(tmp_path.parent / "real-vault")


def test_guard_rejects_root_home_and_shared_tmp_as_test_root(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TIDEMARK_TEST_MODE", "1")
    monkeypatch.setenv("TIDEMARK_TEST_ROOT", "/")
    with pytest.raises(RuntimeError, match="文件系统根"):
        require_isolated_path(Path("/etc/passwd"))
    monkeypatch.setenv("TIDEMARK_TEST_ROOT", str(Path.home()))
    with pytest.raises(RuntimeError, match="用户主目录"):
        require_isolated_path(Path.home() / "Documents")
    monkeypatch.setenv("TIDEMARK_TEST_ROOT", "/tmp")
    with pytest.raises(RuntimeError, match="共享临时目录"):
        require_isolated_path(tmp_path)


def test_guard_rejects_symlink_escape_and_dotdot(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TIDEMARK_TEST_MODE", "1")
    monkeypatch.setenv("TIDEMARK_TEST_ROOT", str(tmp_path))
    outside = tmp_path.parent / "outside-secret"
    outside.write_text("nope", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(outside)
    with pytest.raises(RuntimeError, match="隔离根目录"):
        require_isolated_path(link)
    with pytest.raises(RuntimeError, match="隔离根目录"):
        require_isolated_path(tmp_path / ".." / outside.name)


def test_guard_requires_test_root(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TIDEMARK_TEST_MODE", "1")
    monkeypatch.delenv("TIDEMARK_TEST_ROOT", raising=False)
    with pytest.raises(RuntimeError, match="TIDEMARK_TEST_ROOT"):
        require_isolated_path(tmp_path)


def test_network_guard_blocks_public_tcp(monkeypatch) -> None:
    import socket

    from app.test_guard import install_test_network_guard

    monkeypatch.setenv("TIDEMARK_TEST_MODE", "1")
    monkeypatch.setenv("TIDEMARK_DISABLE_NETWORK", "1")
    install_test_network_guard()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(RuntimeError, match="禁止真实网络"):
            sock.connect(("8.8.8.8", 443))
    finally:
        sock.close()
