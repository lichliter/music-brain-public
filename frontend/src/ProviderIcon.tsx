import { Disc3 } from "lucide-react";

/** Decorative service marks. Keep the service name in the surrounding label. */
export function ProviderIcon({ provider, size = 24 }: { provider: string; size?: number }) {
  const props = { width: size, height: size, viewBox: "0 0 32 32", "aria-hidden": true };
  if (provider === "spotify") {
    return (
      <svg {...props}>
        <circle cx="16" cy="16" r="16" fill="#1ed760" />
        <g stroke="#07160b" strokeLinecap="round" fill="none">
          <path d="M7 11.3c6.3-1.9 13.9-1.35 19.1 1.65" strokeWidth="3" />
          <path d="M8.2 16.3c5.45-1.6 11.55-1.05 16.3 1.75" strokeWidth="2.45" />
          <path d="M9.15 21.05c4.8-1.2 9.35-.96 13.45 1.48" strokeWidth="2" />
        </g>
      </svg>
    );
  }
  if (provider === "apple") {
    return (
      <svg {...props}>
        <rect width="32" height="32" rx="7.4" fill="#fa3757" />
        <path fill="white" d="M23.65 5.28c.53-.1.82.14.82.72v15.6c0 2.51-1.43 3.79-4.14 4.17-1.98.28-3.38-.76-3.38-2.45 0-1.74 1.21-2.6 3.09-2.99l2.24-.48c.63-.14.86-.47.86-1.14v-8.44c0-.41-.18-.54-.55-.47l-9.12 1.83c-.4.08-.58.28-.58.72v11.43c0 2.25-1.12 3.6-3.95 4.06-2.16.35-3.55-.74-3.55-2.47 0-1.53 1.04-2.57 3.01-2.98l2.34-.49c.6-.13.84-.46.84-1.1V8.64c0-.73.29-1.1 1-1.24z" />
      </svg>
    );
  }
  if (provider === "ytm") {
    return (
      <svg {...props}>
        <circle cx="16" cy="16" r="16" fill="#ff1632" />
        <circle cx="16" cy="16" r="10.1" fill="none" stroke="white" strokeWidth="1.35" />
        <path fill="white" d="M13 10.8 21.5 16 13 21.2z" />
      </svg>
    );
  }
  return <Disc3 size={size} aria-hidden="true" />;
}
