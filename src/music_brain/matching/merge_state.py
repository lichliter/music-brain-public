"""Move local sync state without changing recording or occurrence receipts."""

import hashlib
import json
import sqlite3

from music_brain.ingest.snapshots import (
    _spotify_veto_state,
    latest_spotify_save,
    playlist_fallback_receipt,
)
from music_brain.sync.snapshots import (
    _like_scopes,
    resolve_snapshot_bindings,
    restore_legacy_playlist_owners,
)


def _retarget(value, old: str, target: str, keys=("canonical_id", "binding_canonical_id")) -> bool:
    changed = False
    if isinstance(value, dict):
        for key in keys:
            if value.get(key) == old:
                value[key] = target
                changed = True
        for nested in value.values():
            changed |= _retarget(nested, old, target, keys)
    elif isinstance(value, list):
        for nested in value:
            changed |= _retarget(nested, old, target, keys)
    return changed


def _replace_snapshot(conn, sid, payload):
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    # A hash change fires the new-observation triggers. This is only an
    # identity edit, so restore every hold, including unrelated recordings.
    absences = conn.execute(
        "SELECT * FROM routine_like_absences WHERE snapshot_id=?", (sid,)
    ).fetchall()
    receipts = conn.execute(
        "SELECT * FROM contradicted_like_receipts WHERE snapshot_id=?", (sid,)
    ).fetchall()
    gains = conn.execute(
        "SELECT gain_snapshot_id, canonical_id FROM routine_like_conflicts "
        "WHERE gain_snapshot_id=?",
        (sid,),
    ).fetchall()
    conn.execute(
        "UPDATE sync_snapshots SET snapshot_json=?, snapshot_hash=? WHERE id=?",
        (encoded, digest, sid),
    )
    conn.executemany("INSERT OR IGNORE INTO routine_like_absences VALUES (?,?)", absences)
    conn.executemany(
        "INSERT OR IGNORE INTO contradicted_like_receipts VALUES (?,?,?)", receipts
    )
    conn.executemany(
        "UPDATE routine_like_conflicts SET gain_snapshot_id=? WHERE canonical_id=?", gains
    )


