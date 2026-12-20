# Fork addition: the first principles as pure functions.
#
# No database, no Django models: plain values in, plain values out. The gate, the guide, the
# rollup, the steward and the plan command all ask these, so a rule is written once and means
# the same thing in a refusal message, a nudge, the dashboard and the weekly audit.
#
# The source for every rule is the PMO Structural Audit & Hierarchy Guide; the section is
# noted beside each one.
import datetime
import difflib
import re

STARTED = "started"
OPEN_GROUPS = ("backlog", "unstarted", "started")
DONE_GROUPS = ("completed",)
# "Silent": in progress with no activity for 5+ days (audit §1, §5).
SILENT_DAYS = 5

# ---------------------------------------------------------------------------------------
# The "No Orphan Work" entry gate (audit §6.2, and §3: "Cannot enter active work without
# 1 named assignee and a due date")
# ---------------------------------------------------------------------------------------
NO_ASSIGNEE = "no_assignee"
MANY_ASSIGNEES = "many_assignees"
NO_DUE_DATE = "no_due_date"
# where the item sits stops it counting as active work:
NOT_IN_PORTFOLIO = "not_in_portfolio"  # a personal, intake or template workspace
MERGED_DUPLICATE = "merged_duplicate"  # a duplicate folded into its canonical portfolio
NOT_ACTIVE = "not_active"  # its portfolio is paused, killed or archived, or its program is paused or over
GATE_REASONS = (NO_ASSIGNEE, MANY_ASSIGNEES, NO_DUE_DATE, NOT_IN_PORTFOLIO, MERGED_DUPLICATE, NOT_ACTIVE)
# The two the person doing the work can always fix on the spot.
OWNERSHIP = (NO_ASSIGNEE, MANY_ASSIGNEES, NO_DUE_DATE)

MODES = ("off", "guide", "enforce")
# Fork addition: the instance default is "off", so deploying the PMO changes nothing for anyone.
# Workspaces opt in one by one (PortfolioProfile.work_gate, set by the hierarchy plan for the pilot
# portfolios) until an operator widens PMO_WORK_GATE. A mistyped setting also lands here: off.
DEFAULT_MODE = "off"

# The two moments work becomes active (audit §3: "cannot enter active work…"; §6.2: "before
# any item enters an active cycle").
START = "start"
CYCLE = "cycle"

# A program whose status is one of these takes no new active work. "done" is not one of them:
# the outcome happened, and its projects carry on to their own finite end (a post-launch fix is
# ordinary work, not a reason to reopen the program).
CLOSED_PROGRAM = ("paused", "cancelled")


def _merged_before(created_at, merged_at):
    """True when an item already existed when its workspace was folded into another one."""
    if created_at is None:
        return False  # not saved yet: new work
    if merged_at is None:
        return True  # the fold's time isn't known here: don't hold existing work against it
    return created_at <= merged_at


def placement_violation(place, action=START, created_at=None):
    """What, about where the item sits, stops it entering active work. None when nothing does.

    place: {"kind", "merged_into", "merged_at", "status", "program_status", "project_kind"}
    (gate.place_context). created_at: when the item was created; None for one not saved yet.

    An unclassified workspace is not held against the item: the person starting work there
    usually can't classify it, so the PMO asks the workspace's admin instead (guide.py).
    A personal workspace is a private scratchpad (audit §2): starting a draft there is fine;
    putting it in a cycle is shared, committed work, which belongs in a Portfolio.
    A duplicate folded into its canonical portfolio sends NEW work there. Work that was already
    in it when it was folded is the canonical portfolio's now (the logical merge), so it is
    judged like any other work: nobody can move it, and finishing it where it is is right.
    Intake work counts once it is attached to a Portfolio or logged as approved ops (audit §5):
    an intake workspace's project classified as an Ops Desk holds approved ops.
    """
    place = place or {}
    kind = place.get("kind")
    if place.get("merged_into") and not _merged_before(created_at, place.get("merged_at")):
        return MERGED_DUPLICATE
    if kind is None:
        return None
    if kind == "personal":
        return NOT_IN_PORTFOLIO if action == CYCLE else None
    if kind == "intake" and place.get("project_kind") == "ops":
        return None
    if kind != "portfolio":
        return NOT_IN_PORTFOLIO
    if place.get("status") not in (None, "active"):
        return NOT_ACTIVE
    if place.get("program_status") in CLOSED_PROGRAM:
        return NOT_ACTIVE
    return None


