/* PMO announcement banner, and the PMO guide's cards.
 *
 * Injected into Plane's HTML by nginx sub_filter, so it ships without touching
 * apps/web and without any JavaScript build. See ./README.md for the coupling
 * this depends on.
 *
 * Notes that matter:
 *  - React owns <body>, so the host element is appended at runtime and re-appended
 *    by a MutationObserver if React ever removes it.
 *  - A shadow root keeps Plane's Tailwind preflight from restyling the banner and
 *    vice versa.
 *  - 401 (signed out, sign-in page, public space pages) renders nothing.
 *  - The guide cards (bottom right) are a separate host with their own shadow root;
 *    see "Guide cards" below.
 */
(function () {
  "use strict";
  var VERSION = "1.6";
  var HEIGHT = 40;
  var POLL_MS = 60000;
  var host, shadow, current = [], reported = {}, myVote = {}, tallies = {};

  var COLORS = {
    info:     { light: ["#eaf2fd", "#1c5cab", "#cde2fb"], dark: ["#12233c", "#9ec5f4", "#1c3f6b"] },
    warning:  { light: ["#fdf3e2", "#8a5a00", "#f5deb0"], dark: ["#2e2410", "#fab219", "#5a4715"] },
    critical: { light: ["#fdeceb", "#b02a2a", "#f7c9c7"], dark: ["#331717", "#e88b8b", "#6b2727"] }
  };

  function isDark() {
    var t = document.documentElement.getAttribute("data-theme") || "";
    if (t.indexOf("dark") !== -1) return true;
    if (t.indexOf("light") !== -1) return false;
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  }

  function api(path, opts) {
    opts = opts || {};
    opts.credentials = "include";
    opts.headers = opts.headers || { "Content-Type": "application/json" };
    return fetch(path, opts);
  }

  function ensureHost() {
    if (host && document.body.contains(host)) return;
    host = document.createElement("div");
    host.id = "pmo-announcement-host";
    host.style.cssText =
      "position:fixed;top:0;left:0;right:0;z-index:2147483000;pointer-events:none;";
    shadow = host.attachShadow ? host.attachShadow({ mode: "open" }) : host;
    document.body.appendChild(host);
  }

  function reclaimLayout(count) {
    var px = count * HEIGHT;
    var style = document.getElementById("pmo-announcement-layout");
    if (!style) {
      style = document.createElement("style");
      style.id = "pmo-announcement-layout";
      document.head.appendChild(style);
    }
    // push Plane's root container down instead of covering its top bar
    style.textContent = px
      ? ".desktop-app-container{height:calc(100vh - " + px + "px)!important;margin-top:" + px + "px!important}"
      : "";
  }

  function render(items) {
    ensureHost();
    var dark = isDark();
    var html =
      "<style>" +
      ":host{all:initial}" +
      ".wrap{font:500 13px/1.4 system-ui,-apple-system,'Segoe UI',sans-serif;pointer-events:auto}" +
      ".bar{display:flex;align-items:center;gap:12px;height:" + HEIGHT + "px;padding:0 16px;box-sizing:border-box;border-bottom:1px solid}" +
      ".msg{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}" +
      ".who{opacity:.75;font-weight:400}" +
      "a.cta{color:inherit;text-decoration:underline;white-space:nowrap}" +
      "button{all:unset;cursor:pointer;padding:2px 6px;border-radius:4px;opacity:.7;font-size:15px;line-height:1}" +
      "button:hover{opacity:1}" +
      ".poll{display:flex;align-items:center;gap:6px;white-space:nowrap}" +
      ".poll .q{opacity:.8;font-weight:400}" +
      "button.opt{border:1px solid currentColor;border-radius:999px;padding:2px 10px;font-size:12px;opacity:.85}" +
      "button.opt[aria-pressed='true']{background:currentColor;opacity:1}" +
      "button.opt[aria-pressed='true'] span{color:#fff;mix-blend-mode:normal}" +
      ".tally{opacity:.85;font-weight:400;font-size:12px}" +
      "</style><div class='wrap'>" +
      items.map(function (a) {
        var c = (COLORS[a.level] || COLORS.info)[dark ? "dark" : "light"];
        return (
          "<div class='bar' style=\"background:" + c[0] + ";color:" + c[1] + ";border-color:" + c[2] + "\">" +
          "<span class='msg'>" + esc(a.message) +
          (a.author_name ? " <span class='who'>— " + esc(a.author_name) + "</span>" : "") +
          "</span>" +
          pollHtml(a) +
          (a.link_url ? "<a class='cta' data-id='" + esc(a.id) + "' href='" + esc(a.link_url) + "' target='_blank' rel='noopener'>" +
            esc(a.link_label || "Details") + "</a>" : "") +
          (a.is_dismissible ? "<button data-id='" + esc(a.id) + "' title='Dismiss'>&times;</button>" : "") +
          "</div>"
        );
      }).join("") +
      "</div>";
    shadow.innerHTML = html;
    reclaimLayout(items.length);

    items.forEach(function (a) {
      if (reported[a.id]) return;          // one receipt per page load, not per re-render
      reported[a.id] = true;
      api("/api/announcements/" + a.id + "/seen/receipt/", { method: "POST", body: "{}" })
        .catch(function () {});
    });

    var links = shadow.querySelectorAll("a.cta[data-id]");
    for (var k = 0; k < links.length; k++) {
      links[k].addEventListener("click", function (e) {
        api("/api/announcements/" + e.currentTarget.getAttribute("data-id") + "/clicked/receipt/",
            { method: "POST", body: "{}" }).catch(function () {});
      });
    }

    var opts = shadow.querySelectorAll("button[data-vote]");
    for (var v = 0; v < opts.length; v++) {
      opts[v].addEventListener("click", function (e) {
        var id = e.currentTarget.getAttribute("data-vote");
        var choice = parseInt(e.currentTarget.getAttribute("data-choice"), 10);
        api("/api/announcements/" + id + "/vote/", {
          method: "POST", body: JSON.stringify({ choice_index: choice })
        }).then(function (r) { return r.ok ? r.json() : null; })
          .then(function (res) {
            if (!res) return;
            myVote[id] = res.your_choice;
            if (res.tally) tallies[id] = res.tally;
            render(current);
          }).catch(function () {});
      });
    }

    var buttons = shadow.querySelectorAll("button[data-id]");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].addEventListener("click", function (e) {
        var id = e.currentTarget.getAttribute("data-id");
        api("/api/announcements/" + id + "/dismiss/", { method: "POST", body: "{}" })
          .then(function () {
            current = current.filter(function (x) { return x.id !== id; });
            render(current);
          });
      });
    }
  }

  function pollHtml(a) {
    var opts = a.poll_options || [];
    if (!opts.length) return "";
    var voted = myVote[a.id];
    var t = tallies[a.id];
    var out = "<span class='poll'>";
    if (a.poll_question) out += "<span class='q'>" + esc(a.poll_question) + "</span>";
    for (var i = 0; i < opts.length; i++) {
      var mine = voted === i;
      out += "<button class='opt' aria-pressed='" + (mine ? "true" : "false") +
             "' data-vote='" + esc(a.id) + "' data-choice='" + i + "'><span>" + esc(opts[i]) + "</span></button>";
    }
    if (t && t.length && a.poll_show_results === true && voted !== undefined) {
      var parts = [];
      for (var k = 0; k < opts.length; k++) parts.push(esc(opts[k]) + " " + (t[k] || 0));
      out += "<span class='tally'>" + parts.join(" \u00b7 ") + "</span>";
    }
    return out + "</span>";
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function refresh() {
    api("/api/announcements/")
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (items) {
        if (!items) {
          window.__pmoBanner = { version: VERSION, state: "not-signed-in-or-api-error" };
          current = []; if (shadow) { shadow.innerHTML = ""; } reclaimLayout(0); return;
        }
        current = items;
        window.__pmoBanner = { version: VERSION, state: items.length ? "rendered" : "none-for-this-user", count: items.length };
        questFab();                      // signed in, so offer the Quest Board
        guideResume();                   // ...and pick the guide cards back up if sign-out paused them
        if (items.length) render(items);
      })
      .catch(function (e) {
        window.__pmoBanner = { version: VERSION, state: "fetch-failed", error: String(e) };
      });
  }

  function questFab() {
    // small persistent entry point to the personal Quest Board
    if (document.getElementById("pmo-quest-fab")) return;
    var a = document.createElement("a");
    a.id = "pmo-quest-fab";
    a.href = "/quest/";
    a.title = "Your Quest Board";
    a.textContent = "\ud83c\udfae";
    a.style.cssText =
      "position:fixed;right:18px;bottom:18px;z-index:2147482000;text-decoration:none;" +
      "width:44px;height:44px;border-radius:14px;display:flex;align-items:center;justify-content:center;" +
      "font-size:20px;background:#1e2130;border:1px solid #333a52;box-shadow:0 6px 20px rgba(0,0,0,.35);" +
      "opacity:.85;transition:opacity .2s,transform .2s";
    a.onmouseenter = function () { a.style.opacity = "1"; a.style.transform = "translateY(-2px)"; };
    a.onmouseleave = function () { a.style.opacity = ".85"; a.style.transform = ""; };
    document.body.appendChild(a);
  }

  /* ------------------------------------------------------------------------------------
   * Guide cards
   *
   * The PMO's nudges (apps/api/plane/pmo/guide.py): what a piece of work still needs to
   * count — one owner, a due date, a Portfolio — with the fixes as buttons, on whatever
   * Plane page the person is on. The first principles hold without anyone keeping them in
   * mind because the asking happens here, while they are working.
   *
   *  - Its own host and shadow root, bottom right above the Quest Board button, so the
   *    announcement bar's re-renders never touch it, and the other way round.
   *  - Built with createElement + textContent only. Titles and messages carry item and
   *    project names people typed, so nothing from the server is ever parsed as HTML.
   *  - Updated card by card, in place: a poll never wipes a half-filled form, and a card
   *    that has focus or is busy is left alone until it is not.
   *  - Polls GET /api/pmo/nudges/ every poll_seconds (30) while the tab is visible, and
   *    once a few seconds after an in-app navigation; never while the tab is hidden. Backs
   *    off on errors (up to 10 min). Stops on 401/403 (signed out) until the announcement
   *    poll sees the person signed in again, and for the page's life on 404 (an API that
   *    doesn't have the endpoints yet), so the script can ship before the API does.
   *  - Polite: at most 3 cards show ("N more" opens the rest), notices are quiet and fold
   *    themselves away, Escape folds everything into one small pill, and new cards are
   *    announced in an aria-live="polite" region rather than taking focus.
   * ---------------------------------------------------------------------------------- */
  var GUIDE_LIST = "/api/pmo/nudges/";
  var GUIDE_VISIBLE = 3;              // cards shown before "N more"
  var GUIDE_NAV_DELAY_MS = 4000;      // after a navigation: lets the guide's own moment (~3s) land
  var GUIDE_MIN_GAP_MS = 5000;        // never two navigation polls closer than this
  var GUIDE_MAX_BACKOFF_MS = 600000;
  var GUIDE_INFO_FOLD_MS = 8000;      // a notice folds to its title after this
  var GUIDE_KNOWN_KEY = "pmo-guide-known";
  var GUIDE_MIN_KEY = "pmo-guide-minimized";

  var guide = {
    host: null, root: null, cardsEl: null, moreBtn: null, pill: null, live: null,
    items: [], open: 0, cards: {}, known: null, timer: null, navTimer: null,
    pollMs: 30000, backoffMs: 0, stopped: "", inflight: false, lastPoll: 0,
    showAll: false, minimized: false
  };

  var GUIDE_CSS =
    ":host{all:initial;--bg:#ffffff;--ink:#1f2430;--muted:#566074;--line:#d5dbe6;--accent:#1c5cab;" +
    "--accent-ink:#ffffff;--soft:#f4f6fa;--err:#b02a2a;--shadow:0 8px 24px rgba(16,24,40,.16)}" +
    ":host(.dark){--bg:#1e2130;--ink:#eef1f7;--muted:#a7afc2;--line:#363d56;--accent:#8ab4ff;" +
    "--accent-ink:#0e1220;--soft:#1a1d29;--err:#f2a3a3;--shadow:0 10px 28px rgba(0,0,0,.5)}" +
    ".stack{display:flex;flex-direction:column;align-items:flex-end;gap:8px;" +
    "font:400 13px/1.45 system-ui,-apple-system,'Segoe UI',sans-serif;color:var(--ink)}" +
    ".cards{display:flex;flex-direction:column;gap:8px;max-height:calc(100vh - 150px);overflow-y:auto;" +
    "overscroll-behavior:contain;padding:3px}" +
    ".card{box-sizing:border-box;width:340px;max-width:calc(100vw - 36px);background:var(--bg);color:var(--ink);" +
    "border:1px solid var(--line);border-left:3px solid var(--accent);border-radius:10px;padding:10px 12px;" +
    "box-shadow:var(--shadow)}" +
    ".card.info{background:var(--soft);border-left-color:var(--line);box-shadow:none;padding:8px 12px}" +
    "[hidden]{display:none!important}" +
    ".title{all:unset;display:block;font-weight:600;font-size:13px;line-height:1.35;overflow-wrap:anywhere}" +
    ".info .title{font-weight:500;font-size:12.5px;color:var(--muted)}" +
    "button.title{cursor:pointer;box-sizing:border-box;width:100%;border-radius:4px}" +
    ".chev{float:right;margin-left:8px;opacity:.7}" +
    ".msg{margin:4px 0 0;color:var(--muted);font-size:12.5px;overflow-wrap:anywhere}" +
    ".acts{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}" +
    "button{font:inherit;font-size:12px;line-height:1.4;cursor:pointer;border-radius:6px;" +
    "border:1px solid var(--line);background:var(--bg);color:var(--ink);padding:3px 10px}" +
    "button:hover{border-color:var(--accent)}" +
    "button.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-ink);font-weight:600}" +
    "button.ghost{background:transparent;border-color:transparent;color:var(--muted)}" +
    "button.ghost:hover{color:var(--ink);border-color:var(--line)}" +
    "button:focus-visible,input:focus-visible{outline:2px solid var(--accent);outline-offset:2px}" +
    "button[disabled]{opacity:.55;cursor:default}" +
    ".status{margin:6px 0 0;font-size:12px;font-weight:500}" +
    ".status:empty{display:none}" +
    ".status.error{color:var(--err)}" +
    ".card.folded .body{display:none}" +
    ".setup{display:grid;grid-template-columns:1fr 1fr;gap:6px 8px;margin-top:8px}" +
    ".field{display:flex;flex-direction:column;gap:2px;font-size:11.5px;color:var(--muted)}" +
    ".field.wide,.setup .acts{grid-column:1 / -1}" +
    "input{font:inherit;font-size:12.5px;color:var(--ink);background:var(--bg);border:1px solid var(--line);" +
    "border-radius:6px;padding:4px 6px;min-width:0;color-scheme:light}" +
    ":host(.dark) input{color-scheme:dark}" +
    ".more{box-shadow:var(--shadow)}" +
    ".pill{font-weight:600;border-radius:999px;padding:6px 14px;border-left:3px solid var(--accent);" +
    "box-shadow:var(--shadow)}" +
    ".sr{position:absolute;width:1px;height:1px;margin:-1px;padding:0;overflow:hidden;" +
    "clip:rect(0 0 0 0);white-space:nowrap;border:0}" +
    "@media (prefers-reduced-motion:no-preference){.card.enter{animation:pmo-in .2s ease-out}}" +
    "@keyframes pmo-in{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}";

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = String(text);
    return node;
  }

  function button(label, cls, onClick) {
    var b = el("button", cls, label);
    b.type = "button";
    b.addEventListener("click", onClick);
    return b;
  }

  // Only a path on this site ("/acme/projects/…"): never another origin, never javascript:.
  function samePath(url) {
    return typeof url === "string" && url.charAt(0) === "/" && url.charAt(1) !== "/" && url.charAt(1) !== "\\";
  }

  function store(key, value) {
    try {
      if (value === undefined) return window.sessionStorage.getItem(key);
      window.sessionStorage.setItem(key, value);
    } catch (e) { /* private mode: remember nothing, lose nothing */ }
    return null;
  }

  function guideTheme() {
    if (guide.host) guide.host.className = isDark() ? "dark" : "light";
  }

  function guideEnsureHost() {
    if (guide.host) {
      if (!document.body.contains(guide.host)) document.body.appendChild(guide.host);
      return;
    }
    var hostEl = document.createElement("div");
    hostEl.id = "pmo-guide-host";
    hostEl.style.cssText = "position:fixed;right:18px;bottom:72px;z-index:2147482500;";
    var root = hostEl.attachShadow ? hostEl.attachShadow({ mode: "open" }) : hostEl;
    var style = document.createElement("style");
    style.textContent = GUIDE_CSS;
    root.appendChild(style);

    var stack = el("section", "stack");
    stack.setAttribute("aria-label", "PMO guide");
    var live = el("div", "sr");
    live.setAttribute("role", "status");
    live.setAttribute("aria-live", "polite");
    var cardsEl = el("div", "cards");
    cardsEl.id = "pmo-guide-cards";
    var moreBtn = button("", "more", function () { guide.showAll = !guide.showAll; guideLayout(); });
    moreBtn.setAttribute("aria-controls", "pmo-guide-cards");
    var pill = button("", "pill", function () { guideMinimize(false); });
    stack.appendChild(live);
    stack.appendChild(cardsEl);
    stack.appendChild(moreBtn);
    stack.appendChild(pill);
    stack.addEventListener("keydown", guideKeydown);
    root.appendChild(stack);

    guide.host = hostEl; guide.root = root; guide.cardsEl = cardsEl;
    guide.moreBtn = moreBtn; guide.pill = pill; guide.live = live;
    guide.minimized = store(GUIDE_MIN_KEY) === "1";
    guideTheme();
    document.body.appendChild(hostEl);
  }

  function announce(text) {
    if (!guide.live) return;
    guide.live.textContent = "";
    setTimeout(function () { guide.live.textContent = text; }, 60);   // re-announces a repeat
  }

  function activeInside(node) {
    var active = guide.root && guide.root.activeElement;
    return !!(active && node.contains(active));
  }

  function signature(n) {
    return JSON.stringify([n.level, n.title, n.message, n.actions, n.url]);
  }

  function setPending(card, on) {
    card.pending = on;
    card.node.setAttribute("aria-busy", on ? "true" : "false");
    var buttons = card.node.querySelectorAll("button, input");
    for (var i = 0; i < buttons.length; i++) buttons[i].disabled = on;
  }

  function say(card, text, isError) {
    card.status.textContent = text;
    card.status.className = "status" + (isError ? " error" : "");
    announce(text);
  }

  function guidePost(card, path, payload, afterOk) {
    if (card.pending) return;
    setPending(card, true);
    api(path, { method: "POST", body: JSON.stringify(payload) })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (body) {
          return { ok: r.ok, status: r.status, body: body || {} };
        });
      })
      .then(function (res) {
        setPending(card, false);
        var text;
        if (res.ok) text = res.body.message || "Done.";
        else if (res.status === 429) text = "That's a lot of clicks at once. Give it a moment, then try again.";
        else text = res.body.error || "That didn't go through. Try again in a moment.";
        say(card, text, !res.ok);
        if (res.ok && afterOk) afterOk();
        card.settled = res.ok;
        // let the confirmation be read, then take the fresh list (the card usually goes)
        setTimeout(function () { guidePoll(true); }, res.ok ? 1800 : 600);
      })
      .catch(function () {
        setPending(card, false);
        say(card, "Couldn't reach the PMO. Check your connection and try again.", true);
      });
  }

  function guideAct(card, action, value) {
    guidePost(card, "/api/pmo/nudges/" + encodeURIComponent(card.id) + "/act/", { action: action, value: value },
      function () { closeForm(card); });
  }

  function guideDismiss(card) {
    guidePost(card, "/api/pmo/nudges/" + encodeURIComponent(card.id) + "/dismiss/", {});
  }

  function field(form, label, type, value, wide) {
    var wrap = el("label", "field" + (wide ? " wide" : ""));
    wrap.appendChild(el("span", "", label));
    var input = document.createElement("input");
    input.type = type;
    input.value = value || "";
    wrap.appendChild(input);
    form.appendChild(wrap);
    return input;
  }

  // "set_project_setup": the project's start, end and deliverable, saved as one value.
  function toggleForm(card, action, opener) {
    if (card.form) { closeForm(card); opener.focus(); return; }
    var prefill = (action.form && typeof action.form === "object") ? action.form : {};
    var form = el("form", "setup");
    form.setAttribute("aria-label", "Project dates and deliverable");
    var start = field(form, "Start", "date", prefill.start_date);
    var end = field(form, "End", "date", prefill.target_date);
    var what = field(form, "Deliverable \u2014 what has to exist for this to be done?", "text", prefill.deliverable, true);
    what.maxLength = 2000;
    var row = el("div", "acts");
    var save = el("button", "primary", action.label || "Save");
    save.type = "submit";
    row.appendChild(save);
    row.appendChild(button("Cancel", "ghost", function () { closeForm(card); opener.focus(); }));
    form.appendChild(row);
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      if (start.value && end.value && start.value > end.value) {
        say(card, "The start date is after the end date.", true);
        return;
      }
      guideAct(card, "set_project_setup",
        { start_date: start.value, target_date: end.value, deliverable: what.value.trim() });
    });
    card.form = form;
    card.formOpener = opener;
    opener.setAttribute("aria-expanded", "true");
    card.body.insertBefore(form, card.status);
    start.focus();
  }

  function closeForm(card) {
    if (!card.form) return;
    if (card.form.parentNode) card.form.parentNode.removeChild(card.form);
    if (card.formOpener) card.formOpener.setAttribute("aria-expanded", "false");
    card.form = null;
  }

  function setFolded(card, folded) {
    card.folded = folded;
    card.node.classList.toggle("folded", folded);
    if (card.toggle) card.toggle.setAttribute("aria-expanded", folded ? "false" : "true");
    if (card.chev) card.chev.textContent = folded ? "\u25b8" : "\u25be";
  }

  // (Re)draw one card's content from its nudge. Every string goes in as textContent.
  function fillCard(card, n) {
    card.nudge = n;
    card.sig = signature(n);
    card.form = null;
    var node = card.node;
    while (node.firstChild) node.removeChild(node.firstChild);
    var info = n.level === "info";
    node.className = "card " + (info ? "info" : "action") + (card.folded ? " folded" : "");
    var titleId = "pmo-guide-t-" + card.id;

    if (info) {
      card.toggle = button("", "title", function () { setFolded(card, !card.folded); });
      card.toggle.id = titleId;
      card.chev = el("span", "chev");
      card.chev.setAttribute("aria-hidden", "true");
      card.toggle.appendChild(card.chev);
      card.toggle.appendChild(document.createTextNode(n.title || "From the PMO"));
      node.appendChild(card.toggle);
    } else {
      card.toggle = card.chev = null;
      var heading = el("h2", "title", n.title || "From the PMO");
      heading.id = titleId;
      node.appendChild(heading);
    }
    node.setAttribute("aria-labelledby", titleId);

    var body = el("div", "body");
    if (n.message) body.appendChild(el("p", "msg", n.message));
    var acts = el("div", "acts");
    var primary = info;    // notices get no loud button
    var actions = Array.isArray(n.actions) ? n.actions : [];
    actions.forEach(function (a) {
      if (!a || typeof a !== "object" || typeof a.id !== "string") return;
      if (a.id === "open") {
        var url = samePath(a.url) ? a.url : (samePath(n.url) ? n.url : "");
        if (url) acts.appendChild(button(a.label || "Open", "", function () { window.location.assign(url); }));
        return;
      }
      if (a.id === "set_project_setup") {
        var opener = button("Add dates and deliverable", primary ? "" : "primary", function () {
          toggleForm(card, a, opener);
        });
        opener.setAttribute("aria-expanded", "false");
        acts.appendChild(opener);
        primary = true;
        return;
      }
      acts.appendChild(button(a.label || a.id, primary ? "" : "primary", function () {
        guideAct(card, a.id, a.value === undefined ? null : a.value);
      }));
      primary = true;
    });
    acts.appendChild(button(info ? "Got it" : "Not now", "ghost", function () { guideDismiss(card); }));
    body.appendChild(acts);
    card.status = el("p", "status");
    card.status.setAttribute("aria-live", "off");   // the stack's live region does the announcing
    body.appendChild(card.status);
    card.body = body;
    node.appendChild(body);
    if (card.toggle) setFolded(card, card.folded);
  }

  function buildCard(n, isNew) {
    var node = el("article", "card");
    node.setAttribute("data-id", n.id);
    var card = { id: n.id, node: node, folded: false, pending: false, settled: false };
    fillCard(card, n);
    if (isNew) {
      node.classList.add("enter");
      node.addEventListener("animationend", function () { node.classList.remove("enter"); });
    }
    if (n.level === "info") {
      // a notice says what the PMO did; nothing to decide, so it folds away on its own
      card.foldTimer = setTimeout(function () {
        if (!activeInside(node) && !node.matches(":hover")) setFolded(card, true);
      }, GUIDE_INFO_FOLD_MS);
    }
    return card;
  }

  function busy(card) {
    return card.pending || !!card.form || activeInside(card.node);
  }

  function focusFirst(card) {
    var target = card && card.node.querySelector("button:not([disabled])");
    if (target) target.focus();
    return !!target;
  }

  function removeCard(id, order) {
    var card = guide.cards[id];
    if (!card) return;
    var hadFocus = activeInside(card.node);
    clearTimeout(card.foldTimer);
    if (card.node.parentNode) card.node.parentNode.removeChild(card.node);
    delete guide.cards[id];
    if (hadFocus) {
      // keep the keyboard where it was working: the next card, else the stack's own control
      var next = order.map(function (k) { return guide.cards[k]; }).filter(Boolean)[0];
      if (!focusFirst(next) && guide.pill && !guide.pill.hidden) guide.pill.focus();
    }
  }

  function guideLayout() {
    var count = guide.items.length;
    if (!guide.host) return;
    guide.host.style.display = count ? "" : "none";
    guide.cardsEl.hidden = guide.minimized;
    guide.items.forEach(function (n, i) {
      var card = guide.cards[n.id];
      if (card) card.node.hidden = !guide.showAll && i >= GUIDE_VISIBLE;
    });
    var hiddenCount = count - GUIDE_VISIBLE;
    guide.moreBtn.hidden = guide.minimized || hiddenCount <= 0;
    guide.moreBtn.textContent = guide.showAll ? "Show fewer" : hiddenCount + " more";
    guide.moreBtn.setAttribute("aria-expanded", guide.showAll ? "true" : "false");
    var total = Math.max(guide.open, count);
    guide.pill.hidden = !guide.minimized;
    guide.pill.textContent = "PMO \u00b7 " + total + (total === 1 ? " thing" : " things") + " to look at";
    guide.pill.setAttribute("aria-label", "Show the PMO's " + total + (total === 1 ? " card" : " cards"));
  }

  function guideMinimize(on) {
    guide.minimized = on;
    store(GUIDE_MIN_KEY, on ? "1" : "");
    guideLayout();
    if (on) guide.pill.focus();
    else if (guide.items.length) focusFirst(guide.cards[guide.items[0].id]);
  }

  function guideKeydown(e) {
    if (e.key !== "Escape" && e.key !== "Esc") return;
    var active = guide.root.activeElement;
    var node = active && active.closest ? active.closest(".card") : null;
    var card = node ? guide.cards[node.getAttribute("data-id")] : null;
    if (card && card.form) {
      closeForm(card);
      if (card.formOpener) card.formOpener.focus();
    } else if (!guide.minimized) {
      guideMinimize(true);
    }
    e.preventDefault();
    e.stopPropagation();   // Escape here is for the cards, not for whatever Plane has open
  }

  function guideRender(items, open) {
    guide.items = items;
    guide.open = open;
    if (!items.length && !guide.host) return;
    guideEnsureHost();

    if (guide.known === null) {
      guide.known = {};
      (store(GUIDE_KNOWN_KEY) || "").split(",").forEach(function (id) { if (id) guide.known[id] = true; });
    }
    var fresh = [];
    var order = [];
    items.forEach(function (n) {
      if (!n || typeof n.id !== "string") return;
      order.push(n.id);
      var card = guide.cards[n.id];
      var isNew = !guide.known[n.id];
      if (!card) {
        card = guide.cards[n.id] = buildCard(n, isNew);
      } else if (card.sig !== signature(n) && !busy(card)) {
        fillCard(card, n);
      }
      if (isNew) fresh.push(n);
      guide.known[n.id] = true;
    });
    store(GUIDE_KNOWN_KEY, order.join(","));   // what this tab has already announced

    // place cards in the server's order, moving only what is out of place (moving a node
    // would take focus away from someone tabbing through the cards); then drop the settled
    var ref = guide.cardsEl.firstChild;
    order.forEach(function (id) {
      var node = guide.cards[id].node;
      if (node === ref) ref = ref.nextSibling;
      else guide.cardsEl.insertBefore(node, ref);
    });
    Object.keys(guide.cards).forEach(function (id) {
      if (order.indexOf(id) === -1) removeCard(id, order);
    });

    var newDecisions = fresh.filter(function (n) { return n.level !== "info"; });
    if (newDecisions.length && guide.minimized) {   // folded away, but this is new and needs them
      guide.minimized = false;
      store(GUIDE_MIN_KEY, "");
    }
    guideLayout();
    if (fresh.length === 1) announce("New from the PMO: " + (fresh[0].title || ""));
    else if (fresh.length > 1) announce(fresh.length + " new cards from the PMO.");
  }

  function guideSchedule() {
    clearTimeout(guide.timer);
    if (guide.stopped || document.hidden) return;
    guide.timer = setTimeout(function () { guidePoll(true); }, guide.backoffMs || guide.pollMs);
  }

  function guidePoll(force) {
    if (guide.stopped || guide.inflight || document.hidden) return;
    if (!force && Date.now() - guide.lastPoll < GUIDE_MIN_GAP_MS) return;
    guide.inflight = true;
    guide.lastPoll = Date.now();
    api(GUIDE_LIST)
      .then(function (r) {
        if (r.status === 401 || r.status === 403) { guideStop("signed-out"); return null; }
        if (r.status === 404) { guideStop("unavailable"); return null; }
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (data) {
        if (!data) return;
        guide.backoffMs = 0;
        var secs = Number(data.poll_seconds);
        guide.pollMs = (secs >= 10 && secs <= 600 ? secs : 30) * 1000;
        var items = Array.isArray(data.nudges) ? data.nudges : [];
        guideRender(items, Number(data.open) || 0);
        window.__pmoGuide = { version: VERSION, state: items.length ? "cards" : "nothing-to-ask", count: items.length };
      })
      .catch(function (e) {
        guide.backoffMs = Math.min(guide.backoffMs ? guide.backoffMs * 2 : guide.pollMs * 2, GUIDE_MAX_BACKOFF_MS);
        window.__pmoGuide = { version: VERSION, state: "fetch-failed", error: String(e), retry_ms: guide.backoffMs };
      })
      .then(function () {
        guide.inflight = false;
        guideSchedule();
      });
  }

  function guideStop(why) {
    guide.stopped = why;
    clearTimeout(guide.timer);
    clearTimeout(guide.navTimer);
    guideRender([], 0);
    window.__pmoGuide = { version: VERSION, state: why };
  }

  // The announcement poll answered, so the person is signed in: resume after a sign-out stop.
  function guideResume() {
    if (guide.stopped !== "signed-out") return;
    guide.stopped = "";
    guide.backoffMs = 0;
    guidePoll(true);
  }

  // Plane is a single-page app: moving around changes the URL without loading a page, and
  // the moment someone moves on is a good one to show what their last action left open.
  function guideOnNavigate() {
    clearTimeout(guide.navTimer);
    guide.navTimer = setTimeout(function () { guidePoll(false); }, GUIDE_NAV_DELAY_MS);
  }

  function watchNavigation(onChange) {
    var last = location.pathname + location.search;
    function check() {
      var now = location.pathname + location.search;
      if (now !== last) { last = now; onChange(); }
    }
    ["pushState", "replaceState"].forEach(function (name) {
      var original = history[name];
      if (typeof original !== "function" || original.__pmoWatched) return;
      var wrapped = function () {
        var out = original.apply(this, arguments);
        try { check(); } catch (e) { /* never break the app's own navigation */ }
        return out;
      };
      wrapped.__pmoWatched = true;
      history[name] = wrapped;
    });
    window.addEventListener("popstate", check);
  }

  function guideStart() {
    window.__pmoGuide = { version: VERSION, state: "starting" };
    watchNavigation(guideOnNavigate);
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) { clearTimeout(guide.timer); return; }
      if (guide.stopped) return;
      if (Date.now() - guide.lastPoll >= guide.pollMs) guidePoll(true);
      else guideSchedule();
    });
    guidePoll(true);
  }

  function start() {
    window.__pmoBanner = { version: VERSION, state: "starting" };
    refresh();
    setInterval(refresh, POLL_MS);
    // React re-renders <body>; put the banner back if it gets torn out
    new MutationObserver(function () {
      if (current.length && host && !document.body.contains(host)) render(current);
      if (guide.host && guide.items.length && !document.body.contains(guide.host)) {
        document.body.appendChild(guide.host);   // same node: its cards, focus and forms survive
      }
    }).observe(document.body, { childList: true });
    // restyle on theme switch
    new MutationObserver(function () {
      if (current.length) render(current);
      guideTheme();
    }).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    guideStart();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
