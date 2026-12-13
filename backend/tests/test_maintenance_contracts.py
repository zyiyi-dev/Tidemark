"""Cross-file release contracts, run by the normal backend test entry point."""

import ast
from pathlib import Path
import re
import shlex
import subprocess

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
import yaml


ROOT = Path(__file__).resolve().parents[2]
SWIFT = ROOT / "macos/Sources/TidemarkApp"


def _pins(source: str, *, hashed: bool) -> dict[str, str]:
    pins = {}
    for line in source.replace("\\\n", " ").splitlines():
        fields = shlex.split(line, comments=True)
        if not fields:
            continue
        package, *hashes = fields
        req = Requirement(package)
        name = canonicalize_name(req.name)
        assert name not in pins, f"duplicate dependency: {name}"
        assert not (req.extras or req.marker or req.url), package
        (pin,) = req.specifier
        assert pin.operator == "==" and "*" not in pin.version, package
        assert bool(hashes) == hashed, package
        assert all(re.fullmatch(r"--hash=sha256:[0-9a-fA-F]{64}", h) for h in hashes), package
        pins[name] = pin.version
    assert pins, "empty dependency manifest"
    return pins


def test_runtime_inputs_and_hashed_wheels_match_the_test_environment() -> None:
    def pins(name: str) -> dict[str, str]:
        return _pins((ROOT / "backend" / name).read_text(encoding="utf-8"), hashed=name == "requirements.runtime.lock")

    direct = pins("requirements.runtime.in")
    shipped = pins("requirements.runtime.lock")
    tested = pins("requirements.lock")
    assert direct.items() <= shipped.items(), f"not shipped as requested: {direct.items() - shipped.items()}"
    assert shipped.items() <= tested.items(), f"not tested as shipped: {shipped.items() - tested.items()}"


@pytest.mark.parametrize("source", [
    "foo==1",
    "foo==1 --hash=sha256:broken",
    "foo==1 --hash=sha256:" + "a" * 64 + "\nFOO==2 --hash=sha256:" + "b" * 64,
])
def test_runtime_lock_rejects_unhashed_malformed_or_duplicate_pins(source: str) -> None:
    with pytest.raises(AssertionError):
        _pins(source, hashed=True)


def test_installed_updater_can_still_find_the_published_archive() -> None:
    # Released clients cannot learn a new feed or filename from the release they cannot find.
    identity = (SWIFT / "AppIdentity.swift").read_text(encoding="utf-8")
    updater = (SWIFT / "AppUpdate.swift").read_text(encoding="utf-8")
    assert 'static let author = "zyiyi-dev"' in identity
    assert r'static let repository = "\(author)/Tidemark"' in identity
    assert r'https://api.github.com/repos/\(AppIdentity.repository)/releases' in updater
    archive = "tidemark-macos.zip"
    assert f'static let archiveName = "{archive}"' in updater
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["release"]["steps"]
    (pack,) = [step["run"] for step in steps if step.get("name") == "Package"]
    (publish,) = [step for step in steps if "action-gh-release" in step.get("uses", "")]
    assert shlex.split(pack)[-1] == f"dist/{archive}"
    assert f"dist/{archive}" in publish["with"]["files"].splitlines()


_JOB_WRITERS = {"database.py", "pipeline.py", "job_processor.py", "job_cleanup.py", "research_refresh.py"}


def _unexpected_job_writes(source: str) -> list[int]:
    violations = []
    for call in ast.walk(ast.parse(source)):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        # A route may change a path or details, not the lifecycle. **kwargs could carry status.
        if call.func.attr == "update_job":
            if not any(kw.arg in {None, "status"} for kw in call.keywords):
                continue
        elif call.func.attr in {"execute", "executemany", "executescript"}:
            if not call.args or not isinstance(call.args[0], (ast.Constant, ast.JoinedStr)):
                continue
            sql = " ".join(
                node.value for node in ast.walk(call.args[0])
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            )
            if not re.search(r"\b(?:UPDATE\s+jobs\s+SET|DELETE\s+FROM\s+jobs|INSERT\s+INTO\s+jobs)\b", sql, re.I):
                continue
        elif call.func.attr not in {
            "update_job_if_status", "claim_job_cleanup", "finish_job_cleanup_claim", "mark_job_deleted",
            "_update_job_returning", "queue_job_retry", "claim_queued_job", "fail_active_job",
            "finish_cancelled_job_delete", "claim_expired_failed_job_cleanup", "permanently_delete_expired_job",
            "register_video_metadata", "create_job_if_available",
        }:
            continue
        violations.append(call.lineno)
    return violations


def test_job_lifecycle_writes_stay_in_the_state_machine() -> None:
    app = ROOT / "backend/app"
    assert all((app / name).is_file() for name in _JOB_WRITERS)
    bad = {
        str(path.relative_to(app)): lines
        for path in app.rglob("*.py")
        if str(path.relative_to(app)) not in _JOB_WRITERS | {"database_migrations.py"}
        if (lines := _unexpected_job_writes(path.read_text(encoding="utf-8")))
    }
    assert not bad, bad


def test_job_update_guard_distinguishes_metadata_from_transitions() -> None:
    assert _unexpected_job_writes(
        "db.update_job(job_id, details_json=metadata)\n"
        "db.update_job(job_id, status='failed')\n"
        "db.update_job(job_id, **fields)\n"
        "db.update_job_if_status(job_id, active, status='cancelled')\n"
        "conn.execute(\"UPDATE jobs SET status='failed'\")\n"
        "conn.execute('SELECT status FROM jobs')\n"
    ) == [2, 3, 4, 5]


def test_local_guide_links_and_heading_targets_exist() -> None:
    from urllib.parse import unquote, urlsplit

    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "*.md"], cwd=ROOT).decode().split("\0")
    guides = {ROOT / p for p in tracked if p and "/" not in p}
    assert ROOT / "README.md" in guides
    for doc in sorted(guides):
        assert not doc.is_symlink(), doc
        in_code = False
        for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            if line.startswith(("```", "~~~")):
                in_code = not in_code
            if in_code:
                continue
            for href in re.findall(r"\]\(([^)\s]+)\)", line):
                url = urlsplit(href)
                if url.scheme or url.netloc:
                    continue
                path = (doc.parent / unquote(url.path)).resolve() if url.path else doc
                where = f"{doc.name}:{number} → {href}"
                assert path.is_relative_to(ROOT) and path.exists(), where
                if url.fragment and path.suffix == ".md":
                    assert path in guides, where
                    headings = re.findall(r"^#{1,6}\s+(.+)$", path.read_text(encoding="utf-8"), re.M)
                    slugs = {re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in headings}
                    assert unquote(url.fragment) in slugs, where


def test_worker_owns_sqlite_and_client_owns_display() -> None:
    for path in (ROOT / "macos/Sources").rglob("*.swift"):
        swift = path.read_text(encoding="utf-8")
        assert not re.search(r"^\s*import\s+(?:SQLite3?|GRDB)\b|\bworkbench\.sqlite3\b", swift, re.M), path

    for path in (ROOT / "backend/app").rglob("*.py"):
        imports = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            if isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        assert not imports & {"AppKit", "Cocoa", "tkinter", "PyQt5", "PyQt6", "PySide6", "wx"}, path