def ownership_violations(assignee_count, has_due_date):
    found = []
    if assignee_count == 0:
        found.append(NO_ASSIGNEE)
    elif assignee_count > 1:
        found.append(MANY_ASSIGNEES)
    if not has_due_date:
        found.append(NO_DUE_DATE)
    return found


def gate_violations(assignee_count, has_due_date, place=None, action=START, created_at=None):
    """What stops this item entering active work. Empty means it may. created_at: see
    placement_violation (pass the item's own; None for one not saved yet)."""
    found = ownership_violations(assignee_count, has_due_date)
    where = placement_violation(place, action, created_at=created_at)
    if where:
        found.append(where)
    return found


def newly_broken(before, after):
    """Ownership gaps an edit opened on an item that is already active work (audit §6.2: the
    criteria hold for every active item, not only at the door). Gaps it already had don't
    count: legacy items stay editable."""
    return [code for code in after if code in OWNERSHIP and code not in before]


WHERE = {
    "personal": "a personal workspace",
    "intake": "the intake workspace",
    "template": "a template workspace",
    None: "a workspace that hasn't been classified yet",
}


def describe(code, assignee_count=0, place=None):
    """One violation in plain words, written to finish the sentence "It can't count yet:"."""
    place = place or {}
    if code == NO_ASSIGNEE:
        return "nobody owns it"
    if code == MANY_ASSIGNEES:
        return f"it has {assignee_count} owners, and work needs exactly one"
    if code == NO_DUE_DATE:
        return "it has no due date"
    if code == NOT_IN_PORTFOLIO:
        return f"it sits in {WHERE.get(place.get('kind'), WHERE[None])}, not in a Portfolio"
    if code == MERGED_DUPLICATE:
        target = place.get("merged_into_name") or "its canonical Portfolio"
        return f"this workspace was folded into {target}, so new work belongs there"
    if code == NOT_ACTIVE:
        if place.get("program_status") in CLOSED_PROGRAM:
            return f"its program is {place['program_status']}"
        return f"its Portfolio is {place.get('status') or 'not active'}"
    return code


def fix_for(code, place=None):
    """What to do about one violation, written to follow "…, then try again"."""
    place = place or {}
    if code == NOT_ACTIVE:
        # Fork addition: name the person who can actually decide (routing.placement_decider asks
        # the same one): the Program Lead for a closed program, the Portfolio owner otherwise.
        if place.get("program_status") == "paused":
            return "ask the Program Lead to resume the program"
        if place.get("program_status") in CLOSED_PROGRAM:
            return "ask the Program Lead whether the program should restart"
        if place.get("status") == "paused":
            return "ask the Portfolio owner to resume the Portfolio"
        return "ask the Portfolio owner where this work belongs now"
    if code == NOT_IN_PORTFOLIO and place.get("kind") == "intake":
        return "create it in its client's Portfolio, or log it under an Ops Desk project if it's approved ops"
    return {
        NO_ASSIGNEE: "give it exactly one owner",
        MANY_ASSIGNEES: "give it exactly one owner",
        NO_DUE_DATE: "set a due date",
        NOT_IN_PORTFOLIO: "create it in its client's Portfolio",
        MERGED_DUPLICATE: "create it in the canonical Portfolio",
    }.get(code, "")


def join_words(parts):
    parts = [p for p in parts if p]
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


KEEP_WAYS_OUT = {
    "progress": "move it out of progress",
    "cycle": "take it out of the cycle",
    "both": "move it out of progress and out of the cycle",
}


def _sentence(text):
    """Upper-case only the first letter. str.capitalize() would lower-case the rest, and the
    fixes name people and places ("the Program Lead", "an Ops Desk project")."""
    return text[:1].upper() + text[1:]


