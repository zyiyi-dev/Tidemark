from pathlib import Path
import os
import select
import shutil
import signal
import subprocess
import sys
import time

import pytest


ROOT = Path(__file__).resolve().parents[2]


def test_native_launcher_uses_private_bootstrap_and_owns_child() -> None:
    source = (ROOT / "macos/Sources/TidemarkApp/BackendService.swift").read_text(encoding="utf-8")
    assert "Int.random" in source
    assert "sessionToken" in source
    assert "startupProofSecret" in source
    assert "for _ in 0..<3" in source
    assert "api.ready(startupProofSecret:" in source
    assert "child.standardInput = controlPipe" in source
    assert "ownership = .owned" in source
    assert "stopOwnedService" in source
    assert "hasManagedProcess" in source
    assert "processGroupID" in source
    assert "lifecycleGeneration" in source
    assert "BackendProcessStopper" in source
    assert "Darwin.kill(-processGroup" in source
    assert "SIGKILL" in source
    assert 'environment["PYTHONDONTWRITEBYTECODE"] = "1"' in source
    assert "TidemarkBackendPath" not in source

    launcher = (ROOT / "backend/run.py").read_text(encoding="utf-8")
    assert "os.setsid()" in launcher
    assert "sys.dont_write_bytecode = True" in launcher
    assert launcher.index("_isolate_process_group()") < launcher.index("_bootstrap_from_parent()")
    assert launcher.index("    _bootstrap_from_parent()") < launcher.index("    _start_parent_watch()")


