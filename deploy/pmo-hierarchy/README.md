# PMO hierarchy: operator's guide

This is for the person who runs the PMO on this Plane fork. It explains the
hierarchy the PMO keeps, how it guides people at the moment they act, what they
will see, the settings, how to deploy it, and how to move an existing instance
onto the structure with one reviewed plan file.

The one idea behind all of it: **nobody should have to remember the rules.**
People don't keep first principles in mind while they work, so the system does
it for them. When someone starts an item, adds it to a cycle, or creates a
project or workspace, the PMO fills the gaps it safely can and asks for the
rest on the page they are already on. Each question has a one-click fix. If a
question is ignored, the daily steward asks again, and after a day the question
goes to the person's Plane inbox. Refusing a change outright ("enforce") is
something you switch on per workspace, once guiding has made the rules familiar.

Everything here is in the API and in the injected banner script. **Nothing
touches `apps/web`**, and no table Plane already has is changed.

Contents

1. [The hierarchy](#1-the-hierarchy)
2. [How the PMO guides people](#2-how-the-pmo-guides-people)
3. [Settings](#3-settings)
4. [Deploying](#4-deploying)
5. [Rolling out: the order](#5-rolling-out-the-order)
6. [The `pmo_hierarchy` command](#6-the-pmo_hierarchy-command)
7. [The plan file](#7-the-plan-file)
8. [Classifying a project at birth (`pmo_create`)](#8-classifying-a-project-at-birth-pmo_create)
9. [Dashboard / MCP connector](#9-dashboard--mcp-connector)
10. [Where this differs from the audit, and why](#10-where-this-differs-from-the-audit-and-why)
11. [Where things are](#11-where-things-are)

---

## 1. The hierarchy

    Portfolio → Program → Project / Ops Desk → Cycle → Work Item

These are the layers from the PMO Structural Audit (§3). Plane only has
workspaces, projects, cycles and work items. It has no Portfolio or Program, and
it can't tell a finite project from a recurring desk. So each layer is stored as
a typed fact in a side table (`apps/api/plane/db/models/pmo.py`). The rollup,
the entry gate, the steward and the dashboard all read the same facts.

| Layer | In Plane | Stored as | The rule |
|---|---|---|---|
| **Portfolio** | a workspace | `PortfolioProfile`, kind `portfolio` | One per client, venture or core function. Never one per person or per spelling of a name. It has an owner in leadership. |
| **Program** | 2+ projects in one portfolio | `Program` + `ProgramProject` | Create one only when two or more projects must succeed together for one outcome. It has a code (`AC`), a Program Lead, an outcome metric, a target date, a lead project, and one **anchor** item in the lead project that tracks the outcome itself. |
| **Project** | a Plane project | `ProjectProfile`, kind `project` | Finite: one owner (Plane's project lead), a start date, an end date, and a concrete deliverable that says when it's done. |
| **Ops Desk** | a Plane project | `ProjectProfile`, kind `ops` | Recurring work that is never "done". Kept out of every completion percentage. |
| **Cycle** | a Plane cycle | Plane's own | A program's projects run cycles on the same dates, named `<CODE>-S<n>` (`AC-S1`). |
| **Work Item** | a Plane work item | Plane's own | Enters active work only with **exactly one named owner**, an **explicit due date**, and in an **active Portfolio** ("No Orphan Work"). |

Other workspace kinds:

- **`personal`**: one person's scratchpad and private drafts. Never shared
  deliverables.
- **`intake`**: unsorted incoming work (an "Ad-Hoc Work" workspace). Items here
  get attached to a portfolio before they enter a cycle.
- **`template`**: starter boilerplate, tests and empty shells. Left out of every
  rollup.

A portfolio's status is `active`, `paused`, `killed` or `archived`. Only active
portfolios take new active work.

A duplicate workspace (a second spelling of the same client) is folded into its
canonical portfolio with `merged_into`. Plane can't move projects between
workspaces. So the fold is logical: from the day it is recorded, the rollup and
the entry gate treat the duplicate's work as the canonical portfolio's, and new
work is asked to go to the canonical one.

**An admin folder is not a layer.** "Invoices and Reports" or "Deliverables" is
a bucket, not a deliverable. It gets archived, but only once nothing live is
left inside it (see [folders](#folders)).

**Teams.** The five functional teams from the audit (§6.1) are Plane Teams in one
workspace, `PMO_TEAMS_WORKSPACE` (default `pmo`). They are Engineering,
Design/Brand, Content/Community, Growth/Outreach and Operations. Each has a lead
and members. The rollup uses them for capacity: hours due over the next working
week against 8h a day. People are never ranked.

**The three meetings** (audit §5) run from the rollup. Each decision is recorded
as a `Decision` row: who decided, what changed (`{field: [old, new]}`), and when.
Recording a decision also applies it, so a paused portfolio stops taking new
cycle work at once.

| Meeting | Decides about | Decisions |
|---|---|---|
| Portfolio Review (weekly) | a workspace | start, pause, resume, kill, archive, reallocate, reviewed |
| Program Sync (weekly) | a program | start, pause, resume, done, kill, retarget, reallocate, reviewed |
| Project / Cycle execution | a project | retarget, reallocate, reviewed |

A program is `done` only when its anchor item is completed. "Enough tickets
closed" is not the outcome.

---

## 2. How the PMO guides people

### The three modes

Each workspace runs the "No Orphan Work" gate in one of three modes. The mode is
set in `PortfolioProfile.work_gate`. `inherit` (the default) takes the instance
default, `PMO_WORK_GATE`, which is itself `guide` unless you change it.

| Mode | What happens when someone starts an item or puts it in a cycle |
|---|---|
| `off` | Nothing. No nudges and no auto-fills, and the steward stays quiet in that workspace. |
| `guide` (default) | Nothing is refused. Once the change is saved, the PMO fills the safe gaps and asks for the rest in a nudge. |
| `enforce` | As `guide`, plus a change that would leave a gap the PMO can't fill is refused with a message that says exactly what is missing. |

**Switching a workspace.** Put a one-line plan through `apply` (see
[§6](#6-the-pmo_hierarchy-command)):

    {"portfolios": [{"workspace": "acme", "work_gate": "enforce"}]}

(If the workspace isn't classified yet, add its `"kind"` too.) Use `"guide"` to go back, `"off"` to silence it, or `"inherit"` to follow the
instance default. Without a plan file, from the API container:

    python manage.py shell -c "from plane.db.models import PortfolioProfile as P; \
      P.objects.filter(workspace__slug='acme').update(work_gate='enforce')"

To change the default for every workspace that says `inherit`, set
`PMO_WORK_GATE` (see [§3](#3-settings)).

### What is filled in automatically, and why only this

| Gap | Filled with | Why it's safe |
|---|---|---|
| Someone starts an item nobody owns | the person who started it | Starting the work is claiming it. Only for a project member using Plane itself: never for an API key, a connector or the PMO's own commands, because a tool acting for a manager is not the person doing the work. |
| An item without a due date is put in a running or upcoming cycle | the cycle's last day | That is already the promise a cycle makes about its items. Skipped if the item starts after that day. |

Both say so in a quiet card ("ACM-12 is yours now", "Due Fri 15 Jan: the end of
AC-S1"), and both are recorded in the item's history like any other edit.

Some gaps are never filled, because any answer would be a guess: which of
several assignees really owns an item, a due date for an item that isn't in a
cycle, and which workspace the work belongs in. Plane can't move items between
workspaces. These are always asked, never filled.

Set `PMO_GUIDE_AUTOFIX=0` to turn the auto-fills off and ask instead.

### What people see

- **Cards in Plane, bottom right** (`deploy/pmo-banner/banner.js`, injected by
  nginx). Each card says what is missing and why, and has buttons that fix it:
  "Assign to me", "Only Sam", "Today / Tomorrow / Friday / End of cycle",
  "Finite project / Ops Desk", a small dates-and-deliverable form, "I own it",
  "It's done", "Add 2 matching cycles", "Fold into Acme", "Reviewed, no
  change". "Not now" snoozes a card for 3 days.
  - A card disappears by itself once the gap is fixed anywhere: in Plane's UI,
    through the API, or with its own button. Nobody has to close it.
  - The script polls about every 30 seconds while the tab is visible. Details
    are in `deploy/pmo-banner/README.md` ("Guide cards").
- **Chips on the Quest Board** (`deploy/pmo-banner/quest/index.html`). These
  show next to each active quest:
  - "No due date", with one-click Today / Tomorrow / Friday / End of cycle.
  - "N owners — keep one".
  - A quiet "Not in a Portfolio".
- **The Plane inbox, after a day.** If a card about a work item still needs an
  answer 24 hours later, the steward posts it once to that person's Plane inbox,
  as a note from the PMO on the item. `PMO_GUIDE_SENDER_EMAIL` names the account
  it comes from. Explanations of refusals are never posted.

Who is asked:

- **A gap on an item**: the person acting, if there is one. Otherwise the
  item's one owner, otherwise the project lead.
- **"What kind of project is this?"**: the person who can answer. That is the
  actor if they manage the project, otherwise its lead.
- **"What is this workspace?"**: the person acting if they're a workspace
  admin, otherwise the workspace's owner.
- **Program, portfolio and duplicate questions**: the Program Lead, the
  portfolio owner, or the PMO (instance) admins.

Each person only ever hears about their own gaps. Nothing ranks or compares
people.

The kinds of card:

| Card | Raised when | Settles when |
|---|---|---|
| gate | active work lacks one owner, a due date, or a place in an active Portfolio | the item has them, or is no longer active work |
| autofix (quiet) | the PMO filled a gap for you | fades after 48 hours |
| refused | `enforce` stopped a change | fades after 30 minutes (it only explains the toast) |
| cycle_gaps | more than 3 items joined a cycle at once with gaps: one summary card instead of many | every open item in the cycle passes |
| classify_project / project_setup | a project is unclassified, or is missing its owner, dates or deliverable | it's classified and complete |
| classify_workspace | a workspace isn't placed in the hierarchy (asked when it's created or work starts there; the steward asks about ones with real work) | it has a profile |
| silent / overdue | in progress with no update for 5+ days ("Still on it", "It's done", "Back to Todo") / open past its due date, with new dates to pick (steward) | any update / a new date or it's closed |
| program | an active program has structural gaps or cycles out of step (steward) | they're fixed |
| duplicates | two workspaces look like one client (steward, to PMO admins) | folded in, or marked "different clients" |
| portfolio / review | a portfolio has no owner, or a weekly review is more than a week old (steward) | an owner is named, or a decision is recorded |

### The daily steward

The guide asks at the moment someone acts. The steward is the second ask, for
the gaps that come up with nobody acting:

- an item that went quiet or slipped past its due date
- an upcoming cycle that started on its own
- a card nobody answered
- a project nobody classified, a portfolio with no owner, a review that stopped
  happening, two workspaces that are really one client

It runs once a day. Celery beat's `pmo-steward-daily` starts
`plane.bgtasks.pmo_guide_task.pmo_steward` at 23:07 UTC (see
`apps/api/plane/celery.py`). To run it by hand:

    python manage.py pmo_steward --dry-run      # what it would raise and post; changes nothing
    python manage.py pmo_steward                # do it now (safe at any time)
    python manage.py pmo_steward --cap 3        # at most 3 new cards per person this run
    python manage.py pmo_steward --today 2027-01-04 --dry-run   # preview "overdue" against another day

It prints a JSON summary: how many cards it raised (by kind), how many it held
back, and how many it posted to inboxes. With `--dry-run`, it also lists each
card and inbox post it would have made.

**Nobody wakes up to a wall of cards.** The steward raises at most 5 new cards
per person per run, most important first: gate, silent, overdue, project
questions, workspace questions, programs, duplicates, reviews. The rest wait
for tomorrow. A snoozed card stays snoozed, and the same gap never gets a second
card.

The steward stays quiet in workspaces whose mode is `off`, in template
workspaces, in killed or archived portfolios, and around Plane's own onboarding
seed items.

**For the first week after a rollout,** run `pmo_steward --dry-run` each morning
and read it. It is the quickest way to see where people are stuck.

### Enforce mode: what it refuses, and its rough edges

In an `enforce` workspace, these are refused:

- **Starting an item, or adding it to a running or upcoming cycle**, unless the
  item has exactly one owner and a due date and sits in an active Portfolio.
  - An unowned item started by a project member is not refused: the starter
    becomes its owner.
  - An undated item added to a cycle is not refused: it gets the cycle's last
    day.
- **An edit to active work that would open a gap it didn't have**: removing its
  only owner, adding a second owner, or clearing its due date. Old gaps on
  legacy items never block an edit.

The check runs on every way in: the app API, the public API, single and bulk
cycle adds, draft conversion, and the PMO's own `pmo_create` / `pmo_update`.

These are not checked, on purpose:

- carrying unfinished work into the next cycle at the end of a cycle
- accepting intake
- changing a state's group
- Plane's onboarding seed

Items that become active only because an upcoming cycle's start date passes are
caught by the steward.

Rough edges, all from Plane's web UI, which this fork does not rebuild:

- **The UI shows only a generic toast** ("Failed to update work item") for any
  refusal. A refusal also raises a "The PMO stopped that change" card with the
  exact reason, and the banner shows it within seconds. So keep the banner
  healthy before you enforce anywhere.
- **Quick-add inside a cycle creates the item first and adds it to the cycle in
  a second request.** If the add is refused, the new item exists outside the
  cycle. The card says why. Fix the gap, then add it again.
- **The cycle "add existing items" toast says "please try again."** Trying again
  won't help until the gap is fixed. The card says what the gap is.
- **A batch add is all or nothing.** The message lists each item that can't join
  and what it lacks, and nothing is added. So nothing is ever half-planned.

Switch one workspace to `enforce` at a time, and only after its people have
been seeing (and clearing) guide cards for a week.

---

## 3. Settings

Set these in `apps/api/.env` for the `api`, `worker` and `beat-worker` services,
then restart them. They are defined at the end of
`apps/api/plane/settings/common.py`.

| Setting | Default | What it does |
|---|---|---|
| `PMO_WORK_GATE` | `guide` | The gate mode (`off`, `guide`, `enforce`) for every workspace whose own `work_gate` is `inherit`. If this is `off`, the guide still runs in workspaces that opted in to `guide` or `enforce`. |
| `PMO_GUIDE_AUTOFIX` | `1` | `1`: the starter owns an unowned item, and an undated item in a cycle is due on the cycle's last day. `0`: ask instead. |
| `PMO_GUIDE_ENABLED` | `1` | The master switch for nudges and the steward. With `0`, no cards are raised, and the card list shows only explanations of `enforce` refusals, which still apply. |
| `PMO_GUIDE_DELAY_SECONDS` | `3` | How long after a write the guide looks at it. Plane saves an item's assignees just after the item itself, so an instant check would see an unowned item that is about to get its owner. |
| `PMO_TEAMS_WORKSPACE` | `pmo` | The slug of the workspace that holds the five Teams. |
| `PMO_GUIDE_SENDER_EMAIL` | empty | The account shown as the sender of the PMO's inbox notes, e.g. a `pmo@…` user. If empty, the note has no sender. |

The guide's work runs in the Celery worker
(`plane.bgtasks.pmo_guide_task`, listed in `CELERY_IMPORTS`), a few seconds after
each change is saved. Anything that goes wrong in the guide is logged and
swallowed, so it can never turn a saved change into an error. If the worker is
down, the cards wait until it's back.

---

## 4. Deploying

The PMO adds one migration, `db/0130_pmo_hierarchy`. **It only creates new
tables** (`pmo_portfolio_profiles`, `pmo_programs`, `pmo_program_projects`,
`pmo_project_profiles`, `pmo_decisions`, `pmo_nudges`). But their foreign keys
take a brief lock on the tables they point at: `workspaces`, `projects`,
`issues` and `users`. That lock blocks writes, not reads.

On a busy instance, a lock that has to wait behind a long transaction would hold
up every write queued behind it. So apply the migration at a quiet time, with a
5-second lock timeout. If the lock isn't free within 5 seconds, the migration
gives up and rolls back cleanly, and you run it again a minute later.

    # keep a way back
    docker tag plane-api:latest plane-api:rollback-$(date +%Y%m%d)

    # rebuild only the Python services (never a bare `docker compose build`: see deploy/pmo-banner/README.md)
    docker compose build api worker beat-worker

    # at a quiet time: the new tables only, giving up after 5 s rather than queueing writes
    docker compose run --rm --no-deps -e PGOPTIONS="-c lock_timeout=5s" \
      api python manage.py migrate db 0130_pmo_hierarchy

    docker compose up -d api worker beat-worker

`PGOPTIONS` is read by libpq, so every statement in that run has
`SET lock_timeout = '5s'`. If your database sits behind a pooler that refuses
startup options, apply the SQL by hand instead:

    docker compose run --rm --no-deps api python manage.py sqlmigrate db 0130_pmo_hierarchy > 0130.sql
    psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -c "SET lock_timeout = '5s'" -f 0130.sql
    docker compose run --rm --no-deps api python manage.py migrate db 0130_pmo_hierarchy --fake

The beat service picks up the daily steward on restart. The banner script
(`banner.js`) and the Quest Board are static files. Deploy them as described in
`deploy/pmo-banner/README.md`. They stop polling on a 404, so they can ship
before or after the API.

**Rollback.**

- To quiet the guide and keep everything else: set `PMO_GUIDE_ENABLED=0` and
  restart.
- To stop refusals: set the workspace back to `guide`.
- For the code itself: run the rollback image tag. The new tables can stay.
  Nothing in Plane reads them, and Plane's own tables were never changed.

---

## 5. Rolling out: the order

1. **Audit.** Get today's numbers.

       python manage.py pmo_hierarchy audit > audit-before.txt

2. **Suggest.** Write a draft plan from the data.

       python manage.py pmo_hierarchy suggest > plan.json

3. **Edit the plan, privately.** Fill in every `_todo`, check every `_check`,
   delete what's wrong, and move the programs you agree with from
   `_programs_to_consider` into `programs`.
   - **Never commit the real plan.** This repository is public, and the plan
     names real clients and people. Keep it on the server or in a private place.
   - `plan.example.json` shows the shape, with made-up names.
4. **Dry-run it.** Nothing is saved. Read every line. Fix the plan and run again
   until there are no problems and nothing surprises you.

       python manage.py pmo_hierarchy apply plan.json --actor you@example.com

5. **Commit it.** Running it twice is safe: the second run changes nothing.

       python manage.py pmo_hierarchy apply plan.json --actor you@example.com --commit

6. **Watch the steward for a week.** Every workspace is in `guide` mode. Run
   `pmo_steward --dry-run` each morning and `audit` each week. The unassigned
   and gate-conformance numbers should move.
7. **Enforce, one workspace at a time.** Start with a workspace whose people
   have cleared their cards. Switch it with a one-line plan (`work_gate`), and
   go back to `guide` if it hurts.

To pilot first (audit §6.3), scope steps 1–2 with `--workspace <slug>`. Then
apply a plan that names only the pilot workspaces.

The commands run inside the API container, for example
`docker compose exec api python manage.py pmo_hierarchy audit`. To give the
container a plan file, use `docker compose cp plan.json api:/tmp/plan.json`.
Delete it afterwards.

---

## 6. The `pmo_hierarchy` command

    python manage.py pmo_hierarchy audit   [--workspace <slug>] [--json]
    python manage.py pmo_hierarchy suggest [--workspace <slug>]
    python manage.py pmo_hierarchy apply <plan.json> --actor <email or display name> [--commit] [--json]

`--workspace` takes the workspace's slug. It includes any duplicates already
folded into that workspace. A misspelt slug is refused, with the nearest real
slugs listed.

### audit

This recomputes the PMO Structural Audit from live data. It reads the way the
entry gate and the rollup read, and it reuses the rollup itself, so a number
here is the number on the dashboard. It writes nothing.

| Section | What's in it |
|---|---|
| 1 Baseline | Workspaces, projects (and archived), accounts, teams, programs. Work items: total, open, in progress, overdue, silent 5+ days, unassigned open (and %), open without a due date. Estimate coverage of open work. Ad-hoc intake open / overdue / total. The same numbers with starter templates and closed workspaces left out (`without_noise`). |
| 2 Sprawl | Duplicate clusters, each with a suggested canonical workspace. Starter-template workspaces (only Plane's seed items). Starter projects left inside real workspaces. Empty shells. Workspaces named after a person. |
| 3 Classification | Counts by kind. Unclassified workspaces and projects, each with a suggestion and the reason. Projects whose names look like admin folders. |
| 4 Entry gate | How much active work passes "No Orphan Work", overall and per portfolio. Which mode each workspace is in. |
| 5 Programs | Each program and what is wrong with it. |
| 6 Teams | Core teams still to create, portfolios no team member works in, and how many people have more hours due than the week holds. A count, never names. |
| 7 Archived | Open items still sitting in archived projects, which no board shows. |

The default is plain text, with each list capped. `--json` gives everything,
with these top-level keys: `generated_at`, `today`, `scope`, `baseline`,
`sprawl`, `classification`, `gate`, `programs`, `teams`, `archived_open`.

### suggest

This prints a **draft** plan as JSON, in the same schema `apply` takes. Every
entry is a guess from names and counts, for a person to check:

- `_why`: why it is suggested.
- `_todo`: what only a person can supply, such as an owner, dates, a
  deliverable or an outcome.
- `_check`: what to confirm before applying, such as "the names are only
  similar" or "2 open items inside".
- **Programs** are listed under `_programs_to_consider`, from projects that
  already share a `[CODE]` prefix, and are not applied as they stand. Only a
  person knows a program's outcome, lead and anchor.
- **Teams** that are missing are listed with a `_todo` for their lead and
  members. If the teams workspace doesn't exist yet, they are set aside under
  `_teams_to_create`.
- **The teams workspace itself** is left out (`_left_out`) while it holds no
  work. It is the PMO's own, not an empty shell.

Keys starting with `_` are notes and are ignored by `apply`. The draft dry-runs
as it is.

### apply

This applies a plan file (§7).

- **A dry run unless `--commit`.** The dry run makes every change inside one
  database transaction, prints them, and rolls everything back. The real run is
  the same code, so what the dry run shows is what will happen. Anything that
  leaves the database (item history, the guide's follow-ups) is sent only after
  a real run commits.
- **Every problem is reported at once.** Each entry is tried on its own, so one
  bad entry doesn't hide the next. If there is any problem, nothing is saved,
  and the command exits non-zero with "The plan has N problems; nothing was
  saved."
- **Declarative and idempotent.** The plan says how things should be. Applying
  it again changes nothing, so you can finish a half-done rollout by running the
  same file again. Entries with nothing to do are listed as "unchanged".
- **Strict about people.** A name or email that matches nobody, or more than
  one person, stops the plan with the nearest matches listed. Use an email
  address, a display name, or "First Last". Only active, human accounts count.
- **`--actor` is you.** Everything saved is attributed to you: created and
  updated by, the decisions' `decided_by`, the items' history. Run it as a PMO
  (instance) admin, because the `decisions` section uses the same permissions
  as the review meetings. The run acts as a manager using a tool. It never makes
  you the owner of anything by accident.
- **`--json`** prints the report as JSON: `changes`, `unchanged`, `refused`
  (with `open_items` for folders), `notes`, `errors` and a `summary`.

A dry run reads like this:

    PMO hierarchy plan plan.json · DRY RUN — nothing was saved
    Acting as Olive <you@example.com>

    Portfolios
      acme: classify: kind portfolio, owner Alex Lead, work gate guide, notes
      alex: classify: kind personal, notes
      acme-co: classify: kind portfolio, notes, folded into acme
      acme-co: records a "merge" decision

    Projects and ops desks
      acme/WEB: classify: finite project, starts 04 Jan 2027, ends 26 Mar 2027, deliverable set
      acme/WEB: lead nobody → Alex Lead
      acme/OPS: classify: ops desk
      acme/ADMIN: NOT DONE — not archived: 2 open items still inside (ADMIN-1, ADMIN-2). Move or
        close them, or add "force": true to archive it with them inside.

    Programs
      acme/[AC]: create: name "Acme booking launch", outcome, outcome metric, Program Lead Alex Lead, …
      acme/[AC]: create anchor WEB-4 "All booking channels live: first real booking confirmed",
        owned by Alex Lead, due 26 Mar 2027
      acme/[AC]: renames "Booking Site" → "[AC] Booking Site"
      acme/[AC]: create cycle AC-S1 in WEB, 04 Jan–17 Jan 2027
      acme/[AC]: create cycle AC-S1 in GMB, 04 Jan–17 Jan 2027
      acme/[AC]: milestone: GMB-2 blocked by WEB-3
    …
    39 change(s), 0 unchanged, 1 not done. Dry run: rolled back. Add --commit to make these changes.

---

## 7. The plan file

The plan is one JSON object with five lists. Each list is optional, and so is
each optional field. **A field you leave out is left as it is**, so a plan can
say just one thing:

```json
{"portfolios": [{"workspace": "acme", "work_gate": "enforce"}]}
```

Sections run in this order: portfolios, projects, teams, programs, decisions.
Portfolios that fold into another run after the standing ones, so a duplicate
can fold into a portfolio the same plan classifies.

Workspaces are named by slug (the part of the address after the domain), or by
their exact name when only one workspace has it. Projects are named by
identifier (`WEB`), or by their exact name. Prefer identifiers: they never
change. Work items are named by reference (`WEB-12`). Dates are `YYYY-MM-DD`.
Any key starting with `_` is a note and is ignored, so keep your reasons in
`_why`.

A complete generic example is in `plan.example.json`. It has:

- an Acme portfolio
- an `AC` program of two projects, with an anchor, a synchronized cycle and a
  milestone
- an ops desk
- an admin folder to archive
- a personal workspace
- a duplicate "Acme Co" folded into Acme
- the five teams
- a review decision

### portfolios

`{workspace, kind, status?, owner?, merged_into?, work_gate?, notes?}`

| Field | Meaning |
|---|---|
| `workspace` | Required. The slug. |
| `kind` | `portfolio`, `personal`, `intake` or `template`. Required the first time a workspace is classified, unless `merged_into` is given (a duplicate is a portfolio). |
| `status` | `active`, `paused`, `killed` or `archived`. A change is recorded as a decision (pause, kill, archive, resume or start), with `notes` as its note, and counts as a review. |
| `owner` | The portfolio's owner in leadership. You get a note if they aren't a member of the workspace. |
| `merged_into` | The slug of the canonical portfolio this duplicate folds into. That portfolio must be classified as a standing (active or paused) `portfolio`, and not itself folded. A fold is recorded as a `merge` decision, and anything already folded into this workspace is re-pointed to the canonical one. `"merged_into": null` unfolds it, also recorded. |
| `work_gate` | `inherit`, `off`, `guide` or `enforce` (§2). |
| `notes` | Free text, kept on the profile. |

### projects

`{workspace, project, kind, lead?, start_date?, target_date?, deliverable?, archive?, force?}`

| Field | Meaning |
|---|---|
| `workspace`, `project` | Required. The project's identifier, or its exact name. |
| `kind` | `project` (finite), `ops` (a recurring desk) or `folder` (an admin bucket to archive). |
| `lead` | The project's single owner. Set as Plane's project lead, and made a project admin if they aren't one already. They must already be a member of the workspace. |
| `start_date`, `target_date`, `deliverable` | A finite project's dates and what has to exist for it to be done. An ops desk needs none of them. |
| `archive` | `true` archives the project, under the same rule as a folder. |
| `force` | `true` archives a folder even with open items inside. This entry only. |

<a id="folders"></a>**Folders never hide live work.**

- A folder (or `archive: true`) is archived only when it holds no open items.
- Otherwise it is **not done**, and the open items are listed by reference
  (`ADMIN-1, ADMIN-2`). Move or close them, or add `"force": true` to that entry.
- A forced archive still lists the items, in the report and in the `archive`
  decision it records.
- Archiving removes the project from people's favourites, as Plane's own
  archive does.
- A finite project that is still missing its lead, dates or deliverable gets a
  note. The PMO will ask its lead.

### programs

`{workspace, code, name, outcome?, outcome_metric?, owner?, start_date?, target_date?, cycle_days?, lead_project, projects, anchor, cycle?, prefix_names?, milestones?}`

| Field | Meaning |
|---|---|
| `workspace` | The portfolio it lives in. Classify it as a portfolio first, in the same plan or before. |
| `code` | 1–12 letters or digits, e.g. `AC`. It names the cycles (`AC-S1`) and the name prefix (`[AC] …`). |
| `name`, `outcome`, `outcome_metric` | What it is, the business outcome, and what proves the outcome happened. A new program needs a `name`. |
| `owner` | The Program Lead. |
| `start_date`, `target_date`, `cycle_days` | `cycle_days` is the shared sprint length (1–90). |
| `projects` | The **whole** list of the program's projects: 2 or more that must succeed together. A project you leave off is taken out. A project belongs to at most one program, and the plan says so if another program has it. Moving a project between two programs in one plan works. Projects in a duplicate folded into the portfolio can be named as `{"workspace": "acme-co", "project": "WEB"}`. |
| `lead_project` | One of `projects`: the one that holds the anchor. |
| `anchor` | The one item that tracks the outcome itself. Use `{"ref": "WEB-12"}` for an existing item in the lead project, or `{"create": {"title": "…"}}`. A created anchor: is made once in the lead project (never a second one); gets the **Program Lead as its one owner** (made a project member if needed); is **due on the program's target date**, so it is not orphan work itself (it therefore needs `owner` and `target_date`); and is recorded in the item's history. |
| `cycle` | `{"start": "2027-01-04", "end": "2027-01-17"}`, in local dates. Creates one cycle on those dates in every program project, lead project first, named `<CODE>-S<n>` (the lead project's number, where it is free). A project that already has a cycle on exactly those dates is left alone. A project with a cycle that *overlaps* them gets none, and the report says which cycle is in the way. The project's cycle view is turned on. |
| `prefix_names` | `true` renames each program project to `[CODE] Name`, so Plane's own UI, which only shows names, shows the program. Idempotent. An old code-like prefix (`[A C]`, `[AC-2]`) is replaced. Words in brackets (`[Draft]`) are kept. |
| `milestones` | `[{"blocked": "GMB-2", "by": "WEB-3"}]`. A handoff between two program projects, recorded as Plane's "blocked by" relation on the blocked item, once. Items that are already related some other way are reported, not changed. |

Fewer than two projects, or an ops desk inside a program, gets a note. The
rollup flags both.

### teams

`{name, lead?, members?}`

These are created in the `PMO_TEAMS_WORKSPACE` workspace, which must exist.
Create it in Plane first. The name is matched case-insensitively. When `members`
is given, it is the **whole** team: anyone not listed is removed. The lead is
always a member, with the role "lead".

### decisions

`{workspace | program, kind, note, target_date?}`

These are recorded exactly as the review meetings record them, with the same
checks and effects. `program` is the program's code; add `workspace` if two
portfolios use the same code. Kinds are as in [§1](#1-the-hierarchy), and
`reallocate` needs a note. A decision with the same kind and note already on
record is not recorded twice. A decision that changes nothing ("already paused")
is skipped.

---

## 8. Classifying a project at birth (`pmo_create`)

The dashboard's and the connector's `create_project` call
`python manage.py pmo_create --kind project --payload '<json>'`. The payload can
now place the project in the hierarchy the moment it exists:

    {"workspace": "acme", "name": "Booking Site", "lead": "lead@example.com",
     "kind": "project", "start_date": "2027-01-04", "target_date": "2027-03-26",
     "deliverable": "The booking site takes a real booking."}

- **`kind`** is `project` or `ops`. It is saved as the project's
  `ProjectProfile` in the same step.
  - `folder` is refused: an admin bucket shouldn't be created at all.
  - Dates or a deliverable without `kind` are refused too.
  - Both refusals happen before anything is created.
- **Without `kind`**, the project is created unclassified, exactly as before,
  and the PMO asks its creator what it is.
- **With `kind` but something missing** (an owner, dates, the deliverable), the
  lead (or the creator) gets a card asking for it straight away, while they
  still remember the answers.
- **The output keeps every key it had.** It adds `project_kind`, `start_date`,
  `target_date`, `deliverable`, and `pmo_needs`: the list of what the PMO will
  still ask for, empty when nothing is missing.

---

## 9. Dashboard / MCP connector

The server-side connector (`pmo_mcp.py`) is not in this repository. These are
the tools it should offer and the endpoints behind them. All use an API key in
the `X-Api-Key` header, with the public API's usual rate limit. A key issued for
one workspace sees only that workspace. A key without one sees what its owner
would see signed in, so use a PMO admin's key for the whole instance.

| Tool | Endpoint | Notes |
|---|---|---|
| `get_hierarchy(workspace?)` | `GET /api/v1/pmo/hierarchy/[?workspace=<slug>]` | The full rollup: `baseline`, `portfolios[]`, `outside_portfolios[]`, `closed[]`, `programs[]`, `projects[]`, `teams[]`, `team_coverage`, `ad_hoc`, each with its `problems`. On the whole instance this is about 1 MB, so pass `workspace` when the question is about one client, and hand the model the parts it needs. Unknown or invisible slug: `404 {"error"}`. |
| `record_decision(...)` | `POST /api/v1/pmo/decisions/` | Body: `{kind, note?, target_date?, status?, portfolio_kind?}` plus exactly one of `workspace` (slug), `program` (id) or `project` (id). `201 {"message", "decision"}`. Errors are `{"error": "<plain sentence>"}` with 400 (bad input, or "done" while the anchor item is still open), 403 (not allowed), 404 (not visible) or 409 (nothing would change: "already paused"). **Relay the `error` sentence unchanged**: it already says what to do. |
| `list_decisions(...)` | `GET /api/v1/pmo/decisions/[?workspace=&program=&limit=]` | `{"results": [decision…]}`, newest first, up to 200. |

The session-auth twins (`/api/pmo/hierarchy/`, `/api/pmo/decisions/`) answer the
same, for the dashboard's own pages.

**`get_overview` must keep ops desks out of completion %.** A desk is never done,
and averaging it in drags finite projects down. In SQL, join
`pmo_project_profiles` and drop `kind = 'ops'`:

```python
# pmo_mcp.py (sketch): the two hierarchy tools, and completion % without ops desks
import os

import requests

PLANE_URL = os.environ["PLANE_URL"].rstrip("/")
HEADERS = {"X-Api-Key": os.environ["PLANE_API_KEY"]}


def _call(method, path, **kwargs):
    response = requests.request(method, f"{PLANE_URL}{path}", headers=HEADERS, timeout=30, **kwargs)
    body = response.json() if response.content else {}
    if response.status_code >= 400:
        return {"error": body.get("error") or f"HTTP {response.status_code}"}  # already a plain sentence
    return body


def get_hierarchy(workspace=None):
    return _call("GET", "/api/v1/pmo/hierarchy/", params={"workspace": workspace} if workspace else None)


def record_decision(kind, note="", workspace=None, program=None, project=None, target_date=None):
    about = {"workspace": workspace, "program": program, "project": project, "target_date": target_date}
    return _call("POST", "/api/v1/pmo/decisions/", json={"kind": kind, "note": note, **{k: v for k, v in about.items() if v}})


OVERVIEW_COMPLETION_SQL = """
SELECT w.slug,
       round(100.0 * count(*) FILTER (WHERE s."group" = 'completed')
             / nullif(count(*) FILTER (WHERE s."group" <> 'cancelled'), 0)) AS completion_pct
FROM issues i
JOIN states s     ON s.id = i.state_id
JOIN projects p   ON p.id = i.project_id AND p.deleted_at IS NULL AND p.archived_at IS NULL
JOIN workspaces w ON w.id = p.workspace_id
LEFT JOIN pmo_project_profiles pp ON pp.project_id = p.id AND pp.deleted_at IS NULL
WHERE i.deleted_at IS NULL AND i.archived_at IS NULL AND i.is_draft = false
  AND s."group" <> 'triage'
  AND pp.kind IS DISTINCT FROM 'ops'          -- ops desks never count
GROUP BY w.slug
"""
```

`IS DISTINCT FROM` keeps unclassified projects in the count. The rollup's own
`portfolios[].completion_pct` goes one step further: it counts **finite projects
only** (`pp.kind = 'project'`), because an unclassified project might be a desk.
Use that when the two numbers must agree. `projects[].completion_pct` is `null`
for ops desks.

For a raw, read-only extract of every layer (for a dashboard that does its own
aggregation), use `extract_hierarchy.sql` in this folder. Its header documents
the columns.

---

## 10. Where this differs from the audit, and why

- **Side tables, not "without altering Plane core schemas" in the narrowest
  sense.**
  - The audit asks for program rollups without altering Plane's core schemas,
    and suggests a declarative mapping file or `projects.description`.
  - This fork adds new `pmo_*` tables instead. No table Plane owns is changed,
    and Plane's own code never reads them, so upstream migrations can't
    conflict.
  - A mapping file can't be read by the entry gate at the moment someone acts,
    and can't be changed by the people running the meetings. A description
    can't be checked.
  - Names are still kept in step (`prefix_names`), because Plane's UI only
    shows names.
- **The gate looks at two moments, and keeps holding.**
  - The audit says "before any item enters an active cycle" (§6.2), and also
    "cannot enter active work" (§3). So the gate checks both moments: starting
    an item, and adding it to a running or upcoming cycle.
  - Once an item is active work, an edit that takes away its only owner or its
    due date is the same gap arriving by another door, so that is caught too.
  - Legacy gaps never block an edit.
- **Personal workspaces are checked only at cycle entry.**
  - Starting a private draft in your own scratchpad is fine.
  - Putting it in a cycle makes it committed, shared work, which belongs in a
    Portfolio (audit §2).
  - A workspace nobody has classified yet is not held against anyone's item.
    The PMO asks an admin to classify it instead.
- **Guide first, enforce by choice.**
  - The audit says "enforce". This fork guides by default, and enforcing is
    opt-in per workspace.
  - Plane's web UI turns any refusal into a generic error toast, which reads as
    a bug. That is how this fork's earlier estimate rule failed.
- **Merges are logical.** Plane can't move projects between workspaces. A
  duplicate is folded in with `merged_into`, which every rollup and the gate
  honour from that day. Physically moving the work can come later.
- **Teams live in one workspace.** Plane's Teams belong to a workspace, so the
  five functional teams are kept together in `PMO_TEAMS_WORKSPACE` and counted
  across every portfolio.

---

## 11. Where things are

| Piece | Where |
|---|---|
| Models (side tables) and migration | `apps/api/plane/db/models/pmo.py`, `apps/api/plane/db/migrations/0130_pmo_hierarchy.py` |
| The rules, in one place | `apps/api/plane/pmo/rules.py` |
| Entry gate | `apps/api/plane/pmo/gate.py` |
| Guide (nudges, auto-fills, buttons) and the moments it listens for | `apps/api/plane/pmo/guide.py`, `apps/api/plane/pmo/signals.py`, `apps/api/plane/bgtasks/pmo_guide_task.py` |
| Daily steward | `apps/api/plane/pmo/steward.py`, `manage.py pmo_steward`, beat `pmo-steward-daily` in `apps/api/plane/celery.py` |
| Rollup and cycle sync | `apps/api/plane/pmo/hierarchy.py` |
| Review decisions | `apps/api/plane/pmo/decisions.py` |
| Audit and draft plan | `apps/api/plane/pmo/audit.py` |
| Plan apply | `apps/api/plane/pmo/plan.py` |
| Commands | `apps/api/plane/db/management/commands/pmo_hierarchy.py`, `pmo_steward.py`, `pmo_create.py` |
| Endpoints | `apps/api/plane/app/views/pmo_hierarchy.py` (`/api/pmo/hierarchy/`, `/api/pmo/decisions/`), `apps/api/plane/app/views/pmo_guide.py` (`/api/pmo/nudges/…`), `apps/api/plane/api/views/pmo.py` (`/api/v1/pmo/…`), `apps/api/plane/app/views/backlog.py` (Quest Board) |
| Cards and chips | `deploy/pmo-banner/banner.js`, `deploy/pmo-banner/quest/index.html`, `deploy/pmo-banner/README.md` |
| Example plan and read-only extract | `deploy/pmo-hierarchy/plan.example.json`, `deploy/pmo-hierarchy/extract_hierarchy.sql` |