def refusal_message(ref, violations, assignee_count=0, place=None, action=START, active_in="progress"):
    """The text an enforcing workspace answers with. Says what is missing and what to do.

    action "keep" is an edit to work that is already active; active_in says why it is active
    ("progress", "cycle" or "both"), so the way out offered is one that really works.
    """
    reasons = join_words([describe(v, assignee_count, place) for v in violations])
    fixes = []
    for v in violations:
        fix = fix_for(v, place)
        if fix and fix not in fixes:
            fixes.append(fix)
    verb = {"cycle": "join a cycle", "keep": "lose that"}.get(action, "start")
    if action == "keep":
        way_out = KEEP_WAYS_OUT.get(active_in, KEEP_WAYS_OUT["progress"])
        return (
            f"PMO entry gate: {ref} is active work, so it can't lose that — {reasons}. "
            f"{_sentence(join_words(fixes))}, or {way_out} first. (Rule: No Orphan Work)"
        )
    return (
        f"PMO entry gate: {ref} can't {verb} yet — {reasons}. "
        f"{_sentence(join_words(fixes))}, then try again. (Rule: No Orphan Work)"
    )


def resolve_mode(workspace_mode, default=DEFAULT_MODE):
    """A workspace's own setting wins; "inherit" (or nothing) takes the instance default."""
    if workspace_mode in MODES:
        return workspace_mode
    return default if default in MODES else DEFAULT_MODE


def enters_active_work(previous_group, new_group):
    """Moving INTO the started group is the moment the gate looks. Staying in it is not:
    an item already in progress stays editable whatever it is missing."""
    return new_group == STARTED and previous_group != STARTED


def in_portfolio(workspace_kind, merged_into_kind=None):
    """Counts as part of a portfolio for the rollup: a portfolio, or a duplicate folded into one
    (the logical merge). New work is still asked to go to the canonical one (MERGED_DUPLICATE)."""
    return workspace_kind == "portfolio" or merged_into_kind == "portfolio"


# ---------------------------------------------------------------------------------------
# Dates offered as one-click fixes
# ---------------------------------------------------------------------------------------
def zone_name(project_tz=None, default=None):
    """The timezone whose calendar decides "today" for a project.

    A project's own timezone wins. Plane leaves new projects (and every cycle) at "UTC", which
    says nothing about where the team works, so "UTC" or blank falls back to the PMO's calendar
    (settings.PMO_TIME_ZONE), then to UTC.
    """
    if project_tz and project_tz != "UTC":
        return project_tz
    return default or "UTC"


def local_today(tz_name=None, now=None):
    """Today's date on the given timezone's calendar (unknown names fall back to UTC)."""
    import zoneinfo

    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        zone = zoneinfo.ZoneInfo(tz_name or "UTC")
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        zone = datetime.timezone.utc
    return now.astimezone(zone).date()


def next_friday(today):
    """This week's Friday, or next week's when today is already Friday or the weekend."""
    days = (4 - today.weekday()) % 7
    return today + datetime.timedelta(days=days or 7)


def due_choices(today, cycle_end=None):
    """A few honest dates to choose from. Never invented on someone's behalf: the person picks."""
    choices = [("Today", today), ("Tomorrow", today + datetime.timedelta(days=1)), ("Friday", next_friday(today))]
    if cycle_end and cycle_end >= today:
        choices.append(("End of cycle", cycle_end))
    seen, out = set(), []
    for label, day in choices:
        if day not in seen:
            seen.add(day)
            out.append((label, day))
    return out


# ---------------------------------------------------------------------------------------
# Sprawl: duplicate portfolios, starter templates, empty shells (audit §2)
# ---------------------------------------------------------------------------------------
# Plane seeds every new workspace with one project holding these items (seeds/data/issues.json).
SEED_ISSUE_TITLES = frozenset(
    {
        "Welcome to Plane 👋",
        "1. Create Projects 🎯",
        "2. Invite your team 🤜🤛",
        "3. Create and assign Work Items ✏️",
        "4. Visualize your work 🔮",
        "5. Use Cycles to time box tasks 🗓️",
        "6. Customize your settings ⚙️",
    }
)
SEED_CYCLE_NAMES = frozenset({"Cycle 1: Getting Started with Plane", "Cycle 2: Collaboration & Customization"})


def is_seed_title(title):
    return (title or "").strip() in SEED_ISSUE_TITLES


def is_starter_project(item_count, seed_item_count):
    """A project whose every item is Plane's onboarding boilerplate."""
    return item_count > 0 and seed_item_count == item_count


_STOP = {"the", "and", "of", "a", "an", "pvt", "ltd", "group", "page", "com", "lk", "co", "uk", "ta"}


