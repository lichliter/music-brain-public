"""Owned-playlist discovery against a fresh library list.

Membership comes from the same ownership rules as the audit. This pass only
decides what is new, ignored, missing, or no longer owned. It does not
tombstone a playlist that disappeared: whole-playlist deletion stays manual.
"""

from collections import defaultdict
from dataclasses import dataclass

from music_brain.matching.normalize import normalize_text
from music_brain.playlist_ownership import established_owner


@dataclass(frozen=True)
class RemoteEntry:
    provider: str
    remote_id: str
    name: str
    owner: bool
    collaborative: bool
    system: bool = False
    description: str = ""


@dataclass(frozen=True)
class KnownLink:
    playlist_id: str
    name: str
    sync_mode: str
    deleted: bool
    provider: str
    remote_id: str
    is_owner: bool
    is_collaborative: bool


@dataclass(frozen=True)
class InventoryReport:
    adopt: tuple[RemoteEntry, ...]
    ignored: tuple[tuple[str, str, str], ...]
    missing: tuple[tuple[str, str, str], ...]
    ownership_holds: tuple[str, ...]


def _known(conn) -> list[KnownLink]:
    return [
        KnownLink(
            row["playlist_id"],
            row["name"],
            row["sync_mode"],
            row["deleted_at"] is not None,
            row["provider"],
            row["provider_playlist_id"],
            bool(row["is_owner"]),
            bool(row["is_collaborative"]),
        )
        for row in conn.execute(
            """
            SELECT pl.playlist_id, pl.name, pl.sync_mode, pl.deleted_at,
                   m.provider, m.provider_playlist_id, m.is_owner, m.is_collaborative
            FROM playlist_provider_map AS m
            JOIN playlists AS pl USING (playlist_id)
            """
        )
    ]


def classify_inventory(
    remote: dict[str, dict[str, RemoteEntry]],
    known: list[KnownLink],
    *,
    failed_providers: frozenset[str] = frozenset(),
) -> InventoryReport:
    """``remote`` is keyed by provider, then provider playlist id."""
    by_remote = {(row.provider, row.remote_id): row for row in known}
    live_names = {
        normalize_text(row.name)
        for row in known
        if not row.deleted and row.sync_mode in ("two_way", "from_ytm")
    }
    ignored: list[tuple[str, str, str]] = []
    adopt: list[RemoteEntry] = []
    ownership: set[str] = set()
    candidates: dict[str, list[RemoteEntry]] = defaultdict(list)

    for _provider, entries in remote.items():
        for entry in entries.values():
            reason = _ignore_reason(entry)
            link = by_remote.get((entry.provider, entry.remote_id))
            if reason:
                if link and not link.deleted and link.sync_mode == "from_ytm":
                    ownership.add(link.playlist_id)
                ignored.append((entry.provider, entry.remote_id, reason))
                continue
            if link is not None:
                if link.deleted:
                    ignored.append((entry.provider, entry.remote_id, "tombstoned"))
                elif link.sync_mode not in ("two_way", "from_ytm"):
                    ignored.append((entry.provider, entry.remote_id, "user_ignored"))
                elif link.sync_mode == "from_ytm" and link.provider == "ytm":
                    # The original is observed but never edited.
                    continue
                elif not established_owner(entry.provider, entry.owner, entry.collaborative):
                    ownership.add(link.playlist_id)
                continue
            if not established_owner(entry.provider, entry.owner, entry.collaborative):
                ignored.append((entry.provider, entry.remote_id, "followed_or_unowned"))
                continue
            name = normalize_text(entry.name)
            if not name or name in live_names:
                ignored.append((entry.provider, entry.remote_id, "ambiguous_name"))
            else:
                candidates[name].append(entry)

    for group in candidates.values():
        if len({entry.provider for entry in group}) == len(group):
            adopt.extend(group)
        else:
            # No cross-service member can be paired uniquely if any provider
            # has multiple owned playlists under this name.
            ignored.extend((entry.provider, entry.remote_id, "ambiguous_name") for entry in group)

    missing: list[tuple[str, str, str]] = []
    for link in known:
        if link.deleted or link.sync_mode not in ("two_way", "from_ytm"):
            continue
        provider_remote = remote.get(link.provider)
        if link.provider in failed_providers or provider_remote is None:
            if link.sync_mode == "from_ytm":
                ownership.add(link.playlist_id)
            continue
        if link.remote_id not in provider_remote:
            missing.append((link.playlist_id, link.provider, link.remote_id))
            ownership.discard(link.playlist_id)
    return InventoryReport(tuple(adopt), tuple(ignored), tuple(missing), tuple(sorted(ownership)))


def _ignore_reason(entry: RemoteEntry) -> str | None:
    if entry.system:
        return "system_playlist"
    return None
