import { Badge, Box, Text } from "@radix-ui/themes";
import { Disc3 } from "lucide-react";
import { useEffect, useState } from "react";
import type { TrackSource } from "./types";

export const PROVIDER_NAME: Record<string, string> = {
  spotify: "Spotify",
  apple: "Apple Music",
  ytm: "YouTube Music",
};

const PROVIDER_COLOR: Record<string, "green" | "crimson" | "orange"> = {
  spotify: "green",
  apple: "crimson",
  ytm: "orange",
};

export function formatTime(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("en-US", {
    timeZone: "America/Los_Angeles", month: "short", day: "numeric", year: "numeric",
    hour: "numeric", minute: "2-digit", timeZoneName: "short",
  });
}

export function useCatalogCooldown(until?: string | null): string | null {
  const [, refresh] = useState(0);
  const end = until ? Date.parse(until) : NaN;
  const minutes = Math.ceil((end - Date.now()) / 60_000);
  useEffect(() => {
    if (!(minutes > 0)) return;
    // Refresh when the displayed minute changes, including at expiry.
    const nextMinute = end - (minutes - 1) * 60_000;
    const timer = window.setTimeout(
      () => refresh(n => n + 1),
      Math.max(50, nextMinute - Date.now() + 50),
    );
    return () => window.clearTimeout(timer);
  });

  if (!(minutes > 0)) return null;
  const hours = Math.floor(minutes / 60);
  const remaining = hours ? `${hours}h ${minutes % 60}m` : `${minutes}m`;
  return `${formatTime(until)} (~${remaining})`;
}

export function safeHttpsUrl(url: string | null | undefined): string | null {
  if (import.meta.env.MODE === "demo" && url?.startsWith("blob:")) return url;
  if (!url?.startsWith("https://") || /[\s\\]/.test(url)) return null;
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "https:" || parsed.username || parsed.password) return null;
    if (parsed.port && parsed.port !== "443") return null;
    return url;
  } catch {
    return null;
  }
}

export function Artwork({ url, size }: { url?: string | null; size: number }) {
  const safe = safeHttpsUrl(url);
  const [failed, setFailed] = useState<string | null>(null);
  if (!safe || failed === safe) {
    return (
      <span className="artwork missing-art" style={{ width: size, height: size }}>
        <Disc3 size="54%" strokeWidth={1.3} aria-hidden="true" />
      </span>
    );
  }
  return (
    <img
      src={safe}
      alt=""
      width={size}
      height={size}
      loading="lazy"
      referrerPolicy="no-referrer"
      className="artwork"
      onError={() => setFailed(safe)}
    />
  );
}

export function TrackSourceBadge({ source }: { source: TrackSource | null | undefined }) {
  if (source === "upload") return <Badge color="violet">Uploaded</Badge>;
  if (source === "local") return <Badge color="gray">Local</Badge>;
  return <Badge color="blue">Catalog</Badge>;
}

export function ProviderBadge({ provider }: { provider: string | null | undefined }) {
  const key = provider || "";
  return (
    <Badge color={PROVIDER_COLOR[key] ?? "gray"} variant="soft">
      {PROVIDER_NAME[key] ?? provider ?? "Unknown"}
    </Badge>
  );
}

export function OpenLink({ href, provider }: { href?: string | null; provider?: string | null }) {
  if (!href || !safeHttpsUrl(href)) return null;
  const name = PROVIDER_NAME[provider || ""] ?? "provider";
  return (
    <Text size="1">
      <a href={href} target="_blank" rel="noopener noreferrer">
        Open in {name}
      </a>
    </Text>
  );
}

export function formatDuration(ms: number | null | undefined): string | null {
  if (ms == null || !Number.isFinite(ms) || ms <= 0) return null;
  const totalSeconds = Math.round(ms / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const paddedSeconds = String(seconds).padStart(2, "0");
  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, "0")}:${paddedSeconds}`;
  }
  return `${minutes}:${paddedSeconds}`;
}

export function durationDelta(source: number | null | undefined, candidate: number | null | undefined): {
  label: string;
  color: "green" | "amber";
} | null {
  if (source == null || candidate == null) return null;
  const delta = (candidate - source) / 1000;
  const sign = delta > 0 ? "+" : "";
  return {
    label: `${sign}${delta.toFixed(1)}s`,
    color: Math.abs(delta) <= 3 ? "green" : "amber",
  };
}

export function Empty({ children }: { children: string }) {
  return (
    <Box py="3">
      <Text size="2" color="gray">
        {children}
      </Text>
    </Box>
  );
}
