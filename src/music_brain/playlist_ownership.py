"""Who may be mirrored, and which scope selects those playlists.

The owned-playlist mirror copies lists the user owns onto Spotify, Apple Music,
and YouTube Music, including lists that exist on only one service. Explicit
``sync_mode='ignored'`` rows stay out. So do followed lists and collaborative
lists whose owner is not established, even when an earlier pass promoted them
to ``two_way`` and locked that choice.

Established ownership:

- Spotify compares the playlist owner id with the signed-in user. A
  collaborative playlist the user owns is eligible. A different owner is not,
  including when ``collaborative`` is true.
- YouTube Music uses the playlist ``owned`` flag, or an author of "you" /
  "your library" when that flag is absent. ``owned: false`` is not overridden.
  A ``setVideoId`` is a track occurrence id and is not ownership. A named
  author other than the user is not ownership. Playlists that omit both the
  flag and the author stay unowned: library membership includes followed lists.
- Apple Music library playlists expose ``canEdit``, not an owner id. ``canEdit``
  is true for the owner and for collaborators. A collaborative playlist, or one
  with a curator name, is therefore not owned. A non-collaborative editable
  playlist is the strongest signal Apple returns, and it is treated as owned.

Stored rows:

- Planning reads ``playlist_provider_map``. Apple rows with ``is_collaborative``
  stay ineligible even if ``is_owner`` was stored from ``canEdit``.
- Re-audit splits mixed ownership when the stored occurrences are provider-specific.
  The owned copy keeps the original canonical ID and user selection. A mixed
  playlist with shared live history or a pending write is held for repair.
- YouTube rows already marked owned stay eligible until the next library read.
  That read no longer sets ``is_owner`` from occurrence ids, so a re-audit
  clears false owners. This pass does not guess which existing YouTube rows
  came from occurrence ids alone, because those rows are indistinguishable from
  playlists YouTube marked ``owned``.
"""

from typing import Any

from music_brain.constants import PROVIDERS

# Missing destinations are filled only for these live scopes, and only when
# the request allows creates. ``likes_and_paired`` stays paired providers only.
MIRROR_CREATE_SCOPES = frozenset({"all_two_way", "owned_playlists", "playlist"})
_YTM_SELF = frozenset({"you", "your library"})


def established_owner(provider: str, is_owner: bool, is_collaborative: bool) -> bool:
    """True when this provider copy is evidence the user owns the playlist."""
    if provider not in PROVIDERS or not is_owner:
        return False
    if provider == "apple" and is_collaborative:
        return False
    return True


def owned_playlist_sql(playlist_id_sql: str) -> str:
    """SQL existence check. ``playlist_id_sql`` must be a fixed column expression."""
    return f"""(EXISTS (
        SELECT 1 FROM playlist_provider_map AS own
        WHERE own.playlist_id = {playlist_id_sql}
    ) AND NOT EXISTS (
        SELECT 1 FROM playlist_provider_map AS unowned
        WHERE unowned.playlist_id = {playlist_id_sql}
          AND (unowned.is_owner = 0
               OR (unowned.provider = 'apple' AND unowned.is_collaborative = 1))
    ))"""


def not_adopted_sql(playlist_id_sql: str) -> str:
    """Playlists adopted by the per-song playlist sync are not planned here.

    ``music_brain.playlist_sync`` owns their membership. Only pass a fixed SQL
    column.
    """
    return f"""NOT EXISTS (
        SELECT 1 FROM playlist_sync_state AS adopted
        WHERE adopted.playlist_id = {playlist_id_sql}
    )"""


def playlist_songs_sql() -> str:
    """A subquery with every ``(playlist_id, canonical_id)`` in a playlist now.

    ``playlist_items`` stops changing once the per-song sync adopts a playlist.
    """
    return f"""(
        SELECT item.playlist_id, item.canonical_id FROM playlist_items AS item
        WHERE item.deleted_at IS NULL AND {not_adopted_sql("item.playlist_id")}
        UNION ALL SELECT s.playlist_id, song.key
        FROM playlist_sync_state AS s, json_each(s.desired_json) AS song
    )"""


def ytm_mirror_sql(playlist_id_sql: str) -> str:
    """A linked source and two owned destinations. Only pass a fixed SQL column.

    This is a selection check. The routine also verifies all three remote
    identities and both destination owners against the current inventory.
    """
    return f"""(3 = (
        SELECT count(*) FROM playlist_provider_map AS mirror
        WHERE mirror.playlist_id = {playlist_id_sql}
          AND trim(mirror.provider_playlist_id) != ''
          AND (mirror.provider = 'ytm'
               OR (mirror.is_owner = 1 AND (mirror.provider = 'spotify'
                                            OR mirror.is_collaborative = 0)))
    ))"""


def one_way_sql(playlist_id_sql: str) -> str:
    """A YouTube Music list whose other copies, as far as there are any, are the user's own.

    The per-song sync creates the ones that are missing. Only pass a fixed SQL column.
    """
    return f"""(EXISTS (
        SELECT 1 FROM playlist_provider_map AS source
        WHERE source.playlist_id = {playlist_id_sql} AND source.provider = 'ytm'
          AND trim(source.provider_playlist_id) != ''
    ) AND NOT EXISTS (
        SELECT 1 FROM playlist_provider_map AS copy
        WHERE copy.playlist_id = {playlist_id_sql} AND copy.provider != 'ytm'
          AND (copy.is_owner = 0 OR (copy.provider = 'apple' AND copy.is_collaborative = 1))
    ))"""


def apple_library_ownership(attributes: dict[str, Any]) -> tuple[bool, bool]:
    """Return ``(is_owner, is_collaborative)`` from a library-playlist resource."""
    collaborative = bool(attributes.get("isCollaborative", False))
    can_edit = bool(attributes.get("canEdit", False))
    curator = attributes.get("curatorName")
    named_other = isinstance(curator, str) and bool(curator.strip())
    return can_edit and not collaborative and not named_other, collaborative


def ytm_is_owner(playlist: dict[str, Any]) -> bool:
    """YouTube Music ownership. Track occurrence ids are ignored."""
    owned = playlist.get("owned")
    if owned is True:
        return True
    if owned is False:
        return False
    return _author_name(playlist).lower() in _YTM_SELF


def _author_name(playlist: dict[str, Any]) -> str:
    author = playlist.get("author")
    if isinstance(author, dict):
        name = author.get("name")
        return name.strip() if isinstance(name, str) else ""
    if isinstance(author, str):
        return author.strip()
    return ""
