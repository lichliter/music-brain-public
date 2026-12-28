"""Atomic 0600 JSON backups for one audit run."""

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from music_brain.db import Database, utcnow
from music_brain.ingest.models import ProviderDump
from music_brain.ingest.sanitize import assert_clean, scrub

_RUN_ID = re.compile(r"^[0-9a-fA-F-]{36}$")
# The sync runs every two hours, so its newest backups alone would cover less than a day.
ROUTINE_BACKUP_DAYS = 7


def write_provider_backups(
    backups_dir: Path,
    run_id: str,
    dumps: dict[str, ProviderDump],
    secrets: list[str],
) -> Path:
    """Write sanitized provider payloads before any canonical database mutation."""
    destination = prepare_run_directory(backups_dir, run_id)
    for provider in ("spotify", "apple", "ytm"):
        dump = dumps.get(provider)
        payload = _dump_payload(provider, dump)
        _atomic_json(destination / f"{provider}.json", scrub(payload, secrets), secrets)
    _enforce_private_dir(destination)
    return destination


def write_audit_summary(destination: Path, summary: dict[str, Any], secrets: list[str]) -> None:
    if destination.is_symlink() or not destination.is_dir():
        raise OSError("Backup run directory must not be a symlink.")
    _atomic_json(destination / "audit_summary.json", scrub(summary, secrets), secrets)
    _enforce_private_dir(destination)


def prepare_run_directory(backups_dir: Path, run_id: str) -> Path:
    """Create ``backups_dir/run_id`` as a private directory. Symlinks are rejected."""
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("invalid run id")
    root = Path(backups_dir)
    if root.is_symlink():
        raise OSError("Backup directory must not be a symlink.")
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise OSError("Backup directory must not be a symlink.")
    _enforce_private_dir(root)
    destination = root / run_id
    if destination.is_symlink():
        raise OSError("Backup run directory must not be a symlink.")
    os.mkdir(destination, 0o700)
    _enforce_private_dir(destination)
    return destination


def _enforce_private_dir(path: Path) -> None:
    """Force mode 0700 without following a symlink that replaced the directory."""
    if path.is_symlink():
        raise OSError("Backup directory must not be a symlink.")
    os.chmod(path, 0o700, follow_symlinks=False)


def _safe_run_backup_dir(
    root: Path, resolved_root: Path, run_id: str, backup_path: str | None
) -> Path | None:
    """Return an existing non-symlink UUID backup directory directly inside ``root``."""
    candidates: list[Path] = []
    if backup_path:
        path = Path(backup_path)
        if path.parent == root and _RUN_ID.fullmatch(path.name):
            candidates.append(path)
    if _RUN_ID.fullmatch(run_id):
        by_id = root / run_id
        if by_id not in candidates:
            candidates.append(by_id)
    for candidate in candidates:
        if candidate.is_symlink() or not candidate.is_dir():
            continue
        if candidate.resolve().parent != resolved_root:
            continue
        return candidate
    return None


def register_routine_backup(backups_dir: Path, db: Database, destination: Path) -> None:
    """Only register private, completed SQLite snapshots created by this routine."""
    snapshot = destination / "music_brain.db"
    if (
        backups_dir.is_symlink()
        or destination.is_symlink()
        or destination.parent != backups_dir
        or snapshot.is_symlink()
        or not snapshot.is_file()
    ):
        raise OSError("Invalid routine backup.")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO routine_backups (backup_id, created_at) VALUES (?, ?)",
            (destination.name, utcnow()),
        )


PLAYLIST_READS = "playlist_sync_reads.json"


def prune_routine_backups(backups_dir: Path, db: Database, *, keep: int) -> None:
    """Retain the newest routine snapshots, and one a day until a week is covered.

    They are counted separately from live sync and audit runs.
    """
    if keep < 1:
        raise ValueError("Backup retention counts must be at least 1.")
    if backups_dir.is_symlink():
        raise OSError("Backup directory must not be a symlink.")
    root = backups_dir.resolve()
    with db.transaction(immediate=True) as conn:
        rows = conn.execute(
            "SELECT backup_id, date(created_at) FROM routine_backups ORDER BY rowid DESC"
        ).fetchall()
        days = set()
        for backup_id, day in rows:
            path = _safe_run_backup_dir(backups_dir, root, backup_id, None)
            if path is None:
                continue
            snapshot = path / "music_brain.db"
            if snapshot.is_symlink() or not snapshot.is_file():
                continue
            if keep or (day not in days and len(days) < ROUTINE_BACKUP_DAYS):
                keep = max(0, keep - 1)
                days.add(day)
                continue
            if conn.execute(
                "SELECT 1 FROM sync_runs WHERE run_id = ? OR backup_path = ?",
                (backup_id, str(path)),
            ).fetchone():
                continue
            # Routine backups contain just SQLite, and the reads of a playlist sync. A repair
            # by hand also leaves small notes about the old state. Never delete those.
            snapshot.unlink()
            for entry in list(path.iterdir()):
                if entry.name == PLAYLIST_READS and entry.is_file() and not entry.is_symlink():
                    entry.unlink()
            if not any(path.iterdir()):
                path.rmdir()
            conn.execute("DELETE FROM routine_backups WHERE backup_id = ?", (backup_id,))