def test_worker_never_writes_bytecode_next_to_bundled_sources(tmp_path: Path) -> None:
    """__pycache__ inside the App bundle invalidates its code signature."""
    backend = tmp_path / "Backend"
    app = backend / "app"
    app.mkdir(parents=True)
    shutil.copy2(ROOT / "backend/run.py", backend / "run.py")
    shutil.copy2(ROOT / "backend/app/__init__.py", app / "__init__.py")
    shutil.copy2(ROOT / "backend/app/redaction.py", app / "redaction.py")

    # Empty stdin makes the bootstrap fail immediately; the point is only that
    # importing and running the launcher leaves no bytecode behind.
    result = subprocess.run(
        [sys.executable, str(backend / "run.py")],
        cwd=backend,
        input="",
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )

    assert result.returncode != 0
    assert not list(backend.rglob("*.pyc"))
    assert not list(backend.rglob("__pycache__"))


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _group_alive(group: int) -> bool:
    try:
        os.killpg(group, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # macOS answers EPERM while an exiting group holds only zombies;
        # the group counts as alive only if a member is not a zombie.
        listing = subprocess.run(
            ["/bin/ps", "-A", "-o", "pgid=,stat="], capture_output=True, text=True, check=True
        ).stdout
        return any(
            int(pgid) == group and not stat.startswith("Z")
            for pgid, stat in (line.split(None, 1) for line in listing.splitlines() if line.strip())
        )


def test_managed_worker_exits_when_macos_app_disappears(tmp_path: Path) -> None:
    import run as launcher

    backend = ROOT / "backend"
    child_py = tmp_path / "child.py"
    parent_py = tmp_path / "parent.py"
    child_py.write_text(
        "import os\n"
        "import subprocess\n"
        "import sys\n"
        "import time\n"
        f"sys.path.insert(0, {str(backend)!r})\n"
        "os.environ['TIDEMARK_MANAGED_PROCESS'] = '1'\n"
        # Importing run isolates the worker into its own process group.
        "import run as launcher\n"
        "sleeper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "stubborn = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(1, flush=True); time.sleep(60)'],\n"
        "    stdout=subprocess.PIPE, text=True,\n"
        ")\n"
        "stubborn.stdout.readline()\n"
        "launcher._start_parent_watch()\n"
        "print(f'ready {os.getpid()} {sleeper.pid} {stubborn.pid}', flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    parent_py.write_text(
        "import subprocess\n"
        "import sys\n"
        f"child = subprocess.Popen([sys.executable, {str(child_py)!r}], stdout=subprocess.PIPE, text=True)\n"
        "print(child.stdout.readline(), end='', flush=True)\n"
        "raise SystemExit(child.wait())\n",
        encoding="utf-8",
    )
    parent = subprocess.Popen(
        [sys.executable, str(parent_py)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    group = 0
    try:
        readable, _, _ = select.select([parent.stdout], [], [], 10)
        assert readable, parent.stderr.read() or "中间父进程没有输出"
        line = parent.stdout.readline()
        assert line.startswith("ready "), parent.stderr.read()
        worker, sleeper, stubborn = (int(value) for value in line.split()[1:])
        # The worker leads its own group; pytest's group is never a target.
        assert os.getpgid(worker) == worker != os.getpgrp()
        assert os.getpgid(sleeper) == os.getpgid(stubborn) == worker
        group = worker
        os.kill(parent.pid, signal.SIGKILL)
        parent.wait(timeout=5)
        deadline = time.time() + launcher.PARENT_GONE_TERM_GRACE_SECONDS + 3
        while time.time() < deadline and _group_alive(group):
            time.sleep(0.05)
        for pid in (worker, sleeper, stubborn):
            assert not _pid_alive(pid), "父进程退出后 worker 必须带着整个进程组退出，不能继续占着工作区锁"
        assert not _group_alive(group), "忽略 SIGTERM 的组员也必须被升级清理"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)
        if group and _group_alive(group):
            os.killpg(group, signal.SIGKILL)


def test_builder_embeds_backend_and_has_release_signing_gate() -> None:
    builder = (ROOT / "scripts/build_app.zsh").read_text(encoding="utf-8")
    assert "requirements.runtime.lock" in builder
    assert "TIDEMARK_CODE_SIGN_IDENTITY" in builder
    assert "TidemarkBackendPath" not in builder
    verifier = (ROOT / "scripts/verify_app_bundle.zsh").read_text(encoding="utf-8")
    assert "Release 内容扫描失败：发现 Python 字节码缓存" in builder
    assert "App 包含 Python 字节码缓存，会破坏代码签名" in verifier
    assert "Release 内容扫描失败：发现私人路径或开发文件" in builder
    assert "App 包含禁止发行的开发或私人内容" in verifier


def _workflow_steps(text: str) -> list[str]:
    steps: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if line.startswith("      - name:") or line.startswith("      - uses:"):
            if current:
                steps.append("\n".join(current))
            current = [line]
        elif current:
            current.append(line)
    if current:
        steps.append("\n".join(current))
    return steps


def test_release_workflow_runs_full_verify_before_pack() -> None:
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "scripts/verify.zsh" in release
    assert "python -m venv backend/.venv" in release
    assert "backend/.venv/bin/pip install -r backend/requirements.lock" in release
    verify_at = release.index("scripts/verify.zsh")
    assert release.index("python -m venv backend/.venv") < verify_at
    assert (
        release.index("backend/.venv/bin/pip install -r backend/requirements.lock")
        < verify_at
    )
    assert release.index("Restore Developer ID certificate") < release.index(
        "Isolated verification"
    )
    assert verify_at < release.index("generate_sbom.py")
    assert verify_at < release.index("ditto")
    assert verify_at < release.index("action-gh-release")
    # verify.zsh already builds and scans; a pack-time rebuild could ship without tests.
    assert "scripts/build_app.zsh" not in release
    assert "scripts/verify_app_bundle.zsh" not in release

    steps = _workflow_steps(release)
    verify_steps = [step for step in steps if "scripts/verify.zsh" in step]
    assert len(verify_steps) == 1
    verify_step = verify_steps[0]
    assert "if:" not in verify_step
    assert "continue-on-error" not in verify_step
    assert "verify.zsh ||" not in verify_step
    assert "verify.zsh;" not in verify_step
    assert "TIDEMARK_CODE_SIGN_IDENTITY" in verify_step
    assert "TIDEMARK_APP_VERSION" in verify_step
    assert "TIDEMARK_BUILD_NUMBER" in verify_step
    venv_steps = [
        step
        for step in steps
        if "requirements.lock" in step and "pip install" in step
    ]
    assert len(venv_steps) == 1
    assert "if:" not in venv_steps[0]
    assert "continue-on-error" not in venv_steps[0]


def test_workflow_pip_cache_hashes_the_test_lock() -> None:
    import yaml

    # setup-python fails the step when cache: pip finds no requirements.txt/pyproject.toml.
    for workflow in ("ci.yml", "release.yml"):
        parsed = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8"))
        steps = [step for job in parsed["jobs"].values() for step in job["steps"]]
        setups = [step for step in steps if str(step.get("uses", "")).startswith("actions/setup-python")]
        assert setups, workflow
        for step in setups:
            assert step["with"]["cache"] == "pip", workflow
            assert step["with"]["cache-dependency-path"] == "backend/requirements.lock", workflow


def _release_step(name: str) -> dict:
    import yaml

    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    return next(step for step in release["jobs"]["release"]["steps"] if step.get("name") == name)


def _run_step(step: dict, tmp_path: Path, env: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    output = tmp_path / "github-output"
    output.write_text("", encoding="utf-8")
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output), **env},
        check=False,
    )
    values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    return result, values


