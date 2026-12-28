"""Turn a typed city name or US ZIP code into a point on the map.

Only the typed text is sent, to two public lookups that need no key.
"""

import re

ZIP = "https://api.zippopotam.us/us/"
NAMES = "https://geocoding-api.open-meteo.com/v1/search"
STATES = {
    name: code
    for code, name in (
        pair.split(":")
        for pair in (
            "AL:Alabama|AK:Alaska|AZ:Arizona|AR:Arkansas|CA:California|CO:Colorado|"
            "CT:Connecticut|DE:Delaware|DC:District of Columbia|FL:Florida|GA:Georgia|"
            "HI:Hawaii|ID:Idaho|IL:Illinois|IN:Indiana|IA:Iowa|KS:Kansas|KY:Kentucky|"
            "LA:Louisiana|ME:Maine|MD:Maryland|MA:Massachusetts|MI:Michigan|MN:Minnesota|"
            "MS:Mississippi|MO:Missouri|MT:Montana|NE:Nebraska|NV:Nevada|NH:New Hampshire|"
            "NJ:New Jersey|NM:New Mexico|NY:New York|NC:North Carolina|ND:North Dakota|"
            "OH:Ohio|OK:Oklahoma|OR:Oregon|PA:Pennsylvania|RI:Rhode Island|SC:South Carolina|"
            "SD:South Dakota|TN:Tennessee|TX:Texas|UT:Utah|VT:Vermont|VA:Virginia|"
            "WA:Washington|WV:West Virginia|WI:Wisconsin|WY:Wyoming"
        ).split("|")
    )
}
NICKNAMES = {
    "dc": "Washington, DC",
    "la": "Los Angeles, CA",
    "nola": "New Orleans, LA",
    "nyc": "New York, NY",
    "philly": "Philadelphia, PA",
    "sf": "San Francisco, CA",
    "vegas": "Las Vegas, NV",
}


def split_region(text):
    """'Portland, Maine' and 'portland me' both give ('Portland', 'maine')."""
    text = " ".join(text.split()).strip(" ,")
    text = NICKNAMES.get(text.replace(".", "").casefold(), text)
    name, comma, region = text.partition(",")
    if not comma:
        name, _, region = text.rpartition(" ")
        if region.replace(".", "").upper() not in STATES.values():
            return text, ""
    region = region.replace(".", "").strip()
    full = next((state for state, code in STATES.items() if code == region.upper()), region)
    return name.strip(), full.casefold()


def label(row):
    # The directory calls the capital "Washington D.C.".
    name = row["name"].removesuffix(" D.C.")
    region = row.get("country") or row.get("admin1") or ""
    if row.get("country_code") == "US":
        region = STATES.get(row.get("admin1"), "")
    return ", ".join(filter(None, (name, region)))


async def search(client, text):
    if re.fullmatch(r"\d{5}(-\d{4})?", text.strip()):
        response = await client.get(ZIP + text.strip()[:5])
        if response.status_code == 404:
            return []
        response.raise_for_status()
        return [
            {
                "name": f"{p['place name']}, {p['state abbreviation']}",
                "latitude": float(p["latitude"]),
                "longitude": float(p["longitude"]),
            }
            for p in response.json()["places"]
        ]
    name, region = split_region(text)
    rows = await named(client, name, region)
    if not rows and not region:
        # "portland maine" finds nothing as one name. Try the end as a state.
        words = " " + name.casefold()
        for state in STATES:
            if words.endswith(" " + state.casefold()) and len(name) > len(state):
                rows = await named(client, name[: -len(state)].strip(), state.casefold())
                break
    places = {}
    for row in rows:
        places.setdefault(
            label(row),
            {"name": label(row), "latitude": row["latitude"], "longitude": row["longitude"]},
        )
    return list(places.values())[:6]


async def named(client, name, region):
    response = await client.get(NAMES, params={"name": name, "count": 50 if region else 10})
    response.raise_for_status()
    rows = [
        row
        for row in response.json().get("results", [])
        if str(row.get("feature_code", "")).startswith("PPL")
    ]
    if region:
        rows = [
            row
            for row in rows
            if any((row.get(k) or "").casefold().startswith(region) for k in ("admin1", "country"))
        ]
    return rows
