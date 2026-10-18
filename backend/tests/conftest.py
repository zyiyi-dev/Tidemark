from __future__ import annotations

import atexit
import os
from pathlib import Path
import shutil
import sys
import tempfile

import pytest


def _ensure_isolated_test_env() -> None:
    if os.environ.get("TIDEMARK_TEST_MODE", "").strip() != "1":
        # Run without scripts/test_backend.zsh (plain pytest, an editor's test
        # button): build the same isolated root here, bytecode included.
        root = Path(tempfile.mkdtemp(prefix="tidemark-pytest-"))
        (root / "data").mkdir()
        (root / "vault").mkdir()
        os.environ["TIDEMARK_TEST_MODE"] = "1"
        os.environ["TIDEMARK_TEST_ROOT"] = str(root)
        os.environ.setdefault("TIDEMARK_DATA_DIR", str(root / "data"))
        os.environ.setdefault("TIDEMARK_VAULT_PATH", str(root / "vault"))
        os.environ.setdefault("TIDEMARK_MODELS_DIR", str(root / "models"))
        if not sys.pycache_prefix:
            sys.pycache_prefix = str(root / "pycache")
            os.environ["PYTHONPYCACHEPREFIX"] = sys.pycache_prefix
        atexit.register(shutil.rmtree, root, True)
    elif not os.environ.get("TIDEMARK_TEST_ROOT", "").strip():
        raise RuntimeError("测试模式缺少 TIDEMARK_TEST_ROOT")
    os.environ.setdefault("TIDEMARK_DISABLE_NETWORK", "1")
    # The App always sends a note language; tests stand in for it with Chinese.
    os.environ.setdefault("TIDEMARK_NOTE_LANGUAGE", "zh")
    # Imported only now, so the app's bytecode follows the prefix set above.
    from app.test_guard import install_test_network_guard

    install_test_network_guard()


_ensure_isolated_test_env()


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    # A worker started by a test accepts only paths under the test root, so
    # tmp_path has to live there too.
    if config.option.basetemp is None:
        config.option.basetemp = str(Path(os.environ["TIDEMARK_TEST_ROOT"]) / "pytest")
