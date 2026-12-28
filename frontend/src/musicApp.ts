// An iPad says that it is a Mac, but has a touch screen.
const onMac = navigator.platform === "MacIntel" && !navigator.maxTouchPoints;

/**
 * Opens links to songs and albums on Apple Music in the Mac's Music app. On an iPhone they do that by themselves.
 * The link stays as it is, so a copied one, or one opened in a new tab, still leads to the website.
 */
export function openInMusicApp() {
  if (!onMac) return;
  window.addEventListener("click", event => {
    if (event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target instanceof Element ? event.target.closest("a") : null;
    if (!link || !/^https:\/\/music\.apple\.com\/[a-z]{2}\/(song|album)\//.test(link.href)) return;
    event.preventDefault();
    location.href = link.href.replace("https:", "music:");
  });
}
