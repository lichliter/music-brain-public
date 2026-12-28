"""Per-song playlist sync.

A playlist is an ordered list of songs. Songs match across services by
recording: an exact release binding first, then a linked release of the same
recording. Each provider copy keeps its own checkpoint of physical entries.
A change on one copy is replayed on the others. A song that cannot be placed on
one service waits there without holding the rest of the playlist.

``model`` is the pure planner. ``reads`` turns provider responses into physical
entries. ``engine`` runs a preview or a guarded apply.
"""
