"""Owner questions from existing observations. Answers never enter sync state."""

import hashlib
import os
import re
import secrets
import sqlite3
import stat
from collections import defaultdict
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from music_brain.sync.ytm_like_evidence import _digest
from music_brain.sync_status import last_worked_in

from .review_pairs import pairs
from .ytm_upload_inventory import _load as _unique_json

# Keep old Spotify answers readable when saving recording comparisons.
type Choice = Literal["keep", "remove", "bind", "link", "separate", "unsure"]
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

_CHOICES = {
    "recording": {"bind", "link", "separate", "unsure"},
}
_ANSWER_FILE = "answers.json"
_LIMIT = 8 * 1024 * 1024
_INPUT_ERRORS = (OSError, ValueError, RecursionError, sqlite3.Error)


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(min_length=1, max_length=128)
    answer: Choice | None


class _AlbumItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: Digest
    revision: Digest
    previous: Literal["bind", "link", "separate", "unsure"] | None = None
    previous_revision: Digest | None = None


class AlbumAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    album_group: Digest
    answer: Literal["bind", "link", "separate"] | None
    items: list[_AlbumItem] = Field(min_length=1, max_length=1000)

    @field_validator("items")
    @classmethod
    def distinct_questions(cls, items):
        if len({item.id for item in items}) != len(items):
            raise ValueError("Duplicate question.")
        return items


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    evidence: Digest
    counter: int = Field(ge=1)
    answer: Choice | None


class _Answers(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=1, le=1)
    entries: dict[Digest, _Entry]


class StaleQuestion(Exception):
    pass


class InvalidAnswer(Exception):
    pass


class AnswersUnavailable(Exception):
    pass


class AnswerSaveUncertain(Exception):
    """The replacement is visible, but its durability could not be confirmed."""


@contextmanager
def _directory(path, *, parent=None, private=False, create=False):
    with ExitStack() as stack:
        fd = parent
        parts = Path(path).parts
        for index, part in enumerate(parts):
            if create and index == len(parts) - 1:
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=fd)
            fd = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        info = os.fstat(fd)
        if info.st_uid != os.geteuid():
            raise ValueError
        if private and stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError
        yield fd


def _read_bytes(directory, name, *, private=False, limit=_LIMIT):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    before = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not os.path.samestat(info, before) or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or private and stat.S_IMODE(info.st_mode) != 0o600
            or not 0 < info.st_size <= limit
        ):
            raise ValueError
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError
        return data


def cover(data_dir: Path, digest: str) -> bytes | None:
    """Serve only the installed JPEG whose content matches this public identifier."""
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        return None
    try:
        with (
            _directory(data_dir / "review-questions", private=True) as root,
            _directory("covers", parent=root, private=True) as directory,
        ):
            data = _read_bytes(directory, digest + ".jpg", private=True, limit=128 * 1024)
        if (
            data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
            and hashlib.sha256(data).hexdigest() == digest
        ):
            return data
    except (OSError, ValueError):
        pass
    return None


def _answers(data_dir):
    try:
        with _directory(data_dir / "review-questions", private=True) as directory:
            data = _read_bytes(directory, _ANSWER_FILE, private=True)
            return _Answers.model_validate(_unique_json(data.decode()))
    except FileNotFoundError:
        return _Answers(version=1, entries={})


def _save(data_dir, answers):
    data = answers.model_dump_json().encode()
    if len(data) > _LIMIT:
        raise ValueError
    path = data_dir / "review-questions"
    with _directory(path, private=True, create=True) as directory:
        temporary = "." + secrets.token_hex(16)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temporary, flags, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, _ANSWER_FILE, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory)
            raise
        try:
            os.fsync(directory)
        except OSError as exc:
            raise AnswerSaveUncertain from exc


def _attach(question, answers):
    evidence = _digest(question)
    question.pop("_pin")
    key = _digest((question["kind"], question["id"]))
    prior = answers.entries.get(key)
    counter = prior.counter if prior else 0
    answer = prior.answer if prior and prior.evidence == evidence else None
    if answer is not None and answer not in _CHOICES[question["kind"]]:
        raise ValueError
    question.update(answer=answer, revision=_digest((evidence, counter, answer)))
    return key, evidence, counter


def _literal(value):
    return " ".join((value or "").casefold().split())


def _shared_artwork(data_dir, members):
    covers = {tuple(t["artwork_url"] for t in q["tracks"]) for q in members}
    if len(covers) != 1:
        return False
    for url in covers.pop():
        prefix = "/api/review-questions/covers/"
        if not url or not url.startswith(prefix) or not cover(data_dir, url[len(prefix):]):
            return False
    return True


