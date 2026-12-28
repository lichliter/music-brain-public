"""Membership-only checks for an acknowledged Apple append still lacking a handle."""

from itertools import chain

from music_brain.ingest.apple import PurchaseOccurrence
from music_brain.matching.ytm_upload_inventory import _load, _tokens


def _other_claim(conn, owner, handle):
    """Even a retired binding can retain a competing handle in its raw document."""
    # Escaped IDs and padded legacy values can veto, never establish ownership.
    for catalog, library, raw in conn.execute(
        """SELECT catalog_id,library_item_id,raw_json FROM track_provider_bindings
           WHERE provider='apple' AND canonical_id!=:owner AND (
               instr(catalog_id,:handle) OR instr(library_item_id,:handle)
               OR instr(raw_json,:handle) OR instr(raw_json,char(92)||'u'))""",
        {"owner": owner, "handle": handle},
    ):
        try:
            tokens = _tokens(_load(raw)) if raw is not None else ()
            if any(isinstance(t, str) and t.strip() == handle
                   for t in chain((catalog, library), tokens)):
                return True
        except (ValueError, RecursionError):
            return True
    return False


def _unique_slot(conn, remote, position, key):
    """Check the encoded remote even for maps filed under a different local playlist."""
    prefix = remote + ":"
    for (other,) in conn.execute(
        """SELECT provider_item_id FROM playlist_item_provider_map WHERE provider='apple'
           AND provider_item_id>=? AND provider_item_id<? AND provider_item_id!=?""",
        (prefix, remote + ";", key),
    ):
        ordinal, separator, _ = other[len(prefix):].partition(":")
        # The occurrence reader recognizes any decimal ordinal. Only the exact
        # spelling can support a receipt, but all spellings can contradict it.
        if separator and ordinal.isdecimal():
            try:
                if int(ordinal) == position:
                    return False
            except ValueError:
                return False
    return True


def verified_append(conn, key, remote, catalog, item, audit, meta):
    """Constrain an independently verified private purchase to its stored append.

    The two receipt parsers have checked the active owner, item ID and ordinal.
    Require the bare checkpoint format on both sides, including literal flags.
    """
    return (
        key == f"{remote}:{item.position}:{catalog}" and item.position == audit.position
        and meta.get("live") is True and meta.get("apple_ownership_ambiguous") is True
        and all(
            row.keys() == {
                "canonical_id", "catalog_id", "item_id", "position", "library_item_id",
                "append_acknowledged", "removal_unverified",
            }
            and type(row["item_id"]) is int and row["library_item_id"] is None
            and row["append_acknowledged"] is True and row["removal_unverified"] is True
            for row in (item.row, audit.row)
        )
        and _unique_slot(conn, remote, item.position, key)
        and not _other_claim(conn, item.logical, catalog)
    )


def consistent_slots(groups, checkpoints):
    """A second explicit claim in either raw list vetoes a positional receipt."""
    slots = {
        r.position: r.purchase for receipts in groups.values() for r in receipts
        if r.purchase and r.purchase.position is not None
    }
    if not slots:
        return True
    handles = {proof.handle for proof in slots.values()}
    for rows in checkpoints:
        for pos, row in enumerate(rows):
            if pos in slots:
                continue  # Both complete rows at this ordinal passed verified_append.
            if type(row.get("position", pos)) is not int or row.get("position", pos) != pos:
                return False
            if any(
                isinstance(value := row.get(key), str) and value.strip() in handles
                for key in ("catalog_id", "library_item_id", "historical_library_item_id")
            ):
                return False
    return True


def witness(track) -> PurchaseOccurrence | None:
    proof = getattr(track, "_apple_retained_purchase", None)
    return proof if isinstance(proof, PurchaseOccurrence) and proof.position is not None else None
