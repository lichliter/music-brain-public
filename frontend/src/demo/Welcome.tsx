import { Coffee, RotateCcw } from "lucide-react";
import { useEffect, useState } from "react";
import "./welcome.css";

// The repo page has the prompt for an agent near the top.
const REPO = "https://github.com/lichliter/music-brain-public#fork-it-with-your-agent";
const COFFEE = "https://buymeacoffee.com/lichliter";

export default function Welcome({ home, reload }: { home: boolean; reload: () => void }) {
  const [notice, setNotice] = useState(false);
  useEffect(() => {
    window.addEventListener("demo-likes", reload);
    let timer: number;
    function explain(event: MouseEvent) {
      const link = event.target instanceof Element && event.target.closest("a");
      if (!link || !link.href || "real" in link.dataset || link.getAttribute("href")?.startsWith("#")) return;
      event.preventDefault();
      setNotice(true);
      clearTimeout(timer);
      timer = window.setTimeout(() => setNotice(false), 3200);
    }
    const hide = () => setNotice(false);
    window.addEventListener("hashchange", hide);
    document.addEventListener("click", explain, true);
    document.addEventListener("auxclick", explain, true);
    return () => {
      window.removeEventListener("demo-likes", reload);
      window.removeEventListener("hashchange", hide);
      document.removeEventListener("click", explain, true);
      document.removeEventListener("auxclick", explain, true);
      clearTimeout(timer);
    };
  }, [reload]);
  return <>
    <div className="demo-strip" role="region" aria-label="About this demo">
      <p><strong>Demo</strong><span> with invented music</span> · <span>Interested in building your own?</span><em>Want your own?</em>{" "}
        <a href={REPO} target="_blank" rel="noreferrer" data-real>Fork it with your agent</a></p>
      <button type="button" aria-label="Reset the demo" onClick={() => { history.replaceState({}, "", location.pathname); location.reload(); }}>
        <RotateCcw size={14} aria-hidden /><span>Reset</span>
      </button>
    </div>
    <a className={home ? "demo-coffee home" : "demo-coffee"} href={COFFEE} target="_blank" rel="noreferrer" aria-label="Buy me a coffee" data-real>
      <Coffee size={18} aria-hidden /><span>Buy me a coffee</span>
    </a>
    {notice && <div className="demo-note" role="status">External links are off in this demo.</div>}
  </>;
}
