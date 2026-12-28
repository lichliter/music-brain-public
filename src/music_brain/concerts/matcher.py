import re

from music_brain.matching.normalize import normalize_text

from .dedup import distance, merge, normalize_venue

TRIBUTE = re.compile(
    r"\b(tribute|cover band|covers|candlelight|(?:symphony|orchestra) plays|"
    r"music of|songs of|celebrating the music|cover show)\b"
)


def venue_matches(venues):
    # Prefer linked feeds, then exact names, then the most specific phrase.
    linked, exact = {}, {}
    for venue in venues:
        if venue["feed_id"] is not None:
            linked.setdefault(venue["feed_id"], []).append(venue)
        for key in [venue["norm_name"], *map(normalize_venue, venue["aliases"])]:
            if key:
                exact.setdefault(key, []).append(venue)
    phrases = sorted((key for key in exact if len(key) >= 5), key=len, reverse=True)

    def lookup(group):
        names = sorted(group.pop("_venues"))
        feed_hits = []
        for feed_id in group["feed_ids"]:
            feed_hits.extend(linked.get(feed_id, ()))
        if feed_hits:
            return True, feed_hits
        name_hits = []
        for name in names:
            name_hits.extend(exact.get(name, ()))
        if name_hits:
            return False, name_hits
        phrase_hits = []
        for phrase in phrases:
            if any(f" {phrase} " in f" {name} " for name in names):
                phrase_hits.extend(exact[phrase])
        return False, phrase_hits

    return lookup


def match(
    events,
    settings,
    artists,
    ignored,
    include_tributes=False,
    include_outside_radius=False,
    include_unmatched=False,
    venues=(),
):
    for row in events:
        row["distance_miles"] = distance(settings, row)
        row["matches"] = []
        for a in row["performers"]:
            name = normalize_text(a["name"])
            key = (name, row["source"], a["key"])
            if name not in artists or key in ignored:
                continue
            if not include_tributes and any(
                m[0] not in name for m in TRIBUTE.finditer(normalize_text(row["title"]))
            ):
                continue
            row["matches"].append(
                (
                    artists[name],
                    dict(norm_artist=name, source=row["source"], source_artist_key=a["key"]),
                )
            )
    lookup = venue_matches(venues)
    for group in merge(events, include_unmatched):
        miles = group["distance_miles"]
        city = normalize_text(group["city"] or "")
        group["_favorites"] = {}
        by_feed, candidates = lookup(group)
        if by_feed:
            for venue in candidates:
                group["_favorites"][venue["venue_id"]] = venue
        else:
            deduped = list({v["venue_id"]: v for v in candidates}.values())
            if city:
                eligible = [
                    v
                    for v in deduped
                    if (v["norm_city"] == city)
                    or (
                        not v["norm_city"]
                        and (miles is None or miles <= settings["radius_miles"])
                    )
                ]
                city_exact = [v for v in eligible if v["norm_city"] == city]
                chosen = city_exact or eligible
            else:
                # Without city metadata, suppress ambiguous same-name candidates
                # across cities and never bypass radius checks on a name-only match.
                if len(deduped) > 1 and any(v["norm_city"] for v in deduped):
                    chosen = []
                elif miles is not None and miles > settings["radius_miles"]:
                    chosen = []
                else:
                    chosen = deduped
            for venue in chosen:
                group["_favorites"][venue["venue_id"]] = venue
        if (
            group["_favorites"]
            or miles is None
            or include_outside_radius
            or miles <= settings["radius_miles"]
        ):
            yield group
