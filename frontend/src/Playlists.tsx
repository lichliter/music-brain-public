import { Button, Card, Checkbox, Flex, Heading, Select, SegmentedControl, Tabs, Text, TextField, VisuallyHidden } from "@radix-ui/themes";
import { ChevronDown, ListMusic, LockKeyhole, Music2, SlidersHorizontal } from "lucide-react";
import { useEffect, useId, useReducer, useState } from "react";
import { api } from "./api";
import { ProviderIcon } from "./ProviderIcon";
import type { PlaylistAuditRow, PlaylistsAudit, PlaylistSyncMode, ReconciliationSettings } from "./types";
import { PROVIDER_NAME } from "./ui";
import "./collections.css";

const DESTINATIONS = ["spotify", "apple", "ytm"] as const;

function mirrorEligible(playlist: PlaylistAuditRow, syncMode = playlist.sync_mode): boolean {
  if (syncMode !== "two_way") return false;
  return playlist.providers.length > 0 && playlist.providers.every(
    (item) => item.is_owner && !(item.provider === "apple" && item.is_collaborative),
  );
}

function showYouTubeMode(playlist: PlaylistAuditRow) {
  return playlist.from_ytm_eligible || playlist.sync_mode === "from_ytm";
}

// Saves may finish after the user navigates away and opens a new panel.
// Keep their revisions with the app, separate so a playlist toggle never
// discards unsubmitted settings.
export function usePlaylistChanges(scanRevision: number) {
  const [lists, onPlaylistSaved] = useReducer((n: number) => n + 1, 0);
  const [settings, onSettingsSaved] = useReducer((n: number) => n + 1, 0);
  return { lists: lists + scanRevision, settings, onPlaylistSaved, onSettingsSaved };
}

export function PlaylistsPanel({ changes }: { changes: ReturnType<typeof usePlaylistChanges> }) {
  return (
    <Tabs.Root defaultValue="collection" className="mb-collections">
      <Tabs.List aria-label="Playlist views" mb="4">
        <Tabs.Trigger value="collection"><ListMusic size={17} aria-hidden />Your playlists</Tabs.Trigger>
        <Tabs.Trigger value="settings"><SlidersHorizontal size={16} aria-hidden />Settings</Tabs.Trigger>
      </Tabs.List>
      {/* Keep filters and settings edits when switching tabs. */}
      <Tabs.Content value="collection" forceMount>
        <PlaylistList revision={changes.lists} onSaved={changes.onPlaylistSaved} />
      </Tabs.Content>
      <Tabs.Content value="settings" forceMount>
        <SettingsCard revision={changes.settings} onSaved={changes.onSettingsSaved} />
      </Tabs.Content>
    </Tabs.Root>
  );
}

