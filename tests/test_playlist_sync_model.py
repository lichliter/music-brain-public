"""Per-song playlist planning without a database or provider."""

from dataclasses import replace

from music_brain.playlist_sync.model import (
    MAX_ADD_ATTEMPTS,
    RETRY_AFTER_RUNS,
    CopyRead,
    CopyState,
    Entry,
    Op,
    Want,
    plan_playlist,
)

PROVIDERS = ("spotify", "apple", "ytm")


class Ident:
    """Songs a..z. Each song has a Spotify, Apple and YTM release unless unbound."""

    def __init__(self, *, groups=None, unbound=(), exists=None, owners=None):
        self.groups = dict(groups or {})
        self.unbound = set(unbound)
        self.exists = exists
        self.owners = dict(owners or {})

    def key(self, cid):
        return f"g:{self.groups[cid]}" if cid in self.groups else f"t:{cid}"

    def resolve(self, cid, provider, catalog):
        if cid and (self.exists is None or cid in self.exists):
            return cid
        return self.owners.get((provider, catalog))

    def catalog(self, cid, provider):
        if (cid, provider) in self.unbound:
            return None
        return {"spotify": f"s{cid}", "apple": f"c{cid}", "ytm": f"v{cid}"}[provider]

    def target(self, provider, cids):
        for cid in cids:
            if (found := self.catalog(cid, provider)) is not None:
                return found, cid
        for cid in cids:
            group = self.groups.get(cid)
            for member in sorted(m for m, g in self.groups.items() if g == group):
                if (found := self.catalog(member, provider)) is not None:
                    return found, member
        return None


def entry(provider, cid, n=1, *, catalog=None):
    """The nth physical copy of a song on one provider."""
    if provider == "spotify":
        return Entry(f"s{cid}", catalog or f"s{cid}", cid)
    if provider == "apple":
        return Entry(f"i.{cid}{n}" if n > 1 else f"i.{cid}", catalog or f"c{cid}", cid)
    return Entry(f"set-{cid}-{n}", catalog or f"v{cid}", cid)


def read(provider, *songs, status="complete"):
    seen = {}
    rows = []
    for cid in songs:
        if isinstance(cid, Entry):
            rows.append(cid)
            continue
        seen[cid] = seen.get(cid, 0) + 1
        rows.append(entry(provider, cid, seen[cid]))
    return CopyRead(f"remote-{provider}", status, rows)


def reads(spotify=(), apple=(), ytm=(), status=None):
    status = status or {}
    return {
        "spotify": read("spotify", *spotify, status=status.get("spotify", "complete")),
        "apple": read("apple", *apple, status=status.get("apple", "complete")),
        "ytm": read("ytm", *ytm, status=status.get("ytm", "complete")),
    }


def adopt(ident, current, **kw):
    return plan_playlist(
        "pl", mirror=kw.get("mirror", False), desired=None, states={}, reads=current,
        ident=ident, seeds=kw.get("seeds"),
    )


def follow(ident, previous, current, *, mirror=False, pending=None, ok=True):
    """Plan the next run, after the service confirmed all the previous plan's writes, or none."""
    states = {}
    for p, state in previous.states.items():
        sent = list(pending.get(p, ())) if pending is not None else [
            replace(op, ok=ok and op.action == "add")
            for op in (
                previous.copies[p].adds + previous.copies[p].removes if p in previous.copies else []
            )
        ]
        states[p] = CopyState(
            state.remote_id, list(state.entries), list(state.pending) + sent,
            dict(state.failed_adds),
            dict(state.owed), state.snapshot_id, parked=dict(state.parked),
        )
    return plan_playlist(
        "pl", mirror=mirror, desired=previous.desired, states=states, reads=current, ident=ident,
    )


def adds(plan, provider):
    return sorted(op.cid for op in plan.copies[provider].adds)


def removes(plan, provider):
    return sorted(op.cid for op in plan.copies[provider].removes)


def test_adoption_fills_every_copy_to_the_union():
    ident = Ident(unbound={("x", "spotify")})
    plan = adopt(ident, reads(spotify=["a", "b"], apple=["a"], ytm=["a", "c", "x"]))
    assert adds(plan, "spotify") == ["c"]
    assert plan.copies["spotify"].waiting == ["x"]
    assert adds(plan, "apple") == ["b", "c", "x"]
    assert adds(plan, "ytm") == ["b"]
    assert all(not plan.copies[p].removes for p in PROVIDERS)
    assert {cid: w.n for cid, w in plan.desired.items()} == {"a": 1, "b": 1, "c": 1, "x": 1}


def test_new_songs_keep_the_order_of_the_playlist_they_come_from():
    def order(plan):
        return "".join(op.cid for op in plan.copies["apple"].adds)

    plan = adopt(Ident(), reads(ytm="xdacb"))
    assert order(plan) == "xdacb"
    # Spotify has them in another order by now, and Apple still lacks them.
    assert order(follow(Ident(), plan, reads(spotify="abcdx", ytm="xdacb"), ok=False)) == "xdacb"
    unread = reads(spotify="bxcda", status={"ytm": "failed"})
    assert order(follow(Ident(), plan, unread, ok=False)) == "bxcda"


def test_an_unchanged_copy_still_knows_its_order():
    waiting = Ident(unbound={(cid, "apple") for cid in "abcdx"})
    plan = adopt(waiting, reads(spotify="bxcda", ytm="bxcda"))
    assert not plan.copies["apple"].adds
    # Their releases on Apple are found later, when nobody has touched the Spotify copy.
    saved = CopyRead("remote-spotify", "unchanged", plan.states["spotify"].entries)
    now = reads(status={"ytm": "failed"}) | {"spotify": saved}
    later = follow(Ident(), plan, now)
    assert [op.cid for op in later.copies["apple"].adds] == list("bxcda")
    # A copy that was read just now knows better.
    now["ytm"] = read("ytm", *"xdacb")
    later = follow(Ident(), plan, now)
    assert [op.cid for op in later.copies["apple"].adds] == list("xdacb")


