# PMO announcement banner

A banner pinned to the top of the Plane UI, targetable at everyone / a workspace /
a project / a team.

The domain and server paths in this file are placeholders: `pmo.example.com` (or
`<your-domain>`) stands for the domain Plane is served on, and the paths are those
of a Hestia-managed host. Substitute your own.

The coupling below is invisible from the codebase, which is the only reason this
file exists. **Read it before changing the proxy layer or upgrading Plane.**

## How it fits together

| Piece | Where |
|---|---|
| Models | `apps/api/plane/db/models/announcement.py` (+ migration `0123_…`) |
| Read / dismiss / manage API | `apps/api/plane/app/{views,serializers,urls}/announcement.py` |
| Banner script | `deploy/pmo-banner/banner.js` → server `/home/admin/web/<your-domain>/pmo-banner/banner.js` |
| Script route | server `…/conf/web/<your-domain>/nginx.ssl.conf_bannerasset` |
| HTML injection | server `…/conf/web/<your-domain>/nginx.ssl.conf_banner` |
| Authoring UI | dashboard `index.html` → "Announce" tab |
| Watchdog | `<dashboard dir>/check_banner.sh` + a cron file in `/etc/cron.d/` (e.g. `plane-banner-check`) |

**No part of this touches `apps/web`.** That is deliberate: the web bundle is built
into its image, and rebuilding it is a 7–12 min turbo+Vite run at an estimated
4–8 GB peak on a host with no swap that also serves ~100 unrelated client apps.

## The three things that silently break it

1. **Compression upstream.** `sub_filter` cannot rewrite a compressed body. Caddy
   currently does not compress (no `encode` in `/etc/caddy/Caddyfile`). Adding
   `encode gzip` there, or `gzip on` in the web container's nginx, turns the
   injection into a no-op with no error anywhere.
2. **The `</body>` anchor.** A Plane upgrade that changes the HTML tail stops the
   filter matching. Every route currently returns the same static SPA shell.
3. **Hestia regenerating `nginx.ssl.conf`.** The `nginx.ssl.conf_*` drop-ins
   survive domain operations, but the `include` line lives in a file Hestia owns.

All three fail the same way — the banner just disappears — which is why the
15-minute watchdog exists. It notifies the instance admin in Plane.

## Deploying a change

Script only (styling, behaviour) — no rebuild, no restart:

    scp deploy/pmo-banner/banner.js root@HOST:/home/admin/web/<your-domain>/pmo-banner/banner.js

It is served `no-store`, so a browser refresh picks it up.

API change — rebuild **only** the Python services, never bare `docker compose build`:

    docker tag plane-api:latest plane-api:rollback-$(date +%Y%m%d)
    docker compose build api worker beat-worker
    docker compose up -d api worker beat-worker

## Design notes

- React owns `<body>` (`apps/web/app/root.tsx`), so the host element is appended at
  runtime and re-appended by a `MutationObserver`. Never inject static markup.
- The banner reclaims layout by pushing `.desktop-app-container` down, rather than
  covering Plane's top bar.
- A shadow root isolates it from Tailwind preflight in both directions.
- Bind-mounting a modified `index.html` was considered and rejected: asset names are
  content-hashed, so the next web build would leave the mount pinned to stale
  filenames and the whole app would render blank. Injection degrades to "no banner".
- Guests (role 5) are excluded from every announcement.
- `link_url` is validated to http(s) — it renders into an `<a href>`, so
  `javascript:` would be stored XSS.
- Dismissal records the revision dismissed. Bumping `revision` (the "re-show"
  toggle when editing) brings a corrected announcement back for people who had
  dismissed it; a silent edit does not.

## Guide cards