def prune_old_backups(
    backups_dir: Path,
    db: Database,
    *,
    keep_live: int = 10,
    keep_audit: int = 3,
) -> list[Path]:
    """Delete backup directories beyond retention limits and clear their DB paths.

    Never deletes backups belonging to ``running`` jobs, symlinks, or untracked
    directories outside ``sync_runs``.
    """
    if keep_live < 1 or keep_audit < 1:
        raise ValueError("Backup retention counts must be at least 1.")
    root = Path(backups_dir)
    if root.is_symlink():
        raise OSError("Backup directory must not be a symlink.")
    if not root.exists() or not root.is_dir():
        return []
    resolved_root = root.resolve()

    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT run_id, mode, status, backup_path
            FROM sync_runs
            WHERE mode IN ('live', 'audit')
            ORDER BY started_at DESC, rowid DESC
            """
        ).fetchall()

    live_entries: list[tuple[str, Path]] = []
    audit_succeeded: list[tuple[str, Path]] = []
    audit_other: list[tuple[str, Path]] = []
    protected_paths: set[Path] = set()

    for row in rows:
        run_id = str(row["run_id"])
        backup_dir = _safe_run_backup_dir(root, resolved_root, run_id, row["backup_path"])
        if backup_dir is None:
            continue
        if row["status"] == "running":
            protected_paths.add(backup_dir)
            continue
        if row["mode"] == "live":
            live_entries.append((run_id, backup_dir))
        elif row["mode"] == "audit":
            if row["status"] == "succeeded":
                audit_succeeded.append((run_id, backup_dir))
            else:
                audit_other.append((run_id, backup_dir))

    keep_paths: set[Path] = set(protected_paths)
    for _, path in live_entries[:keep_live]:
        keep_paths.add(path)
    if audit_succeeded:
        for _, path in audit_succeeded[:keep_audit]:
            keep_paths.add(path)
    else:
        for _, path in audit_other[:keep_audit]:
            keep_paths.add(path)

    pruned_paths: list[Path] = []
    pruned_run_ids: list[str] = []
    seen_paths: set[Path] = set()
    for run_id, path in [*live_entries, *audit_succeeded, *audit_other]:
        if path in keep_paths:
            continue
        if path not in seen_paths:
            if path.is_symlink() or not path.is_dir() or path.resolve().parent != resolved_root:
                continue
            shutil.rmtree(path)
            seen_paths.add(path)
            pruned_paths.append(path)
        pruned_run_ids.append(run_id)

    if pruned_run_ids:
        with db.transaction() as conn:
            conn.executemany(
                "UPDATE sync_runs SET backup_path = NULL WHERE run_id = ?",
                [(run_id,) for run_id in pruned_run_ids],
            )
    return pruned_paths


def _dump_payload(provider: str, dump: ProviderDump | None) -> dict[str, Any]:
    if dump is None:
        return {"provider": provider, "connected": False}
    return {
        "provider": dump.provider,
        "connected": True,
        "liked_tracks": [track.model_dump(mode="json") for track in dump.liked_tracks],
        "playlists": [playlist.model_dump(mode="json") for playlist in dump.playlists],
        "extra_library_tracks": [
            track.model_dump(mode="json") for track in dump.extra_library_tracks
        ],
        "favorites_complete": dump.favorites_complete,
        "library_complete": dump.library_complete,
        "skipped_counts": dump.skipped_counts,
        "warnings": dump.warnings,
        "raw_backup": dump.raw_backup,
    }


def _atomic_json(path: Path, payload: Any, secrets: list[str]) -> None:
    assert_clean(payload, secrets)
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    assert_clean(encoded.decode("utf-8"), secrets)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    fd: int | None = None
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        view = memoryview(encoded)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write while storing a backup")
            view = view[written:]
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        if fd is not None:
            os.close(fd)
        if tmp.exists():
            tmp.unlink()
        raise
