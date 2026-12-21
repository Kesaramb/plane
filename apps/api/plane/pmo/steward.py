# Fork addition: the steward — the PMO's second ask.
#
# The guide asks at the moment someone acts (guide.py). That covers most gaps, but not all:
#
#   nobody acted        an item went quiet in progress, slipped past its due date, or joined an
#                       upcoming cycle that has since started, and no request ever came to check it
#   somebody ignored    a nudge sat on a card for a day and the gap is still there
#   nobody's job yet    a project nobody classified, a portfolio with no owner, a weekly review
#                       that stopped happening, two workspaces that are one client
#
# So once a day (celery beat, plane/celery.py; or `manage.py pmo_steward` by hand) the steward
# looks at everything and asks the one person best placed to settle each gap, in the same nudges
# the guide uses. It goes through guide.raise_nudge and the guide's raise_* helpers, so a snoozed
# nudge stays snoozed, the same gap never stacks a second card, and each nudge still resolves
# itself the moment the gap is fixed anywhere.
#
# WHAT IT ASKS, MOST IMPORTANT FIRST
#   1 gate                active work that can't count: no single owner or no due date → its one
#                         owner, else the project lead. When all that's left is where it sits (the
#                         intake workspace, a folded duplicate) → whoever can settle that
#                         (guide.placement_receiver), never the worker, who can't. When all that's
#                         left is a pause, the item has no card of its own: see paused_work
#   2 silent              in progress with no update for 5+ days → each owner: "Still on it?"
#                         ("Still on it" is an answer: it counts as the update)
#   3 overdue             open and past its due date where the project's team works → each owner,
#                         with new dates to pick
#   4 classify_project    a project with open work that is neither a Project nor an Ops Desk yet,
#     project_setup       or a classified one missing its owner, dates or deliverable, or a finite
#     project_late        one past its end date with work still open → its lead; a project its lead
#     folder              called an admin folder, still holding open work → a workspace admin
#   5 classify_workspace  a workspace with real work that isn't placed in the hierarchy → its owner
#   6 program             an active program with structural gaps, cycles out of step, no handoffs
#                         between its projects, late handoffs or a late anchor item → its lead
#     paused_work         a paused Portfolio, or a paused or cancelled program, where owned, dated
#                         work is still under way → whoever decides there, ONE card per pause, never
#                         one per item: pausing stops new work, not what's already going. "Let them
#                         finish" settles it for that pause (steward_actions.py)
#   7 duplicates          two workspaces that look like one client → the PMO (instance) admins
#   8 portfolio / review  a portfolio with no owner, or a weekly review gone stale → its owner,
#                         else the PMO admins (else, on an instance with none, the workspace's owner)
#   9 teams               the five core teams (audit §6.1) missing, or without a lead → the PMO
#                         admins, in one card
# Program, review and portfolio cards go only to people still active in that workspace; for someone
# who left, the next person in line is asked. Then it posts each action nudge about a work item that
# sat unanswered for a day to the person's Plane inbox, once (never a placement gap: that is settled
# at the review, not by chasing anyone's inbox).
#
# NOBODY WAKES UP TO A WALL
# At most `per_user_cap` new cards per person per day, counting every card the PMO raised them
# since midnight on its calendar (settings.PMO_TIME_ZONE), the most important first, and at most one
# card per item per person; the rest wait for tomorrow. Nobody is given new ones while they already
# have a full list open (OPEN_CEILING, what the banner shows at most): unanswered cards piling up day
# after day would be the same wall, only slower. Inbox posts are capped per run too. Only one run
# works at a time (a Postgres advisory lock), so running it by hand while the daily one is going
# changes nothing. Nothing here ranks or compares people: each person only ever hears about their
# own gaps.
#
# WHERE IT STAYS QUIET
# A workspace whose gate mode is "off", a template workspace, a killed or archived portfolio, and
# Plane's onboarding seed items wherever they are still just boilerplate. Merged duplicates and
# paused portfolios are not skipped: new work there still can't count, and whoever can settle
# that is told why. Work that was already under way when a portfolio or program was paused is
# asked about once for the whole of it (paused_work), not item by item, every night.
#
# WHY IT READS IN BULK
# The live instance has ~90 workspaces and ~4k items. Everything the passes need is read in a
# handful of aggregate queries, and the open nudges are re-checked against that same snapshot, so
# the per-item cost is paid only for the few new nudges each person gets. A whole run takes seconds.
import datetime
import logging
import time
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import connection
from django.db.models import Count, F, Q
from django.utils import timezone

from plane.db.models import (
    Cycle,
    CycleIssue,
    Decision,
    DecisionKind,
    Issue,
    IssueRelation,
    Nudge,
    NudgeLevel,
    PortfolioKind,
    PortfolioProfile,
    PortfolioStatus,
    Program,
    ProgramProject,
    ProgramStatus,
    Project,
    ProjectMember,
    ProjectProfile,
    User,
    Workspace,
    WorkspaceMember,
)
from plane.license.models import InstanceAdmin

from . import gate, guide, hierarchy, routing, rules, steward_actions

log = logging.getLogger("plane.api")

PER_USER_CAP = 5
# No new nudges for someone who already has this many open: the most the banner lists at once.
OPEN_CEILING = guide.LIST_LIMIT
# An action nudge about a work item that sat this long, still open, goes to the Plane inbox (once).
ESCALATE_AFTER = datetime.timedelta(hours=24)
# Fork addition: each daily run starts at the same minute and raises its cards a few seconds in, so
# yesterday's card is a few seconds short of 24 hours old when today's run looks. Without this slack
# it waited for the run after: 48 hours, not the day the README promises.
ESCALATE_SLACK = datetime.timedelta(hours=1)
# Fork addition: one run at a time (pg_try_advisory_lock on this key, "pmo_stwd"). Raising is safe
# twice over, but two runs at once would each count the day's cards before the other raised any.
RUN_LOCK = 0x706D6F5F73747764
# Kinds never posted to the inbox: a refusal only explains a toast; it is not a gap to chase. Work
# under way in a paused portfolio or program is settled by the person who paused it, not by an inbox
# (it is about no one item, so the inbox couldn't show it anyway).
NOT_ESCALATED = ("refused", "paused_work")
# Kinds that are not asks, so they don't count against the daily cap: a refusal only explains a toast.
NOT_ASKS = ("refused",)
WORKSPACE_ADMIN = 20
CLOSED = (PortfolioStatus.KILLED, PortfolioStatus.ARCHIVED)
STANDING = (PortfolioStatus.ACTIVE, PortfolioStatus.PAUSED)
ITEM_KINDS = ("gate", "silent", "overdue")
PRIORITY = {
    "gate": 1,
    "silent": 2,
    "overdue": 3,
    "classify_project": 4,
    "project_setup": 4,
    "project_late": 4,
    "folder": 4,
    "classify_workspace": 5,
    "program": 6,
    "paused_work": 6,
    "duplicates": 7,
    "portfolio": 8,
    "review": 8,
    "teams": 9,
}
# Most problems spelled out on one program card; the count says how many there are.
PROGRAM_SHOWN = 4
# Most merge targets and owner choices offered on one card.
CHOICES_SHOWN = 4
_UNSET = object()


# ---------------------------------------------------------------------------------------
# the nudges only the steward raises (the guide's resolvers call back into these to keep the
# wording and buttons of a still-open nudge current)
# ---------------------------------------------------------------------------------------
def silent_actions(url):
    """The "Still on it?" card's buttons. Fork addition: "Still on it" is an answer (guide's
    still_on_it marks the item as touched and notes it in its history), not a snooze: the banner's
    own "Not now" is the snooze, on this card as on every other."""
    return [
        {"id": "complete", "label": "It's done"},
        {"id": "to_todo", "label": "Back to Todo"},
        {"id": "still_on_it", "label": "Still on it"},
        {"id": "open", "label": "Open", "url": url},
    ]


def raise_silent(issue, user_id, respect_snooze=True):
    """Ask "Still on it?" about work in progress with no update for SILENT_DAYS. Any update settles it."""
    url = guide.issue_url(issue)
    return guide.raise_nudge(
        user_id,
        f"silent:{issue.id}",
        "silent",
        f"Still on {gate.ref(issue)}?",
        f"“{issue.name}” has been in progress with no update for {rules.SILENT_DAYS}+ days. If it's finished, "
        "mark it done; if it's waiting on something, move it back to Todo so the board tells the truth; if "
        "you're still on it, just say so.",
        silent_actions(url),
        url=url,
        workspace_id=issue.workspace_id,
        project_id=issue.project_id,
        issue_id=issue.id,
        respect_snooze=respect_snooze,
    )


DUE_LABELS = {
    "Today": "Due today",
    "Tomorrow": "Due tomorrow",
    "Friday": "Due Friday",
    "End of cycle": "Due when the cycle ends",
}


def overdue_title(issue):
    return _overdue_title(gate.ref(issue), issue.target_date)


def _overdue_title(item_ref, target_date):
    return f"{item_ref} was due {target_date:%a %d %b}"[:255]