The same script also carries the PMO guide: small cards, bottom-right, that ask a
person for the one thing the PMO still needs ("Who owns ACM-12?", "When is this
due?") with a button that does it. They exist because Plane's own UI shows only a
generic toast when the server refuses something, so a plain-language explanation
can only reach people this way. Everything here is additive: the announcement
banner, its endpoints and the nginx injection above are unchanged. Cards appear
only in workspaces that opted in to the PMO guide (`work_gate` `guide` or
`enforce`; the instance default is `off`, see `deploy/pmo-hierarchy/README.md`).

| Piece | Where |
|---|---|
| Rules and nudge lifecycle | `apps/api/plane/pmo/guide.py` (`open_nudges`, `act`, `dismiss`, `serialize`) |
| Who gets a card the worker can't act on | `apps/api/plane/pmo/routing.py` |
| The steward's own cards (late projects, teams) | `apps/api/plane/pmo/steward_actions.py` |
| Nudge API | `apps/api/plane/app/{views,urls}/pmo_guide.py` |
| Cards | `banner.js`, the "Guide cards" module (a second shadow host, `#pmo-guide-host`) |
| Quest Board chips | `quest/index.html` + `apps/api/plane/app/views/backlog.py` |
| Browser smoke tests | `smoke/guide-cards.smoke.js`, `smoke/quest-chips.smoke.js` (Node + Playwright, no server needed) |

### Endpoints

All use the session cookie, like the announcement endpoints. A person only ever
sees and acts on their **own** nudges; anyone else's id answers 404.

    GET  /api/pmo/nudges/[?workspace=<slug>]
         → 200 {"nudges": [nudge…], "open": <total open>, "poll_seconds": 30}
    POST /api/pmo/nudges/<id>/act/      {"action": "<button id>", "value": …}
         → 200 {"ok": true, "message": "ACM-12 is yours."}
         → 400 / 403 / 404 / 409 {"error": "<plain sentence>"}
    POST /api/pmo/nudges/<id>/dismiss/  {}
         → 200 {"ok": true, "message": "Okay — the PMO will ask again in a few days."}
         → 404 {"error": "<plain sentence>"}
    POST /api/my-backlog/<issue id>/due/ {"date": "YYYY-MM-DD"}
         → 200 {"ok": true, "due": "2027-01-29", "message": "ACM-12 is due Fri 29 Jan."}
         → 400 ("Pick a date, like 2027-01-29." / "That's before the item's start date.") / 403 / 404

Every write above can also answer 415 (not JSON) and 429 (too many clicks).

A nudge is `{id, kind, level: "action"|"info", title, message, url, actions:
[{id, label, value?, url?}], created_at, seen}`. Listing marks the returned nudges
seen. Action-level nudges come before notices; the list holds at most 20, and
`open` is the full count. A batch summary card keeps the list of its items on the
server: `items` and `about` are stripped from every action before it is sent.

- **404** means the nudge isn't this person's, or is gone.
- **409** means the card is out of date: the gap was fixed elsewhere, the option
  on the button is no longer offered, or the person it names has left (for
  example a Portfolio owner to set: "That person isn't a member of this workspace
  any more."). Nothing is written; the next poll drops or redraws the card.
- **403** means the person can no longer do that (left the workspace or the
  project, or isn't a manager). The error says why, e.g. "You need to be a member
  of this project to change its work." A card whose person can no longer see what
  it is about is closed on the next poll, as it stands.
- Writes accept `application/json` only (415 `{"error": "Send JSON."}` otherwise).
  That is the CSRF guard: a cross-site HTML form cannot send JSON, even with an
  empty body. `act` and the due date answer 400 to a JSON body that isn't an
  object; `dismiss` ignores its body.
- `act` and `dismiss` are throttled to 60 a minute per person, and the Quest
  Board's due date to 60 a minute per person too (429, which the card shows as
  "That's a lot of clicks at once…").
- The "Still on it?" card's "Still on it" button posts `{"action": "still_on_it"}`.
  It counts as the update: the item gets a "Still on it." comment from the person
  and the card settles. The banner's own "Not now" stays the snooze, as on every
  card.
- The late-project card's "New end: Fri 29 Jan" buttons are ordinary value
  buttons: `{"action": "retarget_project", "value": "2027-01-29"}`. Any date from
  the project's today on is accepted, and it is recorded as a `retarget` decision.
- "What kind of work is this?" now has a third button, "An admin folder (archive
  it)": `{"action": "set_project_kind", "value": "folder"}`.
- All three are ordinary buttons, so `banner.js` needed no change for them. The
  old "snooze" action is still accepted from an older script, and the nightly
  steward rewrites the buttons on cards that were raised before this change.
- The due endpoint needs an active project member (role ≥ 15); guests and people
  who left get 403. It records an activity entry exactly like the guide's own
  "set due" button.

The Quest Board's `GET /api/my-backlog/` now also returns, per active quest,
`"pmo_needs": [{"code", "text"}]` and `"cycle_end"`. Codes the board draws as chips:
`no_due_date` ("No due date" + Today / Tomorrow / Friday / End of cycle),
`many_assignees` ("2 owners — keep one", links to the item), `not_in_portfolio`
(quiet, informational). Any other code is shown as its text, quietly. Needs are
computed in bulk (a fixed number of queries whatever the board size) and a failure
there never stops the board loading. `cycle_end` is the cycle's last day on the
project's calendar, and `null` when that falls before the item's start date (the
due endpoint would refuse it). Approved ops (an Ops Desk in the intake workspace)
and the projects of a done program have no placement needs.

### Polling budget

- One request per visible tab every `poll_seconds` (30s), plus one ~4s after an
  in-app navigation (at most one per 5s). Hidden tabs do not poll; a tab that comes
  back to the foreground polls straight away if a poll is due.
- A steady-state poll is **2 queries** (list + count; 3 when the list is full)
  and writes nothing. An open nudge is re-checked against the live data at once
  if its item or project changed since its last check, else every 15 minutes
  (`guide.RECHECK_AFTER`); at most 10 re-checks per poll, oldest first, about ten
  queries each. A card whose wording and buttons haven't changed is never
  rewritten.
- Errors back off by doubling, up to 10 minutes. 401/403 stops polling (signed
  out). **404 stops polling too**, so `banner.js` can ship before the API does.

### Rollback

- **Cards only:** redeploy the previous `banner.js` with the same `scp` line as
  above. No rebuild, no restart; the old script never calls `/api/pmo/`.
- **Quiet the guide but keep the cards:** set `PMO_GUIDE_ENABLED=0` for the API
  services and restart them. No new nudges are raised, and the list returns only
  the explanations of refusals the gate enforces, so a refused save still says why.
  With no auto-fill left, an `enforce` workspace then also refuses starting
  unowned work and adding undated work to a cycle; to relax it, set its
  `work_gate` to `guide` or `off`.
- **API:** the endpoints are additive and nothing else calls them; the image
  rollback tag from "Deploying a change" covers them. There are no new tables for
  this step.

### Design notes (cards)

- Built with `createElement` + `textContent` only; no `innerHTML`, no external
  dependencies. Button URLs are followed only when they are same-origin paths
  (`/…`, not `//…`); otherwise the card falls back to the nudge's own link, or none.
- At most 3 cards show, with an "N more" toggle. Notices ("info") are quiet and fold
  to their title after 8s. A card is never redrawn while someone is using it
  (button pending, form open, or focus inside).
- Keyboard: every control is a real `<button>`/`<input>`; Escape closes an open form
  (focus returns to its button), then minimizes the stack to a "PMO · N things to
  look at" pill. New cards are announced through a polite `aria-live` region, once
  per tab session.
- "Add dates and deliverable" (`set_project_setup`) opens an inline form: start
  date, end date, deliverable. The end date may not be before the start.
- Follows Plane's light/dark theme (`data-theme` on `<html>`, else the system
  setting), and animation is only used when `prefers-reduced-motion` allows it.
