"""Text, ISRC, and version-tag normalization."""

import pytest

from music_brain.matching.normalize import (
    artist_relation,
    artist_title,
    catalog_search_terms,
    extract_version_tags,
    hangul_romanizations,
    normalize_album,
    normalize_isrc,
    normalize_text,
    split_credits,
    strip_classical_movement_numeral,
    strip_classical_movement_numeral_text,
    title_aliases,
    versions_compatible,
)


def test_normalize_text_folds_case_diacritics_and_punctuation() -> None:
    assert normalize_text("  Café & Café!! ") == "cafe and cafe"
    assert normalize_text("Tides,   World") == "tides world"
    assert normalize_text("Ａ") == "a"
    assert normalize_text(None) == ""
    assert normalize_text("") == ""


def test_normalize_isrc_accepts_only_twelve_alphanumerics() -> None:
    assert normalize_isrc("us-abc-12-34567") == "USABC1234567"
    assert normalize_isrc("  USABC1234567 ") == "USABC1234567"
    assert normalize_isrc("USABC123456") is None
    assert normalize_isrc("not-an-isrc") is None
    assert normalize_isrc(None) is None


def test_version_tags_and_compatibility_guards() -> None:
    base, tags = extract_version_tags("Song (Live at Rome)", "Studio Album")
    assert base == "Song"
    assert "live" in tags
    assert "classical_movement" not in tags

    remix_base, remix_tags = extract_version_tags("Song - The Remix", "")
    assert remix_base == "Song"
    assert "remix" in remix_tags

    acoustic_base, acoustic_tags = extract_version_tags("Song [Acoustic]", "")
    assert acoustic_base == "Song"
    assert acoustic_tags == frozenset({"acoustic"})

    remaster_base, remaster_tags = extract_version_tags("Song (Remastered 2011)", "Album")
    assert remaster_base == "Song"
    assert "remaster" in remaster_tags

    studio, studio_tags = extract_version_tags("Song", "Album")
    live, live_tags = extract_version_tags("Song (Live)", "Album")
    assert versions_compatible(studio_tags, live_tags) is False
    assert versions_compatible(studio_tags, remix_tags) is False
    assert versions_compatible(studio_tags, acoustic_tags) is False
    assert versions_compatible(live_tags, live_tags) is True
    assert versions_compatible(studio_tags, remaster_tags) is True
    assert studio == "Song"
    assert live == "Song"

    first, first_tags = extract_version_tags("Symphony No. 5: I. Allegro", "Composer")
    second, second_tags = extract_version_tags("Symphony No. 5: II. Andante", "Composer")
    assert "classical_movement" in first_tags
    assert "classical_movement" in second_tags
    assert first != second
    assert versions_compatible(first_tags, studio_tags) is False
    assert versions_compatible(first_tags, second_tags) is True


@pytest.mark.parametrize(
    "edition", ["- Single", "– EP", "(2018 Remaster)", "(Rudy Van Gelder Edition)"]
)
def test_album_packaging_only(edition):
    assert normalize_album(f"Release {edition}") == "release"
    assert normalize_album(f"Release (Live) {edition}") == "release live"
    assert normalize_album(f"Release {edition} Vol. 2") != "release"


def test_credits_keep_roles_and_primary_aliases():
    core, credits = split_credits("가수 (Singer), B", "Title [ft. C & D] (Prod. by E)")
    other, reordered = split_credits("Singer, B, D", "Title (Prod. E) (featuring C)")
    assert normalize_text(core) == normalize_text(other) == "title"
    assert credits.producers == (frozenset({"e"}),)
    assert artist_relation(credits, reordered) == "exact"
    assert artist_relation(credits, split_credits("E", "Title")[1]) == "different"
    assert normalize_text("1, 2, 3, 4") == normalize_text("1,2,3,4")
    assert normalize_text("J'Vel") == normalize_text("J′Vel")
    assert normalize_text("PaPerfly") == normalize_text("Paperfly")


@pytest.mark.parametrize("marker", ["en vivo", "라이브", "a cappella", "VIP Mix", "sped up"])
def test_strict_version_markers_in_title_and_album(marker):
    core, tags = extract_version_tags(f"Song ({marker})", "Release")
    assert core == "Song"
    assert not versions_compatible(tags, frozenset())
    _, album_tags = extract_version_tags("Song", f"Release [{marker}] (Deluxe)")
    assert not versions_compatible(album_tags, frozenset())


