"""Playlist-hold regressions against the real planner, guard, and cycle.

Synthetic library only. No provider calls.
"""

import json

from music_brain.db import utcnow
from music_brain.ingest.models import RemoteTrack
from music_brain.ingest.snapshots import _write_snapshot

FILLERS = [f"F{i}" for i in range(12)]
PROVIDERS = ("spotify", "apple", "ytm")


def _prefix(provider: str) -> str:
    return {"spotify": "sp", "apple": "ap", "ytm": "yt"}[provider]


def _remote(provider: str, playlist_id: str) -> str:
    return {
        "spotify": f"sp-{playlist_id}",
        "apple": f"p.{playlist_id}",
        "ytm": f"PL-{playlist_id}",
    }[provider]


def _library_id(provider: str, canonical: str) -> str | None:
    if provider == "apple":
        return f"i.{canonical}"
    if provider == "ytm":
        return f"set{canonical}"
    return None


def _track(provider: str, canonical: str) -> RemoteTrack:
    return RemoteTrack(
        provider=provider,
        catalog_id=f"{_prefix(provider)}-{canonical}",
        artist="Artist",
        title=canonical,
        album="Album",
        duration_ms=180000,
        library_item_id=_library_id(provider, canonical),
    )


def _seed(db, *, jazz_tombstone: bool) -> None:
    """Jazz holds a preexisting tombstone of A. Rock and Likes still have A."""
    songs = ["A", "D", *FILLERS]
    now = utcnow()
    with db.transaction() as conn:
        for canonical in songs:
            conn.execute(
                """
                INSERT INTO tracks (
                    canonical_id, display_title, display_artist, norm_artist, norm_title
                ) VALUES (?, ?, 'Artist', 'artist', ?)
                """,
                (canonical, canonical, canonical.lower()),
            )
            for provider in PROVIDERS:
                conn.execute(
                    """
                    INSERT INTO track_provider_map (
                        canonical_id, provider, catalog_id, status
                    ) VALUES (?, ?, ?, 'active')
                    """,
                    (canonical, provider, f"{_prefix(provider)}-{canonical}"),
                )
        for canonical in ["A", *FILLERS]:
            conn.execute(
                "INSERT INTO likes (canonical_id, is_liked) VALUES (?, 1)",
                (canonical,),
            )
        for playlist_id, title in (("pl_jazz", "Jazz"), ("pl_rock", "Rock")):
            conn.execute(
                "INSERT INTO playlists (playlist_id, name, sync_mode) VALUES (?, ?, 'two_way')",
                (playlist_id, title),
            )
            for provider, remote in (
                ("spotify", f"sp-{playlist_id}"),
                ("apple", f"p.{playlist_id}"),
                ("ytm", f"PL-{playlist_id}"),
            ):
                conn.execute(
                    """
                    INSERT INTO playlist_provider_map (
                        playlist_id, provider, provider_playlist_id, is_owner, is_collaborative
                    ) VALUES (?, ?, ?, 1, 0)
                    """,
                    (playlist_id, provider, remote),
                )
            members = ["A", *FILLERS]
            for position, canonical in enumerate(members):
                tombstone = jazz_tombstone and playlist_id == "pl_jazz" and canonical == "A"
                deleted = now if tombstone else None
                conn.execute(
                    """
                    INSERT INTO playlist_items (playlist_id, canonical_id, position, deleted_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (playlist_id, canonical, position, deleted),
                )
        rows = {
            (row["playlist_id"], row["canonical_id"]): row["id"]
            for row in conn.execute("SELECT id, playlist_id, canonical_id FROM playlist_items")
        }
        for playlist_id in ("pl_jazz", "pl_rock"):
            for provider in PROVIDERS:
                remote = _remote(provider, playlist_id)
                items = []
                for canonical in ["A", *FILLERS]:
                    item_id = rows[(playlist_id, canonical)]
                    library = _library_id(provider, canonical)
                    conn.execute(
                        """
                        INSERT INTO playlist_item_provider_map (
                            playlist_item_id, provider, provider_item_id
                        ) VALUES (?, ?, ?)
                        """,
                        (
                            item_id,
                            provider,
                            f"{remote}:{library or _prefix(provider) + '-' + canonical}",
                        ),
                    )
                    items.append(
                        {
                            "canonical_id": canonical,
                            "catalog_id": f"{_prefix(provider)}-{canonical}",
                            "item_id": item_id,
                            "library_item_id": library,
                        }
                    )
                for scope in (f"playlist:{playlist_id}", f"live:playlist:{playlist_id}"):
                    _write_snapshot(conn, provider, scope, {"items": items}, now)
        liked = [
            {"canonical_id": canonical, "catalog_id": f"{_prefix(provider)}-{canonical}"}
            for canonical in ["A", *FILLERS]
        ]
        for provider in PROVIDERS:
            payload = [
                dict(row, catalog_id=f"{_prefix(provider)}-{row['canonical_id']}") for row in liked
            ]
            _write_snapshot(conn, provider, "likes", payload, now)
            _write_snapshot(conn, provider, "live:likes", payload, now)


class _Library:
    def __init__(self) -> None:
        self.missing_handles: set[tuple[str, str, str]] = set()
        self.handle_overrides: dict[tuple[str, str, str], str] = {}
        self.playlists = {
            provider: {
                _remote(provider, playlist): ["A", *FILLERS] for playlist in ("pl_jazz", "pl_rock")
            }
            for provider in PROVIDERS
        }
        self.playlists["spotify"][_remote("spotify", "pl_jazz")].append("D")
        self.playlists["spotify"][_remote("spotify", "pl_rock")].remove("A")
        self.likes = {provider: ["A", *FILLERS] for provider in PROVIDERS}
        self.likes["spotify"] = [*FILLERS]

    def drop_like(self, provider: str, catalogs: list[str]) -> None:
        self.likes[provider] = [
            canonical
            for canonical in self.likes[provider]
            if f"{_prefix(provider)}-{canonical}" not in catalogs
        ]

    def drop_playlist(self, provider: str, remote: str, catalogs: list[str]) -> None:
        self.playlists[provider][remote] = [
            canonical
            for canonical in self.playlists[provider][remote]
            if f"{_prefix(provider)}-{canonical}" not in catalogs
        ]

    def add_playlist(self, provider: str, remote: str, catalogs: list[str]) -> None:
        members = self.playlists[provider][remote]
        for catalog in catalogs:
            canonical = catalog.split("-", 1)[1]
            if canonical not in members:
                members.append(canonical)

    def tracks(self, provider: str, name: str, remote: str | None) -> list[RemoteTrack]:
        if name == "likes":
            canonicals = self.likes[provider]
        else:
            canonicals = self.playlists[provider][remote]
        rows = []
        for canonical in canonicals:
            track = _track(provider, canonical)
            key = (provider, name, canonical)
            if key in self.missing_handles:
                track = track.model_copy(update={"library_item_id": None})
            elif key in self.handle_overrides:
                track = track.model_copy(update={"library_item_id": self.handle_overrides[key]})
            rows.append(track)
        return rows


def _snapshot_items(conn, provider: str, scope: str) -> list[dict]:
    row = conn.execute(
        "SELECT snapshot_json FROM sync_snapshots WHERE provider=? AND scope=?",
        (provider, scope),
    ).fetchone()
    payload = json.loads(row[0])
    items = payload["items"] if isinstance(payload, dict) else payload
    return items


def _align(library: _Library) -> None:
    """Same membership everywhere, including Likes and Rock."""

    for provider in PROVIDERS:
        library.likes[provider] = ["A", *FILLERS]
        for playlist in ("pl_jazz", "pl_rock"):
            library.playlists[provider][_remote(provider, playlist)] = ["A", *FILLERS]


def _insert_b(conn) -> None:
    conn.execute(
        """
        INSERT INTO tracks (
            canonical_id, display_title, display_artist, norm_artist, norm_title
        ) VALUES ('B', 'B', 'Artist', 'artist', 'b')
        """
    )
    for provider in PROVIDERS:
        conn.execute(
            """
            INSERT INTO track_provider_map (canonical_id, provider, catalog_id, status)
            VALUES ('B', ?, ?, 'active')
            """,
            (provider, f"{_prefix(provider)}-B"),
        )
