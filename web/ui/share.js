/* Hermes artifacts: Share popover.
 * Runs on the frame page the app serves at /a/<id>/ (njs/hermes.js frame()), for
 * every viewer. The artifact itself is in the #hermes-content iframe, loaded from
 * the content origin with a signed token; this script never runs there.
 * Owner mode when /__hermes/me says signed in (tailnet + the owner's
 * Tailscale login): Share tab with the public/private switch (WebDAV PUT/DELETE on
 * /__hermes/flags/<id>) + link; Export tab. Visitor mode for everyone else: link
 * (+ system share sheet on phones) and Export only; the switch isn't rendered and
 * the server refuses writes anyway.
 * Viewer pages keep their Share button in their own bar (ui/bridge.js, inside the
 * iframe); it asks this page by postMessage to open the popover under it, and this
 * page answers with owner/public state for the button's icon. Raw HTML/site
 * artifacts have no bar: owners get a floating button bottom-right instead.
 * Exports come from the frame's embedded JSON, pointing at the content origin.
 * Shadow DOM so nothing on the page can touch it (or be touched).
 */
(() => {
  const fr = document.getElementById("hermes-frame");
  if (!fr || window.__hermesShare) return;
  window.__hermesShare = 1;
  let F = {};
  try { F = JSON.parse(fr.textContent || "{}"); } catch (e) { return; }
  const id = String(F.id || "");
  if (!/^[A-Za-z0-9]{10}$/.test(id)) return;
  let corigin;
  try { corigin = new URL(F.content).origin; } catch (e) { return; }
  let content = String(F.content);
  const flag = `/__hermes/flags/${id}`;
  const link = `${location.origin}/a/${id}/`;
  const frameEl = document.getElementById("hermes-content");
  const get = (u, o) => fetch(u, { cache: "no-store", credentials: "same-origin", ...o });
  // Export link on the content origin: forced download, with the nice file name.
  const enc = s => encodeURIComponent(s).replace(/[!'()*~]/g, c => "%" + c.charCodeAt(0).toString(16).toUpperCase());
  // content carries the frame's ?v= stats tag; files hang off the bare path.
  const dl = x => `${content.split("?")[0]}${encodeURIComponent(x.file)}?dl=1&name=${enc(x.name || x.file)}`;

  // Deep links (/a/<id>/#heading): the hash belongs to the artifact page.
  if (location.hash && frameEl) frameEl.src = content + location.hash;
  // Token expiry, from /t/<exp>/...
  const expOf = u => Number((u.match(/\/t\/(\d{10})\//) || [])[1] || 0);
  // A fresh token (and scope) from our own frame page: after the owner makes the
  // artifact private (public tokens die at once) or once this one has expired.
  async function fresh(reloadFrame) {
    try {
      const t = await (await get(`/a/${id}/`)).text();
      const d = JSON.parse(new DOMParser().parseFromString(t, "text/html").getElementById("hermes-frame").textContent);
      if (typeof d.content !== "string" || new URL(d.content).origin !== corigin) return false;
      content = d.content;
      if (reloadFrame && frameEl) frameEl.src = content + location.hash;
      return true;
    } catch (e) { return false; }
  }

  // Messages from the artifact page (only from our iframe, only from the content origin).
  let onMsg = null; const early = [];
  addEventListener("message", e => {
    if (!frameEl || e.source !== frameEl.contentWindow || e.origin !== corigin) return;
    const d = e.data && typeof e.data === "object" ? e.data : {};
    if (onMsg) onMsg(d); else early.push(d);
  });

  const ICON = {
    lock: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>',
    globe: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></svg>',
    dl: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11m0 0-4-4m4 4 4-4M5 20h14"/></svg>',
    share: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12M8 7l4-4 4 4"/><path d="M5 12v7a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-7"/></svg>',
    copy: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a1 1 0 0 1 1-1h10"/></svg>',
  };

  const CSS = `
  :host{all:initial;position:relative;display:inline-flex;font:14px/1.45 -apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",Inter,Roboto,sans-serif;
    --bg:#14171f;--fg:#eef0f4;--mut:#8b93a3;--line:#ffffff1a;--card2:#ffffff0d;--acc:#c9b8ff;--acc-ink:#1a1033;--warn:#f6c177;--ok:#7fd1a8}
  @media (prefers-color-scheme: light){:host{--bg:#ffffff;--fg:#14161b;--mut:#5b6170;--line:#00000017;--card2:#00000008;--acc:#5b3fd1;--acc-ink:#fff;--warn:#9a5b00;--ok:#1a7f37}}
  /* Raw HTML pages have their own header: sit bottom-right, open upward. */
  :host(.float){position:fixed;bottom:28px;right:16px;z-index:999999}
  :host(.float) .pop{top:auto;bottom:calc(100% + 8px)}
  /* Viewer pages: the trigger lives in the artifact's own bar (bridge.js); this
     host is an anchor at the viewport's top-right and the popover is placed under
     that button from the coordinates it sends. */
  :host(.framed){position:fixed;top:0;right:0;width:0;height:0;z-index:999999}
  :host(.framed) .trig{display:none}
  *{box-sizing:border-box}
  button{font:inherit;color:inherit}
  .trig{display:inline-flex;align-items:center;gap:6px;height:32px;padding:0 13px;border-radius:99px;font-size:13px;font-weight:600;cursor:pointer;
    background:var(--acc);color:var(--acc-ink);border:1px solid transparent;white-space:nowrap}
  :host(.float) .trig{box-shadow:0 4px 18px #0006}
  .trig svg{width:15px;height:15px;display:block}
  .trig .ti{display:inline-flex}
  .pop{position:absolute;top:calc(100% + 8px);right:0;width:340px;max-width:calc(100vw - 24px);background:var(--bg);color:var(--fg);
    border:1px solid var(--line);border-radius:14px;box-shadow:0 18px 50px #0007;padding:6px;display:none}
  .pop.on{display:block;animation:in .14s ease-out}
  @keyframes in{from{opacity:0;transform:translateY(-4px)}to{opacity:1;transform:none}}
  .tabs{display:flex;gap:4px;padding:4px;background:var(--card2);border-radius:10px;margin-bottom:6px}
  .tabs button{flex:1;height:30px;border:0;border-radius:8px;background:none;cursor:pointer;font-size:13px;font-weight:600;color:var(--mut)}
  .tabs button.on{background:var(--bg);color:var(--fg);box-shadow:0 1px 3px #0003}
  .pane{display:none;padding:8px 8px 6px}.pane.on{display:block}
  .row{display:flex;align-items:center;gap:12px}
  .vis{padding:10px;border:1px solid var(--line);border-radius:11px}
  .vis .ic{width:34px;height:34px;flex:none;border-radius:9px;display:grid;place-items:center;background:var(--card2);color:var(--mut)}
  .vis.pub .ic{color:var(--warn);background:color-mix(in srgb,var(--warn) 14%,transparent)}
  .vis .ic svg{width:18px;height:18px}
  .vis b{display:block;font-size:13.5px}.vis small{color:var(--mut);font-size:12px}
  .sp{flex:1}
  .sw{position:relative;width:40px;height:24px;flex:none;border-radius:99px;border:0;background:var(--line);cursor:pointer;transition:background .15s}
  .sw::after{content:"";position:absolute;top:3px;left:3px;width:18px;height:18px;border-radius:50%;background:#fff;transition:transform .15s;box-shadow:0 1px 3px #0005}
  .sw[aria-checked=true]{background:var(--warn)}.sw[aria-checked=true]::after{transform:translateX(16px)}
  .sw:disabled{opacity:.5;cursor:wait}
  .hint{color:var(--mut);font-size:12px;margin:8px 2px 12px}
  .exp{display:none;align-items:center;gap:8px;margin:8px 2px 0;font-size:12.5px;color:var(--mut)}
  .exp.on{display:flex}
  .exp select{font:inherit;color:var(--fg);background:var(--card2);border:1px solid var(--line);border-radius:8px;padding:4px 8px;margin-left:auto}
  .views{color:var(--mut);font-size:12px;margin:10px 2px 0}
  .hint.err{color:#ff8a8a}
  .link{display:flex;gap:6px}
  .link input{flex:1;min-width:0;height:34px;padding:0 10px;border-radius:9px;border:1px solid var(--line);background:var(--card2);color:var(--fg);font:12.5px ui-monospace,SFMono-Regular,Menlo,monospace}
  .btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;height:34px;padding:0 12px;border-radius:9px;border:1px solid var(--line);
    background:var(--card2);cursor:pointer;font-size:13px;font-weight:600;text-decoration:none;color:var(--fg);white-space:nowrap}
  .btn:hover{border-color:color-mix(in srgb,var(--acc) 55%,transparent)}
  .btn svg{width:15px;height:15px}
  .ex{display:flex;flex-direction:column;gap:6px}
  .ex a{justify-content:flex-start;height:40px}
  .ex a span{flex:1}.ex a small{color:var(--mut);font-weight:500}
  .none{color:var(--mut);font-size:13px;padding:6px 2px}
  .ns{width:100%;margin-top:8px}
  `;

  async function init() {
    // Two modes. Owner (signed in: tailnet + the owner's login): full
    // popover with the visibility switch. Visitor (anyone else): copy/share link
    // + exports.
    let owner = false;
    try { owner = (await get("/__hermes/me")).ok; } catch (e) {}
    const raw = !!F.raw;
    if (raw && !owner) return;          // raw HTML: no floating button for visitors

    let exps = Array.isArray(F.exports) ? F.exports : [];
    exps = exps.filter(x => x && typeof x.file === "string" && x.file);
    // Public state and expiry come from /__hermes/flags.json, which already
    // treats an expired flag as private (HEAD on the flag file can't).
    let pub = false, until = null, stats = null;
    const readFlag = async () => {
      const j = await (await get("/__hermes/flags.json")).json();
      pub = Object.prototype.hasOwnProperty.call(j, id); until = pub ? j[id] : null;
    };
    if (owner) {
      try { await readFlag(); } catch (e) {}
      try { stats = ((await (await get("/artifacts/index.json")).json()) || []).find(m => m && m.id === id)?.stats || null; } catch (e) {}
    }

    const host = document.createElement("hermes-share");
    const root = host.attachShadow({ mode: "closed" });
    host.className = raw ? "float" : "framed";
    document.body.appendChild(host);

    const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    const native = !owner && !!navigator.share && matchMedia("(hover: none)").matches;   // phones: system share sheet
    root.innerHTML = `<style>${CSS}</style>
      <button class="trig" aria-haspopup="dialog" aria-expanded="false"><span class="ti">${owner ? "" : ICON.share}</span><span>Share</span></button>
      <div class="pop" role="dialog" aria-label="Share">
        <div class="tabs" role="tablist"><button class="on" data-t="share">Share</button><button data-t="export">Export</button></div>
        <div class="pane on" data-p="share">
          ${owner ? `<div class="vis row"><div class="ic"></div><div><b class="vt"></b><small class="vs"></small></div><div class="sp"></div>
            <button class="sw" role="switch" aria-label="Public link"></button></div>
          <label class="exp"><span>Link expires</span><select aria-label="Link expires">
            <option value="0">Never</option><option value="86400">In 1 day</option><option value="604800">In 7 days</option><option value="2592000">In 30 days</option>
          </select></label>
          <p class="hint"></p>` : ""}
          <div class="link"><input readonly value="${esc(link)}" aria-label="Link"><button class="btn cp">${ICON.copy}<span>Copy</span></button></div>
          ${native ? `<button class="btn ns">${ICON.share}<span>Share via…</span></button>` : ""}
          ${owner ? `<p class="views"></p>` : ""}
        </div>
        <div class="pane" data-p="export"><div class="ex">${exps.length ? exps.map(x =>
          `<a class="btn" data-file="${esc(x.file)}" data-name="${esc(x.name || x.file)}" href="${esc(dl(x))}">${ICON.dl}<span>${esc(x.label)}</span><small>${esc((x.file.split(".").pop() || "").toUpperCase())}</small></a>`).join("")
          : `<div class="none">Nothing to export for this artifact. Its files are on the page.</div>`}</div></div>
      </div>`;

    const $ = s => root.querySelector(s);
    // Export links carry the token: rebuild them from the current one, and get a
    // new token first if this one has expired (a page left open over an hour).
    const relink = () => root.querySelectorAll(".ex a[data-file]").forEach(a => { a.href = dl({ file: a.dataset.file, name: a.dataset.name }); });
    root.querySelectorAll(".ex a[data-file]").forEach(a => a.addEventListener("click", async e => {
      if (expOf(content) - 30 > Date.now() / 1000) return;
      e.preventDefault();
      if (await fresh(false)) { relink(); location.href = a.href; } else location.reload();
    }));
    const trig = $(".trig"), pop = $(".pop");
    const open = on => { pop.classList.toggle("on", on); trig.setAttribute("aria-expanded", String(on)); };
    // Tell the artifact's bar button which icon to show (lock/globe for the owner).
    const state = () => { try { frameEl?.contentWindow?.postMessage({ hermes: "state", owner, pub }, corigin); } catch (e) {} };
    onMsg = d => {
      if (d.hermes === "ready") state();
      else if (d.hermes === "close") open(false);
      else if (d.hermes === "share" && !raw) {
        const b = Math.max(0, Math.min(innerHeight - 40, Number(d.bottom) || 48));
        const r = Math.max(8, Math.min(innerWidth - 40, Number(d.right) || 12));
        pop.style.top = `${b + 8}px`; pop.style.right = `${r}px`;
        open(!pop.classList.contains("on"));
      }
    };
    early.splice(0).forEach(onMsg); state();
    trig.addEventListener("click", e => { e.stopPropagation(); open(!pop.classList.contains("on")); });
    document.addEventListener("click", e => { if (!e.composedPath().includes(host)) open(false); });
    document.addEventListener("keydown", e => { if (e.key === "Escape") open(false); });
    root.querySelectorAll(".tabs button").forEach(b => b.addEventListener("click", () => {
      root.querySelectorAll(".tabs button").forEach(x => x.classList.toggle("on", x === b));
      root.querySelectorAll(".pane").forEach(p => p.classList.toggle("on", p.dataset.p === b.dataset.t));
    }));
    $(".cp").addEventListener("click", async () => {
      const t = $(".cp span");
      try { await navigator.clipboard.writeText(link); t.textContent = "Copied"; }
      catch (e) { $(".link input").select(); t.textContent = "Select"; }
      setTimeout(() => t.textContent = "Copy", 1300);
    });
    if (native) $(".ns").addEventListener("click", () => navigator.share({ title: document.title, url: link }).catch(() => {}));
    if (!owner) return;

    const sw = $(".sw"), hint = $(".hint"), sel = $(".exp select");
    const when = t => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
    const ago = t => { const s = Date.now() / 1000 - t; if (s < 60) return "just now";
      for (const [n, l] of [[86400, "d"], [3600, "h"], [60, "m"]]) if (s >= n) return `${Math.floor(s / n)}${l} ago`; };
    // Views by others (owner loads aren't counted), from `artifact stats-collect`.
    if (stats) {
      const v = (stats.views?.p || 0) + (stats.views?.t || 0);
      $(".views").textContent = v ? `${v} view${v === 1 ? "" : "s"} · ${stats.visitors || 0} ${stats.visitors === 1 ? "person" : "people"}`
        + (stats.last ? ` · last viewed ${ago(stats.last)}` : "") + " (not counting you)" : "No views yet, not counting yours.";
    } else $(".views").textContent = "No views yet, not counting yours.";
    // Expiry body for the flag file: "1" = never, else a unix time.
    const body = () => { if (sel.value === "keep" && until) return String(until);
      const s = Number(sel.value); return s ? String(Math.floor(Date.now() / 1000) + s) : "1"; };
    async function write(want, msgOk) {
      sw.disabled = sel.disabled = true;
      try {
        const r = await get(flag, { method: want ? "PUT" : "DELETE", headers: { "X-Hermes": "1" }, body: want ? body() : undefined });
        if (!(r.ok || (!want && r.status === 404))) throw new Error(`HTTP ${r.status}`);
        await readFlag();                                      // trust the server, not the click
        paint(pub === want ? (msgOk || "") : "The change didn't stick. Try again.", pub !== want);
        // Going private revokes the public token this page loaded with.
        if (!pub && await fresh(true)) relink();
      } catch (e) { paint(`Couldn't change visibility (${e.message}).`, true); }
      sw.disabled = sel.disabled = false;
    }
    function paint(msg, err) {
      $(".ti").innerHTML = pub ? ICON.globe : ICON.lock;
      $(".vis").classList.toggle("pub", pub);
      $(".ic").innerHTML = pub ? ICON.globe : ICON.lock;
      $(".vt").textContent = pub ? "Public" : "Private";
      $(".vs").textContent = pub ? "Anyone with the link" : "Only you, on your tailnet";
      sw.setAttribute("aria-checked", String(pub));
      $(".exp").classList.toggle("on", pub);
      sel.querySelector('[value="keep"]')?.remove();
      if (pub && until) { sel.insertAdjacentHTML("afterbegin", `<option value="keep">Until ${esc(when(until))}</option>`); sel.value = "keep"; }
      else if (pub) sel.value = "0";
      if (until) $(".vs").textContent = `Anyone with the link, until ${when(until)}`;
      state();
      hint.classList.toggle("err", !!err);
      hint.textContent = msg || (pub
        ? (until ? `The link goes private on its own ${when(until)}. ` : "") +
          "Turning it off makes the link 404 off your tailnet. Copies people already saved stay theirs."
        : "Turn on to let anyone with the link view it. Same link either way.");
    }
    paint();
    sw.addEventListener("click", () => write(!pub));
    // Changing the expiry on a public link rewrites the flag (stays public).
    sel.addEventListener("change", () => { if (pub && sel.value !== "keep") write(true, Number(sel.value) ? "" : "No expiry: public until you turn it off."); });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();
})();
