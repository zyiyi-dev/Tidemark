from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]


def _load_check_worktree():
    spec = importlib.util.spec_from_file_location(
        "tidemark_check_worktree",
        ROOT / "scripts/check_worktree.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
    return repo


def test_check_worktree_detects_secret_in_yaml_and_env(tmp_path: Path) -> None:
    check_worktree = _load_check_worktree()
    repo = _git_repo(tmp_path)
    leaked = "sk-" + "live-" + ("a" * 24)
    (repo / "ci.yml").write_text(f"token: {leaked}\n", encoding="utf-8")
    (repo / "settings.toml").write_text("XAI_API_KEY=" + "xai-" + ("b" * 24) + "\n", encoding="utf-8")
    (repo / "firecrawl.md").write_text("key " + "fc-" + ("c" * 32) + "\n", encoding="utf-8")
    (repo / "docs.md").write_text("FIRECRAWL_API_KEY=" + "fc-test-" + ("d" * 24) + "\n", encoding="utf-8")
    errors = "\n".join(check_worktree.collect_errors(repo))
    assert "ci.yml: 疑似包含 API Key" in errors
    assert "settings.toml: 疑似包含 API Key" in errors
    assert "firecrawl.md: 疑似包含 API Key" in errors
    assert "docs.md" not in errors


def test_check_worktree_rejects_personal_paths_without_echoing_them(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    (repo / ".gitignore").write_text("ignored.md\n", encoding="utf-8")
    home = "/" + "Users/"
    (repo / "ignored.md").write_text(home + "Ignored/history", encoding="utf-8")
    (repo / "tracked.md").write_text("ok\n" * 80_000 + f"path={home}Alex\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.md"], cwd=repo, check=True)
    cases = {
        "long.md": "prefix-" * 60_000 + f" {home}Worker/item",
        "job.py": f'vault = "{home}Ada Lovelace/My Notes"',
        "notes.md": f"位置：{home}小明/笔记.md",
        "folder.md": f'"{home}小明 张/My Notes"',
        "preview.mdc": f"<file://{home}Ada%20Lovelace/Notes>",
        "worker.yml": f"link: file://localhost{home}dev/Desktop",
        "Localizable.strings": f'"note" = "{home}worker/Private";',
        "untracked.txt": f"web https://example.org/Users/me then {home}local",
    }
    for name, value in cases.items():
        (repo / name).write_text(value + "\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/check_worktree.py"), str(repo)],
        check=False, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 1 and not result.stdout
    assert set(result.stderr.splitlines()) == {
        "tracked.md:80001: 私人主目录路径",
        *(f"{path}:1: 私人主目录路径" for path in cases),
    }


