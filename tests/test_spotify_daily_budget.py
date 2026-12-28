"""What local budgets leave for searches when the library syncs every two hours."""

from datetime import timedelta

import pytest

from music_brain import spotify_budget as budget
from music_brain.playlist_sync import engine, finder
from tests.test_phase3_live_sync import connected
from tests.test_spotify_likes_capacity import START, _baseline, window  # noqa: F401


@pytest.fixture
def moved(client, window):  # noqa: F811
    """The per-song sync has the likes. The older checkpoint is still there."""
    db = connected(client).db
    _baseline(db, 1540)
    window.spend(1, START - timedelta(days=2))
    return db


@pytest.mark.parametrize(
    "fixed,adds,least,room",
    [
        (10, 0, 500, 200),  # nothing is found any more
        (10, 1.3, 300, 40),  # what one search finds takes 1.3 requests to add
        (300, 1.3, 0, 0),  # nearly every playlist has to be read again, every time
    ],
)
def test_searches_get_what_twelve_syncs_a_day_leave(
    moved, window, fixed, adds, least, room  # noqa: F811
):
    searched, rooms = [0], []
    for n in range(48):
        window.now = START + n * timedelta(hours=2)
        rooms.append(engine._spotify_room(moved, "routine"))
        assert budget.routine_capacity(moved)["defer"] == (
            budget.routine_capacity(moved)["used"] > budget.READS
        )
        window.spend(min(fixed + round(adds * searched[-1]), rooms[-1]))
        window.now += timedelta(minutes=5)
        found = min(finder.REQUESTS["spotify"], budget.remaining(moved, "backfill"))
        if found:
            window.optional(moved, found)
        searched.append(found)
        assert budget.routine_capacity(moved)["used"] <= budget.TARGET
    assert sum(searched[-12:]) >= least
    assert min(rooms) >= room


def test_searches_never_use_what_the_next_syncs_need(moved, window):  # noqa: F811
    window.spend(budget.SEARCHES - 7)
    assert all(budget.remaining(moved, job) == 7 for job in budget.JOBS)
    assert not budget.charge(moved, "backfill", 8)
    window.optional(moved, 7)
    # A sync may go on from there, and the searches stay out of it.
    half = (budget.READS - budget.SEARCHES) // 2
    for spent in (0, half, half):
        window.spend(spent)
        assert not any(budget.remaining(moved, job) for job in budget.JOBS)
        assert not budget.routine_capacity(moved)["defer"]
    assert engine._spotify_room(moved, "routine") == 0
    window.spend(1)
    assert budget.routine_capacity(moved)["defer"]