def normalize_name(name):
    """'Acme-X Computers' → 'acmexcomputers'; 'Nova OS' → 'novaos'."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower().replace("&", "and"))


def name_key(name):
    """The first meaningful word, joined across hyphens: 'Acme-X Computers' → 'acmex'."""
    words = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", (name or "").lower())
    for word in words:
        word = word.replace("-", "")
        if word not in _STOP and len(word) >= 3:
            return word
    return normalize_name(name)


def duplicate_clusters(workspaces, ignore_keys=()):
    """Groups of workspaces that are probably one client spelled twice.

    workspaces: iterable of (id, name). Returns [{"confidence", "ids", "names"}]:
      "same_name"  identical once case, spaces and punctuation go (NovaOS / Nova OS)
      "similar"    the first meaningful word matches or nearly does (Orchida / Orcida)
    Only ever a suggestion: a person decides, and records it as merged_into.
    """
    items = [(wid, name, normalize_name(name), name_key(name)) for wid, name in workspaces]
    parent = {wid: wid for wid, *_ in items}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    same = set()
    for i, (a, _, na, ka) in enumerate(items):
        for b, _, nb, kb in items[i + 1 :]:
            if na and na == nb:
                parent[find(a)] = find(b)
                same.add(frozenset((a, b)))
            elif ka in ignore_keys or kb in ignore_keys:
                continue
            elif len(ka) >= 4 and len(kb) >= 4 and (
                ka == kb or difflib.SequenceMatcher(None, ka, kb).ratio() >= 0.85
            ):
                parent[find(a)] = find(b)

    groups = {}
    for wid, name, *_ in items:
        groups.setdefault(find(wid), []).append((wid, name))
    clusters = []
    for members in groups.values():
        if len(members) < 2:
            continue
        ids = [m[0] for m in members]
        all_same = all(frozenset((x, y)) in same for i, x in enumerate(ids) for y in ids[i + 1 :])
        clusters.append(
            {"confidence": "same_name" if all_same else "similar", "ids": ids, "names": [m[1] for m in members]}
        )
    clusters.sort(key=lambda c: (c["confidence"] != "same_name", -len(c["ids"]), c["names"][0].lower()))
    return clusters


# ---------------------------------------------------------------------------------------
# Suggestions for classifying what already exists (the plan command's "suggest")
# ---------------------------------------------------------------------------------------
OPS_HINTS = ("desk", "weekly", "daily", "monthly", "retainer", "ops", "operations", "support",
             "maintenance", "routine", "recurring", "calendar", "publishing", "posting", "community manage")
FOLDER_HINTS = ("invoice", "report", "deliverable", "admin", "misc", "general", "inbox", "notes", "documents")
INTAKE_HINTS = ("ad-hoc", "adhoc", "ad hoc", "intake", "requests", "inbox")


def suggest_project_kind(name):
    """(kind, reason). kind is "project", "ops" or "folder" (an admin bucket to archive)."""
    lower = (name or "").lower()
    for hint in FOLDER_HINTS:
        if hint in lower:
            return "folder", f'name contains "{hint}": looks like an admin bucket, not a deliverable'
    for hint in OPS_HINTS:
        if hint in lower:
            return "ops", f'name contains "{hint}": looks recurring'
    return "project", "default: a finite project unless it recurs"


def suggest_workspace_kind(name, project_count, item_count, all_projects_starter, person_names=()):
    """(kind, reason) for a workspace nobody has classified."""
    lower = (name or "").lower().strip()
    if project_count == 0 or item_count == 0:
        return "template", "empty shell: no projects or no items"
    if all_projects_starter:
        return "template", "only Plane's starter items"
    for hint in INTAKE_HINTS:
        if hint in lower:
            return "intake", f'name contains "{hint}"'
    names = {n.lower().strip() for n in person_names if n and len(n.strip()) >= 3}
    if lower in names or any(lower.startswith(n + " ") or lower.startswith(n + "-") for n in names):
        return "personal", "named after a person"
    if lower in ("personal", "my workspace", "personality"):
        return "personal", "named as a personal space"
    return "portfolio", "default: a client, venture or core function"


# ---------------------------------------------------------------------------------------
# Each layer's checks (audit §3, §4, §6). Inputs are plain dicts built by hierarchy.py.
# Each returns a list of {"code", "text"}; empty means the layer is sound.
# ---------------------------------------------------------------------------------------
def _p(code, text):
    return {"code": code, "text": text}


def portfolio_problems(p):
    """p: kind, owner, merged_into (slug|None), merged_into_kind, merged_into_is_merged, self_slug."""
    out = []
    if not p.get("kind"):
        out.append(_p("unclassified", "Not classified: is this a Portfolio, a personal space, intake or a template?"))
        return out
    if p.get("merged_into"):
        if p.get("merged_into") == p.get("self_slug"):
            out.append(_p("merged_into_self", "Recorded as merged into itself."))
        elif p.get("merged_into_kind") != "portfolio":
            out.append(_p("merged_into_not_portfolio", "Merged into a workspace that isn't a Portfolio."))
        elif p.get("merged_into_is_merged"):
            out.append(
                _p("merge_chain", "Merged into a workspace that is itself merged: point it at the canonical one.")
            )
    if p.get("kind") == "portfolio" and not p.get("merged_into") and not p.get("owner"):
        out.append(_p("no_owner", "No owner in leadership for this Portfolio."))
    return out


def program_problems(g):
    """g: project_count, ops_project_ids, foreign_project_ids, owner, outcome_metric, target_date,
    lead_project_in_program (bool|None), anchor (None|{"in_lead_project": bool})."""
    out = []
    if g.get("project_count", 0) < 2:
        out.append(_p("too_few_projects", "A Program needs 2+ projects that must succeed together; this has "
                      f"{g.get('project_count', 0)}. Fewer than two is just a project."))
    if g.get("ops_project_ids"):
        out.append(_p("ops_in_program", "Includes an Ops Desk. Programs group finite projects; keep desks out."))
    if g.get("foreign_project_ids"):
        out.append(_p("project_outside_portfolio", "Includes a project from another Portfolio."))
    if not g.get("owner"):
        out.append(_p("no_owner", "No Program Lead."))
    if not (g.get("outcome_metric") or "").strip():
        out.append(_p("no_outcome_metric", "No outcome metric: what proves the shared outcome happened?"))
    if not g.get("target_date"):
        out.append(_p("no_target_date", "No target date."))
    if g.get("lead_project_in_program") is None:
        out.append(_p("no_lead_project", "No lead project to hold the anchor item."))
    elif g.get("lead_project_in_program") is False:
        out.append(_p("lead_project_outside", "The lead project isn't one of the program's projects."))
    anchor = g.get("anchor")
    if anchor is None:
        out.append(_p("no_anchor", "No anchor item tracking the outcome itself (audit §4, Part 3)."))
    elif not anchor.get("in_lead_project", True):
        out.append(_p("anchor_outside_lead", "The anchor item isn't in the lead project."))
    return out


def project_problems(j):
    """j: kind, lead, start_date, target_date, deliverable, workspace_in_portfolio."""
    out = []
    kind = j.get("kind")
    if not kind:
        out.append(_p("unclassified", "Not classified: a finite Project, or a recurring Ops Desk?"))
    if not j.get("lead"):
        out.append(_p("no_owner", "No single owner (Project Lead)."))
    if kind == "project":
        if not j.get("target_date"):
            out.append(_p("no_end_date", "No end date: a project is finite."))
        if not j.get("start_date"):
            out.append(_p("no_start_date", "No start date."))
        if not (j.get("deliverable") or "").strip():
            out.append(_p("no_deliverable", 'No deliverable: what has to exist for this to be "done"?'))
        if j.get("start_date") and j.get("target_date") and j["start_date"] > j["target_date"]:
            out.append(_p("dates_reversed", "Starts after it ends."))
    if j.get("workspace_in_portfolio") is False:
        out.append(_p("outside_portfolio", "Lives outside a Portfolio workspace."))
    return out


def cycle_sync(current_cycles):
    """current_cycles: [{"project": name, "start": date|None, "end": date|None}] — one per program
    project, start/end None when it has no current cycle. Report §4 Part 2: synchronized cycles."""
    problems = []
    missing = [c["project"] for c in current_cycles if not c.get("start")]
    if missing:
        problems.append(_p("no_current_cycle", f"No current cycle in {join_words(missing)}."))
    windows = {(c["start"], c["end"]) for c in current_cycles if c.get("start")}
    if len(windows) > 1:
        problems.append(_p("cycles_out_of_sync", "Current cycles have different dates across the program's projects."))
    return {"ok": not problems, "problems": problems}


def completion_pct(done, total):
    return round(100 * done / total) if total else None
