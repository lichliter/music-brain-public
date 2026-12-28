"""Preserve acquisition identity when handling decoded tracks."""

import time

from music_brain.ingest.models import RemoteTrack


class ScopeTracks(list[RemoteTrack]):
    """Decoded tracks for one scope."""

    def __init__(self, items: list[RemoteTrack]) -> None:
        super().__init__(items)
        # A quiet confirmation can reuse an earlier peer list. Copying that
        # list must never turn it into another independent physical read.
        self._read_id = time.monotonic_ns()
        # Stamp rows on acquisition, before a caller can copy them into a
        # later response. Apple can share one row between two scopes. Keep
        # its original stamp across both wrappers, outside model_dump().
        for track in self:
            if isinstance(track, RemoteTrack) and track.provider in ("spotify", "apple"):
                if not hasattr(track, "_peer_read_id"):
                    track._peer_read_id = self._read_id