def test_adoption_counts_each_song_once():
    # Old sync glitches left whole duplicate runs. Adoption copies none of them
    # and deletes none of them.
    ident = Ident()
    plan = adopt(ident, reads(spotify=["a"], apple=["b"], ytm=["a", "a", "b", "b", "b"]))
    assert adds(plan, "spotify") == ["b"] and adds(plan, "apple") == ["a"]
    assert not plan.copies["ytm"].adds
    assert all(not plan.copies[p].removes for p in PROVIDERS)
    assert {cid: w.n for cid, w in plan.desired.items()} == {"a": 1, "b": 1}
    # Taking the surplus out by hand removes nothing on the other services.
    clean = follow(ident, plan, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["b", "a"]))
    assert not any(clean.copies[p].adds or clean.copies[p].removes for p in PROVIDERS)
    assert {cid: w.n for cid, w in clean.desired.items()} == {"a": 1, "b": 1}
    # The surplus is not a change, and a deliberate repeat afterwards still syncs.
    current = reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a", "a", "b", "b", "b"])
    quiet = follow(ident, plan, current)
    assert not any(quiet.copies[p].adds or quiet.copies[p].removes for p in PROVIDERS)
    again = follow(ident, quiet, reads(
        spotify=["a", "b", "a"], apple=["a", "b"], ytm=["a", "a", "b", "b", "b"]
    ))
    assert adds(again, "apple") == ["a"] and not again.copies["ytm"].adds
    assert again.desired["a"].n == 2


