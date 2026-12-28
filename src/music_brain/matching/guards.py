"""Shared local edit errors and sync job exclusion."""

from collections.abc import Iterator
from contextlib import contextmanager

from music_brain.db import Database
from music_brain.locks import release_job_lock, try_acquire_job_lock

CONFLICT_MESSAGE = "That recording is already linked to a different catalog id on this provider."


class ReviewConflict(Exception):
    """The resolve lost a race or the catalog id is already taken."""

    def __init__(self, message: str = CONFLICT_MESSAGE) -> None:
        self.message = message
        super().__init__(message)


class ReviewRejected(Exception):
    """The action does not apply to this review. ``message`` is safe to show."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class TrackNotFound(ReviewRejected):
    """The requested library track does not exist."""


@contextmanager
def _merge_job_lock(db: Database) -> Iterator[None]:
    fd = try_acquire_job_lock(db.db_path.parent)
    if fd is None:
        raise ReviewConflict("A sync or audit is running. Retry after the run.")
    try:
        yield
    finally:
        release_job_lock(fd)


def check_pending_writes(conn, old, target):
    """Never retire a binding while a Likes operation still needs its identity."""
    removals = conn.execute(
        "SELECT 1 FROM pending_removal_evidence WHERE canonical_id IN (?,?)", (old, target)
    ).fetchone()
    writes = conn.execute(
        "SELECT 1 FROM pending_like_writes WHERE canonical_id IN (?,?) "
        "UNION ALL SELECT 1 FROM pending_like_aliases WHERE alias_id IN (?,?) "
        "UNION ALL SELECT 1 FROM pending_like_writes w JOIN like_fallback_claims c "
        "ON c.provider=w.provider AND c.scope=w.scope AND c.physical_catalog_id=w.catalog_id "
        "WHERE c.binding_canonical_id IN (?,?)",
        (old, target, old, target, old, target),
    ).fetchone()
    if removals:
        raise ReviewConflict("Wait for pending removals to be reconciled before changing bindings.")
    if writes:
        raise ReviewConflict("Wait for the interrupted Likes write to be verified.")
