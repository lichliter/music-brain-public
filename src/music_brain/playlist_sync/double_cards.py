"""Cards in Review on which the owner listens to both copies of an upload and decides.

``doubles list`` puts its list here. The sound comes from the owner's own files, because
YouTube Music does not hand it out. A spare copy can go only after "same" on its card.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from music_brain.config import Settings
from music_brain.db import utcnow
from music_brain.private_json import read_json, write_json

Answer = Literal["same", "keep"]
_saving = threading.Lock()


class AnswerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stays: str  # the other copy on the card, in case the list has changed since
    answer: Answer | None


class NoSuchCard(Exception):
    """The list has no such pair any more."""


def folder(settings: Settings) -> Path:
    return settings.data_dir / "doubles"


def load_list(settings: Settings) -> dict[str, Any]:
    return _read(settings, "list.json")


def save_list(settings: Settings, found: dict[str, Any]) -> None:
    _write(settings, "list.json", found)


def by_their_files(settings: Settings) -> dict[str, str]:
    """Spares found in a comparison of the owner's own files, each with the copy that stays.

    Written by hand. It names doubles that YouTube's numbers cannot show, such as one with a
    longer silence, and says which file is the better one.
    """
    return _read(settings, "by-files.json")


def answers(settings: Settings) -> dict[str, Answer]:
    """The answer for each spare upload on the list. One about another pair does not count."""
    given = _read(settings, "answers.json")
    return {
        spare: given[spare]["answer"] for spare, stays in _pairs(settings).items()
        if given.get(spare, {}).get("stays") == stays
    }


def save_answer(settings: Settings, spare: str, body: AnswerIn, by: str = "owner") -> None:
    with _saving:
        if _pairs(settings).get(spare) != body.stays:
            raise NoSuchCard
        given = _read(settings, "answers.json")
        given.pop(spare, None)
        if body.answer:
            given[spare] = {**body.model_dump(), "by": by, "at": utcnow()}
        _write(settings, "answers.json", given)


def waiting(settings: Settings) -> int | None:
    """How many cards have no answer yet, or None without a list."""
    pairs = _pairs(settings)
    return len(pairs) - len(answers(settings)) if pairs else None


def cards(settings: Settings) -> list[dict[str, Any]]:
    """The songs from playlists first, album by album."""
    given, sound = answers(settings), _read(settings, "sound.json")

    def copy(upload: dict[str, Any]) -> dict[str, Any]:
        shown = ("video", "title", "artist", "seconds", "apple", "playlists")
        return {
            **{key: upload[key] for key in shown},
            "audio": _sound_file(settings, upload["video"]).is_file(),
        }

    albums, uses = defaultdict(list), defaultdict(int)
    for pair in load_list(settings).get("uploads", ()):
        spare, stays = pair["delete"], pair["keep"]
        found = sound.get(spare["video"], {})
        albums[stays["album"]].append({
            "title": stays["title"], "album": stays["album"], "stays": copy(stays),
            "goes": copy(spare), "answer": given.get(spare["video"]),
            "sound": found.get("verdict"), "note": found.get("note"),
        })
        uses[stays["album"]] += sum(stays["playlists"].values()) + sum(spare["playlists"].values())
    return [
        card for album in sorted(albums, key=lambda name: (-uses[name], name))
        for card in sorted(albums[album], key=lambda card: card["title"])
    ]


def audio(settings: Settings, video: str) -> Path | None:
    """The sound of one copy on the list, if it is here."""
    pairs = _pairs(settings)
    if video not in pairs and video not in pairs.values():
        return None
    path = _sound_file(settings, video)
    return path if path.is_file() else None


def _sound_file(settings: Settings, video: str) -> Path:
    return folder(settings) / "audio" / f"{video}.m4a"


def _pairs(settings: Settings) -> dict[str, str]:
    return {
        pair["delete"]["video"]: pair["keep"]["video"]
        for pair in load_list(settings).get("uploads", ())
    }


def _read(settings: Settings, name: str) -> dict[str, Any]:
    return read_json(folder(settings) / name)


def _write(settings: Settings, name: str, data: dict[str, Any]) -> None:
    write_json(folder(settings) / name, data)