def test_release_workflow_publishes_a_validated_tag(tmp_path: Path) -> None:
    resolve = _release_step("Resolve release version")
    pushed, values = _run_step(resolve, tmp_path, {"GITHUB_EVENT_NAME": "push", "GITHUB_REF_NAME": "v1.2.3"})
    assert pushed.returncode == 0, pushed.stderr
    assert values == {"tag": "v1.2.3", "version": "1.2.3"}
    for typed in ("1.2.3", "v1.2.3"):
        manual, values = _run_step(
            resolve,
            tmp_path,
            {"GITHUB_EVENT_NAME": "workflow_dispatch", "INPUT_VERSION": typed, "GITHUB_REF_NAME": "main"},
        )
        assert manual.returncode == 0, manual.stderr
        assert values == {"tag": "v1.2.3", "version": "1.2.3"}
    for bad in ("main", "1.2", "1.2.3; rm -rf /", ""):
        rejected, values = _run_step(
            resolve, tmp_path, {"GITHUB_EVENT_NAME": "workflow_dispatch", "INPUT_VERSION": bad}
        )
        assert rejected.returncode != 0, bad
        assert values == {}, bad

    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    steps = _workflow_steps(release)
    assert release.index("Resolve release version") < release.index("actions/checkout")
    checkout = next(step for step in steps if "actions/checkout" in step)
    # A manual run must name a tag that already exists; it never releases a branch.
    assert "ref: refs/tags/${{ steps.version.outputs.tag }}" in checkout
    verify = next(step for step in steps if "scripts/verify.zsh" in step)
    assert "TIDEMARK_APP_VERSION: ${{ steps.version.outputs.version }}" in verify
    publish = next(step for step in steps if "action-gh-release" in step)
    assert "tag_name: ${{ steps.version.outputs.tag }}" in publish
    assert "inputs.version" not in release.replace("INPUT_VERSION: ${{ inputs.version }}", "")


