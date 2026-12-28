"""Spotify may report a new save without an intervening read of the absence."""



from collections import Counter

from music_brain.ingest import spotify

OLD = "2026-01-01T01:00:00Z"
NEW = "2026-01-02T01:00:00Z"


def _saved(ids, timestamp):
    return [
        spotify._track_from_saved(
            {
                "track": {
                    "type": "track",
                    "id": f"spotify{i}",
                    "name": f"Song {i}",
                    "artists": [{"name": "Artist"}],
                    "album": {"name": "Album"},
                    "duration_ms": 180000,
                },
                **({"added_at": timestamp} if i == 0 and timestamp is not None else {}),
            },
            Counter(),
        )
        for i in sorted(ids)
    ]


def test_spotify_save_comparison_needs_the_same_exact_copy():
    from music_brain.ingest.snapshots import LikeCopies

    maps = {("spotify", "0"): {"catalog_id": "x", "library_item_id": None, "status": "active"}}
    old = dict(canonical_id="0", catalog_id="x", added_at=OLD)
    new = dict(old, added_at=NEW)

    def copies(*rows):
        return LikeCopies("spotify", "likes", rows, maps)

    assert copies(new).spotify_resaves(copies(old)) == {"0"}
    for change in (
        {"canonical_id": "former"},
        {"catalog_id": "replacement"},
        {"library_item_id": "changed"},
        {"like_receipt_unverified": True},
        {"removal_unverified": True},
        {"added_at": "not a timestamp"},
    ):
        assert not copies(new).spotify_resaves(copies(old | change))
        assert not copies(new | change).spotify_resaves(copies(old))
    assert not copies(new, new).spotify_resaves(copies(old))
    assert not copies(new).spotify_resaves(copies(old, old))


def test_time_is_local_to_spotify_likes_and_requires_a_valid_instant():
    from music_brain.ingest.snapshots import spotify_like_evidence, spotify_saved_at

    song = _saved([0], NEW)[0]
    assert not spotify_like_evidence(song, "playlist:p")
    for provider in ("apple", "ytm"):
        assert not spotify_like_evidence(song.model_copy(update={"provider": provider}), "likes")
    for value in (
        "invalid",
        "2026-01-01",
        "2026-02-30T10:00:00Z",
        "2026-01-02T01:00:00+00:61",
        "0001-01-01T00:00:00+01:00",
        "9999-12-31T23:59:59-01:00",
        {},
        [],
        None,
    ):
        assert spotify_saved_at(value) is None