def overdue_dates(today, cycle_end=None, start_date=None):
    """The new dates an overdue nudge offers today, as (label, date): none before the item starts."""
    return [(label, day) for label, day in rules.due_choices(today, cycle_end) if not start_date or day >= start_date]


def offered_dates(nudge):
    return [a.get("value") for a in nudge.actions if isinstance(a, dict) and a.get("id") == "set_due"]


def overdue_actions(issue, today, cycle_end=None):
    actions = [
        {"id": "set_due", "label": DUE_LABELS.get(label, label), "value": day.isoformat()}
        for label, day in overdue_dates(today, cycle_end, issue.start_date)
    ]
    actions.append({"id": "complete", "label": "It's done"})
    actions.append({"id": "open", "label": "Open", "url": guide.issue_url(issue)})
    return actions


def raise_overdue(issue, user_id, today=None, cycle=_UNSET, respect_snooze=True):
    """Past its due date and still open. Offers honest new dates (today, tomorrow, Friday, the
    end of its cycle) and "done"; never picks a date for anyone. "Today" is where the project's team
    works (guide.today_for), not the server's date."""
    today = today or guide.today_for(issue.project)
    cycle = guide.committed_cycle(issue) if cycle is _UNSET else cycle
    return guide.raise_nudge(
        user_id,
        f"overdue:{issue.id}",
        "overdue",
        overdue_title(issue),
        f"“{issue.name}” is past its due date. Pick a date it can really land, or mark it done if it already has.",
        overdue_actions(issue, today, guide.cycle_last_day(cycle)),
        url=guide.issue_url(issue),
        workspace_id=issue.workspace_id,
        project_id=issue.project_id,
        issue_id=issue.id,
        respect_snooze=respect_snooze,
    )


def refresh_overdue(nudge, issue):
    """Keep an open overdue nudge's dates current. A date offered on an earlier day can be today's
    overdue date (Tuesday's "Due today" is in the past by Friday, even while Friday is still one of
    the choices), so the buttons are rebuilt whenever they differ from what today would offer."""
    today = guide.today_for(issue.project)
    cycle = guide.committed_cycle(issue)
    current = [day.isoformat() for _, day in overdue_dates(today, guide.cycle_last_day(cycle), issue.start_date)]
    if offered_dates(nudge) == current and nudge.title == overdue_title(issue):
        return nudge
    return raise_overdue(issue, nudge.user_id, today, cycle=cycle, respect_snooze=False)


def _sync_problems(plan):
    """What sync_plan says about the program's cycles, as problems a person can act on."""
    out = []
    reference = plan.get("reference")
    if plan["to_create"] and reference:
        names = rules.join_words([row["project"] for row in plan["to_create"]])
        start = datetime.date.fromisoformat(reference["start_date"])
        end = datetime.date.fromisoformat(reference["end_date"])
        verb = "needs" if len(plan["to_create"]) == 1 else "need"
        out.append(
            {
                "code": "cycles_out_of_sync",
                "text": f"{names} {verb} a cycle on {start:%d %b}–{end:%d %b} to match "
                f"{reference['project']} ({reference['name']}).",
            }
        )
    for row in plan["conflicts"]:
        out.append({"code": "cycle_conflict", "text": row["reason"]})
    for row in plan["skipped"]:
        if row.get("project_id"):  # "no lead project" is already one of rules.program_problems
            out.append({"code": "no_cycle_to_follow", "text": row["reason"]})
    return out


def _project_today(zone, now, cache):
    """Today where a project's team works (rules.zone_name: its own timezone, else the PMO's)."""
    if zone not in cache:
        cache[zone] = rules.local_today(rules.zone_name(zone, getattr(settings, "PMO_TIME_ZONE", "UTC")), now=now)
    return cache[zone]


def program_timing(programs, now=None):
    """{program id: {"handoffs", "late_handoffs", "anchor_due"}} for these programs, in a few
    queries for all of them.

    Fork addition: the Program Sync's own subject (audit §4 Part 3). A handoff is a Plane relation
    between items of two of the program's projects (hierarchy.HANDOFF_TYPES), read the way the
    rollup reads it: late when the upstream item is still open past its due date. anchor_due is the
    anchor item's due date when that has passed with the anchor still open, else None.
    """
    programs = list(programs)
    out = {p.id: {"handoffs": 0, "late_handoffs": 0, "anchor_due": None} for p in programs}
    if not programs:
        return out
    now = now or timezone.now()
    members = defaultdict(set)
    for program_id, project_id in ProgramProject.objects.filter(
        program_id__in=list(out), project__deleted_at__isnull=True, project__archived_at__isnull=True
    ).values_list("program_id", "project_id"):
        members[program_id].add(project_id)
    project_ids = set().union(*members.values()) if members else set()
    todays = {}
    if project_ids:
        live = Issue.issue_objects.filter(project_id__in=project_ids).values("id")
        sides = ("issue", "related_issue")
        rows = (
            IssueRelation.objects.filter(
                relation_type__in=hierarchy.HANDOFF_TYPES, issue__in=live, related_issue__in=live
            )
            .exclude(issue__project_id=F("related_issue__project_id"))
            .values(
                "relation_type",
                *[f"{side}__{field}" for side in sides for field in ("project_id", "project__timezone")],
                *[f"{side}__{field}" for side in sides for field in ("state__group", "target_date")],
            )
        )
        for row in rows:
            # "issue blocked_by related_issue": the upstream item (the handoff's sender) is related_issue
            up, down = ("related_issue", "issue") if row["relation_type"] == "blocked_by" else sides
            due = row[f"{up}__target_date"]
            late = bool(
                row[f"{up}__state__group"] not in hierarchy.CLOSED_GROUPS
                and due
                and due < _project_today(row[f"{up}__project__timezone"], now, todays)
            )
            for program_id, mine in members.items():
                if row[f"{up}__project_id"] in mine and row[f"{down}__project_id"] in mine:
                    out[program_id]["handoffs"] += 1
                    out[program_id]["late_handoffs"] += int(late)
    anchors = {p.anchor_issue_id: p.id for p in programs if p.anchor_issue_id}
    for row in Issue.issue_objects.filter(id__in=list(anchors), state__group__in=rules.OPEN_GROUPS).values(
        "id", "target_date", "project__timezone"
    ):
        if row["target_date"] and row["target_date"] < _project_today(row["project__timezone"], now, todays):
            out[anchors[row["id"]]]["anchor_due"] = row["target_date"]
    return out


def _timing_problems(facts, timing):
    """Handoffs and the anchor's date as problems the Program Lead can act on. The wording of the
    first two is the rollup's own (hierarchy.py), so the card and the dashboard say the same."""
    out = []
    if facts.get("project_count", 0) >= 2 and not timing["handoffs"]:
        out.append(
            rules._p(
                "no_handoffs",
                "No integration milestones: link where one project's output feeds another "
                "(a blocked-by relation between their items).",
            )
        )
    late = timing["late_handoffs"]
    if late:
        out.append(rules._p("handoffs_overdue", f"{late} handoff{'s are' if late != 1 else ' is'} overdue."))
    if timing["anchor_due"]:
        out.append(
            rules._p(
                "anchor_overdue",
                f"The anchor item was due {timing['anchor_due']:%a %d %b} and isn't done yet: land it, "
                "or agree a new date at the Program Sync.",
            )
        )
    return out


def program_gaps(program, facts=None, now=None, timing=None):
    """What the Program Sync still has to settle about an active program: (problems, sync plan).

    The program's own structure (rules.program_problems on hierarchy.program_facts), what its
    anchor item says about its status, whether its projects share one cycle (audit §4 Parts 2
    and 3), and (fork addition) its handoffs and its anchor's date (program_timing), so the
    Program Lead is asked before the Program Sync, not left to read the rollup. The plan is None
    when there is nothing to line the cycles up against yet. timing: program_timing's entry for
    this program, when the caller read it in bulk.
    """
    facts = facts if facts is not None else hierarchy.program_facts(program)
    problems = rules.program_problems(facts)
    anchor = facts.get("anchor")
    problems += hierarchy.program_extra_problems(program, anchor["done"] if anchor else None)
    plan = None
    if facts.get("project_count", 0) >= 2 and facts.get("lead_project_in_program"):
        plan = hierarchy.sync_plan(program, now)
        problems += _sync_problems(plan)
    if program.status == ProgramStatus.ACTIVE:
        timing = timing if timing is not None else program_timing([program], now)[program.id]
        problems += _timing_problems(facts, timing)
    return problems, plan


