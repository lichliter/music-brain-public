import type { AuditTrack, PrimaryOverrides, Provider, SplitReleaseOptions, SplitReleasePreview } from "./types";

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export async function api<T>(path: string, init?: RequestInit, onHeaders?: (headers: Headers) => void): Promise<T> {
  const headers = new Headers(init?.headers);
  if (init?.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const response = import.meta.env.MODE === "demo"
    ? (await import("./demo/api")).respond(path, init)
    : await fetch(path, { ...init, headers });
  const text = await response.text();
  let data: unknown = null;
  if (text) {
    try {
      data = JSON.parse(text) as unknown;
    } catch {
      data = { detail: text };
    }
  }
  if (!response.ok) {
    throw new ApiError(response.status, detailMessage(data) || response.statusText);
  }
  onHeaders?.(response.headers);
  return data as T;
}

function detailMessage(data: unknown): string {
  if (!data || typeof data !== "object" || !("detail" in data)) {
    return "";
  }
  const detail = (data as { detail: unknown }).detail;
  if (typeof detail === "string") {
    return detail;
  }
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        if (item && typeof item === "object" && "msg" in item) {
          return String((item as { msg: unknown }).msg);
        }
        return String(item);
      })
      .join("; ");
  }
  return "";
}

export function mergeTracks(source: AuditTrack, target: AuditTrack, primaryOverrides?: PrimaryOverrides) {
  return api<{ canonical_id: string }>(`/api/tracks/${encodeURIComponent(source.canonical_id)}/merge`, {
    method: "POST",
    body: JSON.stringify({
      target_canonical_id: target.canonical_id,
      primary_overrides: primaryOverrides,
      expected_bindings: [source, target].flatMap(track =>
        track.providers.flatMap(p => [
          ...(p.catalog_id ? [[track.canonical_id, p.provider, p.catalog_id, "primary"]] : []),
          ...(p.aliases ?? []).map(a => [track.canonical_id, p.provider, a.catalog_id, "alias"]),
        ])),
    }),
  });
}

type RecordingEdit = { group_id: string; group_revision: number };

export function linkAlias(source: AuditTrack, target: AuditTrack, autoFill = true) {
  const revisions: Record<string, number> = {};
  for (const { recording_group: group } of [source, target]) {
    if (group) revisions[group.group_id] = group.revision;
  }
  return api<RecordingEdit>(`/api/tracks/${encodeURIComponent(source.canonical_id)}/alias-links`, {
    method: "POST",
    body: JSON.stringify({
      target_canonical_id: target.canonical_id, auto_fill_unavailable: autoFill,
      override_exclusions: false, expected_group_revisions: revisions,
    }),
  });
}

export function unlinkAlias(id: string, groupId: string, revision: number) {
  const qs = new URLSearchParams({
    expected_group_id: groupId,
    expected_group_revision: String(revision),
  });
  return api<RecordingEdit>(
    `/api/tracks/${encodeURIComponent(id)}/alias-links?${qs}`,
    { method: "DELETE" },
  );
}

export function setProviderFallback(
  id: string, provider: Provider, via: string, groupId: string, revision: number,
) {
  return api<RecordingEdit>(`/api/tracks/${encodeURIComponent(id)}/fallbacks/${provider}`, {
    method: "PUT",
    body: JSON.stringify({
      via_canonical_id: via,
      expected_group_id: groupId,
      expected_group_revision: revision,
    }),
  });
}

export function clearProviderFallback(
  id: string, provider: Provider, groupId: string, revision: number,
) {
  const qs = new URLSearchParams({
    expected_group_id: groupId,
    expected_group_revision: String(revision),
  });
  return api<RecordingEdit>(
    `/api/tracks/${encodeURIComponent(id)}/fallbacks/${provider}?${qs}`,
    { method: "DELETE" },
  );
}

export function previewSplitRelease(id: string, options: SplitReleaseOptions) {
  return api<SplitReleasePreview>(`/api/tracks/${encodeURIComponent(id)}/split-release/preview`, {
    method: "POST", body: JSON.stringify(options),
  });
}

export function splitRelease(id: string, options: SplitReleaseOptions, revision: string, allowRemoteChanges: boolean) {
  return api<{ new_canonical_id: string }>(`/api/tracks/${encodeURIComponent(id)}/split-release`, {
    method: "POST",
    body: JSON.stringify({ ...options, expected_split_revision: revision, allow_remote_changes: allowRemoteChanges }),
  });
}
