// Fork addition: browser smoke test for the guide cards in ../banner.js.
//
// Loads the script into a blank page on a fake origin, answers every API call with page.route,
// and checks the cards render, keep user text as text, are reachable by keyboard, post the right
// payloads, fold away on Escape, follow the theme, and stop when the person is signed out.
// Needs Node and Playwright with Chromium (no other setup, no server):
//
//   node deploy/pmo-banner/smoke/guide-cards.smoke.js [banner.js] [screenshot.png]
//
// Prints one "ok"/"FAIL" line per check and exits non-zero on any failure.
const fs = require("fs");
const os = require("os");
const path = require("path");
const { chromium } = require("playwright");

const BANNER = process.argv[2] || path.join(__dirname, "../banner.js");
const SHOT = process.argv[3] || path.join(os.tmpdir(), "guide-cards.png");
const ORIGIN = "http://pmo.test";

const NUDGES = [
  {
    id: "11111111-1111-4111-8111-111111111111", kind: "gate", level: "action",
    title: "ACM-12 · <img src=x onerror=window.__pwned=1> Launch page copy",
    message: "It's in progress, but it can't count yet: it has no due date.",
    actions: [
      { id: "set_due", label: "Today", value: "2026-12-20" },
      { id: "set_due", label: "Tomorrow", value: "2026-12-21" },
      { id: "set_due", label: "Friday", value: "2026-12-25" },
      { id: "open", label: "Open", url: "/acme/projects/p1/issues/i1" },
    ],
    url: "/acme/projects/p1/issues/i1", created_at: "2026-12-20T10:00:00Z", seen: false,
  },
  {
    id: "22222222-2222-4222-8222-222222222222", kind: "project_setup", level: "action",
    title: "Nova Website needs a start date, an end date and a deliverable",
    message: "Every project has a single owner, a start and end date, and a concrete deliverable that says when it's done.",
    actions: [{ id: "set_project_setup", label: "Save", form: { start_date: "", target_date: "", deliverable: "" } }],
    url: "/nova/projects/p2/issues", created_at: "2026-12-20T09:00:00Z", seen: false,
  },
  {
    id: "33333333-3333-4333-8333-333333333333", kind: "autofix", level: "info",
    title: "ACM-9 is yours now",
    message: "You started it and nobody owned it, so you do — whoever starts the work owns it.",
    actions: [{ id: "open", label: "Open", url: "javascript:alert(1)" }],
    url: "//evil.example/x", created_at: "2026-12-20T08:00:00Z", seen: true,
  },
];

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  const posts = [];
  let nudges = NUDGES.slice();
  let listCalls = 0;
  page.on("pageerror", (e) => { console.error("PAGE ERROR", e); process.exitCode = 1; });

  await page.route(ORIGIN + "/**", async (route) => {
    const url = new URL(route.request().url());
    const json = (body, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (url.pathname === "/pmo-banner/banner.js") {
      return route.fulfill({ contentType: "text/javascript", body: fs.readFileSync(BANNER, "utf8") });
    }
    if (url.pathname === "/api/announcements/") return json([]);
    if (url.pathname === "/api/pmo/nudges/") { listCalls++; return json({ nudges, open: nudges.length, poll_seconds: 30 }); }
    const m = url.pathname.match(/^\/api\/pmo\/nudges\/([^/]+)\/(act|dismiss)\/$/);
    if (m && route.request().method() === "POST") {
      const body = JSON.parse(route.request().postData() || "{}");
      posts.push({ id: m[1], kind: m[2], body, type: route.request().headers()["content-type"] });
      if (m[2] === "dismiss") { nudges = nudges.filter((n) => n.id !== m[1]); return json({ ok: true, message: "Okay — the PMO will ask again in a few days." }); }
      if (body.action === "set_due") { nudges = nudges.filter((n) => n.id !== m[1]); return json({ ok: true, message: "ACM-12 is due Fri 25 Dec." }); }
      if (body.action === "set_project_setup") return json({ error: "Only the project's owner or an admin can set this." }, 403);
      return json({ error: "That isn't one of this nudge's options." }, 400);
    }
    return route.fulfill({
      contentType: "text/html",
      body: '<!doctype html><html data-theme="light"><head><meta charset="utf-8"><title>Plane</title></head><body style="margin:0;font-family:sans-serif">' +
        '<div class="desktop-app-container" style="padding:24px"><h1>Acme · Work items</h1><p>Plane would be here.</p>' +
        '<button id="plane-button">A Plane button</button></div>' +
        '<script src="/pmo-banner/banner.js"></script></body></html>',
    });
  });

  const check = (ok, what) => { console.log((ok ? "ok   " : "FAIL ") + what); if (!ok) process.exitCode = 1; };

  await page.goto(ORIGIN + "/acme/projects/p1/issues");
  await page.waitForSelector("#pmo-guide-host >> article.card");
  const cards = page.locator("#pmo-guide-host article.card");
  check((await cards.count()) === 3, "three cards render");
  const firstTitle = await page.locator("#pmo-guide-host article.card h2").first().textContent();
  check(firstTitle.includes("<img src=x"), "user text shows as text: " + firstTitle);
  check(await page.evaluate(() => !window.__pwned), "no markup from the server ran");
  check((await page.locator("#pmo-guide-host img").count()) === 0, "no element was created from a title");
  check((await page.locator("#pmo-guide-host article.card.info button:has-text('Open')").count()) === 0,
    "a non-path URL is never offered as a link");
  check(await page.evaluate(() => document.getElementById("pmo-guide-host").shadowRoot.querySelector("[aria-live=polite]") !== null),
    "an aria-live=polite region exists");

  // keyboard: Tab from the page reaches the card buttons, and focus is visible
  await page.focus("#plane-button");
  let reached = false;
  for (let i = 0; i < 6 && !reached; i++) {
    await page.keyboard.press("Tab");
    reached = await page.evaluate(() => {
      const root = document.getElementById("pmo-guide-host").shadowRoot;
      const a = root.activeElement;
      return !!(a && a.tagName === "BUTTON" && getComputedStyle(a).outlineStyle !== "none");
    });
  }
  check(reached, "card buttons are reachable with Tab and show a focus ring");
  await page.screenshot({ path: SHOT });

  // the inline project form: Save posts the value as an object; a refusal is explained
  await page.locator("#pmo-guide-host button:has-text('Add dates and deliverable')").click();
  await page.locator("#pmo-guide-host form.setup input[type=date]").first().fill("2027-01-04");
  await page.locator("#pmo-guide-host form.setup input[type=date]").nth(1).fill("2027-02-26");
  await page.locator("#pmo-guide-host form.setup input[type=text]").fill("The new booking site, live");
  await page.screenshot({ path: SHOT.replace(/\.png$/, "-form.png") });
  await page.locator("#pmo-guide-host form.setup button[type=submit]").click();
  await page.waitForSelector("#pmo-guide-host .status.error");
  const setup = posts.find((p) => p.body.action === "set_project_setup");
  check(setup && setup.body.value.start_date === "2027-01-04" && setup.body.value.deliverable === "The new booking site, live",
    "the form posts {start_date, target_date, deliverable}");
  check(setup && /application\/json/.test(setup.type), "posts are JSON");
  check((await page.locator("#pmo-guide-host .status.error").textContent()).includes("Only the project's owner"),
    "a refusal shows the server's plain words");

  // a one-click fix: Friday → posts the offered value, shows the message, the card goes
  await page.locator("#pmo-guide-host button:has-text('Friday')").click();
  await page.waitForSelector("#pmo-guide-host .status:not(.error)");
  const due = posts.find((p) => p.body.action === "set_due");
  check(due && due.body.value === "2026-12-25" && due.id === NUDGES[0].id, "Friday posts set_due with its date");
  await page.waitForFunction(() => document.getElementById("pmo-guide-host").shadowRoot.querySelectorAll("article.card").length === 2, null, { timeout: 5000 });
  check(true, "the settled card leaves after the refresh");

  // Escape folds the stack into one pill; the pill brings it back
  await page.locator("#pmo-guide-host form.setup input[type=text]").focus();
  await page.keyboard.press("Escape");
  check((await page.locator("#pmo-guide-host form.setup").count()) === 0, "Escape in the form closes the form first");
  check(await page.evaluate(() => document.getElementById("pmo-guide-host").shadowRoot.activeElement.textContent) === "Add dates and deliverable",
    "and focus returns to the button that opened it");
  await page.keyboard.press("Escape");
  check(await page.locator("#pmo-guide-host .pill").isVisible(), "Escape again folds the cards into a pill");
  check(!(await page.locator("#pmo-guide-host .cards").isVisible()), "the cards are hidden while folded");
  await page.locator("#pmo-guide-host .pill").click();
  check(await page.locator("#pmo-guide-host .cards").isVisible(), "the pill opens them again");

  // SPA navigation triggers a poll a few seconds later
  const before = listCalls;
  await page.evaluate(() => history.pushState({}, "", "/acme/projects/p1/cycles"));
  await page.waitForTimeout(4600);
  check(listCalls === before + 1, "an in-app navigation polls once (" + (listCalls - before) + ")");

  // dark theme follows Plane's data-theme
  await page.evaluate(() => document.documentElement.setAttribute("data-theme", "dark"));
  await page.evaluate(() => { document.body.style.background = "#121212"; document.body.style.color = "#ddd"; });
  check((await page.evaluate(() => document.getElementById("pmo-guide-host").className)) === "dark", "dark theme applied");
  await page.screenshot({ path: SHOT.replace(/\.png$/, "-dark.png") });

  // signed out: polling stops and the cards go
  await page.unroute(ORIGIN + "/**");
  await page.route(ORIGIN + "/api/**", (route) => route.fulfill({ status: 401, contentType: "application/json", body: "{}" }));
  await page.evaluate(() => history.pushState({}, "", "/sign-in"));
  await page.waitForTimeout(4600);
  check((await page.evaluate(() => window.__pmoGuide.state)) === "signed-out", "a 401 stops the guide");
  check(!(await page.locator("#pmo-guide-host article.card").count()), "and clears its cards");

  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