def raise_program(program, user_id, problems=None, plan=None, respect_snooze=True):
    """Ask the Program Lead to settle what the program is missing. When its projects' cycles are
    out of step and the PMO can line them up, that is one button (sync_cycle)."""
    if problems is None:
        problems, plan = program_gaps(program)
    if not problems:
        return None
    lead = program.lead_project if program.lead_project_id else None
    url = guide.project_url(lead) if lead else guide.workspace_url(program.workspace)
    actions = []
    # Fork addition: the Program Lead's button only while they're still in the program's workspace
    # (guide._act_sync_cycle checks the same when it's pressed)
    can_sync = (
        program.owner_id == user_id and guide.in_workspace(user_id, program.workspace_id)
    ) or guide.is_instance_admin(user_id)
    if plan and plan["to_create"] and can_sync:
        n = len(plan["to_create"])
        actions.append({"id": "sync_cycle", "label": f"Add {n} matching cycle{'s' if n != 1 else ''}"})
    actions.append({"id": "open", "label": "Open the lead project" if lead else "Open", "url": url})
    shown = " ".join(p["text"] for p in problems[:PROGRAM_SHOWN])
    more = len(problems) - PROGRAM_SHOWN
    if more > 0:
        shown += f" …and {more} more."
    count = len(problems)
    return guide.raise_nudge(
        user_id,
        f"program:{program.id}",
        "program",
        f"[{program.code}] {program.name}: {count} thing{'s' if count != 1 else ''} to settle",
        f"{shown} Settle {'them' if count != 1 else 'it'} before the next Program Sync.",
        actions,
        url=url,
        workspace_id=program.workspace_id,
        project_id=program.lead_project_id,
        program_id=program.id,
        respect_snooze=respect_snooze,
    )


def _or_words(parts):
    parts = [p for p in parts if p]
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " or " + parts[-1]


def raise_duplicates(fold, targets, user_id, respect_snooze=True):
    """Two workspaces that look like one client (audit §2). fold: the workspace to fold, as
    (id, name); targets: the standing Portfolios it could fold into, [(id, name)].

    Folding is logical (PortfolioProfile.merged_into): its work counts in the Portfolio from then on
    and nothing is moved. "Different clients" records that, so the PMO doesn't ask again.
    """
    fold_id, fold_name = fold
    targets = list(targets)[:CHOICES_SHOWN]
    if not targets:
        return None
    workspace = Workspace.objects.filter(id=fold_id).only("slug").first()
    url = guide.workspace_url(workspace) if workspace else ""
    actions = [{"id": "merge_into", "label": f"Fold into {name}", "value": str(wid)} for wid, name in targets]
    actions.append({"id": "not_duplicates", "label": "Different clients"})
    return guide.raise_nudge(
        user_id,
        f"duplicates:{fold_id}",
        "duplicates",
        f"Is {fold_name} the same client as {_or_words([name for _, name in targets])}?",
        "One client in two workspaces splits its work and hides its real health. Folding "
        f"{fold_name} into its Portfolio counts its work there from now on; nothing is moved or deleted. "
        "If they're different clients, say so and the PMO won't ask again.",
        actions,
        url=url,
        workspace_id=fold_id,
        respect_snooze=respect_snooze,
    )


def raise_portfolio_owner(workspace, user_id, others=(), respect_snooze=True):
    """A Portfolio nobody in leadership owns (audit §5: someone answers for it at the review).
    The receiver can take it, or name one of the workspace's admins."""
    actions = [{"id": "set_portfolio_owner", "label": "I do", "value": str(user_id)}]
    for other in [o for o in others if o and o != user_id][: CHOICES_SHOWN - 1]:
        actions.append({"id": "set_portfolio_owner", "label": guide.display(other), "value": str(other)})
    actions.append({"id": "open", "label": "Open", "url": guide.workspace_url(workspace)})
    return guide.raise_nudge(
        user_id,
        f"portfolio:{workspace.id}",
        "portfolio",
        f"Who owns {workspace.name}?",
        "Every Portfolio needs one owner in leadership: the person who answers for it at the weekly "
        "Portfolio Review. Nobody is named for this one yet.",
        actions,
        url=guide.workspace_url(workspace),
        workspace_id=workspace.id,
        respect_snooze=respect_snooze,
    )


def review_due(last_reviewed_at, now=None):
    """The weekly review is overdue: never held, or last held more than 8 days ago."""
    return hierarchy._stale(last_reviewed_at, now or timezone.now())


def _last_review(last_reviewed_at):
    if last_reviewed_at is None:
        return "It hasn't been reviewed yet."
    return f"It was last reviewed on {timezone.localtime(last_reviewed_at):%a %d %b}."


def raise_review(user_id, workspace=None, program=None, last_reviewed_at=None, respect_snooze=True):
    """The weekly review gone stale (audit §5). One button records "reviewed, no change", which is
    a Decision like any other, so next week can see it happened."""
    actions = [{"id": "mark_reviewed", "label": "Reviewed, no change"}]
    if program is not None:
        lead = program.lead_project if program.lead_project_id else None
        url = guide.project_url(lead) if lead else guide.workspace_url(program.workspace)
        actions.append({"id": "open", "label": "Open", "url": url})
        return guide.raise_nudge(
            user_id,
            f"review:program:{program.id}",
            "review",
            f"Program Sync for [{program.code}] {program.name}",
            f"{_last_review(program.last_reviewed_at)} The Program Sync asks: will these projects hit the "
            "outcome together? Check the handoffs and the anchor item; if nothing needs to change, mark it reviewed.",
            actions,
            url=url,
            workspace_id=program.workspace_id,
            project_id=program.lead_project_id,
            program_id=program.id,
            respect_snooze=respect_snooze,
        )
    url = guide.workspace_url(workspace)
    actions.append({"id": "open", "label": "Open", "url": url})
    return guide.raise_nudge(
        user_id,
        f"review:{workspace.id}",
        "review",
        f"Weekly review for {workspace.name}",
        f"{_last_review(last_reviewed_at)} The Portfolio Review asks: are we funding and staffing the right "
        "things? Start, pause, reallocate or kill; if nothing needs to change, mark it reviewed.",
        actions,
        url=url,
        workspace_id=workspace.id,
        respect_snooze=respect_snooze,
    )


def person_names(user_ids):
    """{user id string: the name shown in Plane} in one query. Never the email address."""
    ids = [uid for uid in user_ids if uid]
    if not ids:
        return {}
    names = {}
    for row in User.objects.filter(id__in=ids).values("id", "display_name", "first_name", "last_name"):
        full = " ".join(part for part in (row["first_name"], row["last_name"]) if part).strip()
        names[str(row["id"])] = row["display_name"] or full or "someone"
    return names


def distinct_pairs(workspace_ids=None):
    """Pairs of workspaces a PMO admin said are different clients ("Different clients" on a
    duplicates nudge), as frozensets of id strings. Stored as Decisions, so it is on the record."""
    rows = Decision.objects.filter(kind=DecisionKind.REVIEWED, changes__has_key="distinct_from")
    if workspace_ids is not None:
        rows = rows.filter(workspace_id__in=list(workspace_ids))
    pairs = set()
    for workspace_id, changes in rows.values_list("workspace_id", "changes"):
        value = (changes or {}).get("distinct_from") or []
        others = value[-1] if value and isinstance(value[-1], list) else []
        for other in others:
            pairs.add(frozenset((str(workspace_id), str(other))))
    return pairs


# ---------------------------------------------------------------------------------------
# the run
# ---------------------------------------------------------------------------------------
class Candidate:
    """One gap the steward could ask about: who, which nudge, and how to raise it."""

    __slots__ = ("kind", "key", "user_id", "sort", "subject", "issue_id", "target", "make")

    def __init__(self, kind, key, user_id, sort, subject, make, target=None, issue_id=None):
        self.kind = kind
        self.key = key
        self.user_id = user_id
        self.sort = sort
        self.subject = subject
        self.make = make  # called with the loaded target (or None) to raise the nudge
        self.target = target  # ("issue" | "project" | "workspace", id), loaded in bulk when chosen
        self.issue_id = issue_id


def run(today=None, per_user_cap=PER_USER_CAP, dry_run=False):
    """One steward pass. Returns a summary dict (see Steward.summary); with dry_run, nothing is
    written and the summary lists what would be raised ("would_raise") and posted ("would_post")."""
    if not guide.guidance_enabled():
        log.info("pmo steward: the guide is switched off, nothing to do")
        return {"ok": True, "skipped": "The PMO guide is switched off.", "dry_run": dry_run}
    return Steward(today, per_user_cap, dry_run).run()


def _uuid(value):
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def pmo_zone():
    """The PMO's own calendar (settings.PMO_TIME_ZONE): when its day starts, for the daily cap."""
    name = rules.zone_name(None, getattr(settings, "PMO_TIME_ZONE", "UTC"))
    try:
        return ZoneInfo(name)
    except Exception:  # an unknown zone name must not cost the run
        return ZoneInfo("UTC")


@contextmanager
def run_lock():
    """Yields True when this run may go ahead: no other steward run holds the lock. A session lock,
    released at the end (or when the connection closes, if the worker dies mid-run)."""
    if connection.vendor != "postgresql":
        yield True
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [RUN_LOCK])
        got = bool(cursor.fetchone()[0])
    try:
        yield got
    finally:
        if got:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [RUN_LOCK])