def _group_albums(questions, data_dir):
    # Display-only membership. Keep it out of per-question evidence and revisions.
    groups = defaultdict(list)
    for q in questions:
        if q["kind"] != "recording" or not q["optional"]:
            continue
        tracks = q["tracks"]
        if [t["provider"] for t in tracks] != ["ytm", "apple"]:
            continue
        albums = tuple(_literal(t["album"]) for t in tracks)
        if any(a in ("", "unknown", "unknown album", "untitled", "untitled album") for a in albums):
            continue
        labels = tuple(_literal(t["label"]) for t in tracks)
        groups[albums, labels, _literal(q["context"])].append(q)
    for group, members in groups.items():
        if len(members) < 2:
            continue
        by_artist = defaultdict(list)
        for q in members:
            artists = tuple(_literal(t["artist"]) for t in q["tracks"])
            if all(a not in ("", "unknown", "unknown artist") for a in artists):
                by_artist[artists].append(q)
        # One missing sleeve on a compilation needn't split the other tracks by
        # the same performers. Only combine different credits with shared art.
        batches = list(by_artist.values())
        if (len(batches) != 1 or len(batches[0]) != len(members)) and _shared_artwork(
            data_dir, members
        ):
            batches = [members]
        for batch in batches:
            if len(batch) >= 2:
                digest = _digest(("review-album", group, sorted(q["id"] for q in batch)))
                for q in batch:
                    q["album_group"] = digest


def _album_answer(choice, item: _AlbumItem, current, evidence, counter):
    if choice is not None:
        if "previous_revision" in item.model_fields_set:
            raise InvalidAnswer
        if item.previous != current:
            raise StaleQuestion
        return choice

    # Verify the state immediately before submission using the same evidence as _attach.
    if counter < 1 or item.previous_revision != _digest((evidence, counter - 1, item.previous)):
        raise StaleQuestion
    return item.previous


def _apply_edit(questions, attached, answers, edit):
    if isinstance(edit, AlbumAnswerRequest):
        items = {item.id: item for item in edit.items}
    else:
        question_id, body = edit
        items = {question_id: body}

    selected = [q for q in questions if q["id"] in items]
    if len(selected) != len(items) or {q["id"] for q in selected} != items.keys():
        raise StaleQuestion
    if any(q["revision"] != items[q["id"]].revision for q in selected):
        raise StaleQuestion
    if isinstance(edit, AlbumAnswerRequest):
        if any(
            q["kind"] != "recording"
            or not q["optional"]
            or q.get("album_group") != edit.album_group
            for q in selected
        ):
            raise StaleQuestion
        if edit.answer is None:
            current = {q["answer"] for q in selected}
            if len(current) != 1 or not current <= {"bind", "link", "separate"}:
                raise StaleQuestion

    changes = []
    for question in selected:
        key, evidence, counter = attached[question["id"]]
        item = items[question["id"]]
        if isinstance(edit, AlbumAnswerRequest):
            answer = _album_answer(edit.answer, item, question["answer"], evidence, counter)
        else:
            answer = item.answer
        if answer is not None and answer not in _CHOICES[question["kind"]]:
            raise InvalidAnswer
        # Undo also advances the counter so a stale first submission cannot be replayed.
        entry = _Entry(evidence=evidence, counter=counter + 1, answer=answer)
        changes.append((question, key, entry))

    for question, key, entry in changes:
        answers.entries[key] = entry
        revision = _digest((entry.evidence, entry.counter, entry.answer))
        question.update(answer=entry.answer, revision=revision)


def inbox(
    conn: sqlite3.Connection, data_dir: Path, *, summary: bool = False,
    edit: tuple[str, AnswerRequest] | AlbumAnswerRequest | None = None,
) -> dict:
    """Use a consistent read transaction. Edits additionally require the sync job lock."""
    result = dict(
        pending=0, optional=0, answered=0, observed_at=last_worked_in(data_dir), items=[],
        held_playlists=[], warnings=[],
    )
    questions = []
    library_only = set()
    try:
        recordings, warnings = pairs(conn, data_dir, library_only)
        questions.extend(dict(q) for q in recordings)
        result["warnings"].extend(warnings)
    except _INPUT_ERRORS:
        result["warnings"].append("Recording comparisons are unavailable.")
    try:
        answers = _answers(data_dir)
        attached = {q["id"]: _attach(q, answers) for q in questions}
        if not summary or isinstance(edit, AlbumAnswerRequest):
            _group_albums(questions, data_dir)
        if edit:
            _apply_edit(questions, attached, answers, edit)
            _save(data_dir, answers)
    except _INPUT_ERRORS as exc:
        if edit:
            raise AnswersUnavailable from exc
        result["warnings"].append("Questions are hidden because saved answers could not be read.")
        return result

    for question in questions:
        if question["id"] in library_only:
            question["ytm_library_only"] = True
        if question["answer"] is not None:
            result["answered"] += 1
        elif question["optional"]:
            result["optional"] += 1
        else:
            result["pending"] += 1
    if not summary:
        result["items"] = questions
    return result