def _rewrite_spotify_veto(conn, saves, absent, old=None, target=None):
    checkpoint = conn.execute(
        "SELECT id, snapshot_hash, captured_at FROM sync_snapshots "
        "WHERE provider='spotify' AND scope='live:likes'"
    ).fetchone()
    if old in saves:
        if old not in absent or (target in saves and target not in absent):
            absent.discard(target)
        else:
            absent.add(target)
        absent.discard(old)
        saves[target] = latest_spotify_save(saves.get(target), saves.pop(old))
    veto = {"checkpoint": list(checkpoint), "saves": saves, "absent": sorted(absent)}
    encoded = json.dumps(veto, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    conn.execute(
        "UPDATE sync_snapshots SET snapshot_json=?, snapshot_hash=? "
        "WHERE provider='spotify' AND scope='veto:likes'",
        (encoded, hashlib.sha256(encoded.encode()).hexdigest()),
    )


def _rewrite_checkpoints(conn: sqlite3.Connection, old: str, target: str) -> None:
    # Spotify's provisional saves are keyed by canonical id and explicitly
    # pinned to the prior live hash. Never revive an already-stale veto.
    saves, absent = _spotify_veto_state(conn)
    for sid, raw in conn.execute(
        "SELECT id, snapshot_json FROM sync_snapshots WHERE instr(snapshot_json, ?)", (old,)
    ).fetchall():
        payload = json.loads(raw)
        if not _retarget(payload, old, target):
            continue
        _replace_snapshot(conn, sid, payload)
    if saves:
        _rewrite_spotify_veto(conn, saves, absent, old, target)
    _rewrite_pending_playlists(conn, old, target)


def _rewrite_pending_playlists(conn, old, target, split_provider=None):
    keys = ("binding_canonical_id",) if split_provider else ("canonical_id", "binding_canonical_id")
    for provider, scope, raw in conn.execute(
        "SELECT provider, scope, entries_json FROM pending_playlist_writes "
        "WHERE :provider IS NULL OR provider=:provider", {"provider": split_provider}
    ).fetchall():
        payload = json.loads(raw)
        if _retarget(payload, old, target, keys):
            conn.execute(
                "UPDATE pending_playlist_writes SET entries_json=? WHERE provider=? AND scope=?",
                (json.dumps(payload, sort_keys=True), provider, scope),
            )


def split_sync_state(conn, old, target, provider, now):
    """Detach receipts before moving the binding, preserving the original memberships.

    Keep observed copies local to their provider. Sharing the old item ID would
    attribute a future remote loss to the wrong song. Omitting the checkpoint
    would instead make the next observation look like a new playlist append.
    """
    items = {
        str(row["id"]): row
        for row in conn.execute(
            """SELECT i.*, m.provider_item_id FROM playlist_items i
               LEFT JOIN playlist_item_provider_map m
                 ON m.playlist_item_id=i.id AND m.provider=?
               WHERE i.canonical_id=?""", (provider, old)
        )
    }
    copies = {}
    retained = set()

    def detach(item_id):
        if item_id in copies:
            return copies[item_id]
        item = items[item_id]
        meta = json.loads(item["provider_item_meta_json"] or "{}")
        detached = {"live": True, "local_to": provider}
        if provider == "apple":
            for key in ("apple_absent_from", "apple_ownership_ambiguous"):
                if key in meta:
                    detached[key] = meta.pop(key)
        if (meta.get("audit_append") or {}).get("provider") == provider:
            detached["audit_append"] = meta.pop("audit_append")
        meta["live"] = True
        conn.execute(
            "UPDATE playlist_items SET provider_item_meta_json=? WHERE id=?",
            (json.dumps(meta), item_id),
        )
        # A tombstone on the original recording cannot authorize deleting
        # a different recording. A missing copy stays local to this provider.
        copy = conn.execute(
            """INSERT INTO playlist_items
               (playlist_id,canonical_id,position,added_at,provider_item_meta_json)
               VALUES(?,?,?,?,?)""",
            (item["playlist_id"], target, item["position"], item["added_at"], json.dumps(detached)),
        ).lastrowid
        copies[item_id] = copy
        return copy

    saves, absent = _spotify_veto_state(conn) if provider == "spotify" else ({}, set())
    mapping = conn.execute("SELECT apple_likes_mapping FROM sync_settings").fetchone()[0]
    snapshots = conn.execute(
        "SELECT id,scope,snapshot_json,latest_read_complete FROM sync_snapshots WHERE provider=? "
        "ORDER BY scope LIKE 'live:%' DESC",
        (provider,),
    ).fetchall()
    scopes = {row["scope"] for row in snapshots}
    # The live checkpoint supersedes public observations even if empty or
    # incomplete. Read it first so a stale public copy cannot become a gain.
    live_copies = {}
    baselines = {
        "live:" + name if "live:" + name in scopes else name
        for name, _ in _like_scopes(provider, mapping)
    }
    tombstone = conn.execute(
        "SELECT 1 FROM likes WHERE canonical_id=? AND (NOT is_liked OR deleted_at IS NOT NULL)",
        (old,),
    ).fetchone()
    catalogs = {
        row[0]
        for row in conn.execute(
            "SELECT catalog_id FROM track_provider_bindings WHERE provider=? "
            "AND canonical_id=? AND status='active' AND coalesce(catalog_id,'')!=''",
            (provider, old),
        )
    }
    disputed = {
        row[0]
        for row in conn.execute(
            "SELECT snapshot_id FROM routine_like_absences WHERE canonical_id=? "
            "UNION SELECT snapshot_id FROM contradicted_like_receipts WHERE canonical_id=?",
            (old, old),
        )
    }
    for sid, scope, raw, complete in snapshots:
        name = scope.removeprefix("live:")
        if not name.startswith("playlist:") and name not in {"likes", "apple_library"}:
            continue
        payload = json.loads(raw)
        entries = payload.get("items") if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            continue
        bindings = resolve_snapshot_bindings(
            conn, provider, entries, require_recording=name == "likes"
        )
        if name in {"likes", "apple_library"}:
            # Splitting the physical slot cannot transfer a different release's Like.
            bindings = [
                (entry["canonical_id"], catalog)
                if playlist_fallback_receipt(entry)
                and entry["canonical_id"] != entry["binding_canonical_id"]
                else (owner, catalog)
                for entry, (owner, catalog) in zip(entries, bindings, strict=True)
            ]
        if name in {"likes", "apple_library"} and scope.startswith("live:"):
            if complete and not tombstone and sid not in disputed:
                live_copies[name] = {
                    catalog
                    for entry, (owner, catalog) in zip(entries, bindings, strict=True)
                    if owner == old
                    and catalog in catalogs
                    and isinstance(entry, dict)
                    and not entry.get("like_receipt_unverified")
                    and not entry.get("removal_unverified")
                    and not entry.get("catalog_retry_only")
                }
            else:
                live_copies[name] = set()
        owners = [cid for cid, _ in bindings]
        playlist = name.removeprefix("playlist:") if name.startswith("playlist:") else None
        # A physical split can change the binding on another release's
        # occurrence without changing that occurrence's logical owner.
        moved = _retarget(entries, old, target, ("binding_canonical_id",))
        if not playlist:
            for i, entry in enumerate(entries):
                if playlist_fallback_receipt(entry) and entry["binding_canonical_id"] == target:
                    if entry["canonical_id"] != old:
                        entry["representation"] = "detached"
                elif playlist_fallback_receipt(entry) and entry["canonical_id"] == old:
                    # A newly discovered exact slot was split away. This receipt
                    # is still on another physical binding.
                    owners[i] = None
        if old not in owners:
            if moved:
                _replace_snapshot(conn, sid, payload)
            continue
        if playlist:
            # Use other rows to disambiguate legacy copies, but don't write
            # inferred IDs or reassignment flags to unrelated receipts.
            restored = [dict(e) if isinstance(e, dict) else e for e in entries]
            restore_legacy_playlist_owners(conn, provider, playlist, restored, owners)
        elif complete and scope in baselines and not tombstone and sid not in disputed:
            # A fallback canonical ID is enough to rewrite history but not to
            # establish a Like for an unknown or unconfirmed recording.
            if any(
                owner == old
                and catalog in catalogs
                and not entry.get("like_receipt_unverified")
                and not entry.get("removal_unverified")
                and not entry.get("catalog_retry_only")
                for entry, (owner, catalog) in zip(entries, bindings, strict=True)
            ):
                conn.execute("INSERT OR IGNORE INTO likes(canonical_id) VALUES(?)", (target,))
        for index, (entry, owner) in enumerate(zip(entries, owners, strict=True)):
            if owner != old or not isinstance(entry, dict):
                continue
            if playlist:
                item_id = str(restored[index].get("item_id"))
                if playlist_fallback_receipt(entry) and entry["binding_canonical_id"] != target:
                    if item_id in items:
                        retained.add(item_id)
                    continue
                if item_id in retained:
                    continue
            entry["canonical_id"] = target
            if playlist:
                if item_id in items and items[item_id]["playlist_id"] == playlist:
                    entry["item_id"] = detach(item_id)
                else:
                    entry.pop("item_id", None)
                    entry["reassigned"] = True
        if scope in live_copies:
            entries[:] = [
                entry for entry, (owner, catalog) in zip(entries, bindings, strict=True)
                if owner != old or catalog in live_copies[scope]
            ]
        _replace_snapshot(conn, sid, payload)
    conn.execute(
        """UPDATE like_fallback_claims SET binding_canonical_id=:target,
              logical_canonical_id=CASE WHEN logical_canonical_id=:old THEN :target
                                        ELSE logical_canonical_id END,
              representation=CASE WHEN logical_canonical_id=:old THEN 'exact'
                                  ELSE 'detached' END, updated_at=:now
           WHERE provider=:provider AND binding_canonical_id=:old""",
        dict(old=old, target=target, provider=provider, now=now),
    )
    _rewrite_pending_playlists(conn, old, target, provider)
    for item_id, item in items.items():
        if item_id in retained:
            continue
        meta = json.loads(item["provider_item_meta_json"] or "{}")
        if (item["provider_item_id"] or (meta.get("audit_append") or {}).get("provider") == provider
                or (provider == "apple" and (
                    meta.get("apple_absent_from") or meta.get("apple_ownership_ambiguous")
                ))):
            detach(item_id)
    # Keep old handles available until both public and live snapshots have
    # recovered any missing occurrence IDs.
    conn.executemany(
        "UPDATE playlist_item_provider_map SET playlist_item_id=?, updated_at=? "
        "WHERE playlist_item_id=? AND provider=?",
        ((copy, now, item_id, provider) for item_id, copy in copies.items()),
    )
    if saves:
        _rewrite_spotify_veto(conn, saves, absent, old, target)
    for table in ("routine_like_absences", "contradicted_like_receipts"):
        conn.execute(
            f"UPDATE {table} SET canonical_id=? WHERE canonical_id=? AND snapshot_id IN "
            "(SELECT id FROM sync_snapshots WHERE provider=?)", (target, old, provider),
        )
    conn.execute(
        "UPDATE routine_observed_work SET canonical_id=? "
        "WHERE canonical_id=? AND source_provider=?",
        (target, old, provider),
    )
    conn.execute(
        """INSERT INTO routine_like_conflicts(canonical_id, gain_snapshot_id)
           SELECT ?, CASE WHEN s.provider=? THEN c.gain_snapshot_id END
           FROM routine_like_conflicts c LEFT JOIN sync_snapshots s ON s.id=c.gain_snapshot_id
           WHERE c.canonical_id=?""",
        (target, provider, old),
    )
    conn.execute(
        "UPDATE routine_like_conflicts SET gain_snapshot_id=NULL WHERE canonical_id=? "
        "AND gain_snapshot_id IN (SELECT id FROM sync_snapshots WHERE provider=?)",
        (old, provider),
    )


def move_sync_state(conn: sqlite3.Connection, old: str, target: str, now: str) -> None:
    _rewrite_checkpoints(conn, old, target)
    conn.execute(
        """UPDATE like_fallback_claims SET binding_canonical_id=?, updated_at=?
           WHERE binding_canonical_id=?""",
        (target, now, old),
    )
    conn.execute(
        """UPDATE OR IGNORE like_fallback_claims SET logical_canonical_id=?,updated_at=?
           WHERE logical_canonical_id=?""",
        (target, now, old),
    )
    # The only collision is a second claim for the very same physical Like.
    conn.execute("DELETE FROM like_fallback_claims WHERE logical_canonical_id=?", (old,))
    conn.execute(
        """UPDATE like_fallback_claims SET representation='exact',group_id=NULL,group_revision=NULL
           WHERE binding_canonical_id=? AND logical_canonical_id=?""",
        (target, target),
    )
    # Preserve the original review receipt. Membership guards follow the owner
    # even when an inactive slot keeps the old track alive.
    conn.execute(
        "UPDATE OR IGNORE split_guards SET canonical_id=? WHERE canonical_id=?", (target, old)
    )
    conn.execute("DELETE FROM split_guards WHERE canonical_id=?", (old,))
    conn.execute(
        "UPDATE playlist_items SET canonical_id=?, updated_at=? WHERE canonical_id=?",
        (target, now, old),
    )
    conn.execute(
        "UPDATE OR REPLACE routine_like_absences SET canonical_id=? WHERE canonical_id=?",
        (target, old),
    )
    conn.execute(
        "UPDATE OR REPLACE routine_like_conflicts SET canonical_id=?, gain_snapshot_id=NULL "
        "WHERE canonical_id=?",
        (target, old),
    )
    conn.execute(
        """
        INSERT INTO contradicted_like_receipts
        SELECT snapshot_id, ?, observed_absent FROM contradicted_like_receipts WHERE canonical_id=?
        ON CONFLICT(snapshot_id, canonical_id) DO UPDATE SET
            observed_absent=max(observed_absent, excluded.observed_absent)
        """,
        (target, old),
    )
    conn.execute("DELETE FROM contradicted_like_receipts WHERE canonical_id=?", (old,))
    conn.execute(
        "UPDATE OR IGNORE routine_observed_work SET canonical_id=? WHERE canonical_id=?",
        (target, old),
    )
    conn.execute("DELETE FROM routine_observed_work WHERE canonical_id=?", (old,))
    conn.execute(
        "UPDATE swipe_unlikes SET canonical_id=? WHERE canonical_id=?",
        (target, old),
    )
    # If both have been sorted, the record that stays keeps its own.
    conn.execute(
        "UPDATE OR IGNORE sorted_likes SET canonical_id=? WHERE canonical_id=?", (target, old)
    )
    conn.execute("DELETE FROM sorted_likes WHERE canonical_id=?", (old,))
    # History is append-only. Its catalog keys resolve through track_provider_bindings.