function SettingsCard({ revision, onSaved }: { revision: number; onSaved: () => void }) {
  const [saved, setSaved] = useState<ReconciliationSettings | null>(null);
  // A response from an earlier save can arrive while the user is already
  // editing the next set of changes. Refresh only the underlying saved values.
  const [edits, setEdits] = useState<Partial<ReconciliationSettings>>({});
  const settings = saved && { ...saved, ...edits };
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let cancelled = false;
    void api<ReconciliationSettings>("/api/settings/reconciliation")
      .then((next) => {
        if (!cancelled) {
          setSaved(next);
          setError(null);
        }
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof Error ? err.message : "Could not load settings");
      });
    return () => {
      cancelled = true;
    };
  }, [revision]);

  async function save() {
    if (!settings) return;
    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      const next = await api<ReconciliationSettings>("/api/settings/reconciliation", {
        method: "PUT",
        body: JSON.stringify({
          initial_drift_policy: settings.initial_drift_policy,
          apple_likes_mapping: settings.apple_likes_mapping,
          max_deletes_per_run: Number(settings.max_deletes_per_run),
          max_delete_ratio: Number(settings.max_delete_ratio),
        }),
      });
      setSaved(next);
      setEdits(current => {
        const remaining = { ...current };
        for (const field of Object.keys(edits) as (keyof ReconciliationSettings)[]) {
          if (current[field] === edits[field]) delete remaining[field];
        }
        return remaining;
      });
      onSaved();
      setMessage("Safety limits saved.");
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Could not save settings");
    } finally {
      setSaving(false);
    }
  }

  if (!settings) {
    return error ? <Text color="red" role="alert">{error}</Text>
      : <Text color="gray" role="status">Loading the safety limits…</Text>;
  }
  return (
    <Card className="mb-playlist-settings">
      <Heading as="h2" size="4" mb="1">Safety limits</Heading>
      <Text as="p" size="2" color="gray" mb="4">
        A sync that would remove more songs than this holds them back and says so under <a href="#live">Activity</a>.
        {" "}A ratio of 0.1 means 10% of a playlist. One or two songs can always go.
      </Text>
      <div className="mb-settings-fields">
        <label>
          Max deletes / run
          <TextField.Root
            type="number"
            min={1}
            max={1000}
            value={String(settings.max_deletes_per_run)}
            onChange={(event) =>
              setEdits({ ...edits, max_deletes_per_run: Number(event.target.value) })
            }
          />
        </label>
        <label>
          Max delete ratio
          <TextField.Root
            type="number"
            min={0.01}
            max={1}
            step={0.01}
            value={String(settings.max_delete_ratio)}
            onChange={(event) =>
              setEdits({ ...edits, max_delete_ratio: Number(event.target.value) })
            }
          />
        </label>
      </div>
      <Flex mt="5" gap="3" align="center" wrap="wrap">
        <Button disabled={saving} onClick={() => void save()}>
          {saving ? "Saving…" : "Save"}
        </Button>
        {Object.keys(edits).length > 0
          ? !saving && <Text size="2" color="gray" role="status">Unsaved changes</Text>
          : message && <Text size="2" color="green" role="status">{message}</Text>}
        {error ? <Text size="2" color="red" role="alert">{error}</Text> : null}
      </Flex>
    </Card>
  );
}

