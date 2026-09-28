from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess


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


def test_gitignore_covers_env_files(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    shutil.copy2(ROOT / ".gitignore", repo / ".gitignore")
    names = [".env", "backend/app/resources/.env.local", ".env.production"]
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", *names],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.stdout.split() == names


def test_gitignore_covers_every_category_the_gates_reject(tmp_path: Path) -> None:
    check_worktree = _load_check_worktree()
    repo = _git_repo(tmp_path)
    shutil.copy2(ROOT / ".gitignore", repo / ".gitignore")
    names = [f"backend/app/resources/sample{suffix}" for suffix in sorted(check_worktree.FORBIDDEN_SUFFIXES)]
    names += [f"backend/app/resources/{name}" for name in sorted(check_worktree.FORBIDDEN_NAMES)]
    names += [f"backend/app/{part}/sample.txt" for part in sorted(check_worktree.FORBIDDEN_PARTS)]
    names += [
        f"backend/app/resources/workbench.{base}-{sidecar}"
        for base in ("sqlite3", "sqlite", "db")
        for sidecar in ("wal", "shm", "journal")
    ]
    for name in names:
        # Every such file is refused by the worktree gate and the release scan alike.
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
    shutil.copy2(ROOT / "scripts/verify.zsh", scripts / "verify.zsh")
    (tmp_path / "backend").mkdir()
    result = subprocess.run(
        ["zsh", str(scripts / "verify.zsh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "backend/.venv" in result.stderr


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


def test_verify_zsh_does_not_export_unread_disable_flags() -> None:
    verify = (ROOT / "scripts/verify.zsh").read_text(encoding="utf-8")
    assert "TIDEMARK_DISABLE_NETWORK" in verify
    for flag in (
        "TIDEMARK_DISABLE_SYSTEM_ACTIONS",
        "TIDEMARK_DISABLE_TERMINAL",
        "TIDEMARK_DISABLE_BROWSER",
        "TIDEMARK_DISABLE_MEDIA_TOOLS",
    ):
        assert flag not in verify, flag


def test_verify_covers_agents_md_gates_in_order() -> None:
    verify = (ROOT / "scripts/verify.zsh").read_text(encoding="utf-8")
    steps = [
        "-m pytest",
        "-m compileall",
        "scripts/test_backend_lifecycle.py",
        "scripts/test_swift_contracts.zsh",
        "scripts/build_app.zsh",
        "scripts/verify_app_bundle.zsh",
        "git diff --check",
        "scripts/check_worktree.py",
    ]
    positions = [verify.index(step) for step in steps]
    assert positions == sorted(positions)
    # build_app is the release build gate; verify does not run it twice or
    # repeat the caches each entry point already sets up.
    assert "swift build" not in verify
    assert "CLANG_MODULE_CACHE_PATH" not in verify
    builder = (ROOT / "scripts/build_app.zsh").read_text(encoding="utf-8")
    assert 'swift build --package-path "$macos_dir" -c release' in builder
    for entry in (builder, (ROOT / "scripts/test_swift_contracts.zsh").read_text(encoding="utf-8")):
        assert "CLANG_MODULE_CACHE_PATH" in entry and "SWIFTPM_MODULECACHE_OVERRIDE" in entry


def test_build_app_creates_build_dir_before_its_temp_dir() -> None:
    builder = (ROOT / "scripts/build_app.zsh").read_text(encoding="utf-8")
    assert builder.index('mkdir -p "$build_parent"') < builder.index('mktemp -d "$build_parent/')


def test_bundle_scan_predicates_catch_poisoned_contents(tmp_path: Path) -> None:
    app = tmp_path / "Tidemark.app"
    planted = app / "Contents" / "Resources" / "Backend" / "app" / "__pycache__" / "main.pyc"
    planted.parent.mkdir(parents=True)
    planted.write_bytes(b"\0")
    (app / "Contents" / "Resources" / "credentials.json").write_text("{}", encoding="utf-8")
    pycache = subprocess.run(
        [
            "find",
            str(app),
            "(",
            "-type",
            "d",
            "-name",
            "__pycache__",
            "-o",
            "-type",
            "f",
            "-name",
            "*.pyc",
            ")",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    secrets = subprocess.run(
        [
            "find",
            str(app),
            "(",
            "-name",
            "credentials.json",
            "-o",
            "-name",
            ".env",
            "-o",
            "-name",
            "*.sqlite",
            "-o",
            "-name",
            "*.sqlite3",
            "-o",
            "-name",
            "*.db",
            ")",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "__pycache__" in pycache.stdout
    assert "credentials.json" in secrets.stdout
    shared = (ROOT / "scripts/reject_if_found.zsh").read_text(encoding="utf-8")
    assert "reject_if_found()" in shared
    assert "reject_release_content()" in shared
    assert "find" in shared and "exit 1" in shared
    assert "__pycache__" in shared and "*.pyc" in shared
    assert "credentials.json" in shared
    assert "*.sqlite3" in shared
    assert " -name '.env' " in shared
    for relative in ("scripts/build_app.zsh", "scripts/verify_app_bundle.zsh"):
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert "reject_release_content" in text
        assert "reject_if_found.zsh" in text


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
    secret = _source_reject_script(
        "reject_release_content",
        str(app.parent),
        "logs",
        "bytecode",
        "secrets-msg",
        "private-msg",
    )
    assert secret.returncode == 1
    assert "secrets-msg" in secret.stderr

    for name in (".env", ".env.local", ".env.production"):
        bundle = tmp_path / f"Env{name}.app" / "Contents" / "Resources"
        bundle.mkdir(parents=True)
        (bundle / name).write_text("PASSWORD=hunter2\n", encoding="utf-8")
        env_file = _source_reject_script(
            "reject_release_content",
            str(bundle.parent.parent),
            "logs",
            "bytecode",
            "secrets-msg",
            "private-msg",
        )
        assert env_file.returncode == 1, name
        assert "secrets-msg" in env_file.stderr, name

    private = tmp_path / "Private.app"
    private.mkdir()
    (private / "note.txt").write_text("path /Users/example\n", encoding="utf-8")
    leaked = _source_reject_script(
        "reject_release_content",
        str(private),
        "logs",
        "bytecode",
        "secrets-msg",
        "private-msg",
    )
    assert leaked.returncode == 1
    assert "private-msg" in leaked.stderr

    clean = tmp_path / "Clean.app"
    clean.mkdir()
    (clean / "note.txt").write_text("public\n", encoding="utf-8")
    ok = _source_reject_script(
        "reject_release_content",
        str(clean),
        "logs",
        "bytecode",
        "secrets-msg",
        "private-msg",
    )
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
    result = _source_reject_script(
        "reject_release_content",
        str(app),
        "logs",
        "bytecode",
        "secrets-msg",
        "private-msg",
        path_prefix=bin_dir,
    )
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
        staged = subprocess.run(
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
        assert staged.returncode == 0, staged.stderr
        planted = app / "Contents/Resources/Backend/app/resources" / name
        assert not planted.exists(), name
        # The scan still refuses the file wherever it comes from.
        planted.parent.mkdir(parents=True, exist_ok=True)
        planted.write_bytes(b"\x00fake\x00")
        result = _source_reject_script(
            "reject_release_content",
            str(app),
            "logs",
            "bytecode",
            "secrets-msg",
            "private-msg",
        )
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


def _scan(app: Path) -> subprocess.CompletedProcess[str]:
    return _source_reject_script(
        "reject_release_content",
        str(app),
        "logs-msg",
        "bytecode",
        "secrets-msg",
        "private-msg",
    )


def test_backend_staging_ships_only_modules_and_policy_resources(tmp_path: Path) -> None:
    check_worktree = _load_check_worktree()
    assert set(_MEDIA_SUFFIXES) <= check_worktree.FORBIDDEN_SUFFIXES
    source = tmp_path / "app"
    (source / "resources" / ".claude").mkdir(parents=True)
    (source / "__init__.py").write_text("", encoding="utf-8")
    (source / "resources" / "default_note_policy.md").write_text("policy\n", encoding="utf-8")
    for name in _POISONED_RESOURCES:
        (source / "resources" / name).write_bytes(b"\x00fake\x00")
    app = tmp_path / "Tidemark.app"
    staged = _stage(source, app)
    assert staged.returncode == 0, staged.stderr
    resources = app / "Contents/Resources/Backend/app/resources"
    assert (resources / "default_note_policy.md").read_text(encoding="utf-8") == "policy\n"
    shipped = sorted(str(path.relative_to(resources)) for path in resources.rglob("*") if path.is_file())
    # Only Markdown rules ship; agent notes that are Markdown are the scan's job.
    assert shipped == ["CLAUDE.local.md", "CLAUDE.md", "default_note_policy.md"]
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
    (resources / "Backend/app/resources/default_note_policy.md").write_text("policy\n", encoding="utf-8")
    (resources / "Tidemark.icns").write_bytes(b"icns\x00")
    icon = resources / "Tidemark_TidemarkApp.bundle/Assets.xcassets/MenuBarIcon.imageset/MenuBarIcon.png"
    icon.parent.mkdir(parents=True)
    icon.write_bytes(b"\x89PNG\x00")
    ok = _scan(clean)
    assert ok.returncode == 0, ok.stderr