def test_steady_state_add_and_remove_propagate():
    ident = Ident()
    first = adopt(ident, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a", "b"]))
    assert not any(first.copies[p].adds or first.copies[p].removes for p in PROVIDERS)
    nxt = follow(ident, first, reads(spotify=["a", "b", "c"], apple=["a", "b"], ytm=["a"]))
    assert adds(nxt, "apple") == ["c"] and adds(nxt, "ytm") == ["c"]
    assert removes(nxt, "spotify") == ["b"] and removes(nxt, "apple") == ["b"]
    assert not nxt.copies["spotify"].adds and not nxt.copies["ytm"].removes
    assert {cid: w.n for cid, w in nxt.desired.items()} == {"a": 1, "c": 1}


def test_own_writes_are_not_user_changes():
    ident = Ident()
    first = adopt(ident, reads(spotify=["a", "b"], apple=["a"], ytm=["a"]))
    assert adds(first, "apple") == ["b"] and adds(first, "ytm") == ["b"]
    nxt = follow(ident, first, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a", "b"]))
    assert not any(nxt.copies[p].adds or nxt.copies[p].removes for p in PROVIDERS)
    assert not nxt.gained and not nxt.lost


def test_unobserved_add_retries_then_stops():
    ident = Ident()
    plan = adopt(ident, reads(spotify=["a", "b"], apple=["a"], ytm=["a", "b"]))
    current = reads(spotify=["a", "b"], apple=["a"], ytm=["a", "b"])
    for _ in range(MAX_ADD_ATTEMPTS):
        assert adds(plan, "apple") == ["b"]
        plan = follow(ident, plan, current, ok=False)
        # A failed add on Apple must never look like a removal of b.
        assert not removes(plan, "spotify") and not removes(plan, "ytm")
    assert not plan.copies["apple"].adds
    assert plan.copies["apple"].exhausted == ["b"]
    assert plan.desired["b"].n == 1


def test_filling_a_gap_by_hand_is_not_a_second_copy():
    ident = Ident(unbound={("b", "spotify")})
    first = adopt(ident, reads(spotify=["a"], apple=["a", "b"], ytm=["a", "b"]))
    assert first.copies["spotify"].waiting == ["b"]
    # The user adds b on Spotify themselves, from another release we know.
    manual = Entry("sb-other", "sb-other", "b")
    nxt = follow(ident, first, reads(spotify=["a", manual], apple=["a", "b"], ytm=["a", "b"]))
    assert not adds(nxt, "apple") and not adds(nxt, "ytm")
    assert nxt.desired["b"].n == 1


def test_partial_read_never_removes():
    ident = Ident()
    first = adopt(ident, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a", "b"]))
    nxt = follow(
        ident, first,
        reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a"], status={"ytm": "partial"}),
    )
    assert not any(nxt.copies[p].removes for p in PROVIDERS)
    assert nxt.desired["b"].n == 1
    # The unseen entry stays in the checkpoint for the next complete read.
    assert any(e.cid == "b" for e in nxt.states["ytm"].entries)


def test_song_put_back_as_a_new_row_is_not_the_one_we_removed():
    ident = Ident()
    base = adopt(ident, reads(["a", "b"], ["a", "b"], ["a", "b"]))
    gone = follow(ident, base, reads(["a"], ["a", "b"], ["a", "b"]))
    assert removes(gone, "ytm") == ["b"]
    # The next read is the first one after our removal, and the user was faster.
    fresh = entry("ytm", "b", 2)
    back = follow(ident, gone, reads(["a"], ["a"], ["a", fresh]))
    assert adds(back, "spotify") == adds(back, "apple") == ["b"]
    assert back.desired["b"].n == 1 and not back.copies["ytm"].adds


def test_partial_read_still_sees_our_own_removal():
    ident = Ident()
    first = adopt(ident, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a", "b"]))
    gone = follow(ident, first, reads(spotify=["a"], apple=["a", "b"], ytm=["a", "b"]))
    assert removes(gone, "ytm") == ["b"]
    nxt = follow(
        ident, gone, reads(spotify=["a"], apple=["a"], ytm=["a"], status={"ytm": "partial"}),
    )
    assert not any(nxt.copies[p].adds or nxt.copies[p].removes for p in PROVIDERS)
    assert not nxt.gained and not nxt.lost
    assert [e.cid for e in nxt.states["ytm"].entries] == ["a"]


def test_failed_copy_is_skipped_and_owes_its_removal():
    ident = Ident()
    first = adopt(ident, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a", "b"]))
    current = reads(spotify=["a"], apple=["a", "b"], ytm=["a", "b"])
    current["apple"] = CopyRead("remote-apple", "failed", reason="timeout")
    nxt = follow(ident, first, current)
    assert removes(nxt, "ytm") == ["b"]
    assert not nxt.copies["apple"].removes
    assert nxt.states["apple"].owed == {"b": 0}
    later = follow(ident, nxt, reads(spotify=["a"], apple=["a", "b"], ytm=["a"]))
    assert removes(later, "apple") == ["b"]


def test_late_identification_shares_only_a_missing_song():
    ident = Ident()
    unknown_y = Entry("set-y-1", "vy", None)
    unknown_a = Entry("set-a-9", "vupload", None)
    first = adopt(ident, reads(spotify=["a"], apple=["a"], ytm=["a", unknown_y, unknown_a]))
    assert not any(first.copies[p].adds for p in PROVIDERS)
    # Both uploads are identified later: y is new, the other is another copy of a.
    known_y = Entry("set-y-1", "vy", "y")
    known_a = Entry("set-a-9", "vupload", "a")
    nxt = follow(ident, first, reads(spotify=["a"], apple=["a"], ytm=["a", known_y, known_a]))
    assert adds(nxt, "spotify") == ["y"] and adds(nxt, "apple") == ["y"]
    assert nxt.desired["a"].n == 1


def test_linked_release_counts_as_present():
    ident = Ident(groups={"a1": "A", "a2": "A"}, unbound={("a1", "apple")})
    plan = adopt(ident, reads(spotify=["a1"], apple=[], ytm=["a2"]))
    assert not plan.copies["spotify"].adds and not plan.copies["ytm"].adds
    # Apple has no exact a1 release, so the linked a2 fills in.
    assert [(op.cid, op.catalog) for op in plan.copies["apple"].adds] == [("a2", "ca2")]


def test_exact_release_wins_over_link():
    ident = Ident(groups={"a1": "A", "a2": "A"})
    plan = adopt(ident, reads(spotify=["a1"], apple=[], ytm=["a1"]))
    assert [(op.cid, op.catalog) for op in plan.copies["apple"].adds] == [("a1", "ca1")]


def test_swapped_video_on_the_same_occurrence_is_not_a_change():
    ident = Ident()
    first = adopt(ident, reads(spotify=["a"], apple=["a"], ytm=["a"]))
    swapped = Entry("set-a-1", "vother", "z")
    nxt = follow(ident, first, reads(spotify=["a"], apple=["a"], ytm=[swapped]))
    assert not any(nxt.copies[p].adds or nxt.copies[p].removes for p in PROVIDERS)


def repeated(ident):
    """Adopted once everywhere, then repeated on purpose on Apple and YTM."""
    first = adopt(ident, reads(spotify=["a"], apple=["a"], ytm=["a"]))
    grown = follow(ident, first, reads(spotify=["a"], apple=["a", "a"], ytm=["a", "a"]))
    assert adds(grown, "spotify") == ["a"] and grown.desired["a"].n == 2
    return grown


def test_spotify_cannot_remove_one_of_two_copies():
    ident = Ident()
    nxt = follow(ident, repeated(ident), reads(spotify=["a", "a"], apple=["a", "a"], ytm=["a"]))
    assert not nxt.copies["spotify"].removes
    assert nxt.copies["spotify"].unremovable == [("a", "spotify_repeat")]
    assert len(nxt.copies["apple"].removes) == 0
    assert nxt.copies["apple"].unremovable == [("a", "apple_repeat")]


def test_apple_upload_cannot_be_removed():
    ident = Ident()
    upload = Entry("i.up", "i.up", "u")
    first = adopt(ident, reads(spotify=["u"], apple=[upload], ytm=["u"]))
    nxt = follow(ident, first, reads(spotify=[], apple=[upload], ytm=["u"]))
    assert removes(nxt, "ytm") == ["u"]
    assert nxt.copies["apple"].unremovable == [("u", "apple_library_only")]
    # Nothing comes back on a later run.
    later = follow(ident, nxt, reads(spotify=[], apple=[upload], ytm=[]))
    assert not any(later.copies[p].adds for p in PROVIDERS)


def test_mirror_only_follows_youtube():
    ident = Ident()
    first = adopt(ident, reads(spotify=["a", "s"], apple=["a"], ytm=["a", "b"]), mirror=True)
    assert "ytm" not in first.copies
    assert adds(first, "spotify") == ["b"] and adds(first, "apple") == ["b"]
    nxt = follow(
        ident, first, reads(spotify=["a", "s", "b", "t"], apple=["a", "b"], ytm=["b"]),
        mirror=True,
    )
    assert removes(nxt, "spotify") == ["a"] and removes(nxt, "apple") == ["a"]
    assert not adds(nxt, "spotify") and not adds(nxt, "apple")


def test_adoption_does_not_refill_a_song_removed_since_the_last_sync():
    ident = Ident()
    seeds = {"spotify": [entry("spotify", "a"), entry("spotify", "gone")]}
    plan = adopt(ident, reads(spotify=["a"], apple=["a", "gone"], ytm=["a", "gone"]), seeds=seeds)
    assert plan.bootstrap_removed == ["t:gone"]
    assert removes(plan, "apple") == ["gone"] and removes(plan, "ytm") == ["gone"]
    assert not adds(plan, "spotify")
    # Already gone everywhere, it needs no removal and nobody has to approve one.
    plan = adopt(ident, reads(spotify=["a"], apple=["a"], ytm=["a"]), seeds=seeds)
    assert not plan.bootstrap_removed and set(plan.desired) == {"a"}


def test_merged_recording_follows_its_catalog_owner():
    ident = Ident()
    first = adopt(ident, reads(spotify=["a"], apple=["a"], ytm=["a"]))
    # Review merged a into m. The old id is gone and its catalog ids now belong to m.
    merged = Ident(
        exists={"m"},
        owners={("spotify", "sa"): "m", ("apple", "ca"): "m", ("ytm", "va"): "m"},
    )
    current = {
        "spotify": CopyRead("remote-spotify", "complete", [Entry("sa", "sa", "m")]),
        "apple": CopyRead("remote-apple", "complete", [Entry("i.a", "ca", "m")]),
        "ytm": CopyRead("remote-ytm", "complete", [Entry("set-a-1", "va", "m")]),
    }
    nxt = follow(merged, first, current)
    assert not any(nxt.copies[p].adds or nxt.copies[p].removes for p in PROVIDERS)
    assert {cid: w.n for cid, w in nxt.desired.items()} == {"m": 1}


def test_removing_a_repeat_keeps_the_song():
    ident = Ident()
    nxt = follow(ident, repeated(ident), reads(spotify=["a", "a"], apple=["a", "a"], ytm=["a"]))
    assert nxt.desired["a"].n == 1
    assert len(nxt.copies["apple"].removes) == 0
    assert nxt.copies["spotify"].unremovable == [("a", "spotify_repeat")]


def test_state_round_trip():
    state = CopyState(
        "r", [Entry("h", "c", "x", new=True), Entry("h2", None, None)],
        [Op("add", "x", "c", "h4", True), Op("remove", "y", "c2", "h3")],
        {"c": 2}, {"y": 0}, "snap",
    )
    again = CopyState.load("r", state.dump())
    assert again == state
    assert Want.load(Want(2, "ytm", "v").dump()) == Want(2, "ytm", "v")
    assert Want.load(Want(1, "ytm", None, "g:r").dump()) == Want(1, "ytm", None, "g:r")


def test_removal_follows_the_identity_an_occurrence_was_kept_under():
    # YTM swapped the video behind a's occurrence to b. Spotify then removed b.
    ident = Ident()
    first = adopt(ident, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a", "b"]))
    swapped = Entry("set-a-1", "vb", "b")
    nxt = follow(ident, first, reads(spotify=["a"], apple=["a", "b"], ytm=[swapped, "b"]))
    assert [op.handle for op in nxt.copies["ytm"].removes] == ["set-b-1"]
    assert removes(nxt, "apple") == ["b"]


def test_adoption_keeps_a_song_added_on_a_partial_copy():
    ident = Ident()
    seeds = {"spotify": [entry("spotify", "a"), entry("spotify", "b")], "ytm": [entry("ytm", "b")]}
    current = reads(spotify=["b"], apple=["b"], ytm=["a", "b"], status={"ytm": "partial"})
    plan = adopt(ident, current, seeds=seeds)
    assert not plan.bootstrap_removed
    assert plan.desired["a"].n == 1 and adds(plan, "apple") == ["a"]
    assert not any(plan.copies[p].removes for p in PROVIDERS)


def test_confirmed_add_waits_for_a_whole_read_and_is_never_sent_again():
    ident = Ident()
    plan = adopt(ident, reads(spotify=["a", "b"], apple=["a"], ytm=["a", "b"]))
    assert adds(plan, "apple") == ["b"]
    # A partial read may hide the add. Sending it again could leave a duplicate.
    partial = reads(spotify=["a", "b"], apple=["a"], ytm=["a", "b"], status={"apple": "partial"})
    for _ in range(3):
        plan = follow(ident, plan, partial)
        assert not plan.copies["apple"].adds and not plan.copies["apple"].exhausted
        assert [op.cid for op in plan.states["apple"].pending] == ["b"]
    # Apple said yes, so a whole read without it may show it as something else.
    whole = reads(spotify=["a", "b"], apple=["a"], ytm=["a", "b"])
    for _ in range(MAX_ADD_ATTEMPTS + RETRY_AFTER_RUNS + 2):
        plan = follow(ident, plan, whole)
        assert not plan.copies["apple"].adds and plan.copies["apple"].exhausted == ["b"]
    # Once it does show, it is simply there.
    plan = follow(ident, plan, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a", "b"]))
    assert not plan.copies["apple"].exhausted and plan.desired["b"].n == 1


def test_add_hidden_by_a_partial_read_is_not_sent_twice():
    ident = Ident()
    plan = adopt(ident, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a"]))
    assert adds(plan, "ytm") == ["b"]
    # The add landed, but the next read stopped short of it.
    hidden = follow(ident, plan, reads(
        spotify=["a", "b"], apple=["a", "b"], ytm=["a"], status={"ytm": "partial"},
    ))
    assert not hidden.copies["ytm"].adds
    shown = follow(ident, hidden, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a", "b"]))
    assert not any(shown.copies[p].adds or shown.copies[p].removes for p in PROVIDERS)
    assert shown.desired["b"].n == 1 and not shown.states["ytm"].pending


def test_songs_linked_after_adoption_count_once():
    # Spotify and Apple each hold a different release of one recording, not yet
    # known to be the same, and neither release exists on the other service.
    unbound = {("a", "apple"), ("b", "spotify"), ("a", "ytm"), ("b", "ytm")}
    plan = adopt(Ident(unbound=unbound), reads(spotify=["a"], apple=["b"], ytm=[]))
    assert plan.copies["spotify"].waiting == ["b"] and plan.copies["apple"].waiting == ["a"]
    linked = Ident(groups={"a": "r", "b": "r"}, unbound=unbound)
    nxt = follow(linked, plan, reads(spotify=["a"], apple=["b"], ytm=[]))
    assert not any(nxt.copies[p].adds or nxt.copies[p].removes for p in PROVIDERS)
    assert sum(w.n for w in nxt.desired.values()) == 1
    assert {w.key for w in nxt.desired.values()} == {"g:r"}
    # Settled: the next run is quiet too.
    again = follow(linked, nxt, reads(spotify=["a"], apple=["b"], ytm=[]))
    assert not any(again.copies[p].adds or again.copies[p].removes for p in PROVIDERS)


def test_failed_removal_stays_owed_through_a_partial_read():
    ident = Ident()
    first = adopt(ident, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a", "b"]))
    gone = follow(ident, first, reads(spotify=["a"], apple=["a", "b"], ytm=["a", "b"]))
    assert removes(gone, "ytm") == ["b"]
    gone.states["ytm"].owed["b"] = 0  # the engine owes a write that raised
    hidden = follow(
        ident, gone, reads(spotify=["a"], apple=["a"], ytm=["a"], status={"ytm": "partial"}),
    )
    assert not hidden.copies["ytm"].removes and hidden.states["ytm"].owed
    back = follow(ident, hidden, reads(spotify=["a"], apple=["a"], ytm=["a", "b"]))
    assert [op.handle for op in back.copies["ytm"].removes] == ["set-b-1"]
    assert not back.copies["spotify"].adds and not back.copies["apple"].adds


def test_unidentified_entry_tagged_as_a_song_is_not_added_again():
    ident = Ident()
    upload = Entry("i.upload", "i.upload", None, hint="t:b")
    plan = adopt(ident, reads(spotify=["a", "b"], apple=["a", upload], ytm=["a", "b"]))
    assert not plan.copies["apple"].adds and not plan.copies["apple"].waiting
    assert plan.desired == {
        "a": Want(1, "spotify", "sa", "t:a"), "b": Want(1, "spotify", "sb", "t:b"),
    }


def test_partial_read_never_removes_the_last_wanted_copy():
    ident = Ident()
    grown = repeated(ident)
    settled = follow(ident, grown, reads(spotify=["a", "a"], apple=["a", "a"], ytm=["a", "a"]))
    nxt = follow(
        ident, settled,
        reads(spotify=["a", "a"], apple=["a"], ytm=["a"], status={"ytm": "partial"}),
    )
    assert nxt.desired["a"].n == 1
    assert not nxt.copies["ytm"].removes and nxt.states["ytm"].owed


def test_adoption_keeps_the_seed_identity_of_a_swapped_video():
    ident = Ident()
    seeds = {"ytm": [entry("ytm", "a"), entry("ytm", "b")]}
    swapped = Entry("set-a-1", "vc", "c")
    current = reads(spotify=["a", "b"], apple=["a", "b"], ytm=[swapped, "b"])
    plan = adopt(ident, current, seeds=seeds)
    assert sorted(plan.desired) == ["a", "b"]
    assert not any(plan.copies[p].adds or plan.copies[p].removes for p in PROVIDERS)


def test_adoption_carries_a_seed_copy_a_partial_read_hid():
    ident = Ident()
    seeds = {"ytm": [entry("ytm", "a"), entry("ytm", "a", 2)]}
    plan = adopt(
        ident, reads(spotify=["a"], apple=["a"], ytm=["a"], status={"ytm": "partial"}), seeds=seeds,
    )
    assert plan.desired["a"].n == 1
    nxt = follow(ident, plan, reads(spotify=["a"], apple=["a"], ytm=["a", "a"]))
    assert not any(nxt.copies[p].adds for p in PROVIDERS)


def test_linked_add_runs_out_of_retries():
    ident = Ident(groups={"a": "g", "b": "g"}, unbound={("a", "apple")})
    plan = adopt(ident, reads(spotify=["a"], apple=[], ytm=["a"]))
    current = reads(spotify=["a"], apple=[], ytm=["a"])
    for _ in range(MAX_ADD_ATTEMPTS):
        assert adds(plan, "apple") == ["b"]
        plan = follow(ident, plan, current, ok=False)
    assert not plan.copies["apple"].adds and plan.copies["apple"].exhausted


def test_hint_survives_a_partial_read():
    ident = Ident()
    upload = Entry("i.upload", "i.upload", None, hint="t:b")
    first = adopt(ident, reads(spotify=["a", "b"], apple=["a", upload], ytm=["a", "b"]))
    nxt = follow(
        ident, first,
        reads(spotify=["a", "b"], apple=["a"], ytm=["a", "b"], status={"apple": "partial"}),
    )
    assert not nxt.copies["apple"].adds


def test_unconfirmed_add_is_retried_on_a_copy_that_never_reads_whole():
    ident = Ident()
    current = reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a"], status={"ytm": "partial"})
    plan = adopt(ident, current)
    assert adds(plan, "ytm") == ["b"]
    nxt = follow(ident, plan, current, pending={"ytm": [Op("add", "b", "vb")]})
    assert adds(nxt, "ytm") == ["b"] and nxt.states["ytm"].failed_adds == {"vb": 1}


def test_youtube_add_shown_as_another_video_is_still_ours():
    ident = Ident()
    plan = adopt(ident, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a"]))
    sent = {"ytm": [Op("add", "b", "vb", "set-new", True)]}
    # The other video is unknown, or already known as a different song.
    for shown in (Entry("set-new", "vother", None), Entry("set-new", "vc", "c")):
        nxt = follow(
            ident, plan, reads(spotify=["a", "b"], apple=["a", "b"], ytm=["a", shown]),
            pending=sent,
        )
        assert not any(nxt.copies[p].adds or nxt.copies[p].removes for p in PROVIDERS)
        assert sorted(nxt.desired) == ["a", "b"] and not nxt.gained
        assert not nxt.states["ytm"].failed_adds
        assert [e.cid for e in nxt.states["ytm"].entries if e.handle == "set-new"] == ["b"]


def test_add_shown_under_an_unknown_id_is_recognised_by_its_tags():
    ident = Ident()
    plan = adopt(ident, reads(spotify=["a", "b"], apple=["a"], ytm=["a", "b"]))
    other = Entry("i.new", "cother", None, hint="t:b", alike=frozenset({"t:b"}))
    nxt = follow(ident, plan, reads(spotify=["a", "b"], apple=["a", other], ytm=["a", "b"]))
    assert not any(nxt.copies[p].adds for p in PROVIDERS) and nxt.desired["b"].n == 1
    assert [e.cid for e in nxt.states["apple"].entries if e.handle == "i.new"] == ["b"]
    # When our add is there too, the tagged row is the user's own and stays unknown.
    both = follow(ident, plan, reads(spotify=["a", "b"], apple=["a", "b", other], ytm=["a", "b"]))
    assert not any(both.copies[p].adds for p in PROVIDERS) and both.desired["b"].n == 1
    assert [e.cid for e in both.states["apple"].entries if e.handle == "i.new"] == [None]
    # Two unlinked releases can have these tags, and the id can belong to the other one.
    for cid in (None, "z"):
        other = Entry("i.new", "cother", cid, alike=frozenset({"t:b", "t:z"}))
        nxt = follow(ident, plan, reads(spotify=["a", "b"], apple=["a", other], ytm=["a", "b"]))
        assert not any(nxt.copies[p].adds for p in PROVIDERS) and sorted(nxt.desired) == ["a", "b"]
        assert [e.cid for e in nxt.states["apple"].entries if e.handle == "i.new"] == ["b"]


def test_given_up_add_starts_over_with_a_corrected_match():
    ident = Ident()
    current = reads(spotify=["a", "b"], apple=["a"], ytm=["a", "b"])
    plan = adopt(ident, current)
    for _ in range(MAX_ADD_ATTEMPTS):
        plan = follow(ident, plan, current)
    assert plan.copies["apple"].exhausted == ["b"]
    release = ident.catalog
    ident.catalog = lambda cid, p: "cb-new" if (cid, p) == ("b", "apple") else release(cid, p)
    nxt = follow(ident, plan, current)
    assert [op.catalog for op in nxt.copies["apple"].adds] == ["cb-new"]


def test_given_up_add_gets_one_more_try_much_later():
    ident = Ident()
    current = reads(spotify=["a", "b"], apple=["a"], ytm=["a", "b"])
    plan = adopt(ident, current)
    tried = []
    for _ in range(MAX_ADD_ATTEMPTS + 2 * (RETRY_AFTER_RUNS + 1)):
        tried.append(len(plan.copies["apple"].adds))
        plan = follow(ident, plan, current, ok=False)
    assert tried[:MAX_ADD_ATTEMPTS] == [1] * MAX_ADD_ATTEMPTS
    assert sum(tried[MAX_ADD_ATTEMPTS:]) == 2


def test_second_linked_version_is_sent_as_itself():
    ident = Ident(groups={"a": "r", "b": "r"})
    for first, second in (("a", "b"), ("b", "a")):
        plan = adopt(ident, reads(spotify=[first], apple=[first], ytm=[first]))
        nxt = follow(ident, plan, reads(spotify=[first, second], apple=[first], ytm=[first]))
        assert adds(nxt, "apple") == adds(nxt, "ytm") == [second] and not adds(nxt, "spotify")


def test_one_linked_version_stands_in_for_those_a_service_lacks():
    ident = Ident(groups={"a": "r", "b": "r"}, unbound={("b", "apple")})
    plan = adopt(ident, reads(spotify=["a"], apple=["a"], ytm=["a"]))
    # Apple does not have b. Its copy of a already counts for the song.
    both = reads(spotify=["a", "b"], apple=["a"], ytm=["a"])
    nxt = follow(ident, plan, both)
    assert not adds(nxt, "apple") and adds(nxt, "ytm") == ["b"]
    # A true repeat of one release still syncs, through the linked one if needed.
    ident = Ident(groups={"a": "r", "b": "r"}, unbound={("a", "apple")})
    plan = adopt(ident, reads(spotify=["a"], apple=["b"], ytm=["a"]))
    twice = Entry("sa-2", "sa", "a")
    nxt = follow(ident, plan, reads(spotify=["a", twice], apple=["b"], ytm=["a"]))
    assert adds(nxt, "apple") == ["b"] and adds(nxt, "ytm") == ["a"]


def test_new_video_for_the_same_recap_song_is_not_a_removal():
    # A Recap row is named by its video, so a swap looks like one row gone and one new.
    ident = Ident()
    first = adopt(ident, reads(["a"], ["a"], ["a"]), mirror=True)
    swapped = Entry("v:other:1", "other", None, hint=ident.key("a"))
    plan = follow(ident, first, reads(["a"], ["a"], [swapped]), mirror=True)
    assert not any(c.adds or c.removes for c in plan.copies.values())
    # A swap to a video nobody can place still takes the song away.
    unknown = Entry("v:other:1", "other", None)
    plan = follow(ident, first, reads(["a"], ["a"], [unknown]), mirror=True)
    assert removes(plan, "spotify") == ["a"] and removes(plan, "apple") == ["a"]


def test_song_put_back_on_a_partial_copy_is_not_a_repeat():
    # A list with uploads never proves a removal, so the old row is still carried.
    ident = Ident()
    partial = {"ytm": "partial"}
    first = adopt(ident, reads(["a"], ["a"], ["a"], status=partial))
    again = entry("ytm", "a", 2)
    plan = follow(ident, first, reads(["a"], ["a"], [again], status=partial))
    assert plan.desired["a"].n == 1
    assert not any(c.adds or c.removes for c in plan.copies.values())
    # A row that is really there twice still syncs.
    plan = follow(ident, first, reads(["a"], ["a"], ["a", "a"], status=partial))
    assert adds(plan, "spotify") == ["a"] and adds(plan, "apple") == ["a"]


def test_song_put_back_on_a_partial_copy_after_its_removal_syncs_again():
    # Such a copy never shows that the old row is gone, so its removal stays owed.
    ident = Ident()
    partial = {"ytm": "partial"}
    first = adopt(ident, reads(["a", "b"], ["a", "b"], ["a", "b"], status=partial))
    gone = follow(ident, first, reads(["b"], ["a", "b"], ["b"], status=partial))
    assert removes(gone, "apple") == ["a"] and gone.states["ytm"].owed == {"a": 0}
    again = entry("ytm", "a", 2)
    back = follow(ident, gone, reads(["b"], ["b"], ["b", again], status=partial))
    assert back.desired["a"].n == 1 and not removes(back, "ytm")
    assert adds(back, "spotify") == adds(back, "apple") == ["a"]


def test_removal_is_owed_to_a_copy_that_may_hold_our_unconfirmed_add():
    ident = Ident()
    first = adopt(ident, reads([], ["a"], ["a"]))
    assert adds(first, "spotify") == ["a"]
    # The owner removes it before Spotify could be read again.
    gone = follow(ident, first, reads([], [], [], status={"spotify": "failed"}))
    assert gone.states["spotify"].owed == {"a": 0}
    after = follow(ident, gone, reads(["a"], [], []))
    assert removes(after, "spotify") == ["a"]


def test_corrected_match_moves_its_row_to_the_right_song():
    # Apple's row ca was first taken for z. Review then gave it to a.
    wrong = [Entry("i.a", "ca", "z")]
    right = Ident(owners={("apple", "ca"): "a"})
    plan = adopt(right, reads(["a"], ["a"], ["a"]), seeds={"apple": wrong})
    assert set(plan.desired) == {"a"} and not any(c.adds for c in plan.copies.values())
    # Corrected after adoption, the row is a from then on and gets no twin. The other
    # copies got z by then, so z is still wanted until the user deletes it.
    first = adopt(Ident(), {**reads(["a"], [], ["a"]), "apple": read("apple", *wrong)})
    plan = follow(right, first, reads(["a", "z"], ["a"], ["a", "z"]))
    assert adds(plan, "apple") == ["z"] and not any(c.removes for c in plan.copies.values())
    gone = follow(right, plan, reads(["a"], ["a", "z"], ["a", "z"]))
    assert removes(gone, "apple") == removes(gone, "ytm") == ["z"]


def test_deleting_a_wrong_song_after_its_split_removes_nothing_else():
    ident = Ident()
    base = follow(ident, adopt(ident, reads(["a"], ["a"], ["a"])), reads(["a"], ["a"], ["a"]))
    # Review splits Apple's id off as song x. No Apple release of a is known yet.
    split = Ident(owners={("apple", "ca"): "x"}, unbound={("a", "apple")})
    for current in (reads(["a"], ["x"], ["a"]), reads(["a"], [], ["a"])):
        plan = follow(split, base, {**current, "apple": read("apple", *(
            entry("apple", "a", catalog="ca") for _ in current["apple"].entries
        ))})
        assert not any(c.adds or c.removes for c in plan.copies.values())
        assert plan.copies["apple"].waiting == ["a"]
        # Deleted now or a run later, the wrong song takes nothing with it.
        later = follow(split, plan, reads(["a"], [], ["a"]))
        assert not any(c.adds or c.removes for c in later.copies.values())
        assert later.desired["a"].n == 1


def test_swapped_video_keeps_its_song_when_the_new_id_is_learned():
    ident = Ident()
    base = follow(ident, adopt(ident, reads(["a"], ["a"], ["a"])), reads(["a"], ["a"], ["a"]))
    swapped = {**reads(["a"], ["a"], []), "ytm": read("ytm", Entry("set-a-1", "vnew", None))}
    plan = follow(ident, base, swapped)
    assert plan.states["ytm"].entries[0].owner == ""
    # The index gives the new id a recording of its own, which a merge later replaces.
    for owner in ("x", "y"):
        learned = Ident(owners={("ytm", "vnew"): owner}, exists={"a", owner})
        rows = read("ytm", Entry("set-a-1", "vnew", owner))
        plan = follow(learned, plan, {**swapped, "ytm": rows})
        assert not any(c.adds or c.removes for c in plan.copies.values())
        (row,) = CopyState.load("r", plan.states["ytm"].dump()).entries
        assert (row.cid, row.owner) == ("a", owner)


def test_row_that_stood_in_for_a_removed_song_does_not_bring_it_back():
    ident = Ident()
    tagged = Entry("set-own", "vown", None, hint="t:b")
    base = adopt(ident, reads(["a", "b"], ["a", "b"], ["a", tagged]))
    gone = follow(ident, base, reads(["a"], ["a", "b"], ["a", tagged]))
    assert removes(gone, "apple") == ["b"]
    # Its tags name no wanted song any more, so the index gives the row its own record.
    for cid in ("x", "b"):
        known = replace(tagged, cid=cid, hint=None)
        later = follow(ident, gone, reads(["a"], ["a"], ["a", known]))
        assert set(later.desired) == {"a"} and not adds(later, "spotify")


def test_every_copy_drops_the_release_the_owner_dropped():
    ident = Ident(groups={"a": "1", "b": "1"})
    both = reads(["a", "b"], ["a", "b"], ["a", "b"])
    base = adopt(ident, reads(["a"], ["a"], ["a"]))
    base = follow(ident, base, reads(["a"], ["a", "b"], ["a"]))
    assert adds(base, "spotify") == adds(base, "ytm") == ["b"]
    base = follow(ident, base, both)
    for old, new in ("ab", "ba"):
        current = {**both, "apple": read("apple", new)}
        plan = follow(ident, base, current)
        assert removes(plan, "spotify") == removes(plan, "ytm") == [old]
        # Also when a copy could not be read at first, or its removal was held.
        failed = {p: replace(current[p], status="failed") for p in ("spotify", "ytm")}
        plan = follow(ident, follow(ident, base, {**current, **failed}), current)
        assert removes(plan, "spotify") == removes(plan, "ytm") == [old]


def test_no_other_release_goes_in_place_of_one_that_cannot():
    ident, linked = Ident(), Ident(groups={"a": "1", "b": "1", "c": "1"})
    base = adopt(ident, reads(["a", "b"], ["a", "a", "b"], ["a", "b"]))
    gone = follow(ident, base, reads(["b"], ["a", "a", "b"], ["a", "b"]))
    assert not removes(gone, "apple") and gone.states["apple"].owed == {"a": 0}
    # Review links the two. Apple still cannot remove a, and must not take b.
    for _ in range(2):
        gone = follow(linked, gone, reads(["b"], ["a", "a", "b"], ["b"]))
        assert not removes(gone, "apple") and not adds(gone, "apple")
        assert gone.copies["apple"].unremovable == [("a", "apple_repeat")]
    done = follow(linked, gone, reads(["b"], ["a", "b"], ["b"]))
    assert removes(done, "apple") == ["a"] and not done.states["apple"].owed

    # One of two repeats is dropped where a linked release is present too.
    twice = reads(["a", "a", "b"], ["a", "a", "b"], ["a", "a", "b"])
    base = follow(linked, adopt(linked, reads(["b"], ["b"], ["b"])), twice)
    plan = follow(linked, base, {**twice, "ytm": read("ytm", "a", "b")})
    assert not removes(plan, "spotify") and not removes(plan, "apple")
    plan = follow(linked, base, {**twice, "apple": read("apple", "a", "b")})
    assert removes(plan, "ytm") == ["a"]

    # Each of the two is dropped on another service at once. Only one of them goes.
    rows = reads(["a", "b"], ["a", "a", "b"], ["a", "b", "b"])
    base = follow(linked, adopt(linked, reads(["b"], ["a", "a", "b"], ["b", "b"])), rows)
    fewer = {"spotify": read("spotify", "b"), "ytm": read("ytm", "a", "b")}
    plan = follow(linked, base, {**rows, **fewer})
    assert set(plan.desired) == {"b"} and not removes(plan, "apple")

    # A repeat of the release that stays is not reported in place of the other.
    plan = follow(linked, base, {**rows, "spotify": read("spotify", "b")})
    assert removes(plan, "ytm") == ["a"] and not plan.copies["ytm"].unremovable

    # On Apple another release stands in for a. It goes when a does.
    for kept, stand_in in ("bc", "cb"):
        base = adopt(linked, reads(["a"], [stand_in], ["a"]))
        both = reads(["a", kept], [stand_in, kept], ["a", kept])
        base = follow(linked, base, both)
        plan = follow(linked, base, {**both, "spotify": read("spotify", kept)})
        assert removes(plan, "apple") == [stand_in] and removes(plan, "ytm") == ["a"]


def test_owed_removal_follows_a_song_that_review_moves():
    ident = Ident()
    base = adopt(ident, reads(["a", "b"], ["a", "b"], ["a", "b"]))
    unread = {"apple": "failed", "ytm": "failed"}
    gone = follow(ident, base, reads(["a"], ["a", "b"], ["a", "b"], status=unread))
    gone.states["ytm"].parked = {"b": 1}
    # Review then binds b's ids to x.
    moved = Ident(owners={("apple", "cb"): "x", ("ytm", "vb"): "x"})
    later = follow(moved, gone, {
        "spotify": read("spotify", "a"),
        "apple": read("apple", "a", Entry("i.b", "cb", "x")),
        "ytm": read("ytm", "a", Entry("set-b-1", "vb", "x")),
    })
    assert removes(later, "apple") == removes(later, "ytm") == ["x"]
    assert later.states["ytm"].parked == {"x": 1}


def test_removal_a_service_cannot_make_stays_owed():
    ident = Ident()
    base = adopt(ident, reads(["a", "b"], ["a", "b", "b"], ["a", "b"]))
    gone = follow(ident, base, reads(["a"], ["a", "b", "b"], ["a", "b"]))
    for _ in range(3):
        assert not removes(gone, "apple") and gone.states["apple"].owed == {"b": 0}
        assert [reason for _, reason in gone.copies["apple"].unremovable] == ["apple_repeat"]
        gone = follow(ident, gone, reads(["a"], ["a", "b", "b"], ["a"]))
    # The owner deletes one of the two. The other one can go now.
    done = follow(ident, gone, reads(["a"], ["a", "b"], ["a"]))
    assert removes(done, "apple") == ["b"] and not done.states["apple"].owed
    # Or puts the song back elsewhere, which settles it as well.
    back = follow(ident, gone, reads(["a", "b"], ["a", "b", "b"], ["a"]))
    assert adds(back, "ytm") == ["b"] and not back.states["apple"].owed
