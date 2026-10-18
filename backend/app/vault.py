from __future__ import annotations

import os
import re
import hashlib
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from app.categories import CategoryError, CategoryRegistry, category_directory
from app.config import RESERVED_CATEGORY_NAMES, settings
from app.fs_utils import write_synced_temp
from app.messages import MessageRuntimeError, msg
from app.models import OrganizedNote


class FileCollisionError(MessageRuntimeError):
    pass


class VaultWriteError(MessageRuntimeError):
    pass


INVALID_FILENAME = re.compile(r"[/:\\\x00-\x1f]")


def sanitize_filename(title: str) -> str:
    cleaned = _sanitize_filename_fragment(title)
    if not cleaned:
        raise VaultWriteError(msg("vault.no_title"))
    return cleaned


def _sanitize_filename_fragment(value: str) -> str:
    cleaned = INVALID_FILENAME.sub(" ", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:100]


def note_disambiguators(*values: object) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        value = str(raw or "").strip()
        if not value:
            continue
        key = value.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result


def content_sha256(markdown: str) -> str:
    return hashlib.sha256(markdown.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class NoteWriteClaim:
    """Identity of the file a commit links into the vault, persisted before the link."""

    dev: int
    ino: int
    digest: str
    relative_path: str

    def to_details(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_details(cls, raw: object) -> NoteWriteClaim | None:
        """Parse a stored claim; anything malformed or outside the vault is no claim."""
        if not isinstance(raw, dict):
            return None
        try:
            claim = cls(
                dev=int(raw["dev"]),
                ino=int(raw["ino"]),
                digest=str(raw["digest"]),
                relative_path=str(raw["relative_path"]),
            )
        except (KeyError, TypeError, ValueError):
            return None
        parts = claim.relative_path.split("/")
        if not claim.digest or any(part in {"", ".", ".."} for part in parts):
            return None
        return claim


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class VaultWriter:
    def __init__(
        self,
        vault_path: Path | None = None,
        *,
        category_registry: CategoryRegistry | None = None,
        allowed_paths: set[str] | None = None,
    ) -> None:
        self.vault_path = (vault_path or settings.vault_path).resolve()
        self.category_registry = category_registry
        self.allowed_paths = allowed_paths

    def _require_category_dir(self, category: str) -> Path:
        category = category.strip().strip("/")
        if self.category_registry is not None:
            try:
                self.category_registry.require_active(category)
            except CategoryError as exc:
                raise VaultWriteError(exc.message) from exc
        elif self.allowed_paths is not None:
            if category not in self.allowed_paths or category in RESERVED_CATEGORY_NAMES:
                raise VaultWriteError(msg("vault.category_not_writable", path=category))
        else:
            raise VaultWriteError(msg("vault.no_registry"))
        try:
            target_dir = category_directory(self.vault_path, category)
        except CategoryError as exc:
            raise VaultWriteError(exc.message) from exc
        if not target_dir.is_dir():
            raise VaultWriteError(msg("category.folder_missing", path=category))
        return target_dir

    def target_for(self, note: OrganizedNote) -> Path:
        return self._require_category_dir(note.category) / f"{sanitize_filename(note.title)}.md"

    def candidate_paths(
        self, target: Path, disambiguators: list[str] | None = None
    ) -> list[Path]:
        paths = [target]
        seen = {target.as_posix()}
        for raw in disambiguators or []:
            suffix = _sanitize_filename_fragment(str(raw))
            if not suffix:
                continue
            candidate = target.with_name(f"{target.stem} {suffix}{target.suffix}")
            key = candidate.as_posix()
            if key in seen:
                continue
            seen.add(key)
            paths.append(candidate)
        return paths

    def _is_vault_markdown(self, resolved: Path) -> bool:
        return resolved.suffix.lower() == ".md" and self.vault_path.resolve() in resolved.parents

    def _require_vault_markdown(self, target: Path) -> Path:
        try:
            if target.is_symlink():
                raise VaultWriteError(msg("vault.note_symlink"))
        except OSError as exc:
            raise VaultWriteError(msg("vault.note_moved")) from exc
        resolved = target.resolve()
        if not resolved.is_file() or not self._is_vault_markdown(resolved):
            raise VaultWriteError(msg("vault.note_moved"))
        return resolved

    def require_written_note(self, path: Path, digest: str) -> Path:
        """Accept only a regular vault markdown file whose bytes match digest."""
        if not digest:
            raise VaultWriteError(msg("vault.no_digest"))
        try:
            if path.is_symlink():
                raise VaultWriteError(msg("vault.result_symlink"))
            if not path.is_file():
                raise VaultWriteError(msg("vault.no_file"))
            if _file_digest(path) != digest:
                raise VaultWriteError(msg("vault.content_mismatch"))
        except OSError as exc:
            raise VaultWriteError(msg("vault.no_file")) from exc
        resolved = path.resolve()
        if not self._is_vault_markdown(resolved):
            raise VaultWriteError(msg("vault.result_outside"))
        return resolved

    def movable_note(self, source: Path) -> Path:
        try:
            relative = source.absolute().relative_to(self.vault_path)
            category_directory(self.vault_path, relative.parent.as_posix())
            current = self.vault_path
            for component in relative.parts[:-1]:
                current /= component
                if current.is_symlink():
                    raise VaultWriteError(msg("vault.note_dir_symlink"))
        except (ValueError, CategoryError) as exc:
            raise VaultWriteError(msg("vault.note_outside_movable")) from exc
        return self._require_vault_markdown(source)

    def relocate_note(
        self,
        source: Path,
        category: str,
        *,
        disambiguators: list[str] | None = None,
        persist: Callable[[Path], None] | None = None,
    ) -> Path:
        """Link without replacement, persist the new location, then unlink the source.

        A process crash can leave two names, but the recorded path always exists.
        Never deduplicate another note, even when its bytes happen to match.
        """
        source = self.movable_note(source)
        target = self._require_category_dir(category) / source.name
        if target == source:
            return source
        for candidate in self.candidate_paths(target, disambiguators):
            try:
                os.link(source, candidate, follow_symlinks=False)
            except FileExistsError:
                continue
            try:
                if persist is not None:
                    persist(candidate)
                source.unlink()
            except Exception:
                # Restore the database before removing the alternate file name.
                if persist is not None:
                    persist(source)
                candidate.unlink()
                raise
            return candidate
        raise FileCollisionError(msg("vault.name_taken", path=self._relative(target)))

    def _matching_regular_vault_file(self, path: Path, digest: str) -> Path | None:
        try:
            if path.is_symlink() or not path.is_file():
                return None
            if _file_digest(path) != digest:
                return None
            if not self._is_vault_markdown(path.resolve()):
                return None
            return path
        except OSError:
            return None

    def _relative(self, path: Path) -> str:
        """Vault-relative form of a path for errors and claims; never the absolute path."""
        try:
            parent = path.parent.resolve()
            return (parent / path.name).relative_to(self.vault_path).as_posix()
        except (OSError, ValueError):
            return path.name

    def _is_claimed_note(self, path: Path, claim: NoteWriteClaim) -> bool:
        """Whether path is still the very file the claim recorded: same inode and bytes."""
        if self._relative(path) != claim.relative_path:
            return False
        try:
            status = path.stat()
        except OSError:
            return False
        if (status.st_dev, status.st_ino) != (claim.dev, claim.ino):
            return False
        return self._matching_regular_vault_file(path, claim.digest) is not None

    def find_written_note(self, claim: NoteWriteClaim) -> Path | None:
        """Return the resolved note a commit linked, only while it is unchanged."""
        path = self.vault_path / claim.relative_path
        return path.resolve() if self._is_claimed_note(path, claim) else None

    def _atomic_create(
        self,
        target: Path,
        markdown: str,
        digest: str,
        record_claim: Callable[[NoteWriteClaim], None] | None,
    ) -> Path:
        """Hard-link a synced temp file into place; never replaces an existing name.

        The temp file's inode becomes the note's, so its identity is recorded
        before the link and recovery can tell this note from anyone else's.
        """
        temp_name = write_synced_temp(target.parent, markdown, prefix=".tidemark-", suffix=".tmp")
        collision = msg("vault.note_exists", path=self._relative(target))
        try:
            if target.is_symlink() or target.exists():
                raise FileCollisionError(collision)
            if record_claim is not None:
                status = os.stat(temp_name)
                record_claim(
                    NoteWriteClaim(status.st_dev, status.st_ino, digest, self._relative(target))
                )
            os.link(temp_name, target)
        except FileExistsError as exc:
            raise FileCollisionError(collision) from exc
        finally:
            Path(temp_name).unlink(missing_ok=True)
        return target

    def remove_if_digest_matches(self, path: Path, digest: str) -> bool:
        if not digest:
            return False
        try:
            resolved = self._require_vault_markdown(path)
        except VaultWriteError:
            return False
        if _file_digest(resolved) != digest:
            return False
        resolved.unlink()
        return True

    def write(
        self,
        note: OrganizedNote,
        *,
        expected_target: Path | None = None,
        expected_sha256: str | None = None,
        disambiguators: list[str] | None = None,
        claim: NoteWriteClaim | None = None,
        record_claim: Callable[[NoteWriteClaim], None] | None = None,
    ) -> Path:
        """Create the note under the first free candidate name.

        An existing file is never adopted, even with identical bytes, unless it
        is the one `claim` recorded for this commit before linking it.
        """
        target = self.target_for(note)
        digest = content_sha256(note.markdown)
        if expected_target is not None and expected_target.resolve() != target.resolve():
            raise VaultWriteError(msg("vault.recovery_target_mismatch"))
        if expected_sha256 is not None and expected_sha256 != digest:
            raise VaultWriteError(msg("vault.recovery_digest_mismatch"))
        if claim is not None and claim.digest != digest:
            claim = None
        last_error: FileCollisionError | None = None
        for candidate in self.candidate_paths(target, disambiguators):
            if claim is not None and self._is_claimed_note(candidate, claim):
                return candidate
            if candidate.is_symlink() or candidate.exists():
                same = self._matching_regular_vault_file(candidate, digest) is not None
                code = "vault.note_exists" if same else "vault.note_exists_different"
                last_error = FileCollisionError(msg(code, path=self._relative(candidate)))
                continue
            try:
                return self._atomic_create(candidate, note.markdown, digest, record_claim)
            except FileCollisionError as exc:
                last_error = exc
        raise last_error or FileCollisionError(
            msg("vault.note_exists_different", path=self._relative(target))
        )
