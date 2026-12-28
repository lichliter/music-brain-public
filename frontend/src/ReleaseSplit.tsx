import { Button } from "@radix-ui/themes";
import { useEffect, useId, useRef, useState } from "react";
import { ApiError, previewSplitRelease, splitRelease } from "./api";
import type { AuditTrack, Provider, SplitBinding, SplitReleaseOptions, SplitReleasePreview } from "./types";
import { Artwork, OpenLink, PROVIDER_NAME } from "./ui";
import "./library.css";

type SplitChoice = {
  provider: string;
  id: string;
  album?: string;
  artwork_url?: string | null;
  provider_url?: string | null;
  alias: boolean;
  distinct?: boolean;
};
type AlbumPick = { key: string; album: string; members: SplitChoice[] };

function hasRetainedPrimary(choices: SplitChoice[], members: SplitChoice[]) {
  const moved = new Set(members.map(c => `${c.provider}\0${c.id}`));
  const movedPrimaryProviders = new Set(members.filter(c => !c.alias).map(c => c.provider));
  return choices.some(c =>
    !moved.has(`${c.provider}\0${c.id}`) && (!c.alias || movedPrimaryProviders.has(c.provider))
  );
}

function fallbackAlbumKey(album: string) {
  return album.trim().replace(/\s*-\s*(single|ep)$/i, "").replace(/\s+/g, " ").toLowerCase();
}

function albumPicks(track: AuditTrack, choices: SplitChoice[]): AlbumPick[] {
  const byKey = new Map(choices.map(c => [`${c.provider}\0${c.id}`, c]));
  if (track.split_picks !== undefined) {
    const picks: AlbumPick[] = [];
    for (const pick of track.split_picks) {
      const members = pick.bindings.map(([p, id]) => byKey.get(`${p}\0${id}`)).filter((c): c is SplitChoice => !!c);
      if (
        members.length === pick.bindings.length
        && members.length > 0
        && members.length < choices.length
        && new Set(members.map(c => c.provider)).size === members.length
        && hasRetainedPrimary(choices, members)
      ) {
        picks.push({
          key: pick.bindings.map(([p, id]) => `${p}:${id}`).join("|"),
          album: pick.album.trim(),
          members,
        });
      }
    }
    return picks;
  }
  const primary = track.album.trim() || choices.find(c => !c.alias && c.album?.trim())?.album?.trim() || "";
  const primaryKey = primary ? fallbackAlbumKey(primary) : "";
  const groups = new Map<string, SplitChoice[]>();
  for (const choice of choices) {
    if (!choice.alias && choice.distinct === false) continue;
    const key = choice.album ? fallbackAlbumKey(choice.album) : "";
    if (!key || key === primaryKey) continue;
    const members = groups.get(key) ?? [];
    members.push(choice);
    groups.set(key, members);
  }
  return [...groups.entries()]
    .filter(([, members]) =>
      members.length < choices.length
      && new Set(members.map(c => c.provider)).size === members.length
      && hasRetainedPrimary(choices, members)
    )
    .map(([key, members]) => ({ key, album: members[0].album?.trim() || "", members }));
}

export function splitChoices(track: AuditTrack): SplitChoice[] {
  return track.providers.flatMap(p => [
    ...(p.catalog_id ? [{
      provider: p.provider, id: p.catalog_id, album: p.album, artwork_url: p.artwork_url,
      provider_url: p.provider_url, alias: false, distinct: p.distinct_album,
    }] : []),
    ...(p.aliases ?? []).map(a => ({
      provider: p.provider, id: a.catalog_id, album: a.album, artwork_url: a.artwork_url,
      provider_url: a.provider_url, alias: true,
      distinct: !!a.album && !!track.album && fallbackAlbumKey(a.album) !== fallbackAlbumKey(track.album),
    })),
  ]);
}