def test_check_worktree_keeps_portable_examples_and_web_routes(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    prefix = "/" + "Users/"
    examples = [
        "~", "~/Library/Logs", "~" + prefix + "public", "$HOME/Documents", prefix, prefix + "Shared/public",
        '"' + prefix + 'Shared"',
        prefix + "<username>/file", prefix + "$USER/Documents", "." + prefix + "sam",
        "/opt" + prefix + "sam", "https://example.org" + prefix + "sam",
        "[go](https://example.org/?to=" + prefix + "sam)",
    ]
    (repo / "guide.md").write_text("\n".join(examples) + "\n", encoding="utf-8")
    assert _load_check_worktree().collect_errors(repo) == []


def test_check_worktree_rejects_env_files_whatever_they_hold(tmp_path: Path) -> None:
    check_worktree = _load_check_worktree()
    repo = _git_repo(tmp_path)
    resources = repo / "backend" / "app" / "resources"
    resources.mkdir(parents=True)
    (repo / ".env").write_text("PASSWORD=hunter2\n", encoding="utf-8")
    (resources / ".env.local").write_text("PASSWORD=hunter2\n", encoding="utf-8")
    (repo / ".env.production").write_text("DEBUG=0\n", encoding="utf-8")
    (repo / ".envrc").write_text("layout python\n", encoding="utf-8")
    errors = "\n".join(check_worktree.collect_errors(repo))
    assert "禁止追踪的运行数据：.env\n" in errors + "\n"
    assert "禁止追踪的运行数据：backend/app/resources/.env.local" in errors
    assert "禁止追踪的运行数据：.env.production" in errors
    assert ".envrc" not in errors


def test_gitignore_covers_every_category_the_gates_reject(tmp_path: Path) -> None:
    check_worktree = _load_check_worktree()
    repo = _git_repo(tmp_path)
    shutil.copy2(ROOT / ".gitignore", repo / ".gitignore")
    names = [f"backend/app/resources/sample{suffix}" for suffix in sorted(check_worktree.FORBIDDEN_SUFFIXES)]
    names += [f"backend/app/resources/{name}" for name in sorted(check_worktree.FORBIDDEN_NAMES)]
    names += [f"backend/app/{part}/sample.txt" for part in sorted(check_worktree.FORBIDDEN_PARTS)]
    names += [".env", "backend/app/resources/.env.local", ".env.production"]
    names += [
        f"backend/app/resources/workbench.{base}-{sidecar}"
        for base in ("sqlite3", "sqlite", "db")
        for sidecar in ("wal", "shm", "journal")
    ]
    for name in names:
        # Every such file is refused by the worktree gate.
        assert check_worktree.is_forbidden(repo / name, Path(name)), name
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", *names],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert sorted(result.stdout.split()) == sorted(names)


def test_check_worktree_rejects_credentials_json_and_sqlite(tmp_path: Path) -> None:
    check_worktree = _load_check_worktree()
    repo = _git_repo(tmp_path)
    (repo / "credentials.json").write_text('{"api_key":"not-an-openai-key"}\n', encoding="utf-8")
    (repo / "workbench.sqlite").write_bytes(b"sqlite")
    errors = "\n".join(check_worktree.collect_errors(repo))
    assert "禁止追踪的运行数据：credentials.json" in errors
    assert "禁止追踪的运行数据：workbench.sqlite" in errors


def test_check_worktree_scans_test_trees_except_synthetic_test_keys(tmp_path: Path) -> None:
    check_worktree = _load_check_worktree()
    repo = _git_repo(tmp_path)
    leaked = "sk-" + "live-" + ("a" * 24)
    synthetic = "sk-" + "test-" + ("b" * 24)
    (repo / "backend" / "tests").mkdir(parents=True)
    (repo / "macos" / "Tests").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "backend" / "tests" / "test_redact.py").write_text(f"KEY = {leaked!r}\n", encoding="utf-8")
    (repo / "backend" / "tests" / "test_synthetic.py").write_text(f"KEY = {synthetic!r}\n", encoding="utf-8")
    (repo / "macos" / "Tests" / "main.swift").write_text(f'let secret = "{leaked}"\n', encoding="utf-8")
    (repo / "scripts" / "leak.yml").write_text(f"token: {leaked}\n", encoding="utf-8")
    errors = "\n".join(check_worktree.collect_errors(repo))
    assert "backend/tests/test_redact.py: 疑似包含 API Key" in errors
    assert "macos/Tests/main.swift: 疑似包含 API Key" in errors
    assert "scripts/leak.yml: 疑似包含 API Key" in errors
    assert "test_synthetic.py" not in errors


def test_check_worktree_allows_documented_test_keys_and_catches_trailing_space(
    tmp_path: Path,
) -> None:
    check_worktree = _load_check_worktree()
    repo = _git_repo(tmp_path)
    (repo / "ok.py").write_text('API_KEY = "sk-test-abcdefghijklmnopqrstuvwxyz"\n', encoding="utf-8")
    (repo / "notes.md").write_text("title \n", encoding="utf-8")
    errors = check_worktree.collect_errors(repo)
    assert errors == ["notes.md:1: 行尾空白"]


