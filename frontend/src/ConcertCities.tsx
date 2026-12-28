import { AlertDialog, Button, Dialog, Flex, Select } from "@radix-ui/themes";
import { MapPin, Plus, RefreshCw, Search, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { api } from "./api";

export type Place = {name: string; latitude: number; longitude: number};
export type City = Place & {city_id: number; radius_miles: number; last_refresh_at: string | null};

const popular: Place[] = [
  {name: "Washington, DC", latitude: 38.895, longitude: -77.036},
  {name: "New York, NY", latitude: 40.714, longitude: -74.006},
  {name: "Los Angeles, CA", latitude: 34.052, longitude: -118.244},
  {name: "Chicago, IL", latitude: 41.85, longitude: -87.65},
  {name: "Miami, FL", latitude: 25.774, longitude: -80.194},
  {name: "Seattle, WA", latitude: 47.606, longitude: -122.332},
];
const updated = new Intl.DateTimeFormat("en-US", {
  month: "short", day: "numeric", timeZone: "America/Los_Angeles",
});

function AddCity({cities, add}: {cities: City[]; add: (place: Place) => Promise<void>}) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [found, setFound] = useState<Place[] | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const query = text.trim();
  useEffect(() => {
    setFound(null);
    setError("");
    // Wait for the whole ZIP code before looking it up.
    if (query.length < 2 || /^\d{1,4}$/.test(query)) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      api<Place[]>("/api/concerts/cities/search?q=" + encodeURIComponent(query), {signal: controller.signal})
        .then(setFound)
        .catch(e => { if (!controller.signal.aborted) setError((e as Error).message); });
    }, 300);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [query]);
  function choose(place: Place) {
    setBusy(true);
    setError("");
    add(place)
      .then(() => { setOpen(false); setText(""); })
      .catch(e => setError((e as Error).message))
      .finally(() => setBusy(false));
  }
  const names = new Set(cities.map(c => c.name));
  const places = query ? found ?? [] : popular.filter(p => !names.has(p.name));
  return <Dialog.Root open={open} onOpenChange={value => { setOpen(value); setText(""); }}>
    <Dialog.Trigger>
      <button type="button" className="city-add" aria-label="Add city"><Plus size={16} aria-hidden="true"/><span>Add city</span></button>
    </Dialog.Trigger>
    <Dialog.Content className="concert-config" maxWidth="420px" aria-describedby={undefined}>
      <Flex justify="between" align="center" mb="3">
        <Dialog.Title mb="0">Add a city</Dialog.Title>
        <Dialog.Close><Button aria-label="Close add city" color="gray" variant="ghost"><X size={18}/></Button></Dialog.Close>
      </Flex>
      <form className="library-search city-search" role="search" onSubmit={e => {
        e.preventDefault();
        if (places.length && query && !busy) choose(places[0]);
      }}>
        <Search size={17} aria-hidden="true"/>
        <input autoFocus aria-label="City or ZIP code" placeholder="City or ZIP code" enterKeyHint="search"
          autoComplete="off" value={text} onChange={e => setText(e.target.value)}/>
      </form>
      <div className="city-results">
        {places.map(place => <button type="button" key={place.name} disabled={busy} onClick={() => choose(place)}>
          <MapPin size={15} aria-hidden="true"/>{place.name}
        </button>)}
      </div>
      {error ? <p role="alert">{error}</p> : query && found && !found.length &&
        <p role="status">No city found. Try the full name or a 5-digit ZIP code.</p>}
      <p className="city-credit"><a href="https://open-meteo.com" target="_blank" rel="noreferrer">City search by Open-Meteo</a></p>
    </Dialog.Content>
  </Dialog.Root>;
}

export function CityBar({cities, city, feedCount, running, active, select, add, remove, resize, refresh}: {
  cities: City[]; city: City; feedCount: number; running: boolean; active: boolean;
  select: (id: number) => void; add: (place: Place) => Promise<void>; remove: () => void;
  resize: (miles: number) => void; refresh: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const tabs = useRef<HTMLDivElement>(null);
  useEffect(() => {
    tabs.current?.querySelector("[data-active=true]")?.scrollIntoView({block: "nearest", inline: "nearest"});
  }, [city.city_id]);
  const distances = Array.from(new Set([10, 25, 45, 75, 100, city.radius_miles])).sort((a, b) => a - b);
  return <div className="city-bar">
    <div className="city-row">
      <div className="city-tabs" role="group" aria-label="Cities" ref={tabs}>
        {cities.map(c => <span key={c.city_id} className="city-tab" data-active={c.city_id === city.city_id}>
          <button type="button" aria-pressed={c.city_id === city.city_id} onClick={() => select(c.city_id)}>{c.name}</button>
          {c.city_id === city.city_id && cities.length > 1 &&
            <button type="button" className="city-remove" aria-label={"Remove " + c.name} title="Remove tab"
              onClick={() => feedCount ? setConfirming(true) : remove()}><X size={14}/></button>}
        </span>)}
      </div>
      <AddCity cities={cities} add={add}/>
    </div>
    <div className="city-line">
      <Select.Root size="1" value={String(city.radius_miles)} disabled={running} onValueChange={v => resize(Number(v))}>
        <Select.Trigger variant="ghost" color="gray" aria-label={"Distance from " + city.name}/>
        <Select.Content>{distances.map(n =>
          <Select.Item key={n} value={String(n)}>Within {n} miles</Select.Item>)}</Select.Content>
      </Select.Root>
      <span>{city.last_refresh_at ? "Updated " + updated.format(new Date(city.last_refresh_at)) : "Not updated yet"}</span>
      <button type="button" className="city-refresh" disabled={running || !active} onClick={refresh}>
        <RefreshCw size={13} aria-hidden="true"/>{running ? "Refreshing…" : "Refresh"}
      </button>
    </div>
    <AlertDialog.Root open={confirming} onOpenChange={setConfirming}>
      <AlertDialog.Content maxWidth="400px">
        <AlertDialog.Title>Remove {city.name}?</AlertDialog.Title>
        <AlertDialog.Description size="2">
          This also deletes its {feedCount} local {feedCount === 1 ? "calendar" : "calendars"}, which you would have to set up again.
        </AlertDialog.Description>
        <Flex gap="2" mt="4" justify="end">
          <AlertDialog.Cancel><Button variant="soft" color="gray">Keep</Button></AlertDialog.Cancel>
          <AlertDialog.Action><Button color="red" onClick={remove}>Remove</Button></AlertDialog.Action>
        </Flex>
      </AlertDialog.Content>
    </AlertDialog.Root>
  </div>;
}