@pytest.mark.parametrize("marker", ['Op. 4', 'KV 42', 'IV. Allegro'])
def test_classical_markers_preserve_movement_identity(marker):
    title = f"Work ({marker})"
    assert extract_version_tags(title, "") == (title, frozenset({"classical_movement"}))


def test_complete_bilingual_title_keys():
    title, latin, native = ("夕陽（After Sunset）", "After Sunset", "夕陽")
    assert title_aliases(title) == {normalize_text(t) for t in (title, latin, native)}


def test_incomplete_or_edition_titles_keep_only_full_key():
    title = "Song (日本語版)"
    assert title_aliases(title) == {normalize_text(title)}


def test_japanese_voicing_survives_alias_normalization():
    assert title_aliases("Sunset (バラ)") & title_aliases("ハラ") == set()


def test_missing_artist_parses_one_delimited_dash():
    dash = " – "
    title = f"Group{dash}Song - Part Two"
    assert artist_title("  ", title) == ("Group", "Song - Part Two")
    assert artist_title("Other", title) == ("Other", title)
    assert artist_title("", "Group-Song") == ("", "Group-Song")


@pytest.mark.parametrize("native,roman", [("신라", "silla"), ("바다", "bada")])
def test_romanization_uses_precomposed_or_decomposed_jamo(native, roman):
    assert roman in hangul_romanizations(native)
    assert not hangul_romanizations("달")
    assert not hangul_romanizations("바다 II")


def test_bonus_track_suffix_keeps_album_identity():
    suffix = "[With Bonus Tracks]"
    assert normalize_album(f"Paper Sky {suffix} - EP") == "paper sky"
    assert normalize_album(f"Paper Sky {suffix} Vol. 2") != "paper sky"


def test_album_feature_keeps_other_qualifiers():
    credit = "(feat. A & B)"
    assert normalize_album(f"Song {credit} [Acoustic] - Single") == "song acoustic"
    assert normalize_album("Song (With Friends)") == "song with friends"
    assert normalize_album("Song (feat. A - Second Session)") != "song"


def test_numbered_album_episode():
    episode = "Ep4"
    assert normalize_album(f"Show {episode}") == "show episode 4"
    assert normalize_album(f"Show {episode}") != normalize_album("Show Episode 14")
    assert normalize_album("Step 4") == "step 4"
    assert normalize_album("Show Ep 4a") == "show ep 4a"


def test_orchestral_version_is_explicit():
    qualifier = "[Orchestral Arrangement]"
    base, tags = extract_version_tags(f"Song {qualifier}", "Release")
    assert base == "Song" and "orchestral" in tags
    assert not versions_compatible(tags, frozenset())
    assert "orchestral" in extract_version_tags("Song", "Release (Orchestral Version)")[1]
    assert extract_version_tags("Orchestral Dreams", "Release [Orchestral]") == (
        "Orchestral Dreams",
        frozenset(),
    )


def test_swapped_co_artists_match_exact_without_loosening_subsets():
    _, left = split_credits(
        "Tobin Alder & Mistvale Wind Symphony",
        "Coastal Lanterns: Reeds",
    )
    _, right = split_credits(
        "Mistvale Wind Symphony & Tobin Alder",
        "Coastal Lanterns: III. Reeds",
    )
    assert artist_relation(left, right) == "exact"

    _, with_guest = split_credits(
        "Mistvale Wind Symphony & Tobin Alder",
        "Coastal Lanterns: III. Reeds (feat. Guest)",
    )
    assert artist_relation(left, with_guest) == "conflict"

    _, subset = split_credits("Mistvale Wind Symphony", "Coastal Lanterns: III. Reeds")
    assert artist_relation(left, subset) == "different"


def test_classical_movement_numeral_strip_and_search_terms():
    assert (
        strip_classical_movement_numeral_text("Coastal Lanterns: III. Reeds")
        == "Coastal Lanterns: Reeds"
    )
    assert strip_classical_movement_numeral("Coastal Lanterns: II. Waking Tide") == (
        "coastal lanterns waking tide"
    )
    assert strip_classical_movement_numeral_text("Symphony No. 5: I.") is None
    assert strip_classical_movement_numeral_text("Symphony No. 5: I. II") is None
    assert strip_classical_movement_numeral_text("Coastal Lanterns: Reeds") is None

    terms = catalog_search_terms(
        "Mistvale Wind Symphony & Tobin Alder",
        "Coastal Lanterns: III. Reeds",
    )
    assert "Mistvale Wind Symphony Coastal Lanterns: III. Reeds" in terms
    assert "Mistvale Wind Symphony Coastal Lanterns: Reeds" in terms
