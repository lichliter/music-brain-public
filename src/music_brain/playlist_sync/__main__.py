"""Command line for per-song sync of playlists and likes.

preview  Read every copy and show what would change. Writes nothing.
apply    Run a reviewed preview. Writes only playlists whose plan is still the same.
routine  The unattended pass, inside the safety limits. It also adopts any eligible
         playlist that has all three copies, without a review.
find     Search for songs that wait for a copy on a service, and save what is certain.
         It only reads from the services. The next sync adds what it found.
"""

import argparse
import asyncio
import json
import os

from music_brain.config import Settings
from music_brain.playlist_sync import finder
from music_brain.playlist_sync.engine import run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Music Brain per-song playlist sync")
    parser.add_argument("mode", choices=("preview", "apply", "routine", "find"))
    parser.add_argument(
        "--adopt", metavar="all|ID[,ID...]",
        help="Also plan eligible playlists that are not adopted yet (preview and apply). "
             "Name 'likes' for the liked songs, which 'all' leaves out.",
    )
    parser.add_argument(
        "--only", metavar="ID[,ID...]", help="Leave everything else alone (preview and apply).",
    )
    parser.add_argument("--approve", metavar="HASH", help="Plan hash from the reviewed preview.")
    args = parser.parse_args(argv)
    if args.mode == "apply" and not args.approve:
        parser.error("apply requires --approve with the preview's plan hash")
    if args.mode == "routine" and (args.adopt or args.only):
        parser.error("routine syncs everything, and adopts eligible playlists by itself")
    if args.mode == "find":
        if args.adopt or args.approve or args.only:
            parser.error("find takes no options")
        os.umask(0o077)
        result = asyncio.run(finder.run(Settings()))
        for found in result.get("services", {}).values():
            found.update({
                how: len(found[how]) for how in ("bound", "linked", "asked", "refused")
            })
        print(json.dumps(result, sort_keys=True, indent=1))
        return int(result.get("exit_code", 1))

    def ids(value: str | None) -> set[str] | None:
        return {item.strip() for item in value.split(",") if item.strip()} if value else None

    adopt = "all" if args.adopt == "all" else ids(args.adopt)
    os.umask(0o077)
    result = asyncio.run(run(
        Settings(), mode=args.mode, adopt=adopt, approve=args.approve, only=ids(args.only),
    ))
    summary = {
        key: result.get(key)
        for key in (
            "status", "plan_hash", "playlists", "taken_in", "adopting", "not_adopted",
            "changed_since_preview", "totals", "held", "sent", "adds_seen", "queued_lookups",
            "write_errors", "receipt_path", "provider", "exit_code",
        )
        if key in result
    }
    print(json.dumps(summary, sort_keys=True, indent=1))
    return int(result.get("exit_code", 1))


if __name__ == "__main__":
    raise SystemExit(main())
