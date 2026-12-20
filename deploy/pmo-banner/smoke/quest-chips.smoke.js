// Fork addition: browser smoke test for the Quest Board's PMO chips (../quest/index.html).
//
// Serves the page with a mocked /api/my-backlog/ and checks the chips and the one-click due date.
//
//   node deploy/pmo-banner/smoke/quest-chips.smoke.js [index.html] [screenshot.png]
const fs = require("fs");
const os = require("os");
const path = require("path");
const { chromium } = require("playwright");
const PAGE = process.argv[2] || path.join(__dirname, "../quest/index.html");
const SHOT = process.argv[3] || path.join(os.tmpdir(), "quest-chips.png");
const ORIGIN = "http://pmo.test";

function quest(id, title, needs, extra) {
  return Object.assign({
    id, ref: "ACM-" + id.slice(0, 2), title, priority: "medium", state: "In Progress", workspace: "acme",
    workspace_name: "Acme", project: "Website", due: null, overdue_days: 0, hours: 0, timebox_options: [],
    reward_xp: 10, score: 50, url: "/acme/projects/p/issues/" + id, pmo_needs: needs, cycle_end: null,
  }, extra || {});
}

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1000, height: 900 } });
  const posts = [];
  page.on("pageerror", (e) => { console.error("PAGE ERROR", e); process.exitCode = 1; });
  const today = new Date();
  const iso = (d) => d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
  const cycleEnd = iso(new Date(today.getFullYear(), today.getMonth(), today.getDate() + 9));
  const board = {
    player: "Alex Lead", level: 3, xp_total: 400, xp_into_level: 40, xp_for_next: 240, streak_days: 2,
    completed_today: 1, completed_this_week: 4, completed_all_time: 30, open_total: 3, overdue_total: 0,
    boss: null, active_block: null, block_choices: [30, 50, 90], blocks_today: 0, focus_minutes_today: 0,
    calendar: null, viewing: null,
    quests: [
      quest("11aa", "Launch page <b>copy</b>", [{ code: "no_due_date", text: "it has no due date" }], { cycle_end: cycleEnd }),
      quest("22bb", "Booking flow QA", [{ code: "many_assignees", text: "it has 2 owners, and work needs exactly one", count: 2 }],
        { due: iso(today) }),
      quest("33cc", "Draft notes", [{ code: "not_in_portfolio", text: "it sits in a personal workspace, not in a Portfolio" }]),
      quest("44dd", "Quiet item", []),
    ],
  };
  await page.route(ORIGIN + "/**", async (route) => {
    const url = new URL(route.request().url());
    const json = (b, s = 200) => route.fulfill({ status: s, contentType: "application/json", body: JSON.stringify(b) });
    if (url.pathname === "/api/my-backlog/") return json(board);
    const m = url.pathname.match(/^\/api\/my-backlog\/([^/]+)\/due\/$/);
    if (m) {
      const body = JSON.parse(route.request().postData());
      posts.push({ id: m[1], body });
      board.quests[0].pmo_needs = []; board.quests[0].due = body.date;
      return json({ ok: true, due: body.date, message: "ACM-11 is due " + body.date + "." });
    }
    return route.fulfill({ contentType: "text/html", body: fs.readFileSync(PAGE, "utf8") });
  });
  const check = (ok, what) => { console.log((ok ? "ok   " : "FAIL ") + what); if (!ok) process.exitCode = 1; };

  await page.goto(ORIGIN + "/quest/");
  await page.waitForSelector(".needs");
  check((await page.locator(".q").first().locator(".t").textContent()) === "Launch page <b>copy</b>", "titles stay text");
  const picks = await page.locator(".q").first().locator("button.pick").allTextContents();
  check(picks[0] === "Today" && picks[1] === "Tomorrow" && picks.includes("End of cycle"), "quick picks: " + picks.join(", "));
  check((await page.locator("a.need").textContent()) === "2 owners \u2014 keep one", "the two-owner chip");
  check((await page.locator("a.need").getAttribute("href")) === "/acme/projects/p/issues/22bb", "links to the item");
  check((await page.locator(".need.quiet").textContent()) === "Not in a Portfolio", "the placement chip is informational");
  check((await page.locator(".q").nth(3).locator(".needs").count()) === 0, "nothing on a quest with no needs");
  await page.screenshot({ path: SHOT });

  await page.locator(".q").first().locator("button.pick", { hasText: "Tomorrow" }).click();
  await page.waitForFunction(() => document.querySelectorAll("button.pick").length === 0);
  const tomorrow = iso(new Date(today.getFullYear(), today.getMonth(), today.getDate() + 1));
  check(posts.length === 1 && posts[0].body.date === tomorrow && posts[0].id === "11aa", "Tomorrow posts " + tomorrow);
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