function PlaylistList({ revision, onSaved }: { revision: number; onSaved: () => void }) {
  const [report, setReport] = useState<PlaylistsAudit | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showFollowed, setShowFollowed] = useState(false);
  const [missingOnly, setMissingOnly] = useState(false);
  const [savingIds, setSavingIds] = useState<Set<string>>(new Set());

  useEffect(() => {
    let cancelled = false;
    void api<PlaylistsAudit>("/api/audit/playlists")
      .then((next) => {
        if (!cancelled) setReport(next);
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof Error ? err.message : "Could not load playlists");
      });
    return () => {
      cancelled = true;
    };
  }, [revision]);

  async function changeMode(playlist: PlaylistAuditRow, nextMode: string) {
    if (nextMode !== "two_way" && nextMode !== "from_ytm" && nextMode !== "ignored") return;
    setSavingIds((ids) => new Set(ids).add(playlist.playlist_id));
    setError(null);
    try {
      await api(`/api/playlists/${playlist.playlist_id}`, {
        method: "PATCH",
        body: JSON.stringify({ sync_mode: nextMode }),
      });
      onSaved();
      setReport((current) => {
        if (!current) return current;
        const previous = current.playlists.find((row) => row.playlist_id === playlist.playlist_id);
        const previousMode = previous?.sync_mode ?? nextMode;
        const delta = (mode: PlaylistSyncMode) =>
          (nextMode === mode ? 1 : 0) - (previousMode === mode ? 1 : 0);
        return {
          ...current,
          two_way: current.two_way + delta("two_way"),
          from_ytm: (current.from_ytm ?? 0) + delta("from_ytm"),
          ignored: current.ignored + delta("ignored"),
          playlists: current.playlists.map((row) =>
            row.playlist_id === playlist.playlist_id
              ? {
                  ...row,
                  sync_mode: nextMode,
                  sync_mode_locked: true,
                  mirror_eligible: mirrorEligible(row, nextMode),
                }
              : row,
          ),
        };
      });
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Could not update the playlist");
    } finally {
      setSavingIds((ids) => {
        const next = new Set(ids);
        next.delete(playlist.playlist_id);
        return next;
      });
    }
  }

  const allPlaylists = report?.playlists ?? [];
  // Keep a chosen mirror visible even if a later audit cannot confirm either destination.
  const primary = allPlaylists.filter((playlist) =>
    playlist.sync_mode === "from_ytm" || playlist.providers.some((item) => item.is_owner),
  );
  const followedCount = allPlaylists.length - primary.length;
  const selectedPlaylists = showFollowed ? allPlaylists : primary;
  const missingPlaylists = selectedPlaylists.filter((playlist) => playlist.providers.length < DESTINATIONS.length);
  const visiblePlaylists = missingOnly ? missingPlaylists : selectedPlaylists;

  if (!report) {
    return error ? <Text color="red" role="alert">{error}</Text>
      : <Text color="gray" role="status">Loading playlists…</Text>;
  }

  return (
    <>
      <Text as="p" size="2" color="gray">
        Two-way sync includes playlists you own, even if they’re on just one service. Your choices save automatically.
      </Text>
      {allPlaylists.some(showYouTubeMode) && (
        <Text as="p" size="2" color="gray" mt="2">
          <strong>From YouTube Music</strong> uses only the YouTube playlist to update existing copies you own on Spotify and Apple Music.
        </Text>
      )}
      <Text as="p" size="2" color="gray" mt="2" aria-live="polite">
        All playlists · {report.two_way.toLocaleString()} two-way · {(report.from_ytm ?? 0).toLocaleString()} from YouTube Music · {report.ignored.toLocaleString()} ignored
      </Text>
      <div className="mb-playlist-filters">
        <strong aria-live="polite">
          {visiblePlaylists.length.toLocaleString()} {visiblePlaylists.length === 1 ? "playlist" : "playlists"}
        </strong>
        <label>
          <Checkbox checked={missingOnly} onCheckedChange={(checked) => setMissingOnly(checked === true)} />
          Missing a service ({missingPlaylists.length})
        </label>
        {followedCount > 0 && (
          <label>
            <Checkbox checked={showFollowed} onCheckedChange={(checked) => setShowFollowed(checked === true)} />
            Show followed ({followedCount})
          </label>
        )}
      </div>
      {error && <Text as="p" color="red" size="2" role="alert">{error}</Text>}
      {visiblePlaylists.length > 0 ? (
        <ul className="mb-collection-list" aria-label="Playlists">
          {visiblePlaylists.map((playlist) => (
            <PlaylistRow
              key={playlist.playlist_id}
              playlist={playlist}
              saving={savingIds.has(playlist.playlist_id)}
              onChange={(value) => void changeMode(playlist, value)}
            />
          ))}
        </ul>
      ) : (
        <div className="mb-collection-empty">
          <ListMusic size={30} aria-hidden />
          {allPlaylists.length === 0 ? (
            <span>No playlists yet. <a href="#audit">Run a read-only audit</a> to find them.</span>
          ) : missingOnly ? (
            "All playlists in this view have copies on all three services."
          ) : (
            "No owned playlists found. Enable “Show followed” to view followed playlists."
          )}
        </div>
      )}
    </>
  );
}

