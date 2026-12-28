"""Only independently acquired Apple playlist rows can lift a swap veto."""

from time import monotonic_ns

from music_brain.ingest.models import RemoteTrack
from music_brain.sync.live_reads import ScopeTracks
from music_brain.sync.ytm_video_swap import _fresh_swap_rows


def test_old_plain_row_cannot_gain_acquisition_by_wrapping():
    old = RemoteTrack(provider="apple", catalog_id="123")
    start = monotonic_ns()
    wrapped = ScopeTracks([old.model_copy()])
    fresh = RemoteTrack(provider="apple", catalog_id="123")
    window = start, monotonic_ns()
    assert _fresh_swap_rows([[fresh]], window, apple=True)
    assert not hasattr(fresh, "_peer_read_id")
    assert not _fresh_swap_rows([wrapped], window, apple=True)
    assert not _fresh_swap_rows([[old]], window, pair=True)
    assert not hasattr(old, "_contention_window")
    del fresh._apple_row_read_id
    assert not _fresh_swap_rows([[fresh]], window, pair=True)
