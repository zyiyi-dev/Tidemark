from __future__ import annotations

import atexit
import os
from pathlib import Path
import shutil
import tempfile

from app.test_guard import install_test_network_guard


def _ensure_isolated_test_env() -> None:
    if os.environ.get("TIDEMARK_TEST_MODE", "").strip() != "1":
        root = Path(tempfile.mkdtemp(prefix="tidemark-pytest-"))
        (root / "data").mkdir()
        (root / "vault").mkdir()
        os.environ["TIDEMARK_TEST_MODE"] = "1"
        os.environ["TIDEMARK_TEST_ROOT"] = str(root)
        os.environ.setdefault("TIDEMARK_DATA_DIR", str(root / "data"))
        os.environ.setdefault("TIDEMARK_VAULT_PATH", str(root / "vault"))
        os.environ.setdefault("TIDEMARK_MODELS_DIR", str(root / "models"))
        atexit.register(shutil.rmtree, root, True)
    elif not os.environ.get("TIDEMARK_TEST_ROOT", "").strip():
        raise RuntimeError("测试模式缺少 TIDEMARK_TEST_ROOT")
    os.environ.setdefault("TIDEMARK_DISABLE_NETWORK", "1")
    # The App always sends a note language; tests stand in for it with Chinese.
    os.environ.setdefault("TIDEMARK_NOTE_LANGUAGE", "zh")
    install_test_network_guard()


_ensure_isolated_test_env()