class Steward:
    def __init__(self, today=None, per_user_cap=PER_USER_CAP, dry_run=False):
        self.now = timezone.now()
        # Fork addition: "today" is where each project's team works (project_today); a given `today`
        # pins every project to it (the command's --today preview, tests). The summary shows the
        # PMO's own date.
        self.pinned_today = today
        self.todays = {}
        self.today = today or rules.local_today(pmo_zone().key, now=self.now)
        self.cap = max(0, int(per_user_cap))
        self.dry_run = dry_run
        self.candidates = []
        self.ctx_cache = {}
        self.deciders = {}
        # filled by the passes; empty if a pass fails, so the rest of the run still works
        self.open_nudges = []
        self.snoozed = set()
        self.snoozed_summaries = []
        self.failing = {}
        self.programs = []
        self.program_open = set()
        self.review_open = set()
        self.open_count = Counter()
        self.folders = set()
        self.members = set()
        self.paused = defaultdict(list)
        self.paused_scopes = {}
        self.covered = {}
        self.summary = {
            "ok": True,
            "dry_run": dry_run,
            "today": self.today.isoformat(),
            "raised": 0,
            "by_kind": {},
            "people": 0,
            "held": 0,
            "kept": 0,
            "snoozed": 0,
            "resolved": 0,
            "escalated": 0,
            "escalation_held": 0,
            "errors": 0,
        }
        if dry_run:
            self.summary["would_raise"] = []
            self.summary["would_post"] = []

    # ---------------------------------------------------------------- plumbing
    def safely(self, fn, *args):
        try:
            return fn(*args)
        except Exception:
            self.summary["errors"] += 1
            log.exception("pmo steward: %s failed", getattr(fn, "__name__", fn))
            return None

    def add(self, candidate):
        if candidate.user_id:
            self.candidates.append(candidate)

    def run(self):
        if self.dry_run:  # writes nothing, so it may look while a real run works
            return self._run()
        with run_lock() as free:
            if not free:
                log.warning("pmo steward: another run is still going; this one did nothing")
                self.summary.update(ok=False, skipped="Another steward run is still going, so this one did nothing.")
                return self.summary
            return self._run()

    def _run(self):
        started = time.monotonic()
        try:
            self.load()
        except Exception:  # without the snapshot there is nothing to go on; say so and stop
            log.exception("pmo steward: could not read the snapshot")
            self.summary.update(ok=False, errors=self.summary["errors"] + 1)
            return self.summary
        for step in (
            self.pass_items,
            self.pass_paused_work,
            self.pass_projects,
            self.pass_workspaces,
            self.pass_programs,
            self.pass_duplicates,
            self.pass_portfolios,
            self.pass_teams,
        ):
            self.safely(step)
        self.safely(self.housekeeping)
        self.safely(self.raise_chosen)
        self.safely(self.settle_covered)
        self.safely(self.escalate)
        if self.dry_run:
            self.safely(self.name_people)
        self.summary["seconds"] = round(time.monotonic() - started, 2)
        if self.summary["errors"]:
            self.summary["ok"] = False
        s = self.summary
        log.info(
            "pmo steward%s: %s new nudge%s for %s %s (held %s by the cap), resolved %s, posted %s to inboxes, "
            "%s error%s, %.2fs",
            " (dry run)" if self.dry_run else "",
            s["raised"],
            "" if s["raised"] == 1 else "s",
            s["people"],
            "person" if s["people"] == 1 else "people",
            s["held"],
            s["resolved"],
            s["escalated"],
            s["errors"],
            "" if s["errors"] == 1 else "s",
            s["seconds"],
        )
        return s

    def name_people(self):
        """Put a name beside each user id in the dry-run lists, so whoever reads the preview knows
        who would hear what. The name people chose to show in Plane, never their email address:
        the preview gets pasted into chats and tickets."""
        rows = self.summary["would_raise"] + self.summary["would_post"]
        names = person_names({row["user_id"] for row in rows})
        for row in rows:
            row["name"] = names.get(row["user_id"], "someone")

    # ---------------------------------------------------------------- loading (all in bulk)
    def load(self):
        self.default_mode = gate.default_mode()
        self.workspaces = {
            row["id"]: row for row in Workspace.objects.values("id", "slug", "name", "owner_id", "created_at")
        }
        self.profiles = {p.workspace_id: p for p in PortfolioProfile.objects.all()}
        self.projects = {
            row["id"]: row
            for row in Project.objects.filter(archived_at__isnull=True, workspace__deleted_at__isnull=True).values(
                "id", "name", "identifier", "workspace_id", "project_lead_id", "timezone"
            )
        }
        self.project_profiles = {pp.project_id: pp for pp in ProjectProfile.objects.all()}
        # projects someone answered "An admin folder" for: never asked what kind of work they are again
        self.folders = guide.marked_folders(list(self.projects))
        # when each folded duplicate was folded (gate.merged_at): work it held then is not new work
        self.merged_at = gate.merge_times(self.profiles.values())
        self.program_status, self.program_of = {}, {}
        for project_id, program_id, status in ProgramProject.objects.filter(
            program__deleted_at__isnull=True
        ).values_list("project_id", "program_id", "program__status"):
            self.program_status[project_id] = status
            self.program_of[project_id] = program_id
        # project leads who are still active members: who can be asked about a project's work
        self.active_leads = set(
            ProjectMember.objects.filter(
                is_active=True, role__gte=gate.MEMBER_ROLE, member_id=F("project__project_lead_id")
            ).values_list("project_id", flat=True)
        )
        self.ws_admins = defaultdict(list)
        for ws_id, member_id in (
            WorkspaceMember.objects.filter(is_active=True, role=WORKSPACE_ADMIN)
            .order_by("created_at")
            .values_list("workspace_id", "member_id")
        ):
            self.ws_admins[ws_id].append(member_id)
        self.ws_owner_active = set(
            WorkspaceMember.objects.filter(is_active=True, member_id=F("workspace__owner_id")).values_list(
                "workspace_id", flat=True
            )
        )
        # who is still an active member where: a card about a workspace goes only to someone in it
        self.members = set(WorkspaceMember.objects.filter(is_active=True).values_list("workspace_id", "member_id"))
        self.admins = [
            uid
            for uid in InstanceAdmin.objects.filter(user__is_active=True, user__is_bot=False)
            .order_by("created_at")
            .values_list("user_id", flat=True)
            if uid
        ]
        self.admin_set = set(self.admins)

        live_items = Issue.issue_objects.filter(project__deleted_at__isnull=True, workspace__deleted_at__isnull=True)
        seeds = Q(name__in=sorted(rules.SEED_ISSUE_TITLES))
        is_open = Q(state__group__in=rules.OPEN_GROUPS)
        self.stats = {
            row.pop("project_id"): row
            for row in live_items.order_by()
            .values("project_id")
            .annotate(
                total=Count("id"),
                seeds=Count("id", filter=seeds),
                open=Count("id", filter=is_open),
                open_seeds=Count("id", filter=seeds & is_open),
            )
        }
        open_items = live_items.filter(is_open)
        self.open_rows = {
            row["id"]: row
            for row in open_items.values(
                "id",
                "project_id",
                "workspace_id",
                "sequence_id",
                "name",
                "state__group",
                "start_date",
                "target_date",
                "updated_at",
                "created_at",
            )
            if row["project_id"] in self.projects
        }
        self.owners = defaultdict(list)
        for issue_id, assignee_id in hierarchy.live_owner_rows(Q(issue__in=open_items.values("id"))):
            if assignee_id not in self.owners[issue_id]:
                self.owners[issue_id].append(assignee_id)
        # running or upcoming cycles each open item is in (gate.live_cycle, for every item at once)
        self.item_cycles = defaultdict(list)
        for issue_id, cycle_id in CycleIssue.objects.filter(
            issue__in=open_items.values("id"),
            cycle__deleted_at__isnull=True,
            cycle__archived_at__isnull=True,
            cycle__end_date__gte=self.now,
        ).values_list("issue_id", "cycle_id"):
            self.item_cycles[issue_id].append(cycle_id)
        self.cycle_items = defaultdict(set)
        for issue_id, ids in self.item_cycles.items():
            for cycle_id in ids:
                self.cycle_items[cycle_id].add(issue_id)
        cycle_ids = set(self.cycle_items)
        self.cycles = {c.id: c for c in Cycle.objects.filter(id__in=list(cycle_ids)).select_related("project")}
        self.ws_open = Counter(row["workspace_id"] for row in self.open_rows.values())

        # the nudges already out there: what is open (not raised again) and what is snoozed
        self.open_nudges = list(Nudge.objects.filter(resolved_at__isnull=True, dismissed_at__isnull=True))
        self.snoozed = set(
            Nudge.objects.filter(dismissed_at__gte=self.now - guide.SNOOZE).values_list("user_id", "key")
        )
        # a batch summary someone snoozed (guide.raise_cycle_gaps) snoozes the gaps of the items in it
        self.snoozed_summaries = list(
            Nudge.objects.filter(kind="cycle_gaps", dismissed_at__gte=self.now - guide.SNOOZE).only(
                "user_id", "key", "actions"
            )
        )

    # ---------------------------------------------------------------- facts about the snapshot
    def profile(self, ws_id):
        return self.profiles.get(ws_id)

    def mode(self, ws_id):
        profile = self.profile(ws_id)
        return rules.resolve_mode(profile.work_gate if profile else None, self.default_mode)

    def excluded(self, ws_id):
        """Where the steward says nothing: gate off, a template, a killed or archived portfolio."""
        if ws_id not in self.workspaces or self.mode(ws_id) == "off":
            return True
        profile = self.profile(ws_id)
        return bool(profile and (profile.kind == PortfolioKind.TEMPLATE or profile.status in CLOSED))

    def standing_portfolio(self, ws_id):
        profile = self.profile(ws_id)
        return bool(
            profile
            and profile.kind == PortfolioKind.PORTFOLIO
            and not (profile.merged_into_id and profile.merged_into_id != ws_id)
            and profile.status in STANDING
        )

    def place(self, ws_id, project_id):
        """gate.place_context, from the snapshot: the same facts, so the steward and the guide
        agree on what fails (a duplicate's work from before the fold, an intake Ops Desk)."""
        profile = self.profile(ws_id)
        merged = (
            profile.merged_into_id if profile and profile.merged_into_id and profile.merged_into_id != ws_id else None
        )
        kind = profile.kind if profile else None
        project_profile = self.project_profiles.get(project_id) if kind == PortfolioKind.INTAKE else None
        return {
            "kind": kind,
            "status": profile.status if profile else None,
            "merged_into": str(merged) if merged else None,
            "merged_at": self.merged_at.get(ws_id) if merged else None,
            "program_status": self.program_status.get(project_id),
            "project_kind": project_profile.kind if project_profile else None,
        }

    def project_today(self, project_id, pinned=True):
        """Today where the project's team works (rules.zone_name), as of this run's start; or the
        day the run was given (pinned), for previews."""
        if pinned and self.pinned_today:
            return self.pinned_today
        zone = (self.projects.get(project_id) or {}).get("timezone")
        return _project_today(zone, self.now, self.todays)

    def is_member(self, user_id, ws_id):
        """Still active in the workspace (a PMO admin always is, as in guide.in_workspace)."""
        return bool(user_id) and (user_id in self.admin_set or (ws_id, user_id) in self.members)

    def workspace_admin(self, ws_id):
        """routing.workspace_admin, from the snapshot: its longest-standing active admin, else its
        owner while still a member."""
        admins = self.ws_admins.get(ws_id) or []
        if admins:
            return admins[0]
        workspace = self.workspaces.get(ws_id)
        return workspace["owner_id"] if workspace and ws_id in self.ws_owner_active else None

    def decider(self, ws_id):
        """Who can record a review for a workspace whose owner has left: its first active admin,
        else the PMO admins."""
        admins = self.ws_admins.get(ws_id) or []
        return admins[:1] or list(self.admins)

    def placement_receiver(self, ws_id, project_id, codes):
        """guide.placement_receiver, worked out once per project and set of gaps."""
        key = (ws_id, project_id, frozenset(codes))
        if key not in self.deciders:
            self.deciders[key] = guide.placement_receiver(ws_id, project_id, codes)
        return self.deciders[key]

    def template_like(self, ws_id, project_id):
        profile = self.profile(ws_id)
        if profile is None or profile.kind == PortfolioKind.TEMPLATE:
            return True
        stats = self.stats.get(project_id) or {}
        return rules.is_starter_project(stats.get("total", 0), stats.get("seeds", 0))

    def is_noise(self, row):
        """Plane's onboarding seed items, where they are still just boilerplate."""
        return rules.is_seed_title(row["name"]) and self.template_like(row["workspace_id"], row["project_id"])

    def real_open(self, project_id):
        stats = self.stats.get(project_id) or {}
        row = self.projects[project_id]
        seeds = stats.get("open_seeds", 0) if self.template_like(row["workspace_id"], project_id) else 0
        return stats.get("open", 0) - seeds

    def contact(self, ws_id):
        """Who answers for a workspace: its owner while they're still a member, else its first admin."""
        workspace = self.workspaces.get(ws_id)
        if workspace and workspace["owner_id"] and ws_id in self.ws_owner_active:
            return workspace["owner_id"]
        admins = self.ws_admins.get(ws_id) or []
        return admins[0] if admins else None

    def lead_or_contact(self, project_id):
        row = self.projects[project_id]
        if row["project_lead_id"] and project_id in self.active_leads:
            return row["project_lead_id"]
        return self.contact(row["workspace_id"])

    def ref(self, row):
        project = self.projects[row["project_id"]]
        return f"{project['identifier']}-{row['sequence_id']} · {row['name']}"

    def cycle_for(self, issue_id):
        cycles = [self.cycles[cid] for cid in self.item_cycles.get(issue_id, ()) if cid in self.cycles]
        return min(cycles, key=lambda c: c.end_date) if cycles else None

    def ctx_for(self, issue):
        if issue.project_id not in self.ctx_cache:
            self.ctx_cache[issue.project_id] = gate.item_context(issue)
        return self.ctx_cache[issue.project_id]

    # ---------------------------------------------------------------- passes 1–3: work items
    def pass_items(self):
        """Active work that can't count (gate), work gone quiet (silent), and work past its date."""
        # every active item failing the gate where the gate is on, with its gaps: for housekeeping
        self.failing = {}
        self.paused = defaultdict(list)
        silent_before = self.now - datetime.timedelta(days=rules.SILENT_DAYS)
        for row in self.open_rows.values():
            ws_id, issue_id = row["workspace_id"], row["id"]
            if self.mode(ws_id) == "off":
                continue
            owners = self.owners.get(issue_id, [])
            in_cycle = bool(self.item_cycles.get(issue_id))
            started = row["state__group"] == rules.STARTED
            violations = []
            if started or in_cycle:
                action = rules.CYCLE if in_cycle else rules.START
                violations = rules.gate_violations(
                    len(owners),
                    bool(row["target_date"]),
                    self.place(ws_id, row["project_id"]),
                    action,
                    created_at=row["created_at"],
                )
                if violations:
                    self.failing[issue_id] = violations
            if self.excluded(ws_id) or self.is_noise(row):
                continue
            subject = self.ref(row)
            if violations and routing.paused_only(violations):
                # Fork addition: owned, dated and held back only by a pause. Pausing stops new work, not
                # what's under way: asked once for the whole portfolio or program (pass_paused_work)
                self.paused[self.scope_of(row)].append(row)
            elif violations:
                if routing.placement_only(violations):
                    # Fork addition: only where it sits is wrong, which the worker can't change
                    receiver = self.placement_receiver(ws_id, row["project_id"], violations)
                else:
                    receiver = owners[0] if len(owners) == 1 else self.lead_or_contact(row["project_id"])
                self.add(
                    Candidate(
                        "gate",
                        f"gate:{issue_id}",
                        receiver,
                        (not in_cycle, row["target_date"] or datetime.date.max, row["sequence_id"]),
                        subject,
                        self._make_gate(receiver),
                        target=("issue", issue_id),
                        issue_id=issue_id,
                    )
                )
            if started and row["updated_at"] < silent_before:
                for owner in owners:
                    self.add(
                        Candidate(
                            "silent",
                            f"silent:{issue_id}",
                            owner,
                            (row["updated_at"],),
                            subject,
                            self._make_silent(owner),
                            target=("issue", issue_id),
                            issue_id=issue_id,
                        )
                    )
            today = self.project_today(row["project_id"])
            if row["target_date"] and row["target_date"] < today:
                for owner in owners:
                    self.add(
                        Candidate(
                            "overdue",
                            f"overdue:{issue_id}",
                            owner,
                            (row["target_date"], row["sequence_id"]),
                            subject,
                            self._make_overdue(owner, issue_id, today),
                            target=("issue", issue_id),
                            issue_id=issue_id,
                        )
                    )

    def scope_of(self, row):
        """Which pause holds an item back (steward_actions "paused_work"): its program's when that is
        paused or cancelled, else its portfolio's."""
        if self.program_status.get(row["project_id"]) in rules.CLOSED_PROGRAM:
            return ("program", self.program_of[row["project_id"]])
        return ("portfolio", row["workspace_id"])

    def _make_gate(self, receiver):
        # route=False: the receiver was worked out above, with the guide's own rule
        return lambda issue: guide.raise_gate_nudge(issue, self.ctx_for(issue), receiver_id=receiver, route=False)

    def _make_silent(self, owner):
        return lambda issue: raise_silent(issue, owner)

    def _make_overdue(self, owner, issue_id, today):
        return lambda issue: raise_overdue(issue, owner, today, cycle=self.cycle_for(issue_id))

    # ---------------------------------------------------------------- pass 1b: paused work
    def pass_paused_work(self):
        """Owned, dated work already under way where a portfolio or program is paused or closed: one
        card per portfolio or program per pause, to whoever decides there (steward_actions), never one
        per item. Once someone answered it ("Let them finish") it isn't raised again for that pause."""
        self.paused_scopes, self.covered = {}, {}
        if not self.paused:
            return
        program_ids = [sid for kind, sid in self.paused if kind == "program"]
        portfolio_ids = [sid for kind, sid in self.paused if kind == "portfolio"]
        programs = {
            p.id: p
            for p in Program.objects.filter(id__in=program_ids).select_related(
                "workspace", "lead_project", "lead_project__workspace"
            )
        }
        decided = steward_actions.episodes(portfolio_ids, program_ids)
        for (kind, sid), rows in self.paused.items():
            if kind == "program":
                program = programs.get(sid)
                if program is None or self.excluded(program.workspace_id):
                    continue
                profile = self.profile(program.workspace_id)
                scope = steward_actions.program_scope(program, profile, decided.get((kind, sid)))
            else:
                profile, workspace = self.profile(sid), self.workspaces.get(sid)
                if profile is None or workspace is None:
                    continue
                place = SimpleNamespace(id=sid, name=workspace["name"], slug=workspace["slug"])
                scope = steward_actions.portfolio_scope(place, profile, decided.get((kind, sid)))
            scope.rows = rows
            self.paused_scopes[(kind, sid)] = scope
        if not self.paused_scopes:
            return
        answered = set(
            Nudge.objects.filter(
                kind="paused_work",
                key__in=[scope.key for scope in self.paused_scopes.values()],
                resolved_at__isnull=False,
            ).values_list("user_id", "key")
        )
        for scope in self.paused_scopes.values():
            receiver = steward_actions.decider(scope)
            if (receiver, scope.key) in answered:
                continue
            self.add(
                Candidate(
                    "paused_work",
                    scope.key,
                    receiver,
                    (scope.name.lower(),),
                    scope.name,
                    self._make_paused_work(scope, receiver),
                )
            )
        self.find_covered()

    def _make_paused_work(self, scope, receiver):
        return lambda _: steward_actions.raise_paused_work(scope, receiver)

    def find_covered(self):
        """Per-item cards that earlier steward runs raised about owned, dated work that was already
        under way when its portfolio or program was paused. The scope's card covers them, so they are
        settled once it exists (settle_covered) and don't count against the person's open list
        meanwhile. A card about work someone started or planned there after the pause is not covered:
        it was raised at that moment, and it stays (steward_actions.entered_since tells them apart)."""
        by_scope = defaultdict(list)
        for nudge in self.open_nudges:
            row = self.open_rows.get(nudge.issue_id) if nudge.kind == "gate" and nudge.resolved_at is None else None
            if row is None or not routing.paused_only(self.failing.get(nudge.issue_id, ())):
                continue
            scope = self.paused_scopes.get(self.scope_of(row))
            if scope is not None:
                by_scope[scope.key].append((nudge, row, scope))
        for cards in by_scope.values():
            since = cards[0][2].since
            # with no decision to say when the pause began, everything there counts as already under way
            new = (
                steward_actions.entered_since([(row["id"], row["created_at"]) for _, row, _ in cards], since)
                if since
                else set()
            )
            for nudge, row, scope in cards:
                if row["id"] not in new:
                    self.covered[nudge.pk] = scope.key

    def pending_covered(self):
        """(Counter {user id: covered cards whose scope card doesn't exist yet}, {scope key: Counter
        {user id: how many of that person's covered cards it replaces}}), for raise_chosen."""
        pending, replaces = Counter(), defaultdict(Counter)
        if not self.covered:
            return pending, replaces
        present = set(Nudge.objects.filter(key__in=set(self.covered.values())).values_list("key", flat=True))
        for nudge in self.open_nudges:
            key = self.covered.get(nudge.pk)
            if key and key not in present:
                pending[nudge.user_id] += 1
                replaces[key][nudge.user_id] += 1
        return pending, replaces

    def settle_covered(self):
        """Settle the covered per-item cards (find_covered) whose scope card now exists, whatever its
        state: it is the one card about that work now."""
        if self.dry_run or not self.covered:
            return
        present = set(Nudge.objects.filter(key__in=set(self.covered.values())).values_list("key", flat=True))
        done = [pk for pk, key in self.covered.items() if key in present]
        if done:
            self.summary["resolved"] += Nudge.objects.filter(
                pk__in=done, resolved_at__isnull=True, dismissed_at__isnull=True
            ).update(resolved_at=timezone.now())

    # ---------------------------------------------------------------- pass 4: projects
    def pass_projects(self):
        """Projects with open work that aren't classified yet, classified ones missing setup, finite
        ones past their end date, and admin folders still holding work."""
        for project_id, row in self.projects.items():
            if self.excluded(row["workspace_id"]) or self.real_open(project_id) <= 0:
                continue
            profile = self.project_profiles.get(project_id)
            if project_id in self.folders and profile is None:
                # Fork addition: its lead answered "An admin folder": not asked what it is again; a
                # workspace admin is asked (again, once a snooze lapses) to empty and archive it
                receiver = self.workspace_admin(row["workspace_id"])
                self.add(
                    Candidate(
                        "folder",
                        f"folder:{project_id}",
                        receiver,
                        (row["name"].lower(),),
                        row["name"],
                        self._make_folder(),
                        target=("project", project_id),
                    )
                )
                continue
            receiver = self.lead_or_contact(project_id)
            if profile is None:
                self.add(
                    Candidate(
                        "classify_project",
                        f"classify_project:{project_id}",
                        receiver,
                        (row["name"].lower(),),
                        row["name"],
                        self._make_classify_project(receiver),
                        target=("project", project_id),
                    )
                )
            elif guide.setup_gaps(SimpleNamespace(project_lead_id=row["project_lead_id"]), profile):
                self.add(
                    Candidate(
                        "project_setup",
                        f"project_setup:{project_id}",
                        receiver,
                        (row["name"].lower(),),
                        row["name"],
                        self._make_project_setup(receiver),
                        target=("project", project_id),
                    )
                )
            elif steward_actions.is_late(profile, self.project_today(project_id)):
                # Fork addition: finite, past its end date, work still open (the setup card above
                # already offers the dates, so this only comes once the setup is complete)
                self.add(
                    Candidate(
                        "project_late",
                        f"project_late:{project_id}",
                        receiver,
                        (row["name"].lower(),),
                        row["name"],
                        self._make_project_late(receiver, self.project_today(project_id)),
                        target=("project", project_id),
                    )
                )

    def _make_classify_project(self, receiver):
        return lambda project: guide.raise_classify_project(project, receiver)

    def _make_project_setup(self, receiver):
        return lambda project: guide.raise_project_setup(project, receiver)

    def _make_project_late(self, receiver, today):
        return lambda project: steward_actions.raise_project_late(project, receiver, today=today)

    def _make_folder(self):
        return lambda project: guide.raise_folder(project)

    # ---------------------------------------------------------------- pass 5: workspaces
    def pass_workspaces(self):
        """Workspaces with real work (not just Plane's starter items) nobody has placed yet."""
        real = Counter()
        for project_id, stats in self.stats.items():
            row = self.projects.get(project_id)
            if row:
                real[row["workspace_id"]] += stats["total"] - stats["seeds"]
        for ws_id, workspace in self.workspaces.items():
            if ws_id in self.profiles or self.mode(ws_id) == "off" or real[ws_id] <= 0:
                continue
            receiver = self.contact(ws_id)
            self.add(
                Candidate(
                    "classify_workspace",
                    f"classify_workspace:{ws_id}",
                    receiver,
                    (workspace["name"].lower(),),
                    workspace["name"],
                    self._make_classify_workspace(receiver),
                    target=("workspace", ws_id),
                )
            )

    def _make_classify_workspace(self, receiver):
        return lambda workspace: guide.raise_classify_workspace(workspace, receiver)

    # ---------------------------------------------------------------- pass 6: programs
    def pass_programs(self):
        """Active programs with structural gaps or cycles out of step (audit §4)."""
        self.programs = [
            p
            for p in Program.objects.filter(status=ProgramStatus.ACTIVE)
            .select_related("workspace", "lead_project", "lead_project__workspace")
            .order_by("code")
            if not self.excluded(p.workspace_id)
        ]
        facts = hierarchy.program_facts_bulk(self.programs)
        timing = program_timing(self.programs, self.now)
        self.program_open = set()
        for program in self.programs:
            problems, plan = self.safely(program_gaps, program, facts[program.id], self.now, timing[program.id]) or (
                [],
                None,
            )
            if not problems:
                continue
            self.program_open.add(program.id)
            for receiver in self.program_receivers(program):
                self.add(
                    Candidate(
                        "program",
                        f"program:{program.id}",
                        receiver,
                        (program.code.lower(),),
                        f"[{program.code}] {program.name}",
                        self._make_program(program, receiver, problems, plan),
                    )
                )

    def program_receivers(self, program):
        """Its Program Lead; else its Portfolio's owner; else the PMO admins. Fork addition: only
        people still active in the program's workspace: someone who left is passed over."""
        if self.is_member(program.owner_id, program.workspace_id):
            return [program.owner_id]
        profile = self.profile(program.workspace_id)
        if profile and self.is_member(profile.owner_id, program.workspace_id):
            return [profile.owner_id]
        return list(self.admins)

    def _make_program(self, program, receiver, problems, plan):
        return lambda _: raise_program(program, receiver, problems, plan)

    # ---------------------------------------------------------------- pass 7: duplicate portfolios
    def pass_duplicates(self):
        """Workspaces that look like one client spelled twice (audit §2) → the PMO admins."""
        if not self.admins:
            return
        pool = []
        for ws_id, workspace in self.workspaces.items():
            profile = self.profile(ws_id)
            if profile and (
                profile.kind == PortfolioKind.TEMPLATE
                or profile.status in CLOSED
                or (profile.merged_into_id and profile.merged_into_id != ws_id)
            ):
                continue
            pool.append((ws_id, workspace["name"]))
        clusters = rules.duplicate_clusters(pool)
        if not clusters:
            return
        distinct = distinct_pairs()
        # an open or snoozed duplicates nudge pins which workspace of its cluster is the one to fold,
        # so the question doesn't hop to another member when the open counts shift
        asked = defaultdict(set)
        for user_id, key in (
            Nudge.objects.filter(kind="duplicates")
            .filter(
                Q(resolved_at__isnull=True, dismissed_at__isnull=True) | Q(dismissed_at__gte=self.now - guide.SNOOZE)
            )
            .values_list("user_id", "key")
        ):
            asked[user_id].add(key.split(":", 1)[-1])
        for cluster in clusters:
            members = cluster["ids"]
            names = dict(zip(members, cluster["names"]))
            # only Portfolios where the PMO is switched on (not "off") are offered to fold into
            standing = [m for m in members if self.standing_portfolio(m) and self.mode(m) != "off"]
            if not standing:
                continue  # nothing to fold into yet: classifying the workspaces comes first

            def targets_for(fold):
                return [m for m in standing if m != fold and frozenset((str(fold), str(m))) not in distinct]

            for admin in self.admins:
                pinned = [m for m in members if str(m) in asked[admin]]
                fold = pinned[0] if pinned else self.pick_fold(members, targets_for)
                targets = targets_for(fold) if fold else []
                if not targets or self.settled_pair(fold, targets):
                    continue
                self.add(
                    Candidate(
                        "duplicates",
                        f"duplicates:{fold}",
                        admin,
                        (cluster["confidence"] != "same_name", names[fold].lower()),
                        f"{names[fold]} ~ {_or_words([names[t] for t in targets])}",
                        self._make_duplicates((fold, names[fold]), [(t, names[t]) for t in targets], admin),
                    )
                )

    def pick_fold(self, members, targets_for):
        """Which workspace of a cluster to suggest folding: one that isn't a standing Portfolio
        first (unclassified, personal, intake); else the Portfolio with the least open work, the
        newer one on a tie. Only a suggestion: the admin can say they're different clients."""
        options = [m for m in members if targets_for(m) and not self.settled_pair(m, targets_for(m))]
        if not options:
            return None
        oldest = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
        return min(
            options,
            key=lambda m: (
                self.standing_portfolio(m),
                self.ws_open.get(m, 0),
                -(self.workspaces[m]["created_at"] or oldest).timestamp(),
            ),
        )

    def settled_pair(self, fold, targets):
        """Fork addition: guide._resolve_duplicates' own test for a settled card: everyone in it is
        classified and at most one of them is a standing Portfolio (someone already said what the
        other one is, a personal or intake workspace). Asking would be settled at the admin's next
        poll and asked again the next night, every night."""
        ids = [fold, *targets]
        return all(i in self.profiles for i in ids) and sum(1 for i in ids if self.standing_portfolio(i)) <= 1

    def _make_duplicates(self, fold, targets, admin):
        return lambda _: raise_duplicates(fold, targets, admin)

    # ---------------------------------------------------------------- pass 8: owners and reviews
    def pass_portfolios(self):
        """Portfolios nobody owns, and weekly reviews gone stale (audit §5)."""
        self.review_open = set()
        for ws_id, profile in self.profiles.items():
            if not self.standing_portfolio(ws_id) or self.excluded(ws_id):
                continue
            name = self.workspaces[ws_id]["name"]
            if not profile.owner_id:
                # nobody to ask but the PMO admins; on an instance without any, whoever runs the workspace
                for admin in self.admins or [self.contact(ws_id)]:
                    self.add(
                        Candidate(
                            "portfolio",
                            f"portfolio:{ws_id}",
                            admin,
                            (0, name.lower()),
                            name,
                            self._make_portfolio_owner(admin, self.ws_admins.get(ws_id, [])),
                            target=("workspace", ws_id),
                        )
                    )
            elif review_due(profile.last_reviewed_at, self.now):
                self.review_open.add(f"review:{ws_id}")
                for receiver in self.reviewers(profile.owner_id, ws_id):
                    self.add(
                        Candidate(
                            "review",
                            f"review:{ws_id}",
                            receiver,
                            (1, name.lower()),
                            name,
                            self._make_portfolio_review(profile, receiver),
                            target=("workspace", ws_id),
                        )
                    )
        for program in self.programs:
            if program.owner_id and review_due(program.last_reviewed_at, self.now):
                key = f"review:program:{program.id}"
                self.review_open.add(key)
                for receiver in self.reviewers(program.owner_id, program.workspace_id):
                    self.add(
                        Candidate(
                            "review",
                            key,
                            receiver,
                            (2, program.code.lower()),
                            f"[{program.code}] {program.name}",
                            self._make_program_review(program, receiver),
                        )
                    )

    def reviewers(self, owner_id, ws_id):
        """Who is asked for a stale review: its owner while still in the workspace. Fork addition:
        for an owner who has left, someone who may record the review in their place (decider)."""
        return [owner_id] if self.is_member(owner_id, ws_id) else self.decider(ws_id)

    def _make_portfolio_owner(self, admin, others):
        return lambda workspace: raise_portfolio_owner(workspace, admin, others)

    def _make_portfolio_review(self, profile, receiver):
        return lambda workspace: raise_review(receiver, workspace=workspace, last_reviewed_at=profile.last_reviewed_at)

    def _make_program_review(self, program, receiver):
        return lambda _: raise_review(receiver, program=program)

    # ---------------------------------------------------------------- pass 9: teams
    def pass_teams(self):
        """Fork addition: the five core teams (audit §6.1) missing, or without a lead → one card for
        each PMO admin. Teams are how the rollup balances work; nobody else can set them up."""
        if not self.admins:
            return
        gaps = steward_actions.team_gaps()
        if not gaps["problems"]:
            return
        for admin in self.admins:
            self.add(Candidate("teams", "teams", admin, (0,), "Teams", self._make_teams(admin, gaps)))

    def _make_teams(self, admin, gaps):
        return lambda _: steward_actions.raise_teams(admin, gaps)

    # ---------------------------------------------------------------- housekeeping
    def still_open(self, nudge):
        """True when the snapshot shows the nudge's gap is still there. Only ever short-circuits
        "keep it": anything else goes to the guide's own resolver, which has the final say."""
        kind = nudge.kind
        if nudge.workspace_id and not self.is_member(nudge.user_id, nudge.workspace_id):
            return False  # they've left: the guide closes the card as it stands (guide.refresh)
        if kind == "gate":
            codes = self.failing.get(nudge.issue_id)
            row = self.open_rows.get(nudge.issue_id)
            if not codes or row is None:
                return False
            if routing.placement_only(codes):
                # only where it sits is left: the card stays with whoever can settle that
                return nudge.user_id == self.placement_receiver(row["workspace_id"], row["project_id"], codes)
            return True
        if kind in ("silent", "overdue"):
            row = self.open_rows.get(nudge.issue_id)
            if row is None or self.excluded(row["workspace_id"]):
                return False
            if kind == "silent":
                return row["state__group"] == rules.STARTED and row["updated_at"] <= nudge.created_at
            today = self.project_today(row["project_id"], pinned=False)
            if not (row["target_date"] and row["target_date"] < today):
                return False
            # still overdue; kept as it is only while its dates and title are today's (refresh_overdue)
            cycle_end = guide.cycle_last_day(self.cycle_for(nudge.issue_id))
            current = [day.isoformat() for _, day in overdue_dates(today, cycle_end, row["start_date"])]
            project = self.projects[row["project_id"]]
            title = _overdue_title(f"{project['identifier']}-{row['sequence_id']}", row["target_date"])
            return offered_dates(nudge) == current and nudge.title == title
        if kind in ("classify_project", "project_setup"):
            row = self.projects.get(nudge.project_id)
            if row is None:
                return False
            profile = self.project_profiles.get(nudge.project_id)
            if kind == "classify_project":
                return profile is None and nudge.project_id not in self.folders
            return bool(profile and guide.setup_gaps(SimpleNamespace(project_lead_id=row["project_lead_id"]), profile))
        if kind == "classify_workspace":
            return nudge.workspace_id in self.workspaces and nudge.workspace_id not in self.profiles
        if kind == "portfolio":
            profile = self.profile(nudge.workspace_id)
            return bool(
                self.standing_portfolio(nudge.workspace_id)
                and not self.excluded(nudge.workspace_id)
                and not profile.owner_id
            )
        if kind == "review":
            return nudge.key in self.review_open
        if kind == "program":
            return nudge.program_id in self.program_open
        return False

    def housekeeping(self):
        """Settle every open nudge whose gap is gone, so nobody comes back to a stale card and the
        inbox never hears about something already fixed. Most are confirmed open from the snapshot;
        the rest are checked one by one with the guide's resolvers."""
        rows = self.open_nudges
        if not self.dry_run:
            for nudge in rows:
                if self.safely(self.still_open, nudge):
                    if nudge.kind == "silent":
                        self.safely(self.current_silent_buttons, nudge)
                    continue
                if self.safely(guide.refresh, nudge):
                    self.summary["resolved"] += 1

    def current_silent_buttons(self, nudge):
        """A "Still on it?" card raised while its button only snoozed gets today's buttons, so the
        answer is kept the moment it's given."""
        wanted = silent_actions(nudge.url)
        if nudge.actions != wanted:
            Nudge.objects.filter(pk=nudge.pk).update(actions=wanted)
            nudge.actions = wanted

    # ---------------------------------------------------------------- choosing and raising
    def choose(self):
        """Per person: the new nudges to raise, most important first, one card per item. Already-open
        and snoozed gaps are not new. raise_chosen applies the cap and the ceiling."""
        still = [n for n in self.open_nudges if n.resolved_at is None]
        # cards a scope card is about to cover (find_covered) don't fill the person's list: a full list
        # of them must not keep out the one card that replaces them (raise_chosen counts them back in
        # until that card exists)
        self.open_count = Counter(n.user_id for n in still if n.pk not in self.covered)
        open_keys = {(n.user_id, n.key) for n in still}
        open_items = {(n.user_id, n.issue_id) for n in still if n.kind in ITEM_KINDS}
        # Fork addition: a batch summary (guide.raise_cycle_gaps: "6 items in S1 can't count yet") is
        # the card for each item in it, for the person it went to: no card per item on top of it. A
        # snoozed summary snoozes the same gaps, as a snoozed card about one item would.
        open_items |= self.summary_items(n for n in still if n.kind == "cycle_gaps")
        snoozed_items = self.summary_items(self.snoozed_summaries)
        receivers = {c.user_id for c in self.candidates}
        active = set(
            User.objects.filter(id__in=list(receivers), is_active=True, is_bot=False).values_list("id", flat=True)
        )
        by_user = defaultdict(list)
        for c in self.candidates:
            if c.user_id in active:
                by_user[c.user_id].append(c)
        chosen = {}
        for user_id, items in by_user.items():
            items.sort(key=lambda c: (PRIORITY[c.kind], c.sort, c.key))
            keys, issues, picked = set(), set(), []
            for c in items:
                if c.key in keys:
                    continue
                keys.add(c.key)
                if (user_id, c.key) in open_keys:
                    self.summary["kept"] += 1
                    continue
                if (user_id, c.key) in self.snoozed or (c.kind == "gate" and (user_id, c.issue_id) in snoozed_items):
                    self.summary["snoozed"] += 1
                    continue
                if c.issue_id and ((user_id, c.issue_id) in open_items or c.issue_id in issues):
                    continue  # one card per item: the next one waits until this one is settled
                if c.issue_id:
                    issues.add(c.issue_id)
                picked.append(c)
            chosen[user_id] = picked
        return chosen

    def summary_items(self, nudges):
        """(user id, item id) for every item the batch summaries hold. A summary from before the
        batch was kept on it (guide.cycle_card_items gives None) holds its whole cycle."""
        out = set()
        for nudge in nudges:
            ids, _ = guide.cycle_card_items(nudge)
            if ids is None:
                parts = nudge.key.split(":")
                items = self.cycle_items.get(_uuid(parts[1]) if len(parts) > 1 else None, ())
            else:
                items = [_uuid(i) for i in ids]
            out.update((nudge.user_id, item) for item in items if item)
        return out

    def raised_today(self):
        """{user id: cards the PMO raised them today}: since midnight on the PMO's calendar
        (settings.PMO_TIME_ZONE), by the guide or by any steward run. Notices and refusals are not
        asks, so they don't count."""
        start = self.now.astimezone(pmo_zone()).replace(hour=0, minute=0, second=0, microsecond=0)
        return Counter(
            dict(
                Nudge.objects.filter(created_at__gte=start, level=NudgeLevel.ACTION)
                .exclude(kind__in=NOT_ASKS)
                .order_by()
                .values("user_id")
                .annotate(n=Count("id"))
                .values_list("user_id", "n")
            )
        )

    def load_targets(self, candidates):
        want = defaultdict(set)
        for c in candidates:
            if c.target:
                want[c.target[0]].add(c.target[1])
        found = {}
        if want["issue"]:
            for issue in Issue.issue_objects.filter(id__in=list(want["issue"])).select_related(
                "project", "workspace", "state"
            ):
                found[("issue", issue.id)] = issue
        if want["project"]:
            for project in Project.objects.filter(id__in=list(want["project"])).select_related("workspace"):
                found[("project", project.id)] = project
        if want["workspace"]:
            for workspace in Workspace.objects.filter(id__in=list(want["workspace"])):
                found[("workspace", workspace.id)] = workspace
        return found

    def raise_chosen(self):
        chosen = self.choose()
        # load the first few of each person's targets in one go; a raise that comes to nothing (the
        # gap closed a moment ago) makes room for the next one, which is loaded on its own
        first = [c for picked in chosen.values() for c in picked[: self.cap + 2]]
        targets = {} if self.dry_run else self.load_targets(first)
        # Fork addition: the cap is per person per day, not per run: a second run the same day (by
        # hand, after the daily one) only tops up to it
        already = self.raised_today()
        # Fork addition: covered cards (find_covered) are left out of open_count, so a full list of
        # them can't keep out the scope card that replaces them. They still fill the list until that
        # card exists, so the scope card goes first and the room for the rest is counted with them.
        pending, replaces = self.pending_covered()
        raised_by_kind = Counter()
        people = 0
        for user_id, picked in chosen.items():
            picked.sort(key=lambda c: 0 if replaces.get(c.key, {}).get(user_id) else 1)
            raised = 0
            day_room = max(0, self.cap - already.get(user_id, 0))
            for index, c in enumerate(picked):
                frees = replaces.get(c.key, {}).get(user_id, 0)
                full = self.open_count.get(user_id, 0) + raised + pending[user_id] >= OPEN_CEILING
                if raised >= day_room or (full and not frees):
                    self.summary["held"] += len(picked) - index
                    break
                if self.dry_run:
                    self.summary["would_raise"].append(
                        {"user_id": str(user_id), "kind": c.kind, "key": c.key, "subject": c.subject}
                    )
                    made = True
                else:
                    target = None
                    if c.target:
                        if c.target not in targets:
                            targets.update(self.load_targets([c]))
                        target = targets.get(c.target)
                        if target is None:
                            continue  # gone since the snapshot
                    made = self.safely(c.make, target)
                if made:
                    raised += 1
                    raised_by_kind[c.kind] += 1
                    for other, n in replaces.pop(c.key, {}).items():
                        pending[other] -= n  # settle_covered closes them after this
            people += int(raised > 0)
        self.summary["raised"] = sum(raised_by_kind.values())
        self.summary["by_kind"] = dict(raised_by_kind)
        self.summary["people"] = people

    # ---------------------------------------------------------------- escalation
    def escalate(self):
        """A nudge about a work item that sat unanswered for a day goes to the person's Plane inbox,
        once. Notices are never escalated, nor anything where the steward stays quiet (excluded), nor
        anything already settled: each is checked against live data first. Nor a gap only in where
        the work sits: that is settled by a decision at the review, not by chasing anyone's inbox.

        "A day" is ESCALATE_AFTER less ESCALATE_SLACK, so what yesterday's run raised is posted by
        today's run, not tomorrow's."""
        rows = (
            Nudge.objects.filter(
                resolved_at__isnull=True,
                dismissed_at__isnull=True,
                notified_at__isnull=True,
                level=NudgeLevel.ACTION,
                issue_id__isnull=False,
                created_at__lte=self.now - (ESCALATE_AFTER - ESCALATE_SLACK),
                user__is_active=True,
            )
            .exclude(kind__in=NOT_ESCALATED)
            .order_by("created_at")
        )
        posted = Counter()
        for nudge in rows:
            if self.excluded(nudge.workspace_id):
                continue
            if nudge.kind == "gate" and routing.placement_only(self.failing.get(nudge.issue_id, ())):
                continue
            if posted[nudge.user_id] >= self.cap:
                self.summary["escalation_held"] += 1
                continue
            if self.dry_run:
                self.summary["would_post"].append(
                    {"user_id": str(nudge.user_id), "nudge_id": str(nudge.id), "kind": nudge.kind, "title": nudge.title}
                )
                posted[nudge.user_id] += 1
                continue
            if self.safely(guide.refresh, nudge):
                self.summary["resolved"] += 1
                continue
            nudge.refresh_from_db()  # the check may have rewritten its wording
            if nudge.is_open and self.safely(guide.post_to_inbox, nudge):
                posted[nudge.user_id] += 1
        self.summary["escalated"] = sum(posted.values())