export function ReleaseSplit({ track, onChanged, onConflict, onStart, onCancel, decisionButtons = false }: {
  track: AuditTrack; onChanged: (resolved: string[]) => void; onConflict: (message: string) => void; onStart: () => void;
  onCancel?: () => void; decisionButtons?: boolean;
}) {
  const relationship = useId();
  const [editing, setEditing] = useState(false);
  const [selected, setSelected] = useState<Record<string, string>>({});
  const [link, setLink] = useState(true);
  const [autoFill, setAutoFill] = useState(true);
  const [mode, setMode] = useState<SplitReleaseOptions["like_mode"]>("evidence");
  const [preview, setPreview] = useState<SplitReleasePreview>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [acknowledged, setAcknowledged] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { if (preview) heading.current?.focus(); }, [preview]);
  if (!(track.can_split_release ?? track.providers.some(p => p.aliases?.length || p.distinct_album))) return null;

  const choices = splitChoices(track);
  if (choices.length < 2) return null;
  function start(asLink: boolean) {
    onStart();
    setLink(asLink);
    setEditing(true);
  }

  if (!editing) return decisionButtons ? <div className="release-actions">
    <Button variant="soft" onClick={() => start(true)}>Link</Button>
    <Button variant="soft" color="gray" onClick={() => start(false)}>Separate</Button>
    <small>Link the same recording across releases. Separate different recordings.</small>
  </div> : <div className="release-actions">
    <Button variant="soft" onClick={() => start(true)}>Split release…</Button>
    <small>Move selected service IDs to a new release.</small>
  </div>;

  const picks = preview ? [] : albumPicks(track, choices);
  const options: SplitReleaseOptions = {
    bindings: Object.entries(selected).filter(([, id]) => id),
    link_as_alias: link, like_mode: mode, auto_fill_unavailable: link && autoFill,
  };

  async function submit() {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      if (preview) {
        await splitRelease(track.canonical_id, options, preview.split_revision, acknowledged);
        onChanged(preview.reviews_effect.filter(r => r.will_resolve).map(r => r.review_id));
      } else {
        setAcknowledged(false);
        setPreview(await previewSplitRelease(track.canonical_id, options));
      }
    } catch (err) {
      setPreview(undefined);
      if (err instanceof ApiError && err.status === 409) {
        setSelected({});
        setEditing(false);
        onConflict(err.message);
      } else setError(err instanceof Error ? err.message : "Couldn’t split this release.");
    } finally {
      setBusy(false);
    }
  }

  function releaseName(id: string | null) {
    if (id === null) return "New release";
    if (id === track.canonical_id) return "Original release";
    return track.recording_group?.siblings.find(s => s.canonical_id === id)?.album || id;
  }
  const likes = preview?.likes_effect;
  const changes = likes ? [
    ...likes.projected_adds.map(change => ({ ...change, action: "Add" })),
    ...likes.projected_removes.map(change => ({ ...change, action: "Remove" })),
  ] : [];
  return <section className="linked-releases release-split" aria-label="Split release">
    {preview && likes ? <>
      <h3 ref={heading} tabIndex={-1}>Split preview</h3>
      <SplitSummary label="New release" bindings={preview.extracted_bindings}
        liked={likes.extracted_liked} evidence={likes.extracted_providers} />
      <SplitSummary label="Original release" bindings={preview.remaining_bindings}
        liked={likes.original_liked} evidence={likes.remaining_providers} />
      <strong>{link ? "Link · Same recording on separate releases" : "Separate · Different recordings"}</strong>
      {preview.recording_group_effect.auto_fallbacks.map(f => <span key={f.provider + f.canonical_id}>
        {releaseName(f.canonical_id)} · {PROVIDER_NAME[f.provider]} via {releaseName(f.via_canonical_id)}
      </span>)}
      {preview.recording_group_effect.redirected_fallbacks.map(f => <span key={f.provider + f.canonical_id}>
        {releaseName(f.canonical_id)} · {PROVIDER_NAME[f.provider]} via New release
      </span>)}
      {preview.reviews_effect.map(r => <span key={r.review_id}>
        {r.will_resolve ? "Resolves review" : "Review stays pending"} · {r.reason.replaceAll("_", " ")}
        {" · "}{PROVIDER_NAME[r.source_provider]} and {PROVIDER_NAME[r.target_provider]}
      </span>)}
      <strong>Playlists ({preview.playlists_effect.length})</strong>
      {preview.playlists_effect.map(p => <div key={p.playlist_id}>
        {p.name} · {p.occurrences.filter(o => o.move).length} of {p.occurrences.length} move
        {p.occurrences.filter(o => o.ambiguous).map(o => <small key={o.item_id}>
          Copy {o.position + 1} stays on the original release.
          {o.extracted_providers.length > 0 &&
            ` Uses the new release on ${o.extracted_providers.map(p => PROVIDER_NAME[p]).join(", ")}.`}
        </small>)}
      </div>)}
      {preview.warnings.map((warning, i) => <span className="split-warning" key={i}>{warning}</span>)}
      {changes.length > 0 && <>
        <strong>Possible Like changes on the next sync</strong>
        {changes.map(c => <span key={c.provider + c.scope + c.catalog_id}>
          {c.action} · {PROVIDER_NAME[c.provider]} {c.scope === "apple_library" ? "library" : "Likes"}
          {" · "}{releaseName(c.canonical_id)} · {c.catalog_id}
        </span>)}
        <label><input type="checkbox" checked={acknowledged} disabled={busy}
          onChange={event => setAcknowledged(event.target.checked)} />
          I understand the next sync may change these Likes.
        </label>
      </>}
      <span>This changes your local library and can’t be undone.</span>
    </> : <>
      <strong>Choose the new release</strong>
      <span>Select up to one ID per service. Leave at least one on the original release.</span>
      {picks.length > 0 && <div className="album-picks">
        {picks.map(({ key, album, members }) => {
          const active = options.bindings.length === members.length
            && members.every(c => selected[c.provider] === c.id);
          const services = members.length === 1 ? PROVIDER_NAME[members[0].provider] : `${members.length} services`;
          return <Button key={key} size="1" variant={active ? "solid" : "soft"}
            aria-pressed={active} disabled={busy}
            onClick={() => setSelected(Object.fromEntries(members.map(c => [c.provider, c.id])))}>
            Select {album} ({services})
          </Button>;
        })}
      </div>}
      {choices.map(({ provider, id, album, artwork_url, provider_url, alias }) => (
        <div className="release-row" key={provider + id}>
          <label>
            <input type="checkbox" disabled={busy} checked={selected[provider] === id}
              onChange={e => setSelected({ ...selected, [provider]: e.target.checked ? id : "" })} />
            <Artwork url={artwork_url} size={32} />
            <span>{PROVIDER_NAME[provider]} · {album || "Unknown album"}
              <small>{alias ? "Alias" : "Primary"} · {id}</small>
            </span>
          </label>
          {(track.source_type ?? "catalog") === "catalog" && <OpenLink href={provider_url} provider={provider} />}
        </div>
      ))}
      <label>Likes
        <select value={mode} disabled={busy}
          onChange={e => setMode(e.target.value as SplitReleaseOptions["like_mode"])}>
          <option value="evidence">Use verified Likes</option>
          <option value="both">Like both</option>
          <option value="keep_original">Original only</option>
          <option value="move_to_extracted">New release only</option>
        </select>
      </label>
      <div role="radiogroup" aria-label="Relationship between releases">
        <label><input type="radio" name={relationship} checked={link} disabled={busy}
          onChange={() => setLink(true)} /> Link · Same recording on separate releases</label>
        <label><input type="radio" name={relationship} checked={!link} disabled={busy}
          onChange={() => setLink(false)} /> Separate · Different recordings</label>
      </div>
      {link && <label><input type="checkbox" checked={autoFill} disabled={busy}
        onChange={event => setAutoFill(event.target.checked)} /> Fill unavailable matches</label>}
    </>}
    {busy && <span role="status">{preview ? "Saving split…" : "Loading split preview…"}</span>}
    {error && <span role="alert">{error}</span>}
    <div className="merge-actions">
      <Button variant="soft" color="gray" disabled={busy}
        onClick={() => {
          setError("");
          if (preview) setPreview(undefined);
          else { setEditing(false); onCancel?.(); }
        }}>
        {preview ? "Back" : "Cancel"}
      </Button>
      <Button disabled={busy || !options.bindings.length || options.bindings.length >= choices.length
        || (changes.length > 0 && !acknowledged)}
        onClick={submit}>{busy ? "Working…" : !preview ? "Preview split" : link ? "Confirm link" : "Confirm separation"}</Button>
    </div>
  </section>;
}

function SplitSummary({ label, bindings, liked, evidence }: {
  label: string; bindings: SplitBinding[]; liked: boolean; evidence: Provider[];
}) {
  return <div>
    <strong>{label} · {liked ? "Liked" : "Not liked"}</strong>
    {bindings.map(b => <div key={b.provider + b.catalog_id} style={{ display: "flex", alignItems: "center", gap: 8 }}>
      <Artwork url={b.artwork_url} size={28} />
      <span>
        {PROVIDER_NAME[b.provider]} · {b.album || "Unknown album"} · {b.catalog_id}
        {b.promoted && " · New primary"}
      </span>
    </div>)}
    <small>{evidence.length ? "Liked on " + evidence.map(p => PROVIDER_NAME[p]).join(", ") : "No verified Likes"}</small>
  </div>;
}
