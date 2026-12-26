// Hermes artifacts: signed content links.
//
// Two halves of one scheme, shared by both nginx containers in this stack:
//   frame()  the app origin. Renders /a/<id>/ as a thin
//            frame page (title, link-preview tags, Share popover) around an
//            iframe that loads the artifact from the content origin with a
//            freshly signed token. Only reached after default.conf's gate has
//            passed (internal, or the artifact is public).
//   verify() the content origin. "1" only for a valid, unexpired token whose
//            scope still holds: a public-scope token also needs the artifact's
//            public flag to exist right now, so making it private revokes every
//            public link at once. Private-scope tokens just expire (TTL.i).
//
// Public flag: data/flags/<id> holds "1" (public, no expiry) or a 10-digit unix
// time after which the link is private again. Anything else (empty, garbage)
// counts as private: fail closed. Every check
// below goes through until(), so an expired flag is private everywhere at once;
// `artifact stats-collect` deletes expired flags later, only to tidy up.
//
// View stats: frame() tags the iframe URL with ?v=o|t|p (owner, other tailnet
// viewer, public visitor) and the content server logs it with vid(), a keyed
// hash of the visitor's IP + user agent. `artifact stats-collect` counts page
// loads from that log; link-preview bots never load the iframe.
//
// Token path: /t/<exp>/<scope>/<sig>/<id>/<file...>
//   exp   unix seconds, 10 digits, rounded down to a STEP (see below)
//   scope p (public: flag existed when signed) | i (internal: tailnet viewer)
//   sig   HMAC-SHA256(key, "v1.<exp>.<scope>.<id>"), base64url, 43 chars
// The token sits in the PATH (not a query string) so relative sub-resources
// (images, CSS, a site's other pages) inherit it. bin/artifact mints the same
// token in Python for headless-Chrome PDF exports; keep the two in sync.
import fs from 'fs';
import crypto from 'crypto';

const CONTENT = '@CONTENT_ORIGIN@';
const APP = '@APP_ORIGIN@';
const KEY_FILE = '/etc/hermes/token.key';
const TTL = { p: 86400, i: 3600 };
// Expiries land on multiples of STEP, so for that long every view gets the same link and
// the browser can ask "changed?" (304) instead of downloading the artifact again. Rounded
// down, never up: a link lives between TTL - STEP and TTL, so STEP must stay below TTL.
const STEP = { p: 21600, i: 900 };
const RAW_KINDS = { html: 1, site: 1 };

function key() {
    const k = fs.readFileSync(KEY_FILE).toString().trim();
    if (k.length < 32) { throw new Error('token key missing or too short'); }
    return k;
}

function sign(exp, scope, id) {
    return crypto.createHmac('sha256', key()).update(`v1.${exp}.${scope}.${id}`).digest('base64url');
}

// Length-independent of where the first mismatch is.
function same(a, b) {
    if (a.length !== b.length) { return false; }
    let d = 0;
    for (let i = 0; i < a.length; i++) { d |= a.charCodeAt(i) ^ b.charCodeAt(i); }
    return d === 0;
}

function now() { return Math.floor(Date.now() / 1000); }

// 0 = not public, Infinity = public with no expiry, else the expiry (unix s).
function until(id) {
    let s;
    try { s = fs.readFileSync(`/srv/flags/${id}`).toString(); } catch (e) { return 0; }
    // Fail closed: only "1" (no expiry) or a 10-digit time is public. No trimming:
    // library.py applies the same rule to the raw bytes.
    // The length check matters: in njs, $ also matches before a final newline.
    if (s.endsWith('\n')) { s = s.slice(0, -1); }
    if (s === '1') { return Infinity; }
    if (s.length !== 10 || !/^[0-9]{10}/.test(s)) { return 0; }
    const t = Number(s);
    return t > now() ? t : 0;
}

// $pub for default.conf's /a/ gate: "1" when the URL's artifact is public now.
function pub(r) {
    const m = r.uri.match(/^\/a\/([A-Za-z0-9]{10})(\/|$)/);
    return m && until(m[1]) ? '1' : '0';
}

// /__hermes/flags.json (tailnet only): {"<id>": null | <expiry>} for every
// public, unexpired artifact. The index and the Share popover read it.
function flags(r) {
    const out = {};
    let names = [];
    try { names = fs.readdirSync('/srv/flags'); } catch (e) {}
    names.filter(n => /^[A-Za-z0-9]{10}$/.test(n)).forEach(n => {
        const u = until(n);
        if (u) { out[n] = u === Infinity ? null : u; }
    });
    r.headersOut['Content-Type'] = 'application/json';
    r.headersOut['Cache-Control'] = 'no-store';
    r.return(200, JSON.stringify(out));
}

// Visitor id for view stats: keyed hash, never the raw IP. First XFF hop is the
// client as the proxy saw it; empty for direct local hits (PDF printing).
function vid(r) {
    const ip = String(r.headersIn['X-Forwarded-For'] || '').split(',')[0].trim();
    if (!ip) { return '-'; }
    try {
        return crypto.createHmac('sha256', key()).update(`vid.${ip}.${r.headersIn['User-Agent'] || ''}`).digest('hex').slice(0, 12);
    } catch (e) { return '-'; }
}

