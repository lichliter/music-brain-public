"""Read one provider copy as physical entries.

These readers reuse the provider decoders, but not the older engine's private
membership proofs. An entry needs a physical handle. Identity is a separate
lookup, and an entry nobody can identify is simply carried along.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace

from music_brain.ingest import spotify
from music_brain.ingest.http import (
    ConnectorNotIncluded,
    ProviderIngestionError,
    ProviderRequestError,
)
from music_brain.ingest.models import RemoteTrack
from music_brain.playlist_sync.model import Entry
from music_brain.sync.writers import Writer, segment


@dataclass
class RawEntry:
    handle: str
    catalog: str | None
    track: RemoteTrack | None
    # The row's own labels, when the service cannot say which song it is.
    tags: RemoteTrack | None = None


@dataclass
class RawRead:
    status: str  # complete | partial | failed | unchanged
    entries: list[RawEntry]
    reason: str | None = None
    rows: int = 0
    snapshot: str | None = None
    # Entries of the last checkpoint that are still there, although this read did not
    # return them.
    still: list[Entry] = field(default_factory=list)
    # What the read cost, where the service counts requests.
    requests: int = 0


SOURCE_HANDLE = "v:"  # a Recap row's video and occurrence; never written through


def failed(reason: str) -> RawRead:
    return RawRead("failed", [], reason)


async def read_spotify(
    writer: Writer, remote: str, first: list[RawEntry] | None = None
) -> RawRead:
    """``first`` are the rows it certainly starts with. Then its end shows the rest."""
    path = f"/v1/playlists/{segment(remote)}/items?limit=100"
    try:
        if first is not None:
            body = await writer.http("GET", f"{path}&offset={len(first)}")
            rows = body.get("items")
            if isinstance(rows, list) and body.get("total") == len(first) + len(rows):
                end = _spotify_rows(rows)
                return replace(end, entries=[*first, *end.entries], rows=len(first) + end.rows)
        rows = await writer.pages(path, "items")
    except ProviderIngestionError:
        return failed("spotify_pages")
    except ProviderRequestError as exc:
        if exc.status == 404:
            return failed("missing")
        raise
    return _spotify_rows(rows)


def _spotify_rows(rows: list) -> RawRead:
    entries = []
    unkeyed = 0
    for row in rows:
        track = spotify._track_from_saved(row, Counter())
        if track is not None:
            # Spotify can serve a relinked track in place of the saved one. The
            # saved id names the occurrence and is what a removal must send.
            saved = track.raw_metadata.get("linked_from_id")
            entries.append(RawEntry(saved or track.catalog_id, track.catalog_id, track))
            if saved:
                # An older checkpoint may name the served id instead, so this
                # read cannot prove either id was removed.
                unkeyed += 1
            continue
        item = None
        if isinstance(row, dict):
            item = row.get("item") if "item" in row else row.get("track")
        uri = item.get("uri") if isinstance(item, dict) else None
        if isinstance(uri, str) and uri.startswith(("spotify:local:", "spotify:episode:")):
            # A local file or episode keeps its place. It is never identified.
            entries.append(RawEntry(uri, None, None))
        else:
            unkeyed += 1
    return RawRead("partial" if unkeyed else "complete", entries, rows=len(rows))


class AppleReader:
    """Supply a complete playlist or fail the read."""

    def __init__(self, writer: Writer, data_dir) -> None:
        self.writer = writer

    async def read(self, remote: str) -> RawRead:
        raise ConnectorNotIncluded()


async def read_ytm(writer, remote: str, *, source_only: bool = False) -> RawRead:
    raise ConnectorNotIncluded()