function PlaylistRow({ playlist, saving, onChange }: {
  playlist: PlaylistAuditRow;
  saving: boolean;
  onChange: (value: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const detailsId = useId();
  const missing = playlist.missing_providers ?? DESTINATIONS.filter(
    (provider) => !playlist.providers.some((item) => item.provider === provider),
  );
  const canMirror = mirrorEligible(playlist, "two_way");
  const excluded = playlist.sync_mode === "two_way" && !(playlist.mirror_eligible ?? canMirror);
  const fromYouTube = playlist.sync_mode === "from_ytm";
  const name = playlist.name || "Untitled playlist";
  // Keep each sleeve color stable as playlists are filtered or reordered.
  const sleeve = Array.from(playlist.playlist_id).reduce((sum, char) => sum + char.charCodeAt(0), 0) % 5;
  return (
    <li>
      <div className="mb-playlist-row">
        <button
          type="button"
          className="mb-playlist-summary"
          aria-expanded={open}
          aria-controls={detailsId}
          onClick={() => setOpen(!open)}
        >
          <span className="mb-playlist-cover" data-sleeve={sleeve} aria-hidden><Music2 size={24} /></span>
          <span>
            <span className="mb-playlist-name">
              <strong>{name}</strong>
              {playlist.sync_mode_locked && (
                <span className="mb-playlist-lock" title="Audits keep your choice. You can still change it here.">
                  <LockKeyhole size={12} aria-hidden />Locked
                </span>
              )}
            </span>
            <span className="mb-playlist-services">
              {playlist.providers.map(({ provider, track_count }) => {
                const tracks = `${track_count.toLocaleString()} ${track_count === 1 ? "track" : "tracks"}`;
                const label = `${PROVIDER_NAME[provider] ?? provider} · ${tracks}`;
                return (
                  <span key={provider} title={label}>
                    <ProviderIcon provider={provider} size={16} />
                    <span aria-hidden>{track_count.toLocaleString()}</span>
                    <VisuallyHidden>{label}</VisuallyHidden>
                  </span>
                );
              })}
            </span>
          </span>
          <ChevronDown className="mb-disclosure-arrow" size={18} aria-hidden />
        </button>
        {showYouTubeMode(playlist) ? (
          <Select.Root disabled={saving} value={playlist.sync_mode} onValueChange={onChange}>
            <Select.Trigger className="mb-playlist-source" data-mode={playlist.sync_mode}
              aria-label={`Sync mode for ${name}`} aria-busy={saving} />
            <Select.Content>
              <Select.Item value="two_way" disabled={!canMirror}>Two-way</Select.Item>
              <Select.Item value="from_ytm" disabled={!playlist.from_ytm_eligible}>From YouTube Music</Select.Item>
              <Select.Item value="ignored">Ignore</Select.Item>
            </Select.Content>
          </Select.Root>
        ) : (
          <SegmentedControl.Root
            className="mb-playlist-mode"
            data-mode={playlist.sync_mode}
            disabled={saving || !canMirror}
            aria-label={`Mirror ${name}`}
            aria-busy={saving}
            value={playlist.sync_mode}
            onValueChange={onChange}
          >
            <SegmentedControl.Item value="two_way">Two-way</SegmentedControl.Item>
            <SegmentedControl.Item value="ignored">Ignore</SegmentedControl.Item>
          </SegmentedControl.Root>
        )}
      </div>
      {excluded && (
        <Text as="p" size="2" color="amber" mb="3">
          Two-way sync needs confirmed ownership on every linked service.
        </Text>
      )}
      {fromYouTube && !playlist.from_ytm_eligible && (
        <Text as="p" size="2" color="amber" mb="3">
          Automatic sync is on hold. Check the YouTube Music link and your ownership of the Spotify and non-collaborative Apple Music copies.
        </Text>
      )}
      <div id={detailsId} hidden={!open} className="mb-collection-detail">
        <dl>
          {playlist.providers.map((item) => (
            <div key={item.provider}>
              <dt><ProviderIcon provider={item.provider} size={16} />{PROVIDER_NAME[item.provider] ?? item.provider}</dt>
              <dd>
                {fromYouTube && item.provider === "ytm" && "Source · "}
                {!item.is_owner ? "Followed" : !item.is_collaborative ? "Owner"
                  : item.provider === "apple" ? "Can edit" : "Owner, collaborative"}
              </dd>
            </div>
          ))}
          <div>
            <dt>Missing on</dt>
            <dd>{missing.map((provider) => PROVIDER_NAME[provider] ?? provider).join(", ") || "None"}</dd>
          </div>
          <div>
            <dt>Drift</dt>
            <dd>{playlist.drift_count.toLocaleString()} track {playlist.drift_count === 1 ? "difference" : "differences"}</dd>
          </div>
        </dl>
        {fromYouTube && (
          <Text as="p" size="2" color="gray" mt="2">
            YouTube Music stays unchanged. Songs added only to a copy stay there. Automatic sync can restore songs you remove from a copy.
          </Text>
        )}
        {!canMirror && !excluded && !fromYouTube && (
          <Text as="p" size="2" color="gray" mt="2">Two-way sync requires ownership on every linked service.</Text>
        )}
        {playlist.warnings?.map((warning) => <Text as="p" key={warning} size="2" color="amber" mt="2">{warning}</Text>)}
      </div>
    </li>
  );
}
