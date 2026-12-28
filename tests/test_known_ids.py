"""Catalog copy validation and the per-song sync’s handling of held IDs."""

from dataclasses import replace
from itertools import permutations

import pytest

from music_brain.db import init_db, utcnow
from music_brain.ingest.snapshots import _write_snapshot, provider_maps
from music_brain.playlist_sync.identity import Identity
from music_brain.sync.catalog_disappearance import HOLD_MEMORY_SCOPE
from music_brain.sync.known_ids import KnownId, choose_addition

AUDIO = "a" * 11
VIDEO = "y" * 11
PRIMARY = KnownId(VIDEO, verified=True, media="audio", playable=True)
OTHER = replace(PRIMARY, catalog_id=AUDIO)


@pytest.mark.parametrize(
    "provider,ids",
    [("ytm", (AUDIO, VIDEO)), ("spotify", ("a" * 22, "z" * 22)), ("apple", ("1000", "2000"))],
)
def test_quality_then_stable_id_for_equivalent_copies(provider, ids):
    first, second = (replace(PRIMARY, catalog_id=catalog) for catalog in ids)
    for items in permutations((first, second, first)):
        assert choose_addition(provider, iter(items)) == ids[0]
    assert choose_addition(provider, [first, replace(second, quality=2)]) == ids[1]
    assert choose_addition("other", [first, second]) is None


def test_ineligible_or_contradictory_copies_cannot_win():
    field = dict(verified=1)
    bad = replace(OTHER, **field)
    assert choose_addition("ytm", [bad]) is None
    for items in permutations((PRIMARY, bad, OTHER)):
        assert choose_addition("ytm", items) == VIDEO
    assert choose_addition("ytm", [OTHER, replace(OTHER, quality=1)]) is None


def test_bad_identifiers_never_establish_a_new_target():
    catalog = "urn:track:invalid"
    assert choose_addition("ytm", [replace(OTHER, catalog_id=catalog)]) is None


@pytest.mark.parametrize("held", [VIDEO, AUDIO])
def test_catalog_hold_blocks_only_the_named_copy_without_changing_ownership(settings, held):
    with init_db(settings.db_path).transaction() as conn:
        conn.execute("INSERT INTO tracks(canonical_id) VALUES('owner')")
        conn.execute(
            "INSERT INTO track_provider_map(canonical_id,provider,catalog_id) "
            "VALUES('owner','ytm',?)",
            (VIDEO,),
        )
        conn.execute(
            "INSERT INTO track_provider_aliases(canonical_id,provider,catalog_id) "
            "VALUES('owner','ytm',?)",
            (AUDIO,),
        )
        entries = {held: dict(kind="relinked", blocking=True)}
        _write_snapshot(conn, "ytm", HOLD_MEMORY_SCOPE, dict(entries=entries), utcnow())
        maps = provider_maps(conn)
        before = conn.total_changes
        identity = Identity(conn)
        assert identity.target("ytm", ["owner"]) == (None if held == VIDEO else (VIDEO, "owner"))
        assert identity.owners["ytm", held] == "owner"
        assert conn.total_changes == before
        assert maps == provider_maps(conn)
        assert maps["ytm", "owner"]["catalog_id"] == VIDEO
