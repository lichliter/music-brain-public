import { Search, X } from "lucide-react";
import { useEffect, useRef } from "react";

/** The one search of a page. The slash key jumps to it. */
export function SearchBar({ label, placeholder = label, value, onChange, onSubmit }: {
  label: string; placeholder?: string; value: string; onChange: (value: string) => void; onSubmit: () => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    function focusSearch(event: KeyboardEvent) {
      if (event.key !== "/" || event.defaultPrevented || event.ctrlKey || event.altKey || event.metaKey ||
          !(event.target instanceof Element) ||
          event.target.closest("input, textarea, select, [contenteditable], [role=combobox], [role=dialog], [role=listbox]")) return;
      event.preventDefault();
      input.current?.focus();
    }
    document.addEventListener("keydown", focusSearch);
    return () => document.removeEventListener("keydown", focusSearch);
  }, []);
  return (
    <form role="search" className="library-search" onSubmit={event => { event.preventDefault(); onSubmit(); }}>
      <Search size={19} aria-hidden="true" />
      <input ref={input} aria-label={label} enterKeyHint="search" placeholder={placeholder}
        value={value} onChange={event => onChange(event.target.value)}
        onKeyDown={event => { if (event.key === "Escape") onChange(""); }} />
      {value ? (
        <button type="button" aria-label="Clear search" onClick={() => { onChange(""); input.current?.focus(); }}>
          <X size={17} />
        </button>
      ) : <kbd aria-hidden="true">/</kbd>}
    </form>
  );
}