function verify(r) {
    const m = r.uri.match(/^\/t\/(\d{10})\/([pi])\/([A-Za-z0-9_-]{43})\/([A-Za-z0-9]{10})\//);
    if (!m) { return '0'; }
    const exp = Number(m[1]), scope = m[2], id = m[4], t = now();
    if (exp < t || exp > t + TTL[scope]) { return '0'; }
    let want;
    try { want = sign(m[1], scope, id); } catch (e) { r.error(`hermes verify: ${e.message}`); return '0'; }
    if (!same(m[3], want)) { return '0'; }
    if (scope === 'p' && !until(id)) { return '0'; }
    return '1';
}

const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
// JSON safe inside <script type="application/json">.
const blob = o => JSON.stringify(o).replace(/</g, '\\u003c').replace(/>/g, '\\u003e').replace(/&/g, '\\u0026');

const FRAME_CSP = "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src 'self'; " +
    `frame-src ${CONTENT}; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`;

function frame(r) {
    const m = r.uri.match(/^\/__frame\/([A-Za-z0-9]{10})$/);
    if (!m) { return r.return(404); }
    const id = m[1];
    let f;
    try { f = JSON.parse(fs.readFileSync(`/srv/store/${id}/.frame.json`)); } catch (e) { return r.return(404); }
    const pu = until(id);
    const scope = pu ? 'p' : 'i';
    // The /a/ gate and this check read the flag separately: if it vanished in
    // between, a non-tailnet viewer must not walk away with a private token.
    if (scope === 'i' && r.variables.internal !== '1') { return r.return(404); }
    // A public token never outlives the link's own expiry.
    const step = STEP[scope], latest = now() + TTL[scope];
    const exp = String(Math.min(latest - latest % step, scope === 'p' ? pu : Infinity));
    const who = r.variables.signed_in === '1' ? 'o' : r.variables.internal === '1' ? 't' : 'p';
    let sig;
    try { sig = sign(exp, scope, id); } catch (e) { r.error(`hermes frame: ${e.message}`); return r.return(500); }
    const src = `${CONTENT}/t/${exp}/${scope}/${sig}/${id}/?v=${who}`;
    const link = `${APP}/a/${id}/`;
    const v = String(f.updated || '').replace(/\D/g, '');
    const title = String(f.title || 'Artifact');
    const desc = f.note || `Shared from Hermes · ${f.kind}`;
    const exports = (Array.isArray(f.exports) ? f.exports : []).filter(x => x && typeof x.file === 'string' && x.file)
        .map(x => ({ label: String(x.label || ''), file: x.file, name: String(x.name || x.file) }));
    const data = { id, kind: String(f.kind || ''), raw: !!RAW_KINDS[f.kind], content: src, exports };
    const t = esc(title), og = esc(`${link}og.jpg?v=${v}`);
    const page = '<!doctype html><html lang="en"><head><meta charset="utf-8">' +
        '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">' +
        '<meta name="robots" content="noindex,nofollow"><meta name="theme-color" content="#0b0d12">' +
        `<title>${t} · Hermes</title>` +
        '<meta property="og:type" content="website"><meta property="og:site_name" content="Hermes">' +
        `<meta property="og:title" content="${t}"><meta property="og:description" content="${esc(desc)}">` +
        `<meta property="og:url" content="${esc(link)}"><meta property="og:image" content="${og}">` +
        '<meta property="og:image:type" content="image/jpeg">' +
        '<meta property="og:image:width" content="1200"><meta property="og:image:height" content="630">' +
        `<meta property="og:image:alt" content="Hermes · ${t}">` +
        `<meta name="twitter:card" content="summary_large_image"><meta name="twitter:title" content="${t}">` +
        `<meta name="twitter:image" content="${og}">` +
        `<link rel="apple-touch-icon" href="/a/${id}/apple-touch-icon.png">` +
        `<link rel="icon" type="image/png" href="/a/${id}/apple-touch-icon.png">` +
        '<style>html,body{margin:0;height:100%;overflow:hidden;background:#0b0d12}' +
        '@media (prefers-color-scheme: light){html,body{background:#fff}}' +
        'iframe{display:block;border:0;width:100%;height:100%}</style>' +
        `<script type="application/json" id="hermes-frame">${blob(data)}</script>` +
        '<script src="/__hermes/share.js" defer></script></head><body>' +
        `<iframe id="hermes-content" src="${esc(src)}" title="${t}" referrerpolicy="no-referrer" ` +
        'allow="fullscreen; clipboard-write"' +
        // Raw HTML is also sandboxed by content.conf's CSP header; viewer pages are
        // not, because a sandboxed frame can't show Chrome's inline PDF viewer.
        (data.raw ? ' sandbox="allow-scripts allow-same-origin allow-popups allow-popups-to-escape-sandbox allow-forms allow-modals allow-downloads"' : '') +
        '></iframe></body></html>';
    r.headersOut['Content-Type'] = 'text/html; charset=utf-8';
    r.headersOut['Cache-Control'] = 'no-store';
    r.headersOut['Content-Security-Policy'] = FRAME_CSP;
    r.return(200, page);
}

export default { frame, verify, pub, flags, vid };