def test_release_note_matches_signing_state(tmp_path: Path) -> None:
    detect = _release_step("Detect signing capability")
    notes = {}
    for label, env in {
        "unsigned": {},
        "signed": {"DEVELOPER_ID_APPLICATION": "Developer ID Application: Example"},
        "notarized": {"DEVELOPER_ID_APPLICATION": "Developer ID Application: Example", "APPLE_API_KEY_ID": "KEY"},
    }.items():
        result, values = _run_step(detect, tmp_path, env)
        assert result.returncode == 0, result.stderr
        notes[label] = values["release_note"]
    assert notes["notarized"] == ""
    assert "未经 Apple 签名与公证" in notes["unsigned"]
    assert "已用 Developer ID 签名" in notes["signed"] and "未经 Apple 公证" in notes["signed"]
    assert "未经 Apple 签名" not in notes["signed"]
    publish = next(step for step in _workflow_steps((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")) if "action-gh-release" in step)
    assert "body: ${{ steps.signing.outputs.release_note }}" in publish


def test_third_party_notices_cover_runtime_lock_and_ship_in_app() -> None:
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    rows = {
        line.split("|")[1].strip(): line.split("|")[2].strip()
        for line in notices.splitlines()
        if line.startswith("| ") and not line.startswith("| 组件")
    }
    lock = (ROOT / "backend/requirements.runtime.lock").read_text(encoding="utf-8")
    pinned = dict(line.split()[0].split("==") for line in lock.splitlines() if "==" in line)
    assert rows == pinned
    builder = (ROOT / "scripts/build_app.zsh").read_text(encoding="utf-8")
    verifier = (ROOT / "scripts/verify_app_bundle.zsh").read_text(encoding="utf-8")
    for name in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md"):
        assert f'"$project_dir/{name}"' in builder, name
        assert f'"$app_path/Contents/Resources/{name}"' in verifier, name


def _zsh_backend_package(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "zsh",
            "-c",
            'set -euo pipefail; source "$1"; shift; "$@"',
            "zsh",
            str(ROOT / "scripts/stage_backend_package.zsh"),
            *arguments,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_backend_package_staging_copies_nested_modules(tmp_path: Path) -> None:
    """A subpackage under backend/app must ship; bytecode and stray files must not."""
    source = tmp_path / "app"
    package = source / "formatting"
    package.mkdir(parents=True)
    (source / "main.py").write_text("print('top')\n", encoding="utf-8")
    (package / "__init__.py").write_text("print('pkg')\n", encoding="utf-8")
    (package / "render.py").write_text("x = 1\n", encoding="utf-8")
    cache = package / "__pycache__"
    cache.mkdir()
    (cache / "render.cpython-314.pyc").write_bytes(b"\0")
    (source / "notes.txt").write_text("not runtime\n", encoding="utf-8")
    resources = source / "resources" / "snippets"
    resources.mkdir(parents=True)
    (source / "resources" / "default_note_policy.md").write_text("policy\n", encoding="utf-8")
    (resources / "a.md").write_text("a\n", encoding="utf-8")
    (source / "resources" / "__pycache__").mkdir()
    (source / "resources" / "__pycache__" / "x.pyc").write_bytes(b"\0")

    staged = tmp_path / "Backend" / "app"
    copied = _zsh_backend_package("stage_backend_package", str(source), str(staged))
    assert copied.returncode == 0, copied.stderr
    assert (staged / "main.py").read_text(encoding="utf-8") == "print('top')\n"
    assert (staged / "formatting" / "__init__.py").read_text(encoding="utf-8") == "print('pkg')\n"
    assert (staged / "formatting" / "render.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (staged / "resources" / "default_note_policy.md").read_text(encoding="utf-8") == "policy\n"
    assert (staged / "resources" / "snippets" / "a.md").read_text(encoding="utf-8") == "a\n"
    assert not (staged / "notes.txt").exists()
    assert not (staged / "formatting" / "__pycache__").exists()
    assert not list(staged.rglob("*.pyc"))

    present = _zsh_backend_package("assert_backend_modules_copied", str(source), str(staged))
    assert present.returncode == 0, present.stderr
    (staged / "formatting" / "render.py").unlink()
    missing = _zsh_backend_package("assert_backend_modules_copied", str(source), str(staged))
    assert missing.returncode == 1
    assert "formatting/render.py" in missing.stderr

    builder = (ROOT / "scripts/build_app.zsh").read_text(encoding="utf-8")
    verifier = (ROOT / "scripts/verify_app_bundle.zsh").read_text(encoding="utf-8")
    assert "stage_backend_package" in builder
    assert "-maxdepth 1" not in builder
    assert "assert_backend_modules_copied" in verifier


def test_runtime_lock_includes_browser_downloader_dependency() -> None:
    runtime_input = (ROOT / "backend/requirements.runtime.in").read_text(encoding="utf-8")
    runtime_lock = (ROOT / "backend/requirements.runtime.lock").read_text(encoding="utf-8")
    installer = (ROOT / "macos/Sources/TidemarkApp/Resources/InstallDependencies.command").read_text(encoding="utf-8")
    dependencies = (ROOT / "macos/Sources/TidemarkApp/Dependencies.swift").read_text(encoding="utf-8")

    assert "websockets==16.1.1" in runtime_input
    assert "websockets==16.1.1 --hash=sha256:" in runtime_lock
    assert "import fastapi, uvicorn, websockets, yt_dlp" in installer
    assert "import fastapi, uvicorn, websockets, yt_dlp" in dependencies


@pytest.mark.parametrize("relative", ["ARCHITECTURE.md", "CONTRIBUTING.md", "SECURITY.md", "PRIVACY.md"])
def test_public_distribution_documents_exist(relative: str) -> None:
    root = Path(__file__).resolve().parents[2]
    assert (root / relative).is_file()


@pytest.mark.parametrize("forbidden", ['"$brew_path" upgrade', '"$brew_path" uninstall', '"$brew_path" cleanup', "shellenv", "/usr/bin/security"])
def test_dependency_installer_never_contains_destructive_or_keychain_commands(forbidden: str) -> None:
    root = Path(__file__).resolve().parents[2]
    script = (root / "macos/Sources/TidemarkApp/Resources/InstallDependencies.command").read_text(encoding="utf-8")
    assert forbidden not in script


def test_dependency_installer_uses_hashes_and_atomic_runtime_manifest() -> None:
    root = Path(__file__).resolve().parents[2]
    script = (root / "macos/Sources/TidemarkApp/Resources/InstallDependencies.command").read_text(encoding="utf-8")
    assert "--require-hashes" in script
    assert "requirements.runtime.lock" in script
    assert "manifest_tmp" in script and 'mv "$manifest_tmp" "$runtime_manifest"' in script


def test_dependency_installer_validates_staging_path_without_extended_glob() -> None:
    root = Path(__file__).resolve().parents[2]
    script = (root / "macos/Sources/TidemarkApp/Resources/InstallDependencies.command").read_text(encoding="utf-8")
    assert "[0-9]##" not in script
    assert '"${staging_dir:h}" != "$versions_dir"' in script
    assert '"${staging_dir:t}" != ".staging-$$"' in script


def test_dependency_installer_log_redacts_home_and_app_location() -> None:
    import re

    script = (ROOT / "macos/Sources/TidemarkApp/Resources/InstallDependencies.command").read_text(encoding="utf-8")
    assert 'tee -a "$installer_log"' not in script
    redirect = next(line for line in script.splitlines() if line.startswith("exec > >(tee"))
    assert '>> "$installer_log"' not in redirect
    assert '> "$installer_log"' in redirect
    program = re.search(r"/usr/bin/awk '([^']+)'", redirect)
    assert program is not None
    home = "/Users/example user"
    redacted = subprocess.run(
        ["/usr/bin/awk", program.group(1)],
        input=f"{home}/Library/x and {home}/Downloads/y\nplain\n",
        capture_output=True,
        text=True,
        env={"HOME": home},
        check=True,
    ).stdout
    assert redacted == "~/Library/x and ~/Downloads/y\nplain\n"
    missing_lock = next(line for line in script.splitlines() if "缺少锁定依赖文件" in line)
    assert "$backend_dir" not in missing_lock
    assert "Contents/Resources/Backend/requirements.runtime.lock" in missing_lock


def test_dependency_installer_log_keeps_only_the_latest_run(tmp_path: Path) -> None:
    script = (ROOT / "macos/Sources/TidemarkApp/Resources/InstallDependencies.command").read_text(encoding="utf-8")
    redirect = next(line for line in script.splitlines() if line.startswith("exec > >(tee"))
    log = tmp_path / "installer.log"
    for run in ("first", "second"):
        subprocess.run(
            ["/bin/zsh", "-c", f'installer_log="$1"\n{redirect}\nprint {run}-run', "zsh", str(log)],
            capture_output=True,
            env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
            check=True,
        )
        # tee and awk finish after the shell exits.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and f"{run}-run" not in log.read_text(encoding="utf-8", errors="replace"):
            time.sleep(0.05)
    assert log.read_text(encoding="utf-8") == "second-run\n"