def test_verify_zsh_fails_closed_without_venv(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("verify.zsh", "test_backend.zsh"):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)
    (tmp_path / "backend").mkdir()
    result = subprocess.run(
        ["zsh", str(scripts / "verify.zsh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "backend/.venv" in result.stderr


def test_backend_test_script_runs_only_pytest_in_a_removed_isolated_root(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(ROOT / "scripts/test_backend.zsh", scripts / "test_backend.zsh")
    python = tmp_path / "backend/.venv/bin/python"
    python.parent.mkdir(parents=True)
    record = tmp_path / "calls.txt"
    python.write_text(
        "#!/bin/zsh\n"
        f'print -r -- "$TIDEMARK_TEST_ROOT|$TIDEMARK_TEST_MODE|$TIDEMARK_DISABLE_NETWORK|$PYTHONPYCACHEPREFIX|$*" >> "{record}"\n'
        '[[ -d "$TIDEMARK_DATA_DIR" && -d "$TIDEMARK_VAULT_PATH/.obsidian" && -d "$TIDEMARK_VAULT_PATH/待归类" ]]\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    result = subprocess.run(
        ["zsh", str(scripts / "test_backend.zsh"), "tests/test_video_downloader.py", "-k", "cache"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    (call,) = record.read_text(encoding="utf-8").splitlines()
    root, mode, network, pycache, arguments = call.split("|")
    assert (mode, network) == ("1", "1")
    assert pycache.startswith(root)
    assert arguments.startswith("-m pytest") and arguments.endswith("tests/test_video_downloader.py -k cache")
    assert not Path(root).exists()


def test_plain_pytest_keeps_tmp_path_and_caches_in_its_own_removed_root(tmp_path: Path) -> None:
    backend = tmp_path / "backend"
    (backend / "tests").mkdir(parents=True)
    shutil.copy2(ROOT / "backend/pytest.ini", backend / "pytest.ini")
    shutil.copy2(ROOT / "backend/tests/conftest.py", backend / "tests/conftest.py")
    (backend / "tests/test_probe.py").write_text(
        "import os\n"
        "from pathlib import Path\n\n\n"
        "def test_tmp_path_is_inside_the_test_root(tmp_path):\n"
        "    assert Path(os.environ['TIDEMARK_TEST_ROOT']) in tmp_path.parents\n",
        encoding="utf-8",
    )
    temp = tmp_path / "temp"
    temp.mkdir()
    # As if run from a terminal or an editor: none of the script's variables.
    env = {key: value for key, value in os.environ.items() if not key.startswith("TIDEMARK_")}
    env.pop("PYTHONPYCACHEPREFIX", None)
    env |= {"TMPDIR": str(temp), "PYTHONPATH": str(ROOT / "backend")}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"],
        cwd=backend,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # pytest compiles conftest.py before it can move the cache; nothing else stays.
    left = {path.relative_to(backend).as_posix() for path in backend.rglob("*")}
    assert {path for path in left if not path.startswith("tests/__pycache__/conftest.")} == {
        "pytest.ini",
        "tests",
        "tests/conftest.py",
        "tests/test_probe.py",
        "tests/__pycache__",
    }
    assert list(temp.iterdir()) == []


def test_swift_source_gate_fails_closed_when_grep_errors(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(ROOT / "scripts/test_swift_contracts.zsh", scripts / "test_swift_contracts.zsh")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    grep = bin_dir / "grep"
    grep.write_text("#!/bin/zsh\nexit 2\n", encoding="utf-8")
    grep.chmod(0o755)
    result = subprocess.run(
        ["zsh", str(scripts / "test_swift_contracts.zsh")],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        check=False,
    )
    assert result.returncode == 1
    assert "Swift 源码规则扫描失败" in result.stderr


def _source_reject_script(*arguments: str, path_prefix: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["REJECT_SCAN_FAIL"] = "内容扫描失败"
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}{os.pathsep}{env.get('PATH', '')}"
    return subprocess.run(
        [
            "zsh",
            "-c",
            'set -euo pipefail; source "$1"; shift; "$@"',
            "zsh",
            str(ROOT / "scripts/reject_if_found.zsh"),
            *arguments,
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _stage(source: Path, app: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "zsh",
            "-c",
            'set -euo pipefail; source "$1"; stage_backend_package "$2" "$3"',
            "zsh",
            str(ROOT / "scripts/stage_backend_package.zsh"),
            str(source),
            str(app / "Contents/Resources/Backend/app"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _scan(app: Path, path_prefix: Path | None = None) -> subprocess.CompletedProcess[str]:
    return _source_reject_script(
        "reject_release_content",
        str(app),
        "logs-msg",
        "bytecode",
        "secrets-msg",
        "private-msg",
        path_prefix=path_prefix,
    )


def test_reject_if_found_fails_closed_when_find_errors(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    find = bin_dir / "find"
    find.write_text("#!/bin/zsh\nexit 2\n", encoding="utf-8")
    find.chmod(0o755)
    result = _source_reject_script(
        "reject_if_found",
        "发现禁止文件",
        str(tmp_path),
        "-name",
        "nope",
        path_prefix=bin_dir,
    )
    assert result.returncode == 1
    assert "内容扫描失败" in result.stderr
    assert "发现禁止文件" not in result.stderr


def test_release_content_scan_uses_caller_messages(tmp_path: Path) -> None:
    app = tmp_path / "App.app" / "Contents"
    app.mkdir(parents=True)
    (app / "credentials.json").write_text("{}\n", encoding="utf-8")
    secret = _scan(app.parent)
    assert secret.returncode == 1
    assert "secrets-msg" in secret.stderr

    for name in (".env", ".env.local", ".env.production"):
        bundle = tmp_path / f"Env{name}.app" / "Contents" / "Resources"
        bundle.mkdir(parents=True)
        (bundle / name).write_text("PASSWORD=hunter2\n", encoding="utf-8")
        env_file = _scan(bundle.parent.parent)
        assert env_file.returncode == 1, name
        assert "secrets-msg" in env_file.stderr, name

    private = tmp_path / "Private.app"
    private.mkdir()
    (private / "note.txt").write_text("path /" + "Users/example\n", encoding="utf-8")
    leaked = _scan(private)
    assert leaked.returncode == 1
    assert "private-msg" in leaked.stderr

    clean = tmp_path / "Clean.app"
    clean.mkdir()
    (clean / "note.txt").write_text("public\n", encoding="utf-8")
    ok = _scan(clean)
    assert ok.returncode == 0
    assert ok.stderr == ""


def test_release_content_scan_fails_closed_when_grep_errors(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    grep = bin_dir / "grep"
    grep.write_text("#!/bin/zsh\nexit 2\n", encoding="utf-8")
    grep.chmod(0o755)
    app = tmp_path / "empty.app"
    app.mkdir()
    result = _scan(app, path_prefix=bin_dir)
    assert result.returncode == 1
    assert "内容扫描失败" in result.stderr
    assert "private-msg" not in result.stderr


def test_release_content_scan_rejects_ignored_keys_and_sqlite_sidecars(tmp_path: Path) -> None:
    check_worktree = _load_check_worktree()
    key_suffixes = {".key", ".pem", ".p12", ".mobileprovision"}
    assert key_suffixes <= check_worktree.FORBIDDEN_SUFFIXES
    names = [f"signing{suffix}" for suffix in sorted(key_suffixes)] + [
        f"workbench.{base}-{sidecar}"
        for base in ("sqlite3", "sqlite", "db")
        for sidecar in ("wal", "shm", "journal")
    ]
    for name in names:
        source = tmp_path / name / "app"
        (source / "resources").mkdir(parents=True)
        (source / "__init__.py").write_text("", encoding="utf-8")
        (source / "resources" / name).write_bytes(b"\x00fake\x00")
        if not name.startswith(("workbench.db-", "workbench.sqlite-")):
            # The worktree gate never sees these: Git ignores them.
            ignored = subprocess.run(
                ["git", "check-ignore", "--no-index", "-q", f"backend/app/resources/{name}"],
                cwd=ROOT,
                check=False,
            )
            assert ignored.returncode == 0, name
        app = tmp_path / name / "Tidemark.app"
        staged = _stage(source, app)
        assert staged.returncode == 0, staged.stderr
        planted = app / "Contents/Resources/Backend/app/resources" / name
        assert not planted.exists(), name
        # The scan still refuses the file wherever it comes from.
        planted.parent.mkdir(parents=True, exist_ok=True)
        planted.write_bytes(b"\x00fake\x00")
        result = _scan(app)
        assert result.returncode == 1, name
        assert "secrets-msg" in result.stderr, name


# Runtime media, rotated logs, agent state and Finder metadata. Git ignores
# them, so only the staging boundary and the bundle scan keep them out.
_MEDIA_SUFFIXES = (".wav", ".mp3", ".mp4", ".mov", ".m4a", ".webm")
_POISONED_RESOURCES = (
    *(f"capture{suffix}" for suffix in _MEDIA_SUFFIXES),
    "worker.log.1",
    ".DS_Store",
    ".claude/context.md",
    "CLAUDE.md",
    "CLAUDE.local.md",
)


def test_backend_staging_ships_only_modules_and_policy_resources(tmp_path: Path) -> None:
    check_worktree = _load_check_worktree()
    assert set(_MEDIA_SUFFIXES) <= check_worktree.FORBIDDEN_SUFFIXES
    source = tmp_path / "app"
    (source / "resources" / ".claude").mkdir(parents=True)
    (source / "__init__.py").write_text("", encoding="utf-8")
    (source / "resources" / "note_policy.md").write_text("policy\n", encoding="utf-8")
    for name in _POISONED_RESOURCES:
        (source / "resources" / name).write_bytes(b"\x00fake\x00")
    app = tmp_path / "Tidemark.app"
    staged = _stage(source, app)
    assert staged.returncode == 0, staged.stderr
    resources = app / "Contents/Resources/Backend/app/resources"
    assert (resources / "note_policy.md").read_text(encoding="utf-8") == "policy\n"
    shipped = sorted(str(path.relative_to(resources)) for path in resources.rglob("*") if path.is_file())
    # Only Markdown rules ship; agent notes that are Markdown are the scan's job.
    assert shipped == ["CLAUDE.local.md", "CLAUDE.md", "note_policy.md"]
    assert _scan(app).returncode == 1


def test_release_content_scan_rejects_poisoned_resources(tmp_path: Path) -> None:
    for name in _POISONED_RESOURCES:
        app = tmp_path / name.replace("/", "_") / "Tidemark.app"
        planted = app / "Contents/Resources/Backend/app/resources" / name
        planted.parent.mkdir(parents=True)
        planted.write_bytes(b"\x00fake\x00")
        result = _scan(app)
        assert result.returncode == 1, name
        assert "logs-msg" in result.stderr, name

    clean = tmp_path / "Clean" / "Tidemark.app"
    resources = clean / "Contents" / "Resources"
    (resources / "Backend/app/resources").mkdir(parents=True)
    (resources / "Backend/app/resources/note_policy.md").write_text("policy\n", encoding="utf-8")
    (resources / "Tidemark.icns").write_bytes(b"icns\x00")
    icon = resources / "Tidemark_TidemarkApp.bundle/Assets.xcassets/MenuBarIcon.imageset/MenuBarIcon.png"
    icon.parent.mkdir(parents=True)
    icon.write_bytes(b"\x89PNG\x00")
    ok = _scan(clean)
    assert ok.returncode == 0, ok.stderr
