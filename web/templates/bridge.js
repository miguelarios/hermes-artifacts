/* Hermes artifacts: the content-side half of the Share popover.
 * Loaded by our own viewer pages on the content origin , which
 * run inside the app's frame page (/a/<id>/, ui/share.js). The bar's
 * Share button doesn't do anything itself: it asks the frame, by postMessage, to
 * open the popover under it. The frame answers with owner/public state, which
 * only changes the button's icon (lock/globe for the owner).
 * Never copies or shares this page's own URL: it carries the signed token. The
 * bar's old "Copy link" button is removed for that reason, and opened outside the
 * frame (a token link pasted directly) the page has no Share button at all.
 */
(() => {
  const APP = "@APP_ORIGIN@";
  // The frame only lets this iframe navigate within the content origin
  // (frame-src), so links elsewhere, and the phone PDF card (iOS has no real
  // PDF viewer inside an iframe), open in a new tab instead of a blocked page.
  document.addEventListener("click", e => {
    // getAttribute, not .href/.target: those are objects on SVG <a> (diagrams).
    const a = e.target && e.target.closest ? e.target.closest("a") : null;
    if (!a || a.getAttribute("target")) return;
    const h = a.getAttribute("href") || a.getAttribute("xlink:href");
    if (!h) return;
    let u; try { u = new URL(h, location.href); } catch (_) { return; }
    if (!/^https?:$/.test(u.protocol)) return;
    if (u.origin !== location.origin || a.classList.contains("pdfcard")) { a.setAttribute("target", "_blank"); a.setAttribute("rel", "noopener"); }
  }, true);
  const bar = document.querySelector("header.bar");
  if (!bar) return;
  bar.querySelectorAll("[data-share]").forEach(e => e.remove());
  if (window.parent === window) return;

  const ICON = {
    lock: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>',
    globe: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></svg>',
    share: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12M8 7l4-4 4 4"/><path d="M5 12v7a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-7"/></svg>',
  };
  let exps = [];
  try { exps = JSON.parse(document.getElementById("hermes-exports")?.textContent || "[]"); } catch (e) {}
  // The popover's Export tab replaces Download when it has something to offer.
  if (Array.isArray(exps) && exps.length) bar.querySelectorAll("a.btn[download]").forEach(e => e.style.display = "none");

  const b = document.createElement("button");
  b.type = "button"; b.className = "btn pri"; b.setAttribute("aria-haspopup", "dialog");
  b.innerHTML = `${ICON.share}<span class="t">Share</span>`;
  bar.appendChild(b);
  const send = d => parent.postMessage(d, APP);
  b.addEventListener("click", e => {
    e.stopPropagation();
    const r = b.getBoundingClientRect();
    send({ hermes: "share", bottom: Math.round(r.bottom), right: Math.round(innerWidth - r.right) });
  });
  document.addEventListener("click", () => send({ hermes: "close" }));
  document.addEventListener("keydown", e => { if (e.key === "Escape") send({ hermes: "close" }); });
  addEventListener("scroll", () => send({ hermes: "close" }), { passive: true });
  addEventListener("message", e => {
    if (e.source !== parent || e.origin !== APP) return;
    const d = e.data && typeof e.data === "object" ? e.data : {};
    if (d.hermes !== "state") return;
    const svg = b.querySelector("svg");
    if (svg) svg.outerHTML = d.owner ? (d.pub ? ICON.globe : ICON.lock) : ICON.share;
  });
  send({ hermes: "ready" });
})();
