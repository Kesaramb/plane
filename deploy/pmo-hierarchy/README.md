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
question is ignored, the nightly steward asks again, and after about a day a
question about a work item goes to the person's Plane inbox. Refusing a change
outright ("enforce") is something you switch on per workspace, once guiding has
made the rules familiar.

**Deploying it changes nothing for anyone.** The instance default is `off`. The
PMO starts guiding a workspace only when you opt it in, normally through the
plan file for a few pilot Portfolios, and you widen it from there
([§5](#5-rolling-out-the-order)).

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
9. [Dashboard / MCP connector, and every endpoint](#9-dashboard--mcp-connector-and-every-endpoint)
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
  deliverables. Starting a draft there is fine; putting it in a cycle makes it
  shared work, which belongs in a Portfolio.
- **`intake`**: unsorted incoming work (an "Ad-Hoc Work" workspace). Picking an
  item up is starting it, so it counts as active work only once it is in its
  client's Portfolio, or logged under an intake project classified as an
  **Ops Desk**, which is how approved ops is recorded. This is checked when the
  item is started and when it joins a cycle.
- **`template`**: starter boilerplate, tests and empty shells. Left out of every
  rollup.

A workspace nobody has classified yet is not held against anyone's item. The
PMO asks an admin what it is instead.

**Status.** A portfolio is `active`, `paused`, `killed` or `archived`. A program
is `active`, `paused`, `done` or `cancelled`. New active work belongs only in an
active portfolio, and not in a paused or cancelled program. A `done` program
holds nothing back: its outcome happened, and its projects carry on to their own
end. What "doesn't belong" does in practice depends on the workspace's mode
([§2](#the-three-modes)): `enforce` refuses the work, `guide` asks whoever can
decide, and `off` does nothing.

**Duplicates.** A duplicate workspace (a second spelling of the same client) is
folded into its canonical portfolio with `merged_into`. Plane can't move
projects between workspaces, so the fold is logical:

- The rollup counts the duplicate's work in the canonical portfolio, for anyone
  who can see both.
- Work that was already in the duplicate when it was folded is left to finish
  where it is. It is judged like any other work, and nobody is nagged about
  where it sits.
- Only **new** work in the duplicate (created after the fold) is flagged
  `merged_duplicate` and asked to go to the canonical portfolio.
- The fold time is stored on the duplicate's profile (`merged_at`) the moment
  it is folded, by the guide's button or by a plan. Only folding it, unfolding
  it or folding it somewhere else changes it. Later edits to the profile (its
  work gate, its owner, its notes) leave it alone, so new work stays new work.
  Every fold is also recorded as a `merge` decision, with who made it.
- A duplicate folded before migration `0131` got its fold time from its latest
  `merge` decision, else from its profile's last change (the best that was known
  then). If that left one empty, the PMO reads the latest `merge` decision, and
  never the profile's last change.
- The duplicate keeps its own `work_gate`. Give it the same one as its canonical
  portfolio if you want its new work guided.

**An admin folder is not a layer.** "Invoices and Reports" or "Deliverables" is
a bucket, not a deliverable. It gets archived, but only once nothing live is
left inside it (see [folders](#folders)). When the PMO asks a project's lead
what kind of work it is, "An admin folder (archive it)" is one of the answers.
That answer is recorded as a decision, the question isn't asked again, a
workspace admin is asked to empty and archive it, and `suggest` proposes it as a
`folder`.

**Teams.** The five functional teams from the audit (§6.1) are Plane Teams in one
workspace, `PMO_TEAMS_WORKSPACE` (default `pmo`). They are Engineering,
Design/Brand, Content/Community, Growth/Outreach and Operations. Each has a lead
and members. The rollup uses them for capacity: hours due over the next working
week against 8h a day. People are never ranked. If the teams workspace, a core
team or a team's lead is missing, the steward asks the PMO admins.

**The three meetings** (audit §5) run from the rollup. Each decision is recorded
as a `Decision` row: who decided, what changed (`{field: [old, new]}`), and when.

| Meeting | Decides about | Decisions |
|---|---|---|
| Portfolio Review (weekly) | a workspace | start, pause, resume, kill, archive, reallocate, reviewed |
| Program Sync (weekly) | a program | start, pause, resume, done, kill, retarget, reallocate, reviewed |
| Project / Cycle execution | a project | retarget, reallocate, reviewed |

Recording a decision also applies it: a pause or a kill sets the status the
entry gate reads, at once. What that means for new work depends on the
workspace's mode, and the confirmation says which, so nobody leaves the meeting
believing work stopped when it didn't:

| Mode | The confirmation after pausing Acme |
|---|---|
| `enforce` | "Acme is paused. New work there can't start or join a cycle until it's resumed." |
| `guide` | "Acme is paused. Nothing is blocked: when someone starts or plans new work there, the PMO asks the Portfolio owner about it." |
| `off`, or `guide` with `PMO_GUIDE_ENABLED=0` | "Acme is paused. The work gate is off for this workspace, so this is a record only: nobody is stopped or asked." |

A program reads the same, naming the Program Lead and "its projects". A kill
starts "Acme is closed and leaves the review lists." (for a program, "… is
cancelled."), followed by the same sentence for the mode.

**A pause stops new work, not what's already under way.** In `guide` and
`enforce`, when items there are still in progress or in a running or upcoming
cycle, the confirmation says how many, and that they can finish:

| Decision | What is added after the sentence for the mode |
|---|---|
| Pause a Portfolio, or pause or cancel a program | "12 items there are still in progress or in a cycle: they can finish, and the PMO will ask the Portfolio owner about them once." (a program says "in its projects" and "the Program Lead") |
| ...when some of them still need an owner or a due date | The same, then: "2 of them still need an owner or a due date; the PMO asks for that first." |
| ...when none of them has both yet | "3 items there are still in progress or in a cycle: they can finish. They still need an owner or a due date, so the PMO asks for that first, then asks the Portfolio owner about them once." |
| Kill a Portfolio, or pause or cancel a program inside a closed one | "12 items there are still in progress or in a cycle. They can finish; a closed Portfolio leaves the PMO's lists, so nobody is asked about them." |

"Once" is the `paused_work` card ([§2](#what-people-see)): one card for the
whole Portfolio or program, not one per item. It is about work held back by
the pause alone (one owner and a due date), so work still missing either is
asked about first, item by item, and the card follows once something there is
owned and dated. With the gate `off` the
confirmation is unchanged, and a pause on a workspace that isn't a Portfolio
counts nothing (only a Portfolio's status holds its work back).

A program is `done` only when its anchor item is completed. "Enough tickets
closed" is not the outcome.

---

## 2. How the PMO guides people

### The three modes

Each workspace runs the "No Orphan Work" gate in one of three modes, set in
`PortfolioProfile.work_gate`. A profile starts at `inherit`, which takes the
instance default, `PMO_WORK_GATE`. **That default is `off`.** A workspace with
no profile at all also follows the default.

| Mode | What happens when someone starts an item or puts it in a cycle |
|---|---|
| `off` (default) | Nothing. No nudges, no auto-fills, no refusals, no Quest Board chips, nothing is queued for the worker, and the steward stays quiet in that workspace. |
| `guide` | Nothing is refused. Once the change is saved, the PMO fills the safe gaps and asks for the rest in a nudge. Where a workspace should start. |
| `enforce` | As `guide`, plus a change that would leave a gap the PMO can't fill is refused with a message that says exactly what is missing. |

Each workspace follows its own setting. A folded duplicate or an intake
workspace doesn't borrow one from anywhere else, so opt it in too if it is part
of a pilot. While the default is `off`, a new workspace, and a project created
in a workspace that hasn't opted in, is not asked anything.

**Switching a workspace.** Put a one-line plan through `apply` (see
[§6](#6-the-pmo_hierarchy-command)):

    {"portfolios": [{"workspace": "acme", "work_gate": "guide"}]}

(If the workspace isn't classified yet, add its `"kind"` too.) Use `"enforce"`
to refuse, `"off"` to silence it, or `"inherit"` to follow the instance default.
Without a plan file, from the API container:

    python manage.py shell -c "from plane.db.models import PortfolioProfile as P; \
      P.objects.filter(workspace__slug='acme').update(work_gate='guide')"

To change the default for every workspace that says `inherit` (and every
workspace without a profile), set `PMO_WORK_GATE` (see [§3](#3-settings)).

Switching a workspace to `off` settles its open gate, item, program and review
cards on their next check. A question already asked about classifying a project
or workspace stays until it is answered or snoozed.

### What is filled in automatically, and why only this

| Gap | Filled with | Why it's safe |
|---|---|---|
| Someone starts an item nobody owns | the person who started it | Starting the work is claiming it. Only for a project member (Member role or above) acting in Plane itself: never for an API key, a connector or the PMO's own commands, because a tool acting for a manager is not the person doing the work. |
| An item without a due date is put in a running or upcoming cycle | the cycle's last day | That is already the promise a cycle makes about its items. Read on the project's own calendar, exactly as Plane stored it. Skipped if the item starts after that day. Only for items of the cycle's own project that are really in the cycle. |

Both say so in a quiet card ("ACM-12 is yours now", "Due Fri 15 Jan: the end of
AC-S1"), and both are recorded in the item's history like any other edit.

Some gaps are never filled, because any answer would be a guess: which of
several assignees really owns an item, a due date for an item that isn't in a
cycle, and which workspace the work belongs in. Plane can't move items between
workspaces. These are always asked, never filled.

**Plane's onboarding seed is never touched.** The starter items and cycles
Plane creates in a new workspace are never dated, assigned or asked about.

Set `PMO_GUIDE_AUTOFIX=0` to turn the auto-fills off and ask instead. In an
`enforce` workspace that also means the two gaps are refused rather than let
through ([Enforce mode](#enforce-mode-what-it-refuses-and-its-rough-edges)).

### What people see

- **Cards in Plane, bottom right** (`deploy/pmo-banner/banner.js`, injected by
  nginx). Each card says what is missing and why, and has buttons that fix it:
  "Assign to me", "Only Sam", "Today / Tomorrow / Friday / End of cycle",
  "Finite project / Ops Desk (recurring) / An admin folder (archive it)", a
  small dates-and-deliverable form, "I own it", "It's done", "Back to Todo",
  "Still on it", "New end: Fri 15 Jan", "Add 2 matching cycles", "Fold into
  Acme", "Different clients", "Reviewed, no change", "Let them finish". "Not
  now" snoozes a card for 3 days.
  - Due-date buttons never offer a date before the item's start date. "Today" is
    the project's today: its own timezone, or `PMO_TIME_ZONE` when it is left at
    Plane's default "UTC".
  - A card disappears by itself once the gap is fixed anywhere: in Plane's UI,
    through the API, or with its own button. Nobody has to close it. A fix to
    the item or its project shows on the next poll. A fix made elsewhere (a
    profile set on the dashboard, a portfolio resumed) shows within 15 minutes.
  - A button checks the live data first. If the gap was fixed elsewhere in the
    meantime, nothing is written and the card says so.
  - Someone who leaves a workspace, or a private project, stops seeing its cards
    on their next poll. The card closes as it stands and is never re-worded with
    live titles. A button on it answers with a plain reason, such as "You need
    to be a member of this project to change its work."
  - The script polls about every 30 seconds while the tab is visible. Details
    are in `deploy/pmo-banner/README.md` ("Guide cards").
- **Chips on the Quest Board** (`deploy/pmo-banner/quest/index.html`). These
  show next to each active quest in a workspace the PMO guides:
  - "No due date", with one-click Today / Tomorrow / Friday / End of cycle. End
    of cycle is offered only when it isn't before the item's start date.
  - "N owners — keep one".
  - A quiet "Not in a Portfolio".
  - Approved ops (an intake Ops Desk) and the projects of a done program ask
    for nothing.
- **The Plane inbox, after about a day.** If a card about a work item still
  needs an answer about a day later, the next nightly steward run posts it once
  to that person's Plane inbox, as a note from the PMO on the item.
  `PMO_GUIDE_SENDER_EMAIL` names the account it comes from. At most 5 posts per
  person per run. Never posted: explanations of refusals, and cards about where
  the work sits (that is settled at the review, not by chasing anyone's inbox).

Who is asked:

- **A missing owner or due date on an item**: the person acting, if there is
  one. Otherwise (and always for the steward) the item's one owner, otherwise
  the project lead.
- **Where an item sits**, when that is all that's left: a paused or closed
  portfolio or program, the intake or a template workspace, a personal
  workspace's item put in a cycle, new work in a folded duplicate. This never
  goes to the person doing the work, who can't change it. It goes to whoever can
  decide:
  - a paused or cancelled program: its Program Lead
  - a paused, killed or archived portfolio: its Portfolio owner
  - new work in a folded duplicate: the canonical Portfolio's owner
  - an intake, personal or template workspace: the owner named on its profile
  - otherwise, or if that person has left or can't see the project: a
    workspace admin.

  When the item also lacks an owner or a date, the worker's card names only
  those.
- **Work already under way where a Portfolio or program was paused**: pausing
  stops new work, not what's already going. So the steward doesn't send a card
  per item still in progress (or in a cycle) there. It asks the same person who
  decides about the pause, once per pause, about all of it together (the
  `paused_work` card below). Someone who starts or plans work there after the
  pause is still asked about that item at that moment: that's new work. The
  steward tells the two apart by Plane's activity log: an item counts as new
  work when it was created after the pause, moved into a started state from
  outside the started group (a move from "In Progress" to "In Review" doesn't
  count), or added or moved into a running or upcoming cycle (Plane moves an
  item between cycles in place, so only the log shows when). Older per-item
  cards about work that was already under way settle once the Portfolio's or
  program's card exists; until then they still count toward the person's open
  list, and that card is raised ahead of their other cards.
- **A batch**: when more than 3 items join a cycle at once with gaps, one summary
  card goes to whoever planned it (else the cycle's owner) instead of a card
  each, and a second summary about where the work sits goes to whoever can
  decide that. The steward then doesn't send that person a card per item.
- **"What kind of work is this?"**: the person acting if they manage the
  project, otherwise its lead.
- **An admin folder still holding work**: a workspace admin (its
  longest-standing active admin, else the workspace owner).
- **"What is this workspace?"**: the person acting if they're a workspace
  admin, otherwise the workspace's owner. It names look-alike Portfolios only to
  people who are already members of them (and to PMO admins). Everyone else
  reads the same line: "If the client already has a Portfolio, keep the work
  there; a PMO admin can fold this one into it." So nobody learns another
  client's name by creating a workspace.
- **A finite project past its end date**: its lead.
- **Programs**: the Program Lead, else the Portfolio owner, else the PMO
  (instance) admins. **Stale reviews**: the Portfolio owner or Program Lead,
  else a workspace admin, else the PMO admins. **A Portfolio with no owner,
  duplicate workspaces, missing teams**: the PMO admins.
- Only people still active in the workspace are asked. When someone has left,
  the next person in line is asked instead.

Each person only ever hears about gaps they can act on. Nothing ranks or
compares people.

The kinds of card:

| Card | Raised when | Settles when |
|---|---|---|
| gate | active work lacks one owner, a due date, or a place in an active Portfolio | the item has them, or is no longer active work. A card about where it sits also settles if someone else now decides it. |
| autofix (quiet) | the PMO filled a gap for you | fades after 48 hours |
| refused | `enforce` stopped a change | fades after 30 minutes (it only explains the toast) |
| cycle_gaps | more than 3 items joined a running or upcoming cycle at once with gaps: one summary for owner and date gaps, one for where the work sits | every item in that batch is settled. Other items in the cycle don't count. |
| classify_project / project_setup | a project is unclassified, or is missing its owner, dates or deliverable | it's classified (or answered "admin folder") and complete |
| folder | its lead or an admin answered "An admin folder" while it still holds open items: move or close them, then archive it | it's archived or empty, or classified as a project or desk after all |
| project_late | a finite project is past its end date with open items (steward). "New end" buttons (this Friday, two and four weeks on, never before its start) record a `retarget` decision. | it has an end date from today on, nothing is open, or it's archived |
| classify_workspace | a workspace isn't placed in the hierarchy (asked when it's created or work starts there; the steward asks about ones with real work) | it has a profile |
| silent | in progress with no update for 5+ days: "It's done", "Back to Todo", "Still on it" (steward) | any update. "Still on it" is itself the update: it adds a "Still on it." comment from the person, and the PMO asks again only if the item goes quiet for another 5 days. |
| overdue | open past its due date on the project's calendar, with new dates to pick (steward) | a date from today on, or it's closed |
| program | an active program has structural gaps, cycles out of step, no handoffs between its projects, late handoffs, or an anchor item past its date (steward) | they're fixed |
| paused_work | a paused Portfolio, or a paused or cancelled program, still has owned, dated items in progress or in a running or upcoming cycle (steward, one card per Portfolio or program per pause, to whoever decides there): "Acme is paused, but 12 items there are still in progress". Let them finish, move them out of progress (or out of their cycle), or resume it. Buttons: "Let them finish" (records nothing and blocks nothing) and "Open". Never posted to the inbox. | "Let them finish" is pressed, it's active again, or nothing is under way there any more. Settled for that pause for good: only a new pause (a new pause or kill decision) asks again. Older per-item cards about that same work settle once it exists. |
| duplicates | two workspaces look like one client, and one of them is a standing Portfolio the PMO guides (steward, to PMO admins) | folded in, marked "different clients", or everyone involved is classified with at most one standing Portfolio |
| portfolio / review | a portfolio has no owner, or a weekly review is more than 8 days old (steward) | an owner is named, or a decision is recorded |
| teams | the teams workspace, a core team or a team's lead is missing (steward, one card per PMO admin) | all five core teams exist and have a lead |

### The daily steward

The guide asks at the moment someone acts. The steward is the second ask, for
the gaps that come up with nobody acting:

- an item that went quiet or slipped past its due date
- an upcoming cycle that started on its own
- a card nobody answered
- a project nobody classified, a finite project past its end date, an admin
  folder still holding work, a portfolio with no owner, a review that stopped
  happening, a program whose handoffs or anchor are late, two workspaces that
  are really one client, missing teams

It runs once a day. Celery beat's `pmo-steward-daily` starts
`plane.bgtasks.pmo_guide_task.pmo_steward` at 23:07 UTC (see
`apps/api/plane/celery.py`). To run it by hand:

    python manage.py pmo_steward --dry-run      # what the next run would raise and post; changes nothing
    python manage.py pmo_steward                # do it now (safe at any time)
    python manage.py pmo_steward --cap 3        # at most 3 new cards per person today, counting today's
    python manage.py pmo_steward --today 2027-01-04 --dry-run   # preview "overdue" as if every project were on that day

It prints a JSON summary: `raised` (and `by_kind`), `people`, `held` back by the
cap, `kept` (already open), `snoozed`, `resolved`, `escalated` to inboxes,
`escalation_held`, `errors` and `seconds`. `today` is the PMO calendar's date.
With `--dry-run`, it also lists each card (`would_raise`) and inbox post
(`would_post`) it would have made, with the person's display name, never their
email.

Two summaries mean it did nothing, on purpose:

- `{"ok": true, "skipped": "The PMO guide is switched off."}`:
  `PMO_GUIDE_ENABLED=0`, or no workspace has opted in yet and the default is
  `off`. This is what you see right after deploying.
- `{"ok": false, "skipped": "Another steward run is still going, so this one did
  nothing."}`: only one run works at a time (a Postgres advisory lock). Dry runs
  don't take the lock.

**Nobody wakes up to a wall of cards.**

- At most 5 new cards per person **per day**. That counts every card that asks
  for something the PMO raised them since midnight on the PMO calendar
  (`PMO_TIME_ZONE`), including the guide's own cards during the day. Quiet
  notices and refusal explanations don't count. Running the steward again the
  same day only tops up to the cap.
- No new cards for someone who already has 20 open, the most the banner lists.
- Most important first: gate, silent, overdue, project questions (classify,
  setup, late, folder), workspace questions, programs, duplicates, portfolio
  owners and reviews, teams. The rest wait for tomorrow.
- One card per item per person, and a batch summary counts as the card for each
  item in it (snoozing the summary snoozes its items). A snoozed card stays
  snoozed, and the same gap never gets a second card.
- A card about a work item that sat unanswered for about a day (24 hours less an
  hour, so last night's cards are posted by tonight's run) goes to the inbox
  once, at most 5 per person per run.

"Today", for overdue checks and the new-date buttons, is each project's own
today: its timezone, or `PMO_TIME_ZONE` when it is left at Plane's default
"UTC". `--today` pins every project to that day.

The steward stays quiet in workspaces whose mode is `off`, in template
workspaces, in killed or archived portfolios, and around Plane's own onboarding
seed items. Once any workspace has opted in, the PMO admins also get the cards
that span the instance: duplicates (offered only as folds into Portfolios the
PMO guides) and teams. A duplicates card is not raised for a cluster that is
already settled (everyone classified, at most one standing Portfolio).

**For the first week of a pilot,** run `pmo_steward --dry-run` each morning and
read it. It is the quickest way to see where people are stuck. It is a preview:
the real run happens every night in the workspaces that opted in.

### Enforce mode: what it refuses, and its rough edges

In an `enforce` workspace, these are refused:

- **Starting an item, or adding it to a running or upcoming cycle**, unless the
  item has exactly one owner and a due date, and sits where active work belongs:
  an active Portfolio, not in a paused or cancelled program (an intake Ops Desk
  counts). Two gaps are let through, because the guide fills them a few seconds
  later:
  - An unowned item started by a project member in Plane itself: the starter
    becomes its owner.
  - An undated item added to a cycle: it gets the cycle's last day, unless it
    starts after that day.

  Both only while the auto-fill will really run: `PMO_GUIDE_ENABLED=1` and
  `PMO_GUIDE_AUTOFIX=1`. With either at `0` nothing would fill them, so they are
  refused like any other gap.

  Neither is let through for Plane's starter items ("1. Create Projects 🎯" and
  the rest, in a project that holds nothing else), because the guide never
  fills those. The gate and the guide ask the very same question, so they can't
  disagree. Once the project holds real work, a starter item is an ordinary
  item again. An ordinary title costs no extra query.
- **An edit that opens a gap on active work**, meaning work that is still in
  progress or in a running or upcoming cycle once the edit is saved: removing its
  only owner, clearing its due date, or giving unowned work two owners at once.
  Old gaps on legacy items never block an edit.
  - **Handing work over works.** Plane's web picker adds the new owner first and
    removes the old one in a second request. A second owner on an item that had
    exactly one is let through for that, and the guide asks which one keeps it.
  - Moving an item out of progress and unassigning it in the same edit is fine,
    if it isn't in a live cycle.
  - The refusal names a way out that really works: "move it out of progress
    first", "take it out of the cycle first", or both.

A refusal about where work sits names who can decide: "ask the Program Lead to
resume the program" (or "… whether the program should restart"), "ask the
Portfolio owner to resume the Portfolio", "ask the Portfolio owner where this
work belongs now", or, for the intake workspace, "create it in its client's
Portfolio, or log it under an Ops Desk project if it's approved ops".

The check runs on every way in: the app API, the public API, single and bulk
cycle adds, draft conversion, and the PMO's own `pmo_create` / `pmo_update`.

- `pmo_update` has no hand-over step. It sets the final owner list in one go, so
  the result must have exactly one owner.
- `pmo_create`, putting a new item straight into a cycle, counts only assignees
  who can own work there: people it adds to the project, and active members with
  the Member role or above. A guest or a deactivated member doesn't count, and
  the refusal says so and points to the project's members.

How a refusal comes back:

| Where | Answer |
|---|---|
| Creating or editing an item (app API, public API) | `400`. `error` carries the sentence; `pmo_gate` lists the codes (`no_assignee`, `many_assignees`, `no_due_date`, `not_in_portfolio`, `merged_duplicate`, `not_active`). |
| Adding to a cycle, app API | `400 {"error": "<sentence>"}`. A batch lists each item that can't join and what it lacks (up to 8), and nothing is added. |
| Adding to a cycle, public API | `400 {"error", "code": "PMO_ENTRY_GATE", "message"}` |
| Converting a draft straight into a cycle | `400 {"error"}`, before the item is created |
| `pmo_create` / `pmo_update` | the command fails with the sentence, and nothing is written |

These are not checked, on purpose:

- carrying unfinished work into the next cycle at the end of a cycle
- accepting intake
- changing a state's group
- done or cancelled items joining a cycle (a done draft converted straight into
  a cycle included): that is history, not active work
- Plane putting its onboarding seed in place (a background task, with nobody
  acting)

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
been seeing (and clearing) guide cards for a week. Keep `PMO_GUIDE_ENABLED=1`
and `PMO_GUIDE_AUTOFIX=1` while any workspace enforces, unless you want the two
gaps above refused too.

### Cycle adds only take the cycle's own work items

In every mode, `off` included, a cycle add (the app's cycle views, and the
public API's cycle work items) whose ids are not all live work items of the
cycle's project is refused with `400`, and nothing is added. Malformed ids
count. The message is: "Some of these work items aren't in this project, so
nothing was added. A cycle can only hold work items from its own project." The
public API adds `"code": "WORK_ITEMS_NOT_IN_PROJECT"`. Upstream Plane linked any
id it was sent.

---

## 3. Settings

Set these in `apps/api/.env` for the `api`, `worker` and `beat-worker` services,
then restart them. They are defined at the end of
`apps/api/plane/settings/common.py`.

| Setting | Default | What it does |
|---|---|---|
| `PMO_WORK_GATE` | `off` | The gate mode (`off`, `guide`, `enforce`) for every workspace whose own `work_gate` is `inherit`, and every workspace with no profile. Workspaces that opted in to `guide` or `enforce` are guided whatever this says. A value it doesn't know reads as `off`. Widen it to `guide` only once the pilot has worked ([§5](#5-rolling-out-the-order)). |
| `PMO_GUIDE_AUTOFIX` | `1` | `1`: the starter owns an unowned item, and an undated item in a cycle is due on the cycle's last day. `0`: ask instead, and in `enforce` refuse those two gaps. |
| `PMO_GUIDE_ENABLED` | `1` | The master switch for nudges, auto-fills and the steward. With `0`, no new cards are raised, nothing is filled, the steward skips, and the card list shows only explanations of `enforce` refusals. Those refusals still apply, and with nothing left to fill the two safe gaps, `enforce` refuses them too. |
| `PMO_GUIDE_DELAY_SECONDS` | `3` | How long after a write the guide looks at it. Plane saves an item's assignees just after the item itself, so an instant check would see an unowned item that is about to get its owner. |
| `PMO_TIME_ZONE` | `UTC` | The PMO's calendar. It decides which day "today" is (overdue, due-date buttons, days left, the steward's daily cap) for every project left at Plane's default timezone, "UTC". A project with a timezone of its own uses that. Any IANA name, such as `Europe/Berlin`. The server clock stays UTC. A cycle's last day is always read in its project's own timezone, exactly as Plane stored it. |
| `PMO_TEAMS_WORKSPACE` | `pmo` | The slug of the workspace that holds the five Teams. |
| `PMO_GUIDE_SENDER_EMAIL` | empty | The account shown as the sender of the PMO's inbox notes, e.g. a `pmo@example.com` user. If empty, the note has no sender. |

Fixed in code, for reference:

| What | Value | Where |
|---|---|---|
| "Not now" snooze | 3 days | `guide.SNOOZE` |
| Re-check of an open card nobody touched | every 15 minutes (at once when its item or project changes) | `guide.RECHECK_AFTER` |
| New steward cards per person per day | 5 (`pmo_steward --cap`) | `steward.PER_USER_CAP` |
| Unanswered card to the inbox | after about 23 hours (24 hours less an hour) | `steward.ESCALATE_AFTER`, `ESCALATE_SLACK` |
| "Silent" | in progress, no update for 5 days | `rules.SILENT_DAYS` |
| Nightly steward | 23:07 UTC | `apps/api/plane/celery.py` |
| Write limits per person | card buttons 60/min, decisions 30/min, Quest Board due date 60/min | the views' throttle classes ([§9](#9-dashboard--mcp-connector-and-every-endpoint)) |

The guide's work runs in the Celery worker
(`plane.bgtasks.pmo_guide_task`, listed in `CELERY_IMPORTS`), a few seconds after
each change is saved. Only a change that could open a gap is handed to it: an
item started, its only owner removed or a second one added, its due date
cleared, work put in a cycle, a project or workspace created. Nothing at all is
handed over from a workspace whose mode is `off`. Anything that goes wrong in
the guide is logged and swallowed, so it can never turn a saved change into an
error. If the worker is down, the cards wait until it's back.

---

## 4. Deploying

**The order:** the banner first, or together with the API. Then the API, with
the defaults. Then opt pilot workspaces in through the plan ([§5](#5-rolling-out-the-order)).

- **Ship the banner no later than the API.** Once a workspace opts in, the cards
  are the only place the PMO speaks at the moment someone acts, and under
  `enforce` they are the only place a refusal is explained. `banner.js` and the
  Quest Board are static files: deploy them as described in
  `deploy/pmo-banner/README.md`. They stop polling on a 404, so shipping them
  first is harmless.
- **Deploy the API with the defaults.** With `PMO_WORK_GATE=off` and no
  workspace opted in, nobody is asked anything, nothing is filled or refused, and
  the nightly steward skips. The rollup, the decisions, the audit and the plan
  command all work. The one change everyone gets is the cycle-add check in
  [§2](#cycle-adds-only-take-the-cycles-own-work-items): only a cycle's own
  project's work items can join it.
- **Set `PMO_TIME_ZONE`** to the calendar most of the team works on, before the
  first workspace opts in.

### The migration

The PMO adds two migrations. Run `migrate db` to the latest, which is
`db/0131_portfolioprofile_merged_at`:

- `db/0130_pmo_hierarchy` **only creates new tables** (`pmo_portfolio_profiles`,
  `pmo_programs`, `pmo_program_projects`, `pmo_project_profiles`,
  `pmo_decisions`, `pmo_nudges`). But their foreign keys take a brief lock on
  the tables they point at: `workspaces`, `projects`, `issues` and `users`. That
  lock blocks writes, not reads.
- `db/0131_portfolioprofile_merged_at` adds one empty column to the PMO's own
  `pmo_portfolio_profiles` (when each folded duplicate was folded,
  [§1](#1-the-hierarchy)) and fills it for duplicates already folded: from their
  latest `merge` decision, else their profile's last change. It touches no
  table of Plane's own, and it is instant.

On a busy instance, a lock that has to wait behind a long transaction would hold
up every write queued behind it. So apply the migration at a quiet time, with a
5-second lock timeout. If the lock isn't free within 5 seconds, the migration
gives up and rolls back cleanly, and you run it again a minute later.

    # keep a way back
    docker tag plane-api:latest plane-api:rollback-$(date +%Y%m%d)

    # rebuild only the Python services (never a bare `docker compose build`: see deploy/pmo-banner/README.md)
    docker compose build api worker beat-worker

    # at a quiet time: to the latest (0131), giving up after 5 s rather than queueing writes
    docker compose run --rm --no-deps -e PGOPTIONS="-c lock_timeout=5s" \
      api python manage.py migrate db

    docker compose up -d api worker beat-worker

`PGOPTIONS` is read by libpq, so every statement in that run has
`SET lock_timeout = '5s'`. If your database sits behind a pooler that refuses
startup options, apply 0130's SQL by hand instead, then run 0131 as usual (it
fills the new column in Python, which `sqlmigrate` can't print, and it locks
only the PMO's own table):

    docker compose run --rm --no-deps api python manage.py sqlmigrate db 0130_pmo_hierarchy > 0130.sql
    psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -c "SET lock_timeout = '5s'" -f 0130.sql
    docker compose run --rm --no-deps api python manage.py migrate db 0130_pmo_hierarchy --fake
    docker compose run --rm --no-deps api python manage.py migrate db

**Already on 0130** (an earlier PMO deploy): the same `migrate db` applies only
0131. Check with `python manage.py showmigrations db | tail -3`: both
`0130_pmo_hierarchy` and `0131_portfolioprofile_merged_at` should be ticked.

The beat service picks up the daily steward on restart.

**Check it after deploying.** `python manage.py pmo_steward --dry-run` should
print `"skipped": "The PMO guide is switched off."` until a workspace opts in.

### What it costs

Every work item write passes through the gate, so the cheap answers come first:

- A rename or a description edit costs no extra queries.
- A change to an item's state, owners or due date costs one small lookup of the
  workspace's mode in an `off` workspace, and one or two in a guided one, plus a
  worker task a few seconds later when the change could have opened a gap.
- A steady-state banner poll costs two or three queries and writes nothing.
- A steward run reads everything in a handful of bulk queries and takes seconds.

### Rollback

- **Quiet one workspace:** set its `work_gate` to `off`. To stop refusals but
  keep guiding, set it to `guide`.
- **Undo a widened default:** set `PMO_WORK_GATE=off` again and restart. Only
  workspaces that opted in themselves stay guided.
- **Quiet the guide everywhere:** set `PMO_GUIDE_ENABLED=0` and restart. No new
  cards, no auto-fills, and the steward skips. `enforce` refusals stay, and they
  then also cover the two gaps the guide used to fill: starting unowned work and
  adding undated work to a cycle. So move any enforcing workspace back to
  `guide` (or `off`) first, unless you want that.
- **The code itself:** run the rollback image tag. The new tables can stay, and
  so can 0131's column (code from before it simply doesn't read it). Nothing in
  Plane reads them, and Plane's own tables were never changed. To take the
  column away as well, `migrate db 0130_pmo_hierarchy` drops it and changes
  nothing else.

---

## 5. Rolling out: the order

Deploying ([§4](#4-deploying)) changes nothing: every workspace follows the
instance default, `off`. You switch the PMO on for a few pilot Portfolios
through the plan (audit §6.3), watch it, and widen it.

1. **Audit.** Get today's numbers.

       python manage.py pmo_hierarchy audit > audit-before.txt

2. **Suggest.** Write a draft plan from the data.

       python manage.py pmo_hierarchy suggest > plan.json

3. **Edit the plan, privately.** Fill in every `_todo`, check every `_check`,
   delete what's wrong, and move the programs you agree with from
   `_programs_to_consider` into `programs`.
   - **Opt the pilot in.** Add `"work_gate": "guide"` to each pilot Portfolio:
     `suggest` never sets it. Add it too to any duplicate folded into a pilot
     Portfolio, and to the intake workspace if it is part of the pilot. Leave
     everyone else without a `work_gate`: classifying a workspace switches
     nothing on.
   - **Never commit the real plan.** This repository is public, and the plan
     names real clients and people. Keep it on the server or in a private place.
   - `plan.example.json` shows the shape, with made-up names.
4. **Dry-run it.** Nothing is saved. Read every line. Fix the plan and run again
   until there are no problems and nothing surprises you.

       python manage.py pmo_hierarchy apply plan.json --actor you@example.com

5. **Commit it.** Running it twice is safe: the second run changes nothing.

       python manage.py pmo_hierarchy apply plan.json --actor you@example.com --commit

   From then on the pilot workspaces are guided at every write, and the steward
   includes them from its next nightly run. Their existing gaps come at most 5
   cards per person a day, most important first. Nothing goes to an inbox until
   a card has sat unanswered for a day.
6. **Watch the pilot for a week.** Run `pmo_steward --dry-run` each morning and
   `audit` each week. The unassigned and gate-conformance numbers should move.
7. **Widen it.** Opt more workspaces in with the same one-line plan. Once the
   pilot has worked, you can set `PMO_WORK_GATE=guide`, so every workspace that
   says `inherit`, or has no profile, is guided. From then on new workspaces
   are asked what they are, and the steward reaches everyone, still at most 5
   new cards per person a day.
8. **Enforce, one workspace at a time.** Start with a workspace whose people
   have cleared their cards. Switch it with a one-line plan (`work_gate`), and
   go back to `guide` if it hurts.

To scope the audit and the draft to the pilot, run steps 1–2 with
`--workspace <slug>`.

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
| 1 Baseline | Workspaces, projects (and archived), accounts, teams, programs. Work items: total, open, in progress, overdue (on each project's calendar), silent 5+ days, unassigned open (and %), open without a due date. Estimate coverage of open work. Ad-hoc intake open / overdue / total. The same numbers with starter templates and closed workspaces left out (`without_noise`). |
| 2 Sprawl | Duplicate clusters, each with a suggested canonical workspace. Starter-template workspaces (only Plane's seed items). Starter projects left inside real workspaces. Empty shells. Workspaces named after a person. |
| 3 Classification | Counts by kind. Unclassified workspaces and projects, each with a suggestion and the reason. Projects whose names look like admin folders, and projects someone already called one. |
| 4 Entry gate | How much active work passes "No Orphan Work", overall and per portfolio. Which mode each workspace is in. |
| 5 Programs | Each program and what is wrong with it. |
| 6 Teams | Core teams still to create, portfolios no team member works in, and how many people have more hours due than the week holds. A count, never names. |
| 7 Archived | Open items still sitting in archived projects, which no board shows. |

The default is plain text, with each list capped. `--json` gives everything,
with these top-level keys: `generated_at`, `today`, `scope`, `baseline`,
`sprawl`, `classification`, `gate`, `programs`, `teams`, `archived_open`.
`today` is the PMO calendar's date.

### suggest

This prints a **draft** plan as JSON, in the same schema `apply` takes. Every
entry is a guess from names and counts, for a person to check:

- `_why`: why it is suggested.
- `_todo`: what only a person can supply, such as an owner, dates, a
  deliverable or an outcome.
- `_check`: what to confirm before applying, such as "the names are only
  similar" or "2 open items inside".
- **Admin folders someone already named.** A project whose lead or an admin
  answered "An admin folder" when the PMO asked is proposed as kind `folder`
  (archive it), unless it was classified after that answer.
- **Programs** are listed under `_programs_to_consider`, from projects that
  already share a `[CODE]` prefix, and are not applied as they stand. Only a
  person knows a program's outcome, lead and anchor.
- **Teams** that are missing are listed with a `_todo` for their lead and
  members. If the teams workspace doesn't exist yet, they are set aside under
  `_teams_to_create`.
- **The teams workspace itself** is left out (`_left_out`) while it holds no
  work. It is the PMO's own, not an empty shell.
- **`work_gate` is never suggested.** Opting a workspace in is your decision
  ([§5](#5-rolling-out-the-order)).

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

- an Acme portfolio, opted in to `guide`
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
| `merged_into` | The slug of the canonical portfolio this duplicate folds into. That portfolio must be classified as a standing (active or paused) `portfolio`, and not itself folded. A fold is recorded as a `merge` decision, and anything already folded into this workspace is re-pointed to the canonical one. `"merged_into": null` unfolds it, also recorded. Without `notes`, the decision's note is "Folded into its canonical Portfolio.": it names no workspace, because the duplicate's own members can read its decisions. Only PMO admins are shown which workspace a decision folded it into. |
| `work_gate` | `inherit`, `off`, `guide` or `enforce` (§2). A new profile starts at `inherit`, which follows `PMO_WORK_GATE` (default `off`). Set `guide` to opt a pilot workspace in. |
| `notes` | Free text, kept on the profile. |

### projects

`{workspace, project, kind, lead?, start_date?, target_date?, deliverable?, archive?, force?}`

| Field | Meaning |
|---|---|
| `workspace`, `project` | Required. The project's identifier, or its exact name. |
| `kind` | `project` (finite), `ops` (a recurring desk) or `folder` (an admin bucket to archive). In an intake workspace, `ops` marks the project as the home of approved ops. |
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
  note. The PMO will ask its lead, once its workspace is guided.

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
- **Without `kind`**, the project is created unclassified, exactly as before.
  In a workspace the PMO guides, it asks the creator what it is.
- **With `kind` but something missing** (an owner, dates, the deliverable), the
  lead (or the creator) gets a card asking for it straight away, while they
  still remember the answers. Again only in a workspace the PMO guides.
- **The output keeps every key it had.** It adds `project_kind`, `start_date`,
  `target_date`, `deliverable`, and `pmo_needs`: the list of what the project
  still lacks, empty when nothing is missing.

`pmo_create --kind item` with a cycle puts the new item straight into that
cycle. In an `enforce` workspace the gate is asked first, counting only the
assignees who can own work there (see [Enforce mode](#enforce-mode-what-it-refuses-and-its-rough-edges)).

---

## 9. Dashboard / MCP connector, and every endpoint

The server-side connector (`pmo_mcp.py`) is not in this repository. These are
the tools it should offer and the endpoints behind them. All use an API key in
the `X-Api-Key` header, with the public API's usual rate limit.

- A key without a workspace sees what its owner would see signed in, so use a
  PMO admin's key for the whole instance.
- A key issued for one workspace sees only that workspace, and is **never the
  PMO admin**, even when a PMO admin owns it: `scope.admin` is `false`, admin-only
  details are left out, and the teams section is empty unless that workspace is
  the teams workspace and the key's owner is a member there. What it may decide
  still follows its owner's own rights.

| Tool | Endpoint | Notes |
|---|---|---|
| `get_hierarchy(workspace?)` | `GET /api/v1/pmo/hierarchy/[?workspace=<slug>]` | The full rollup: `baseline`, `portfolios[]`, `outside_portfolios[]`, `closed[]`, `programs[]`, `projects[]`, `teams[]`, `team_coverage`, `ad_hoc`, each with its `problems`. On the whole instance this is about 1 MB, so pass `workspace` when the question is about one client (its folded duplicates come with it), and hand the model the parts it needs. Unknown or invisible slug: `404 {"error"}`. |
| `record_decision(...)` | `POST /api/v1/pmo/decisions/` | Body: `{kind, note?, target_date?, status?, portfolio_kind?}` plus exactly one of `workspace` (slug), `program` (id) or `project` (id). `201 {"message", "decision"}`. Errors are `{"error": "<plain sentence>"}` with 400 (bad input, or "done" while the anchor item is still open), 403 (not allowed), 404 (not visible, including a project the caller can't read) or 409 (nothing would change: "already paused"). **Relay the `error` sentence unchanged**: it already says what to do. For a pause or a kill, `message` says what it means in that workspace's mode ([§1](#1-the-hierarchy)). |
| `list_decisions(...)` | `GET /api/v1/pmo/decisions/[?workspace=&program=&limit=]` | `{"results": [decision…]}`, newest first, up to 200. |

### Who sees what in the rollup and the decisions

- **PMO (instance) admins** see everything, as does the system itself.
- **Everyone else** sees only the workspaces they are an active member of. A
  workspace guest gets no rollup.
- Inside a workspace, they see only the projects Plane lets them read: those
  they are an active member of (Member role or above), or any they belong to
  when they administer the workspace. Archived projects count. Counts, overdue
  lists, a program's projects and the decisions about a project all follow this.
- A program's anchor in a project the reader can't read shows only
  `progress.anchor: {"done": true|false}`.
- Decision changes that name other workspaces (`merged_into`, `distinct_from`)
  are shown only to PMO admins: in the rollup, the decision list and the answer
  to a recorded decision.

Overdue, `days_left` and `past_end_date` for a project are read on that
project's calendar (its timezone, else `PMO_TIME_ZONE`). A program's
`days_left` and the response's `today` are on the PMO calendar.

### Every endpoint

The session-auth twins answer the same as the API-key endpoints, for the
dashboard's own pages, the banner and the Quest Board.

| Endpoint | Auth and limits | Answers |
|---|---|---|
| `GET /api/pmo/hierarchy/[?workspace=]` | session | `200` the rollup; `404 {"error"}` for a slug you can't see |
| `GET /api/pmo/decisions/[?workspace=&program=&limit=]` | session | `200 {"results"}`; `404` |
| `POST /api/pmo/decisions/` | session; JSON only; 30 a minute per person | `201 {"message", "decision"}`; `400`, `403`, `404`, `409` as above; `415 {"error": "Send JSON."}`; `429` |
| `GET /api/v1/pmo/hierarchy/`, `GET` and `POST /api/v1/pmo/decisions/` | API key; the public API's rate limit | as the session twins (not JSON-only: a key is not a cookie) |
| `GET /api/pmo/nudges/[?workspace=]` | session | `200 {"nudges", "open", "poll_seconds"}` |
| `POST /api/pmo/nudges/<id>/act/` | session; JSON only; 60 a minute per person | `200 {"ok", "message"}`; `400` not one of the card's options; `403` not allowed, or no longer a member (the card closes); `404` not yours or gone; `409` already settled, the option is no longer offered, or the person named has left; `415`; `429` |
| `POST /api/pmo/nudges/<id>/dismiss/` | session; JSON only; 60 a minute per person | `200 {"ok", "message"}`; `404`; `415`; `429` |
| `GET /api/my-backlog/` | session | the Quest Board, with `pmo_needs` and `cycle_end` per active quest |
| `POST /api/my-backlog/<issue id>/due/` | session; JSON only; 60 a minute per person | `200 {"ok", "due", "message"}`; `400` not a date, or before the item's start; `403` not an active project member; `404`; `415`; `429` |
| Cycle adds (app and public API) | Plane's own | `400` for ids that aren't the cycle's project's work items ([§2](#cycle-adds-only-take-the-cycles-own-work-items)); `400` for an `enforce` refusal |

The session writes are JSON-only because session auth in this fork skips
Django's CSRF check, and a cross-site HTML form can't send JSON. A decision, a
card button or a due date sent as a JSON body that isn't an object gets `400`.
The banner and the Quest Board already send JSON.

### Completion %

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
- **Approved ops has a typed home.** The audit lets Ad-Hoc work be "logged as
  approved ops" (§5) without saying where. Here that is an intake project
  classified as an Ops Desk: its work passes the gate. Other intake work is
  asked to find its Portfolio when it is started, as well as at cycle entry,
  because picking it up is starting it.
- **Off until opted in, then guide first, enforce by choice.**
  - The audit pilots before rolling out (§6.3). Here the instance default is
    `off`, and pilot workspaces opt in through the plan.
  - The audit says "enforce". This fork guides, and enforcing is opt-in per
    workspace.
  - Plane's web UI turns any refusal into a generic error toast, which reads as
    a bug. That is how this fork's earlier estimate rule failed.
- **Merges are logical.** Plane can't move projects between workspaces. A
  duplicate is folded in with `merged_into`, which every rollup honours from
  that day. Work already in the duplicate finishes where it is; only new work
  there is asked to go to the canonical portfolio. Physically moving the work
  can come later.
- **Teams live in one workspace.** Plane's Teams belong to a workspace, so the
  five functional teams are kept together in `PMO_TEAMS_WORKSPACE` and counted
  across every portfolio.

---

## 11. Where things are

| Piece | Where |
|---|---|
| Models (side tables) and migrations | `apps/api/plane/db/models/pmo.py`, `apps/api/plane/db/migrations/0130_pmo_hierarchy.py`, `apps/api/plane/db/migrations/0131_portfolioprofile_merged_at.py` |
| The rules, in one place | `apps/api/plane/pmo/rules.py` |
| Entry gate | `apps/api/plane/pmo/gate.py` |
| Who hears about a gap the worker can't fix | `apps/api/plane/pmo/routing.py` |
| Guide (nudges, auto-fills, buttons) and the moments it listens for | `apps/api/plane/pmo/guide.py`, `apps/api/plane/pmo/signals.py`, `apps/api/plane/bgtasks/pmo_guide_task.py` |
| Daily steward, and its own cards (late projects, teams, work under way in a paused portfolio or program) | `apps/api/plane/pmo/steward.py`, `apps/api/plane/pmo/steward_actions.py`, `manage.py pmo_steward`, beat `pmo-steward-daily` in `apps/api/plane/celery.py` |
| Rollup and cycle sync | `apps/api/plane/pmo/hierarchy.py` |
| Review decisions | `apps/api/plane/pmo/decisions.py` |
| Audit and draft plan | `apps/api/plane/pmo/audit.py` |
| Plan apply | `apps/api/plane/pmo/plan.py` |
| Commands | `apps/api/plane/db/management/commands/pmo_hierarchy.py`, `pmo_steward.py`, `pmo_create.py`, `pmo_update.py` |
| Endpoints | `apps/api/plane/app/views/pmo_hierarchy.py` (`/api/pmo/hierarchy/`, `/api/pmo/decisions/`), `apps/api/plane/app/views/pmo_guide.py` (`/api/pmo/nudges/…`), `apps/api/plane/api/views/pmo.py` (`/api/v1/pmo/…`), `apps/api/plane/app/views/backlog.py` (Quest Board) |
| Cards and chips | `deploy/pmo-banner/banner.js`, `deploy/pmo-banner/quest/index.html`, `deploy/pmo-banner/README.md` |
| Example plan and read-only extract | `deploy/pmo-hierarchy/plan.example.json`, `deploy/pmo-hierarchy/extract_hierarchy.sql` |
