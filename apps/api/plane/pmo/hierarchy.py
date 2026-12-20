# Fork addition: the Portfolio → Program → Project / Ops Desk → Cycle → Work Item rollup.
#
# The audit (§5) runs the hierarchy through three meetings, each with its own question and its
# own altitude, and each one fails if it is handed the others' detail:
#
#   Portfolio Review   weekly, leadership     "Are we funding and staffing the right things?"
#                      → baseline, portfolios[], teams[], ad_hoc. Decisions: start, pause,
#                        reallocate, kill (recorded with plane/pmo/decisions.py).
#   Program Sync       weekly, program lead   "Will these projects hit the outcome together?"
#                      → programs[]: the anchor item, synchronized cycles, handoffs between
#                        projects (§4 Part 2 and Part 3).
#   Cycle Execution    daily, project owner   "Are we shipping the deliverable on time?"
#                      → projects[]: the current cycle, and the overdue, silent, unowned and
#                        undated items to clear.
#
# One function builds all three from the same typed facts (plane/db/models/pmo.py) and the same
# rules (rules.py), so a number means the same thing in every meeting, on the dashboard and in a
# nudge. It reads the way the entry gate reads: items through Issue.issue_objects (no drafts,
# archived or triage items), owners as live assignee rows held by active project members (what
# gate.live_assignee_ids counts), and profiles with .filter(), never a reverse accessor.
#
# WHY PROGRESS IS THE ANCHOR, NOT TASKS CLOSED
# "Measuring true operational completion rather than cumulative tasks closed" (§4 Part 3). A
# program with 40 of 41 tasks closed and the booking engine still not taking bookings is not 98%
# done. So a program's progress is its anchor item's state; tasks_closed_pct is kept, under that
# name, as a secondary signal. Ops desks never enter any completion percentage: a desk is never
# done, and averaging it in drags every finite project down (§3).
#
# WHY A HANDFUL OF AGGREGATE QUERIES
# The live instance has ~90 workspaces, 363 projects and ~4k items, and the Portfolio Review
# opens this in a browser. Counts come from one GROUP BY; only open items are read row by row
# (they feed the lists, the gate check and team load), so the whole rollup is about a dozen
# queries however many projects there are.
#
# WHO SEES WHAT
# Instance admins see everything (optionally narrowed to one workspace and the duplicates folded
# into it). Everyone else sees only workspaces they are an active member of (not as a guest), and
# inside them only the projects Plane itself lets them read: those they are an active member of.
# Items, counts, a program's projects, its anchor and the decisions about a project all follow
# that, so nothing about other workspaces or private projects leaks, not even a name. A merged
# duplicate is folded into its canonical portfolio only when the viewer can see both. A
# public-API token tied to one workspace sees only that one, and is never treated as a PMO admin
# (no Teams section, no admin flag), whoever owns it.
#
# SYNCHRONIZED CYCLES (§4 Part 2)
# sync_plan() / sync_program_cycles() put a program's projects on one shared cycle: the lead
# project's current cycle (or its next one) is the reference, and every other project gets a
# cycle on the same local dates, named <CODE>-S<n>. A cycle is never created on top of one a
# project already has on overlapping dates: that is reported as a conflict for a person to settle.
import datetime
import re
import uuid
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Exists, F, IntegerField, Max, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from plane.db.models import (
    Cycle,
    CycleIssue,
    Decision,
    DecisionKind,
    Issue,
    IssueAssignee,
    IssueRelation,
    PortfolioKind,
    PortfolioProfile,
    PortfolioStatus,
    Program,
    ProgramProject,
    ProgramStatus,
    Project,
    ProjectKind,
    ProjectMember,
    ProjectProfile,
    Team,
    TeamMember,
    User,
    Workspace,
    WorkspaceMember,
)
from plane.utils.timezone_converter import convert_to_utc

from . import gate, rules

# A Portfolio Review is weekly; one missed week is a slip, two is a portfolio nobody is steering.
REVIEW_STALE_DAYS = 8
# Most items shown per list on a project; the counts still say how many there are.
LIST_CAP = 20
# Decision changes that name other workspaces (the look-alikes a "Different clients" answer was
# about, the target a duplicate was folded into). Only PMO admins are shown them: a workspace's own
# members read its decisions, and they may have no access to those other workspaces.
ADMIN_ONLY_CHANGES = ("distinct_from", "merged_into")
# Team load: hours due over the next working week against an 8h day (the Quest Board's budget).
HOURS_PER_DAY = 8
WORKING_DAYS = 5
WORKSPACE_ADMIN = 20
CLOSED_GROUPS = ("completed", "cancelled")
# Plane's relations that mark a handoff between projects. Each row reads "issue <type> related_issue":
# for blocked_by the upstream item is related_issue; for start_before / finish_before it is issue.
HANDOFF_TYPES = ("blocked_by", "start_before", "finish_before")
OPEN_PORTFOLIO = (PortfolioStatus.ACTIVE, PortfolioStatus.PAUSED)
CLOSED_PORTFOLIO = (PortfolioStatus.KILLED, PortfolioStatus.ARCHIVED)
# The five functional teams the audit asks for (§6.1), matched on the first word of a team's name.
CORE_TEAMS = (
    ("engineering", "Engineering"),
    ("design", "Design/Brand"),
    ("content", "Content/Community"),
    ("growth", "Growth/Outreach"),
    ("operations", "Operations"),
)


# ---------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------
def _zone(name):
    try:
        return ZoneInfo(name or "UTC")
    except Exception:  # an unknown zone name must not cost the rollup
        return ZoneInfo("UTC")


def local_date(moment, zone_name):
    """A stored cycle datetime as a calendar date where the project keeps time."""
    if moment is None:
        return None
    if timezone.is_naive(moment):
        moment = timezone.make_aware(moment, datetime.timezone.utc)
    return moment.astimezone(_zone(zone_name)).date()


def _iso(value):
    return value.isoformat() if value else None


def _uuid(value):
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def person_name(row):
    """What to call someone in the rollup. Never their email: the rollup is shown to a room."""
    if not row:
        return None
    full = f"{row.get('first_name') or ''} {row.get('last_name') or ''}".strip()
    return row.get("display_name") or full or "A member"


def cycle_name_pattern(code):
    return re.compile(rf"^{re.escape(code)}-S(\d+)$", re.IGNORECASE)


def core_team_key(name):
    """Which of the five core teams a team's name means: "Design & Brand" → "design", "Ops" → "operations"."""
    words = re.findall(r"[a-z]+", (name or "").lower())
    first = words[0] if words else ""
    return "operations" if first in ("ops", "operation") else first


def working_days(today, count=WORKING_DAYS):
    """The next `count` Monday–Friday dates, starting today when today is one."""
    days, day = [], today
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += datetime.timedelta(days=1)
    return days


def _hours(value):
    try:
        hours = float(value)
    except (TypeError, ValueError):
        return None  # no estimate, or a scale that does not mean hours
    return hours if hours >= 0 else None


def live_owner_count():
    """Subquery: how many live owners an item has — undeleted assignee rows held by active members
    of the project (gate.live_assignee_ids, as one expression so it can be counted in SQL)."""
    members = ProjectMember.objects.filter(
        project_id=OuterRef("project_id"),
        member_id=OuterRef("assignee_id"),
        is_active=True,
        role__gte=gate.MEMBER_ROLE,
    )
    owners = (
        IssueAssignee.objects.filter(issue_id=OuterRef("pk"))
        .filter(Exists(members))
        .order_by()
        .values("issue_id")
        .annotate(n=Count("id"))
        .values("n")[:1]
    )
    return Coalesce(Subquery(owners, output_field=IntegerField()), Value(0))


def live_owner_rows(issue_filter):
    """(issue_id, assignee_id) for live owners of the items matching issue_filter, oldest first."""
    members = ProjectMember.objects.filter(
        project_id=OuterRef("project_id"),
        member_id=OuterRef("assignee_id"),
        is_active=True,
        role__gte=gate.MEMBER_ROLE,
    )
    return (
        IssueAssignee.objects.filter(issue_filter)
        .filter(Exists(members))
        .order_by("created_at")
        .values_list("issue_id", "assignee_id")
    )


def _users(ids):
    ids = {i for i in ids if i}
    if not ids:
        return {}
    rows = User.objects.filter(id__in=ids).values("id", "display_name", "first_name", "last_name")
    return {row["id"]: row for row in rows}


def _person(users, user_id):
    if not user_id:
        return None
    return {"id": str(user_id), "name": person_name(users.get(user_id))}


def pmo_zone():
    return getattr(settings, "PMO_TIME_ZONE", "UTC") or "UTC"


def pmo_today():
    """Today on the PMO's own calendar (settings.PMO_TIME_ZONE): for what belongs to no single
    project, such as a program's days left or the team-load week."""
    return rules.local_today(rules.zone_name(None, pmo_zone()))


def project_todays(rows, today=None):
    """{project id: today where its team works} for project rows with "id" and "timezone".

    Fork addition: a due date is a calendar date, so "overdue" depends on whose calendar it is. The
    server's UTC date is a day behind east of UTC every early morning (rules.zone_name: a project's
    own timezone, else the PMO's). A given `today` pins every project to it (tests, a fixed audit).
    """
    out, by_zone = {}, {}
    for row in rows:
        if today is not None:
            out[row["id"]] = today
            continue
        zone = row.get("timezone")
        if zone not in by_zone:
            by_zone[zone] = rules.local_today(rules.zone_name(zone, pmo_zone()))
        out[row["id"]] = by_zone[zone]
    return out


def overdue_q(todays):
    """Q: the item is due before its project's today. todays: {project id: date} (project_todays).
    There are only ever a few distinct dates, so this stays a short OR however many projects."""
    by_day = {}
    for project_id, day in todays.items():
        by_day.setdefault(day, []).append(project_id)
    found = Q(pk__isnull=True)  # matches nothing: no projects, nothing overdue
    for day, ids in by_day.items():
        found |= Q(project_id__in=ids, target_date__lt=day)
    return found


def _stale(last_reviewed_at, now):
    return last_reviewed_at is None or last_reviewed_at < now - datetime.timedelta(days=REVIEW_STALE_DAYS)


def _review_problem(last_reviewed_at, now, what):
    if last_reviewed_at is None:
        return rules._p("never_reviewed", f"Never reviewed in the {what}.")
    if _stale(last_reviewed_at, now):
        days = (now - last_reviewed_at).days
        return rules._p("review_stale", f"Last reviewed {days} days ago: the {what} is weekly.")
    return None


# ---------------------------------------------------------------------------------------
# who sees what
# ---------------------------------------------------------------------------------------
class ScopeError(Exception):
    def __init__(self, message, status=404):
        super().__init__(message)
        self.message = message
        self.status = status


def is_instance_admin(user_id):
    from . import guide

    return guide.is_instance_admin(user_id)


def scope_for(user, slug=None, token_workspace_id=None):
    """What a caller may see.

    {"workspace_ids": set or None (everything), "project_ids": set or None (every project of
     those workspaces), "admin": bool, "token_workspace_id": the workspace a token is tied to, or None}

    Instance admins see everything; anyone else, only workspaces they are an active member of (a
    workspace guest is not: Plane shows guests only what they were invited to), and inside them
    only the projects they may read in Plane (visible_project_ids). A token tied to one workspace
    narrows that to the one, and is never "admin": an integration set up for one client gets that
    client's rollup, not the PMO's own view. ?workspace=<slug> narrows further, to that workspace
    and the duplicates folded into it; a slug the caller can't see answers exactly like one that
    doesn't exist, so the answer says nothing about other people's workspaces.
    """
    instance_admin = bool(user and is_instance_admin(user.id))
    if instance_admin:
        ids = None
    elif user is None:
        ids = set()
    else:
        ids = set(
            WorkspaceMember.objects.filter(
                member_id=user.id,
                is_active=True,
                role__gte=gate.MEMBER_ROLE,
                workspace__deleted_at__isnull=True,
            ).values_list("workspace_id", flat=True)
        )
    if token_workspace_id:
        token_workspace_id = _uuid(token_workspace_id)
        ids = {token_workspace_id} if ids is None or token_workspace_id in ids else set()
    if slug:
        workspace_id = Workspace.objects.filter(slug=slug).values_list("id", flat=True).first()
        if workspace_id is None or (ids is not None and workspace_id not in ids):
            raise ScopeError("No workspace you can see has that address.")
        folded = set(
            PortfolioProfile.objects.filter(merged_into_id=workspace_id).values_list("workspace_id", flat=True)
        )
        narrowed = {workspace_id} | folded
        ids = narrowed if ids is None else narrowed & ids
    return {
        "workspace_ids": ids,
        # Fork addition: an instance admin reads every project of the workspaces in scope (a token
        # narrows the workspaces, not what the person may read inside them); anyone else, their own.
        "project_ids": None if instance_admin else visible_project_ids(getattr(user, "id", None), ids),
        "admin": instance_admin and not token_workspace_id,
        "token_workspace_id": token_workspace_id or None,
    }


def visible_project_ids(user_id, workspace_ids=None):
    """The projects whose work someone who isn't a PMO admin may read: the ones they are an active
    member of, as Plane decides it (allow_permission) — a project guest only when they administer
    the workspace. Archived projects are included: decisions about them stay readable."""
    if not user_id or workspace_ids == set():
        return set()
    rows = ProjectMember.objects.filter(member_id=user_id, is_active=True, project__deleted_at__isnull=True)
    if workspace_ids is not None:
        rows = rows.filter(project__workspace_id__in=workspace_ids)
    rows = rows.filter(Q(role__gte=gate.MEMBER_ROLE) | Q(project__workspace_id__in=admin_workspace_ids(user_id)))
    return set(rows.values_list("project_id", flat=True))


def admin_workspace_ids(user_id):
    """Workspaces where the person is an active admin (role 20)."""
    if not user_id:
        return set()
    return set(
        WorkspaceMember.objects.filter(member_id=user_id, is_active=True, role=WORKSPACE_ADMIN).values_list(
            "workspace_id", flat=True
        )
    )


# ---------------------------------------------------------------------------------------
# programs: the typed facts rules.program_problems checks
# ---------------------------------------------------------------------------------------
def _canonical_map(workspace_ids):
    merged = PortfolioProfile.objects.filter(workspace_id__in=workspace_ids, merged_into__isnull=False).values_list(
        "workspace_id", "merged_into_id"
    )
    return {ws: target for ws, target in merged if target != ws}


def program_facts_bulk(programs):
    """{program id: facts} for many programs in a few queries. See program_facts."""
    programs = list(programs)
    if not programs:
        return {}
    links = list(
        ProgramProject.objects.filter(
            program_id__in=[p.id for p in programs],
            project__deleted_at__isnull=True,
            project__archived_at__isnull=True,
        ).values("program_id", "project_id", "project__workspace_id")
    )
    project_ids = {link["project_id"] for link in links}
    kinds = dict(ProjectProfile.objects.filter(project_id__in=project_ids).values_list("project_id", "kind"))
    canonical = _canonical_map({p.workspace_id for p in programs} | {link["project__workspace_id"] for link in links})
    anchors = {
        row["id"]: row
        for row in Issue.objects.filter(id__in=[p.anchor_issue_id for p in programs if p.anchor_issue_id]).values(
            "id", "project_id", "state__group"
        )
    }
    facts = {}
    for program in programs:
        mine = [link for link in links if link["program_id"] == program.id]
        ids = [link["project_id"] for link in mine]
        home = canonical.get(program.workspace_id, program.workspace_id)
        lead = program.lead_project_id
        row = anchors.get(program.anchor_issue_id)
        anchor = None
        if row:
            group = row["state__group"]
            # With no lead project there is nothing to compare against; that gap is reported on its own.
            anchor = {
                "in_lead_project": lead is None or row["project_id"] == lead,
                "state_group": group,
                "done": group in rules.DONE_GROUPS,
            }
        facts[program.id] = {
            "project_count": len(ids),
            "ops_project_ids": [str(pid) for pid in ids if kinds.get(pid) == ProjectKind.OPS],
            "foreign_project_ids": [
                str(link["project_id"])
                for link in mine
                if canonical.get(link["project__workspace_id"], link["project__workspace_id"]) != home
            ],
            "owner": str(program.owner_id) if program.owner_id else None,
            "outcome_metric": program.outcome_metric,
            "target_date": program.target_date,
            "lead_project_in_program": None if lead is None else lead in ids,
            "anchor": anchor,
        }
    return facts


def program_facts(program):
    """The program as plain facts for rules.program_problems.

    Keys: project_count, ops_project_ids, foreign_project_ids, owner, outcome_metric, target_date,
    lead_project_in_program (True/False, None when there is no lead project), anchor (None, or
    {"in_lead_project", "state_group", "done"}). Only live, unarchived projects count as members;
    a project in a duplicate folded into the program's portfolio is not "from another Portfolio".
    """
    return program_facts_bulk([program])[program.id]


def program_extra_problems(program, anchor_done):
    """What the program's status and its anchor say about each other (audit §4 Part 3)."""
    out = []
    if anchor_done and program.status == ProgramStatus.ACTIVE:
        out.append(
            rules._p(
                "anchor_done_program_active",
                "The anchor item is done: the outcome happened. Record the program as done.",
            )
        )
    if program.status == ProgramStatus.DONE and anchor_done is False:
        out.append(
            rules._p(
                "done_without_anchor",
                "Recorded as done, but its anchor item isn't: the outcome hasn't been confirmed.",
            )
        )
    return out


# ---------------------------------------------------------------------------------------
# synchronized cycles (audit §4 Part 2)
# ---------------------------------------------------------------------------------------
def _program_projects(program):
    return list(
        Project.objects.filter(
            pmo_program_links__program=program,
            pmo_program_links__deleted_at__isnull=True,
            archived_at__isnull=True,
        )
        .distinct()
        .order_by("name")
    )


def _reference_cycle(project, now):
    """The lead project's cycle the others follow: its current one, else its next upcoming one."""
    live = Cycle.objects.filter(project=project, archived_at__isnull=True, start_date__isnull=False)
    current = live.filter(start_date__lte=now, end_date__gte=now).order_by("start_date").first()
    return current or live.filter(start_date__gt=now).order_by("start_date").first()


def overlapping_cycles(project_id, start_utc, end_utc):
    """Non-archived cycles in the project that intersect [start, end] — the same test Plane's
    CycleDateCheckEndpoint uses before it lets anyone create a cycle on those dates."""
    return Cycle.objects.filter(project_id=project_id, archived_at__isnull=True).filter(
        Q(start_date__lte=start_utc, end_date__gte=start_utc)
        | Q(start_date__lte=end_utc, end_date__gte=end_utc)
        | Q(start_date__gte=start_utc, end_date__lte=end_utc)
    )


def next_cycle_name(code, existing_names, preferred=None):
    """<CODE>-S<n>: the reference's own number when it is free in this project, so the program's
    cycles share one name (BL-S1 everywhere); otherwise the next number after the project's last."""
    pattern = cycle_name_pattern(code)
    used = {int(m.group(1)) for m in (pattern.match(name or "") for name in existing_names) if m}
    if preferred and preferred not in used:
        n = preferred
    else:
        n = max(used, default=0) + 1
    return f"{code}-S{n}"


def sync_plan(program, now=None):
    """What bringing the program onto one synchronized cycle would do, without doing it.

    {"reference": {...} or None, "to_create": [...], "in_sync": [...], "conflicts": [...],
     "skipped": [...]}. Dates are local calendar dates (ISO strings), compared in each project's
    own timezone: a cycle "on the same dates" in Colombo and in London starts on the same day on
    the wall, not at the same instant.
    """
    now = now or timezone.now()
    plan = {"reference": None, "to_create": [], "in_sync": [], "conflicts": [], "skipped": []}
    projects = _program_projects(program)
    lead = next((p for p in projects if p.id == program.lead_project_id), None)
    if lead is None:
        plan["skipped"].append(
            {"project_id": None, "reason": "The program has no lead project to take the cycle dates from."}
        )
        return plan
    reference = _reference_cycle(lead, now)
    if reference is None or not reference.end_date:
        plan["skipped"].append(
            {
                "project_id": str(lead.id),
                "reason": f"{lead.name} (the lead project) has no current or upcoming cycle to follow.",
            }
        )
        return plan
    ref_start = local_date(reference.start_date, lead.timezone)
    ref_end = local_date(reference.end_date, lead.timezone)
    match = cycle_name_pattern(program.code).match(reference.name or "")
    plan["reference"] = {
        "project_id": str(lead.id),
        "project": lead.name,
        "cycle_id": str(reference.id),
        "name": reference.name,
        "start_date": ref_start.isoformat(),
        "end_date": ref_end.isoformat(),
    }
    for project in projects:
        if project.id == lead.id:
            continue
        cycles = list(
            Cycle.objects.filter(project=project).values("id", "name", "start_date", "end_date", "archived_at")
        )
        same = [
            c
            for c in cycles
            if c["archived_at"] is None
            and local_date(c["start_date"], project.timezone) == ref_start
            and local_date(c["end_date"], project.timezone) == ref_end
        ]
        if same:
            plan["in_sync"].append({"project_id": str(project.id), "project": project.name, "cycle": same[0]["name"]})
            continue
        try:
            start_utc = convert_to_utc(date=str(ref_start), project_id=project.id, is_start_date=True)
            end_utc = convert_to_utc(date=str(ref_end), project_id=project.id)
        except Exception:
            plan["skipped"].append(
                {"project_id": str(project.id), "reason": f"{project.name} has no usable timezone setting."}
            )
            continue
        clash = list(overlapping_cycles(project.id, start_utc, end_utc).order_by("start_date"))
        if clash:
            names = rules.join_words([c.name for c in clash])
            plan["conflicts"].append(
                {
                    "project_id": str(project.id),
                    "project": project.name,
                    "cycles": [
                        {
                            "id": str(c.id),
                            "name": c.name,
                            "start_date": _iso(local_date(c.start_date, project.timezone)),
                            "end_date": _iso(local_date(c.end_date, project.timezone)),
                        }
                        for c in clash
                    ],
                    "reason": (
                        f"{project.name} already has {names} on overlapping dates, so no cycle was added there. "
                        f"Line it up with {ref_start:%d %b}–{ref_end:%d %b} or end it, then sync again."
                    ),
                }
            )
            continue
        name = next_cycle_name(program.code, [c["name"] for c in cycles], int(match.group(1)) if match else None)
        plan["to_create"].append(
            {
                "project_id": str(project.id),
                "project": project.name,
                "name": name,
                "start_date": ref_start.isoformat(),
                "end_date": ref_end.isoformat(),
            }
        )
    return plan


def sync_program(program, actor_id=None, now=None):
    """Carry out sync_plan: create the missing cycles. The plan, plus "created" (Cycle objects).

    Each cycle is owned by the person syncing, else the Program Lead (Plane requires an owner).
    Each project is locked and its overlap re-checked just before its cycle is written, so two
    syncs at once cannot stack two cycles on the same dates.
    """
    plan = sync_plan(program, now)
    plan["created"] = []
    owner_id = actor_id or program.owner_id
    if plan["to_create"] and not owner_id:
        plan["skipped"].extend(
            {"project_id": row["project_id"], "reason": "Nobody to own the cycle: the program has no Program Lead."}
            for row in plan["to_create"]
        )
        plan["to_create"] = []
        return plan
    for row in plan["to_create"]:
        with transaction.atomic():
            project = Project.objects.select_for_update().filter(id=row["project_id"]).first()
            if project is None:
                continue
            start_utc = convert_to_utc(date=row["start_date"], project_id=project.id, is_start_date=True)
            end_utc = convert_to_utc(date=row["end_date"], project_id=project.id)
            if overlapping_cycles(project.id, start_utc, end_utc).exists():
                plan["conflicts"].append(
                    {
                        "project_id": row["project_id"],
                        "project": project.name,
                        "cycles": [],
                        "reason": f"{project.name} got a cycle on these dates a moment ago, so none was added.",
                    }
                )
                continue
            cycle = Cycle(
                name=row["name"],
                description=f"Synchronized cycle for program [{program.code}] {program.name}.",
                project=project,
                workspace_id=project.workspace_id,
                start_date=start_utc,
                end_date=end_utc,
                owned_by_id=owner_id,
                timezone=project.timezone or "UTC",
            )
            if actor_id:
                cycle.save(created_by_id=actor_id)
            else:
                cycle.save()
            if not project.cycle_view:
                # .update(): the switch is all that changes, and nothing should react to a project save here
                Project.objects.filter(id=project.id).update(cycle_view=True)
        plan["created"].append(cycle)
    return plan


def sync_program_cycles(program, actor_id=None):
    """Bring the program's projects onto one synchronized cycle. Returns the Cycles created.

    Conflicts (a project already has a cycle on overlapping dates) and skips are not errors: they
    are left for a person, and sync_program()/sync_plan() say what they were.
    """
    return sync_program(program, actor_id=actor_id)["created"]


# ---------------------------------------------------------------------------------------
# the rollup
# ---------------------------------------------------------------------------------------
def build_hierarchy(viewer=None, workspace_ids=None, today=None, scope=None):
    """The rollup the three review meetings run from (audit §5).

    viewer: the person asking (None for the system: everything visible, nothing decidable).
    workspace_ids: the workspaces in scope, or None for every workspace.
    scope: scope_for(...) for the caller; when given, it decides the workspaces, the projects and
        whether the caller is treated as a PMO admin. Without it, a viewer who isn't an instance
        admin still sees only the projects they may read (visible_project_ids).
    today: pins the date overdue is measured against. By default each project's own today
        (project_todays), and the PMO's calendar for what belongs to no single project.
    """
    if scope is not None:
        workspace_ids = scope["workspace_ids"]
    return _Rollup(viewer, workspace_ids, today, timezone.now(), scope=scope).build()


class _Rollup:
    def __init__(self, viewer, workspace_ids, today, now, scope=None):
        self.viewer = viewer
        self.viewer_id = getattr(viewer, "id", None)
        # May decide anything and read every project: the system, or an instance admin.
        self.instance_admin = viewer is None or is_instance_admin(self.viewer_id)
        # The PMO's own view (admin flag, the Teams section). Never for a token tied to one workspace.
        self.admin = self.instance_admin if scope is None else viewer is None or bool(scope.get("admin"))
        self.token_workspace_id = (scope or {}).get("token_workspace_id")
        if scope is not None and "project_ids" in scope:
            self.project_scope = scope["project_ids"]
        else:
            self.project_scope = None if self.instance_admin else visible_project_ids(self.viewer_id, workspace_ids)
        self.scope = None if workspace_ids is None else {_uuid(w) for w in workspace_ids if _uuid(w)}
        self.fixed_today = today
        self.today = today or pmo_today()
        self.now = now
        self.silent_before = now - datetime.timedelta(days=rules.SILENT_DAYS)
        self.user_ids = set()

    # ---------------------------------------------------------------- loading
    def load(self):
        qs = Workspace.objects.all() if self.scope is None else Workspace.objects.filter(id__in=self.scope)
        self.workspaces = {w["id"]: w for w in qs.values("id", "slug", "name", "owner_id").order_by("name")}
        ws_ids = set(self.workspaces)
        self.profiles = {p.workspace_id: p for p in PortfolioProfile.objects.filter(workspace_id__in=ws_ids)}
        # merge targets outside the scope: read for their kind only (never shown by name)
        targets = {p.merged_into_id for p in self.profiles.values() if p.merged_into_id} - ws_ids
        self.target_profiles = {p.workspace_id: p for p in PortfolioProfile.objects.filter(workspace_id__in=targets)}
        self.decider_ws = set() if self.viewer_id is None else admin_workspace_ids(self.viewer_id)

        projects = Project.objects.filter(workspace_id__in=ws_ids).values(
            "id", "name", "identifier", "workspace_id", "project_lead_id", "archived_at", "timezone"
        )
        if self.project_scope is not None:
            projects = projects.filter(id__in=self.project_scope)
        self.projects, self.archived_projects = {}, {}
        for row in projects.order_by("name"):
            (self.archived_projects if row["archived_at"] else self.projects)[row["id"]] = row
        self.project_today = project_todays(self.projects.values(), self.fixed_today)
        self.project_profiles = {
            pp.project_id: pp for pp in ProjectProfile.objects.filter(project_id__in=self.projects)
        }
        # When each folded duplicate was folded: only work created after it is "new work" there (rules.py).
        merged = {
            ws_id: p.updated_at for ws_id, p in self.profiles.items() if p.merged_into_id and p.merged_into_id != ws_id
        }
        if merged:
            merged.update(
                Decision.objects.filter(workspace_id__in=list(merged), kind=DecisionKind.MERGE)
                .order_by()
                .values("workspace_id")
                .annotate(latest=Max("created_at"))
                .values_list("workspace_id", "latest")
            )
        self.merged_at = merged

        self.programs = list(Program.objects.filter(workspace_id__in=ws_ids).order_by("code"))
        self.facts = program_facts_bulk(self.programs)
        self.program_links = {}
        self.program_of = {}
        by_id = {p.id: p for p in self.programs}
        for link in ProgramProject.objects.filter(program_id__in=by_id, project__deleted_at__isnull=True).values(
            "program_id", "project_id"
        ):
            self.program_links.setdefault(link["program_id"], []).append(link["project_id"])
            self.program_of[link["project_id"]] = by_id[link["program_id"]]

        live = list(self.projects)
        self.counts = {}
        aggregate = (
            Issue.issue_objects.filter(project_id__in=live)
            .annotate(owners=live_owner_count())
            .order_by()
            .values("project_id")
            .annotate(
                total=Count("id"),
                open=Count("id", filter=Q(state__group__in=rules.OPEN_GROUPS)),
                in_progress=Count("id", filter=Q(state__group=rules.STARTED)),
                completed=Count("id", filter=Q(state__group="completed")),
                cancelled=Count("id", filter=Q(state__group="cancelled")),
                overdue=Count("id", filter=Q(state__group__in=rules.OPEN_GROUPS) & overdue_q(self.project_today)),
                silent=Count("id", filter=Q(state__group=rules.STARTED, updated_at__lt=self.silent_before)),
                unassigned_open=Count("id", filter=Q(state__group__in=rules.OPEN_GROUPS, owners=0)),
                no_due_date_open=Count("id", filter=Q(state__group__in=rules.OPEN_GROUPS, target_date__isnull=True)),
            )
        )
        for row in aggregate:
            self.counts[row.pop("project_id")] = row

        # open items still sitting in archived projects: invisible to every board, counted nowhere
        self.archived_open = dict(
            Issue.objects.filter(
                project_id__in=list(self.archived_projects),
                archived_at__isnull=True,
                is_draft=False,
                state__group__in=rules.OPEN_GROUPS,
            )
            .order_by()
            .values("project__workspace_id")
            .annotate(n=Count("id"))
            .values_list("project__workspace_id", "n")
        )

        open_items = Issue.issue_objects.filter(project_id__in=live, state__group__in=rules.OPEN_GROUPS)
        self.open_rows = list(
            open_items.order_by("project_id", "sequence_id").values(
                "id",
                "project_id",
                "workspace_id",
                "sequence_id",
                "name",
                "state__name",
                "state__group",
                "target_date",
                "updated_at",
                "created_at",
                "estimate_point__value",
            )
        )
        self.owners = {}
        for issue_id, assignee_id in live_owner_rows(Q(issue__in=open_items.values("id"))):
            self.owners.setdefault(issue_id, []).append(assignee_id)
            self.user_ids.add(assignee_id)

        cycle_project_ids = set(live)
        for ids in self.program_links.values():
            cycle_project_ids.update(pid for pid in ids if pid in self.projects)
        self.live_cycles = {}
        for row in (
            Cycle.objects.filter(
                project_id__in=cycle_project_ids,
                archived_at__isnull=True,
                start_date__isnull=False,
                end_date__gte=self.now,
            )
            .order_by("start_date")
            .values("id", "name", "project_id", "start_date", "end_date")
        ):
            self.live_cycles.setdefault(row["project_id"], []).append(row)
        live_cycle_ids = {c["id"] for rows in self.live_cycles.values() for c in rows}
        self.item_cycles = {}
        for issue_id, cycle_id in CycleIssue.objects.filter(
            issue__in=open_items.values("id"), cycle_id__in=live_cycle_ids
        ).values_list("issue_id", "cycle_id"):
            self.item_cycles.setdefault(issue_id, set()).add(cycle_id)

        decisions = Decision.objects.filter(
            workspace_id__in=ws_ids, created_at__gte=self.now - datetime.timedelta(days=90)
        )
        if self.project_scope is not None:
            # a decision about a project is as private as the project's own work
            decisions = decisions.filter(Q(project_id__isnull=True) | Q(project_id__in=self.project_scope))
        self.decisions = list(
            decisions.order_by("-created_at").values(
                "id",
                "workspace_id",
                "program_id",
                "project_id",
                "kind",
                "note",
                "changes",
                "decided_by_id",
                "created_at",
            )[:500]
        )

        for w in self.workspaces.values():
            self.user_ids.add(w["owner_id"])
        for p in self.profiles.values():
            self.user_ids.add(p.owner_id)
        for row in self.projects.values():
            self.user_ids.add(row["project_lead_id"])
        for program in self.programs:
            self.user_ids.add(program.owner_id)
        for d in self.decisions:
            self.user_ids.add(d["decided_by_id"])

    # ---------------------------------------------------------------- placement
    def role(self, ws_id):
        """portfolio | merged | outside | closed — where a workspace sits in the rollup."""
        profile = self.profiles.get(ws_id)
        if profile is None:
            return "outside"
        if profile.status in CLOSED_PORTFOLIO:
            return "closed"
        if profile.merged_into_id and profile.merged_into_id != ws_id:
            target = self.profiles.get(profile.merged_into_id)
            if (
                target
                and target.kind == PortfolioKind.PORTFOLIO
                and not (target.merged_into_id and target.merged_into_id != target.workspace_id)
                and target.status in OPEN_PORTFOLIO
            ):
                return "merged"
            return "outside"
        if profile.kind == PortfolioKind.PORTFOLIO:
            return "portfolio"
        return "outside"

    def portfolio_of(self, ws_id):
        role = self.role(ws_id)
        if role == "portfolio":
            return ws_id
        if role == "merged":
            return self.profiles[ws_id].merged_into_id
        return None

    def counted(self, ws_id):
        """In the baseline: everything but starter templates and closed workspaces (audit §2:
        archiving templates "eliminates false open load")."""
        profile = self.profiles.get(ws_id)
        return not (profile and (profile.kind == PortfolioKind.TEMPLATE or profile.status in CLOSED_PORTFOLIO))

    def place(self, project_id):
        """The gate's placement context (gate.place_context), from what is already loaded. Its
        verdict on an item also needs the item's created_at (rules.gate_violations)."""
        project = self.projects[project_id]
        profile = self.profiles.get(project["workspace_id"])
        program = self.program_of.get(project_id)
        folded = bool(profile and profile.merged_into_id and profile.merged_into_id != profile.workspace_id)
        kind = profile.kind if profile else None
        project_profile = self.project_profiles.get(project_id)
        return {
            "kind": kind,
            "status": profile.status if profile else None,
            "merged_into": str(profile.merged_into_id) if folded else None,
            "merged_at": self.merged_at.get(profile.workspace_id) if folded else None,
            "program_status": program.status if program else None,
            # only read in an intake workspace, where an Ops Desk holds approved ops (as the gate does)
            "project_kind": project_profile.kind if kind == PortfolioKind.INTAKE and project_profile else None,
        }

    # ---------------------------------------------------------------- items
    def analyse_items(self):
        """One pass over the open items: per-project lists, gate conformance, per-person load."""
        self.window = working_days(self.today)
        window_end = self.window[-1]
        self.project_items = {}
        self.project_gate = {}
        self.person_load = {}
        self.current_cycle_ids = {}
        for project_id, cycles in self.live_cycles.items():
            self.current_cycle_ids[project_id] = [c["id"] for c in cycles if c["start_date"] <= self.now]
        cycle_open = {}
        for row in self.open_rows:
            pid = row["project_id"]
            owners = self.owners.get(row["id"], [])
            cycles = self.item_cycles.get(row["id"], set())
            current = set(self.current_cycle_ids.get(pid, ()))
            started = row["state__group"] == rules.STARTED
            in_live_cycle = bool(cycles)
            active = started or in_live_cycle
            overdue = bool(row["target_date"] and row["target_date"] < self.project_today[pid])
            silent = started and row["updated_at"] < self.silent_before
            row["_owners"] = owners
            row["_in_current"] = bool(cycles & current)
            row["_active"] = active
            lists = self.project_items.setdefault(
                pid, {"overdue": [], "silent": [], "unassigned": [], "no_due_date": []}
            )
            if overdue:
                lists["overdue"].append(row)
            if silent:
                lists["silent"].append(row)
            if not owners:
                lists["unassigned"].append(row)
            if not row["target_date"]:
                lists["no_due_date"].append(row)
            for cycle_id in cycles & current:
                stats = cycle_open.setdefault(cycle_id, {"open": 0, "gaps": 0})
                stats["open"] += 1
                if len(owners) != 1 or not row["target_date"]:
                    stats["gaps"] += 1
            if active:
                action = rules.CYCLE if in_live_cycle else rules.START
                # Fork addition: created_at, so work already in a duplicate when it was folded is
                # judged like any other work rather than failing as "new work belongs elsewhere".
                passing = not rules.gate_violations(
                    len(owners), bool(row["target_date"]), self.place(pid), action, created_at=row["created_at"]
                )
                gate_stats = self.project_gate.setdefault(pid, {"active": 0, "passing": 0})
                gate_stats["active"] += 1
                gate_stats["passing"] += int(passing)
            hours = _hours(row["estimate_point__value"])
            due_in_window = bool(row["target_date"] and row["target_date"] <= window_end)
            in_window = due_in_window or (started and not row["target_date"])
            portfolio = self.portfolio_of(row["workspace_id"])
            for owner in owners:
                load = self.person_load.setdefault(
                    owner, {"open": 0, "overdue": 0, "silent": 0, "hours": 0.0, "unestimated": 0, "by_portfolio": {}}
                )
                load["open"] += 1
                load["overdue"] += int(overdue)
                load["silent"] += int(silent)
                share = load["by_portfolio"].setdefault(portfolio, {"open": 0, "hours": 0.0})
                share["open"] += 1
                if in_window:
                    if hours is None:
                        load["unestimated"] += 1
                    else:
                        load["hours"] += hours
                        share["hours"] += hours
        self.cycle_open = cycle_open

    def item(self, row):
        project = self.projects[row["project_id"]]
        workspace = self.workspaces.get(row["workspace_id"]) or self.workspaces[project["workspace_id"]]
        owners = row.get("_owners") or []
        return {
            "id": str(row["id"]),
            "ref": f"{project['identifier']}-{row['sequence_id']}",
            "name": row["name"],
            "state": row["state__name"],
            "state_group": row["state__group"],
            "assignee": person_name(self.users.get(owners[0])) if owners else None,
            "assignee_count": len(owners),
            "target_date": _iso(row["target_date"]),
            "in_current_cycle": row.get("_in_current", False),
            "url": f"/{workspace['slug']}/projects/{row['project_id']}/issues/{row['id']}",
        }

    # ---------------------------------------------------------------- layers
    def project_entry(self, project_id):
        row = self.projects[project_id]
        profile = self.project_profiles.get(project_id)
        kind = profile.kind if profile else None
        counts = dict(self.counts.get(project_id) or _empty_counts())
        gate_stats = self.project_gate.get(project_id, {"active": 0, "passing": 0})
        counts["active_work"] = gate_stats["active"]
        counts["active_passing_gate"] = gate_stats["passing"]
        role = self.role(row["workspace_id"])
        in_portfolio = None if row["workspace_id"] not in self.profiles else role in ("portfolio", "merged")
        problems = rules.project_problems(
            {
                "kind": kind,
                "lead": row["project_lead_id"],
                "start_date": profile.start_date if profile else None,
                "target_date": profile.target_date if profile else None,
                "deliverable": profile.deliverable if profile else "",
                "workspace_in_portfolio": in_portfolio,
            }
        )
        current_ids = self.current_cycle_ids.get(project_id, [])
        cycles = {c["id"]: c for c in self.live_cycles.get(project_id, [])}
        current = None
        if current_ids:
            c = cycles[current_ids[0]]
            stats = self.cycle_open.get(c["id"], {"open": 0, "gaps": 0})
            current = {
                "id": str(c["id"]),
                "name": c["name"],
                "start_date": _iso(local_date(c["start_date"], row["timezone"])),
                "end_date": _iso(local_date(c["end_date"], row["timezone"])),
                "open": stats["open"],
                "gaps": stats["gaps"],
            }
        if len(current_ids) > 1:
            names = rules.join_words([cycles[cid]["name"] for cid in current_ids])
            problems.append(rules._p("many_current_cycles", f"More than one current cycle ({names}): keep one."))
        today = self.project_today[project_id]
        if kind == ProjectKind.PROJECT and profile and profile.target_date and counts["open"]:
            if profile.target_date < today:
                problems.append(
                    rules._p("past_end_date", "Past its end date with work still open: finish it or move the date.")
                )
        lists = self.project_items.get(project_id, {})

        def ordered(rows, key):
            return [self.item(r) for r in sorted(rows, key=key)[:LIST_CAP]]

        def active_first(r):
            return (not r["_active"], r["target_date"] or datetime.date.max, r["sequence_id"])

        program = self.program_of.get(project_id)
        workspace = self.workspaces[row["workspace_id"]]
        portfolio = self.portfolio_of(row["workspace_id"])
        return {
            "id": str(project_id),
            "name": row["name"],
            "identifier": row["identifier"],
            "workspace": {"id": str(workspace["id"]), "slug": workspace["slug"], "name": workspace["name"]},
            "portfolio_id": str(portfolio) if portfolio else None,
            "kind": kind,
            "lead": _person(self.users, row["project_lead_id"]),
            "start_date": _iso(profile.start_date if profile else None),
            "target_date": _iso(profile.target_date if profile else None),
            "deliverable": profile.deliverable if profile else "",
            "days_left": (profile.target_date - today).days if profile and profile.target_date else None,
            "program": {"id": str(program.id), "code": program.code} if program else None,
            "counts": counts,
            # ops desks never contribute to a completion percentage (audit §3)
            "completion_pct": None
            if kind == ProjectKind.OPS
            else rules.completion_pct(counts["completed"], counts["total"] - counts["cancelled"]),
            "current_cycle": current,
            "items": {
                "overdue": ordered(lists.get("overdue", []), lambda r: (r["target_date"], r["sequence_id"])),
                "silent": ordered(lists.get("silent", []), lambda r: (r["updated_at"], r["sequence_id"])),
                "unassigned": ordered(lists.get("unassigned", []), active_first),
                "no_due_date": ordered(lists.get("no_due_date", []), active_first),
            },
            "problems": problems,
            "url": f"/{workspace['slug']}/projects/{project_id}/issues",
        }

    def recent_decisions(self, predicate, limit=5):
        out = []
        for d in self.decisions:
            if predicate(d):
                out.append(serialize_decision_row(d, self.users, admin=self.admin))
                if len(out) >= limit:
                    break
        return out

    def program_entry(self, program):
        facts = self.facts[program.id]
        member_ids = [pid for pid in self.program_links.get(program.id, []) if pid in self.projects]
        visible = [self.projects[pid] for pid in member_ids]
        kinds = {pid: getattr(self.project_profiles.get(pid), "kind", None) for pid in member_ids}
        # The anchor's details only when the viewer may read its project (an anchor can sit in a
        # duplicate or a private project they can't open); whether the outcome happened, always.
        anchor_done = facts["anchor"]["done"] if facts["anchor"] else None
        anchor = self.anchors.get(program.anchor_issue_id)
        if anchor is None and anchor_done is not None:
            anchor = {"done": anchor_done}
        problems = rules.program_problems(facts) + program_extra_problems(program, anchor_done)

        done = total = 0
        for pid in member_ids:
            if kinds[pid] == ProjectKind.OPS:
                continue
            c = self.counts.get(pid)
            if c:
                done += c["completed"]
                total += c["total"] - c["cancelled"]

        sync = self.cycle_sync(program, visible)
        handoffs = self.handoffs.get(program.id, [])
        if program.status == ProgramStatus.ACTIVE:
            problems.extend(sync["problems"])
            if facts["project_count"] >= 2 and not handoffs:
                problems.append(
                    rules._p(
                        "no_handoffs",
                        "No integration milestones: link where one project's output feeds another "
                        "(a blocked-by relation between their items).",
                    )
                )
            late = [h for h in handoffs if h["overdue"]]
            if late:
                problems.append(
                    rules._p("handoffs_overdue", f"{len(late)} handoff{'s are' if len(late) != 1 else ' is'} overdue.")
                )
            anchor_due = self.anchor_due(program)
            if anchor_due:
                # Fork addition: the steward asks the Program Lead about this (steward.program_timing),
                # so the Program Sync's own list says it too, in the same words.
                problems.append(
                    rules._p(
                        "anchor_overdue",
                        f"The anchor item was due {anchor_due:%a %d %b} and isn't done yet: land it, "
                        "or agree a new date at the Program Sync.",
                    )
                )
            review = _review_problem(program.last_reviewed_at, self.now, "Program Sync")
            if review:
                problems.append(review)

        workspace = self.workspaces[program.workspace_id]
        lead = self.projects.get(program.lead_project_id)
        return {
            "id": str(program.id),
            "code": program.code,
            "name": program.name,
            "status": program.status,
            "workspace": {"id": str(workspace["id"]), "slug": workspace["slug"], "name": workspace["name"]},
            "portfolio_id": _str(self.portfolio_of(program.workspace_id)),
            "owner": _person(self.users, program.owner_id),
            "outcome": program.outcome,
            "outcome_metric": program.outcome_metric,
            "start_date": _iso(program.start_date),
            "target_date": _iso(program.target_date),
            "days_left": (program.target_date - self.today).days if program.target_date else None,
            "cycle_days": program.cycle_days,
            "last_reviewed_at": _iso(program.last_reviewed_at),
            "review_stale": _stale(program.last_reviewed_at, self.now),
            "lead_project": {"id": str(lead["id"]), "name": lead["name"]} if lead else None,
            "projects": [
                {"id": str(p["id"]), "name": p["name"], "identifier": p["identifier"], "kind": kinds[p["id"]]}
                for p in visible
            ],
            "project_count": facts["project_count"],
            # the outcome is measured by the anchor, not by tasks closed (audit §4 Part 3)
            "progress": {
                "anchor": anchor,
                "tasks_closed_pct": rules.completion_pct(done, total),
            },
            "cycle_sync": sync,
            "handoffs": handoffs,
            "handoff_counts": {
                "total": len(handoffs),
                "open": sum(1 for h in handoffs if not h["done"]),
                "overdue": sum(1 for h in handoffs if h["overdue"]),
            },
            "problems": problems,
            "decisions": self.recent_decisions(lambda d: d["program_id"] == program.id),
            "can_decide": self.can_decide_program(program),
        }

    def cycle_sync(self, program, visible):
        """rules.cycle_sync, plus: an upcoming cycle on the shared dates counts as synced when a
        project has no current one; dates compared in each project's own timezone; more than one
        current cycle, and names that aren't <CODE>-S<n>, are flagged too."""
        rows = []
        for project in visible:
            cycles = self.live_cycles.get(project["id"], [])
            current = [c for c in cycles if c["start_date"] <= self.now]
            upcoming = [c for c in cycles if c["start_date"] > self.now]
            rows.append({"project": project, "current": current, "upcoming": upcoming})

        def window(c, project):
            return (local_date(c["start_date"], project["timezone"]), local_date(c["end_date"], project["timezone"]))

        reference = None
        lead_row = next((r for r in rows if r["project"]["id"] == program.lead_project_id), None)
        if lead_row and (lead_row["current"] or lead_row["upcoming"]):
            reference = window((lead_row["current"] or lead_row["upcoming"])[0], lead_row["project"])
        elif rows:
            windows = [window(r["current"][0], r["project"]) for r in rows if r["current"]]
            if windows:
                reference = max(set(windows), key=windows.count)

        entries, problems = [], []
        pattern = cycle_name_pattern(program.code)
        for r in rows:
            project = r["project"]
            chosen, status = None, None
            if r["current"]:
                chosen, status = r["current"][0], "current"
            else:
                synced = [c for c in r["upcoming"] if window(c, project) == reference]
                if synced:
                    chosen, status = synced[0], "upcoming"
            start, end = window(chosen, project) if chosen else (None, None)
            entries.append(
                {
                    "project_id": str(project["id"]),
                    "project": project["name"],
                    "cycle_id": str(chosen["id"]) if chosen else None,
                    "name": chosen["name"] if chosen else None,
                    "status": status,
                    "start_date": _iso(start),
                    "end_date": _iso(end),
                    "current_count": len(r["current"]),
                    "named_ok": bool(chosen and pattern.match(chosen["name"] or "")),
                }
            )
        base = rules.cycle_sync(
            [{"project": e["project"], "start": e["start_date"], "end": e["end_date"]} for e in entries]
        )
        problems.extend(base["problems"])
        many = [e["project"] for e in entries if e["current_count"] > 1]
        if many:
            problems.append(
                rules._p("many_current_cycles", f"More than one current cycle in {rules.join_words(many)}.")
            )
        misnamed = [f"{e['project']} ({e['name']})" for e in entries if e["name"] and not e["named_ok"]]
        if misnamed:
            problems.append(
                rules._p(
                    "cycle_names",
                    f"Cycles not named {program.code}-S<n>: {rules.join_words(misnamed)}. "
                    "One shared name keeps the program's sprints recognisable in every project.",
                )
            )
        return {
            "ok": not problems,
            "reference": {"start_date": _iso(reference[0]), "end_date": _iso(reference[1])} if reference else None,
            "projects": entries,
            "problems": problems,
        }

    def anchor_due(self, program):
        """The anchor item's due date when that has passed with the anchor still open, read on its
        project's calendar as steward.program_timing reads it; else None. Only for an anchor the
        viewer may read, so its date says nothing about a project they can't open."""
        row = self._anchor_rows.get(program.anchor_issue_id, (None,))[0]
        if not row or row["state__group"] not in rules.OPEN_GROUPS or not row["target_date"]:
            return None
        today = self.project_today.get(row["project_id"]) or self.fixed_today
        if today is None:  # an archived project's anchor: its own calendar all the same
            today = rules.local_today(rules.zone_name(row["project__timezone"], pmo_zone()))
        return row["target_date"] if row["target_date"] < today else None

    def load_program_details(self):
        """Anchors and handoffs for the programs in scope: a few queries for all of them. Only
        anchors in projects the viewer may read (live or archived) are read in full."""
        readable = set(self.projects) | set(self.archived_projects)
        anchor_ids = [p.anchor_issue_id for p in self.programs if p.anchor_issue_id]
        rows = list(
            Issue.objects.filter(id__in=anchor_ids, project_id__in=readable).values(
                "id",
                "name",
                "sequence_id",
                "project_id",
                "project__identifier",
                "workspace__slug",
                "state__name",
                "state__group",
                "target_date",
                "project__timezone",
            )
        )
        owners = {}
        for issue_id, assignee_id in live_owner_rows(Q(issue_id__in=[r["id"] for r in rows])):
            owners.setdefault(issue_id, []).append(assignee_id)
            self.user_ids.add(assignee_id)
        self._anchor_rows = {r["id"]: (r, owners.get(r["id"], [])) for r in rows}

        member_ids = {pid for ids in self.program_links.values() for pid in ids if pid in self.projects}
        live_items = Issue.issue_objects.filter(project_id__in=member_ids).values("id")
        relations = list(
            IssueRelation.objects.filter(
                relation_type__in=HANDOFF_TYPES,
                issue__in=live_items,
                related_issue__in=live_items,
            )
            .exclude(issue__project_id=F("related_issue__project_id"))
            .values(
                "id",
                "relation_type",
                *[
                    f"{side}__{field}"
                    for side in ("issue", "related_issue")
                    for field in (
                        "id",
                        "name",
                        "sequence_id",
                        "project_id",
                        "project__identifier",
                        "project__name",
                        "workspace__slug",
                        "state__name",
                        "state__group",
                        "target_date",
                    )
                ],
            )
        )
        sides = {r[f"{side}__id"] for r in relations for side in ("issue", "related_issue")}
        self._handoff_owners = {}
        for issue_id, assignee_id in live_owner_rows(Q(issue_id__in=sides)):
            self._handoff_owners.setdefault(issue_id, []).append(assignee_id)
            self.user_ids.add(assignee_id)
        self._relations = relations

    def finish_program_details(self):
        self.anchors = {}
        for anchor_id, (row, owners) in self._anchor_rows.items():
            self.anchors[anchor_id] = {
                "id": str(row["id"]),
                "ref": f"{row['project__identifier']}-{row['sequence_id']}",
                "name": row["name"],
                "state": row["state__name"],
                "state_group": row["state__group"],
                "assignee": person_name(self.users.get(owners[0])) if owners else None,
                "target_date": _iso(row["target_date"]),
                "done": row["state__group"] in rules.DONE_GROUPS,
                "url": f"/{row['workspace__slug']}/projects/{row['project_id']}/issues/{row['id']}",
            }
        self.handoffs = {}
        program_sets = {
            program.id: {pid for pid in self.program_links.get(program.id, []) if pid in self.projects}
            for program in self.programs
        }
        for r in self._relations:
            # "issue blocked_by related_issue": the upstream (the handoff's sender) is related_issue
            upstream, downstream = (
                ("related_issue", "issue") if r["relation_type"] == "blocked_by" else ("issue", "related_issue")
            )
            up_project, down_project = r[f"{upstream}__project_id"], r[f"{downstream}__project_id"]
            for program_id, members in program_sets.items():
                if up_project in members and down_project in members:
                    open_upstream = r[f"{upstream}__state__group"] not in CLOSED_GROUPS
                    due = r[f"{upstream}__target_date"]
                    up_today = self.project_today.get(up_project, self.today)
                    self.handoffs.setdefault(program_id, []).append(
                        {
                            "id": str(r["id"]),
                            "kind": r["relation_type"],
                            "from": self.handoff_side(r, upstream),
                            "to": self.handoff_side(r, downstream),
                            "done": not open_upstream,
                            "overdue": bool(open_upstream and due and due < up_today),
                        }
                    )
        for items in self.handoffs.values():
            items.sort(key=lambda h: (not h["overdue"], h["done"], h["from"]["target_date"] or "9999"))

    def handoff_side(self, r, side):
        owners = self._handoff_owners.get(r[f"{side}__id"], [])
        return {
            "id": str(r[f"{side}__id"]),
            "ref": f"{r[f'{side}__project__identifier']}-{r[f'{side}__sequence_id']}",
            "name": r[f"{side}__name"],
            "project": r[f"{side}__project__name"],
            "state": r[f"{side}__state__name"],
            "state_group": r[f"{side}__state__group"],
            "assignee": person_name(self.users.get(owners[0])) if owners else None,
            "target_date": _iso(r[f"{side}__target_date"]),
            "url": f"/{r[f'{side}__workspace__slug']}/projects/{r[f'{side}__project_id']}/issues/{r[f'{side}__id']}",
        }

    # can_decide mirrors decisions.py, which asks who the person is, not how they signed in.
    def can_decide_program(self, program):
        if self.viewer_id is None:
            return False
        return self.instance_admin or program.owner_id == self.viewer_id or program.workspace_id in self.decider_ws

    def can_decide_portfolio(self, ws_id):
        if self.viewer_id is None:
            return False
        profile = self.profiles.get(ws_id)
        return self.instance_admin or ws_id in self.decider_ws or bool(profile and profile.owner_id == self.viewer_id)

    def sum_counts(self, project_ids):
        total = _empty_counts()
        total["active_work"] = total["active_passing_gate"] = 0
        for pid in project_ids:
            for key, value in (self.counts.get(pid) or {}).items():
                total[key] += value
            gate_stats = self.project_gate.get(pid, {"active": 0, "passing": 0})
            total["active_work"] += gate_stats["active"]
            total["active_passing_gate"] += gate_stats["passing"]
        return total

    def workspace_projects(self, ws_ids):
        return [pid for pid, row in self.projects.items() if row["workspace_id"] in ws_ids]

    def portfolio_entry(self, ws_id, folded):
        workspace = self.workspaces[ws_id]
        profile = self.profiles[ws_id]
        members = [ws_id, *folded]
        project_ids = self.workspace_projects(set(members))
        kinds = {pid: getattr(self.project_profiles.get(pid), "kind", None) for pid in project_ids}
        finite = [pid for pid in project_ids if kinds[pid] == ProjectKind.PROJECT]
        ops = [pid for pid in project_ids if kinds[pid] == ProjectKind.OPS]
        unclassified = [pid for pid in project_ids if kinds[pid] is None]
        programs = [p for p in self.programs if p.workspace_id in members]
        counts = self.sum_counts(project_ids)
        finite_counts = self.sum_counts(finite)
        counts.update(
            {
                "projects": len(finite),
                "ops_desks": len(ops),
                "unclassified_projects": len(unclassified),
                "programs": len(programs),
            }
        )
        problems = rules.portfolio_problems(
            {"kind": profile.kind, "owner": profile.owner_id, "merged_into": None, "self_slug": workspace["slug"]}
        )
        review = _review_problem(profile.last_reviewed_at, self.now, "Portfolio Review")
        if review:
            problems.append(review)
        if unclassified:
            problems.append(
                rules._p(
                    "unclassified_projects",
                    f"{len(unclassified)} project{'s are' if len(unclassified) != 1 else ' is'} not classified "
                    "as a finite Project or an Ops Desk.",
                )
            )
        archived_open = sum(self.archived_open.get(w, 0) for w in members)
        if archived_open:
            problems.append(
                rules._p(
                    "open_in_archived_projects",
                    f"{archived_open} open item{'s sit' if archived_open != 1 else ' sits'} in archived projects, "
                    "where no board shows them: close them or move them to a live project.",
                )
            )
        if profile.status == PortfolioStatus.PAUSED and counts["in_progress"]:
            problems.append(
                rules._p(
                    "paused_with_work",
                    f"Paused, but {counts['in_progress']} item{'s are' if counts['in_progress'] != 1 else ' is'} "
                    "still in progress.",
                )
            )

        def brief(pid):
            row = self.projects[pid]
            return {"id": str(pid), "name": row["name"], "identifier": row["identifier"]}

        return {
            "id": str(ws_id),
            "slug": workspace["slug"],
            "name": workspace["name"],
            "status": profile.status,
            "work_gate": rules.resolve_mode(profile.work_gate, gate.default_mode()),
            "owner": _person(self.users, profile.owner_id),
            "last_reviewed_at": _iso(profile.last_reviewed_at),
            "review_stale": _stale(profile.last_reviewed_at, self.now),
            "merged_workspaces": [
                {"id": str(w), "slug": self.workspaces[w]["slug"], "name": self.workspaces[w]["name"]} for w in folded
            ],
            "programs": [{"id": str(p.id), "code": p.code, "name": p.name, "status": p.status} for p in programs],
            "projects": [brief(pid) for pid in finite],
            "ops_desks": [brief(pid) for pid in ops],
            "unclassified_projects": [brief(pid) for pid in unclassified],
            "counts": counts,
            # finite projects only: ops desks never count, and an unclassified project might be one
            "completion_pct": rules.completion_pct(
                finite_counts["completed"], finite_counts["total"] - finite_counts["cancelled"]
            ),
            "gate_conformance_pct": rules.completion_pct(counts["active_passing_gate"], counts["active_work"]),
            "problems": problems,
            "decisions": self.recent_decisions(lambda d: d["workspace_id"] in members),
            "can_decide": self.can_decide_portfolio(ws_id),
            "url": f"/{workspace['slug']}/",
        }

    def outside_entry(self, ws_id):
        workspace = self.workspaces[ws_id]
        profile = self.profiles.get(ws_id)
        project_ids = self.workspace_projects({ws_id})
        counts = self.sum_counts(project_ids)
        counts["projects"] = len(project_ids)
        merged_into = profile.merged_into_id if profile and profile.merged_into_id != ws_id else None
        target = (self.profiles.get(merged_into) or self.target_profiles.get(merged_into)) if merged_into else None
        problems = rules.portfolio_problems(
            {
                "kind": profile.kind if profile else None,
                "owner": profile.owner_id if profile else None,
                "merged_into": str(merged_into) if merged_into else None,
                "merged_into_kind": target.kind if target else None,
                "merged_into_is_merged": bool(target and target.merged_into_id),
                "self_slug": str(ws_id),
            }
        )
        if profile and profile.kind == PortfolioKind.PERSONAL and counts["open"]:
            problems.append(
                rules._p(
                    "shared_work_in_personal",
                    "A personal workspace is for private drafts. Shared or client work belongs in its Portfolio.",
                )
            )
        return {
            "id": str(ws_id),
            "slug": workspace["slug"],
            "name": workspace["name"],
            "kind": profile.kind if profile else None,
            "status": profile.status if profile else None,
            "merged_into": (
                {"id": str(merged_into), "slug": self.workspaces[merged_into]["slug"]}
                if merged_into and merged_into in self.workspaces
                else None
            ),
            "counts": counts,
            "problems": problems,
            "can_decide": self.can_decide_portfolio(ws_id),
            "url": f"/{workspace['slug']}/",
        }

    def closed_entry(self, ws_id):
        workspace = self.workspaces[ws_id]
        profile = self.profiles[ws_id]
        counts = self.sum_counts(self.workspace_projects({ws_id}))
        problems = []
        if counts["open"]:
            problems.append(
                rules._p(
                    "open_work_in_closed",
                    f"{counts['open']} open item{'s are' if counts['open'] != 1 else ' is'} still here: "
                    f"close {'them' if counts['open'] != 1 else 'it'} or move the live work to an active Portfolio.",
                )
            )
        return {
            "id": str(ws_id),
            "slug": workspace["slug"],
            "name": workspace["name"],
            "kind": profile.kind,
            "status": profile.status,
            "open": counts["open"],
            "problems": problems,
            "decisions": self.recent_decisions(lambda d: d["workspace_id"] == ws_id, limit=1),
        }

    def teams(self, portfolios):
        """Team load (audit §6.1): each team's open work, overdue, silent, and hours due over the next
        working week against 8h a day per member, split by portfolio. People are listed by name and
        never ranked: the point is to rebalance work, not to compare anyone."""
        slug = getattr(settings, "PMO_TEAMS_WORKSPACE", "pmo")
        home = Workspace.objects.filter(slug=slug).values("id", "slug").first()
        capacity = HOURS_PER_DAY * len(self.window)
        coverage = {
            "workspace": slug,
            "visible": False,
            "window": {
                "start_date": self.window[0].isoformat(),
                "end_date": self.window[-1].isoformat(),
                "working_days": len(self.window),
                "hours_per_day": HOURS_PER_DAY,
            },
            "people_over_capacity": [],
            "portfolios_without_team": [],
            "missing_core_teams": [],
        }
        if home is None:
            coverage["missing_core_teams"] = [label for _, label in CORE_TEAMS]
            return [], coverage
        # Who is on which team, and their load across every portfolio, is the PMO's own view: shown
        # to its admins and to members (not guests) of the teams' workspace, never to a token tied
        # to another workspace, whoever owns it.
        visible = (
            self.viewer_id is None
            or self.admin
            or (
                self.token_workspace_id in (None, home["id"])
                and WorkspaceMember.objects.filter(
                    workspace_id=home["id"], member_id=self.viewer_id, is_active=True, role__gte=gate.MEMBER_ROLE
                ).exists()
            )
        )
        if not visible:
            return [], coverage
        coverage["visible"] = True
        teams = list(Team.objects.filter(workspace_id=home["id"]).values("id", "name", "lead_id").order_by("name"))
        memberships = list(
            TeamMember.objects.filter(team_id__in=[t["id"] for t in teams], member__is_active=True).values(
                "team_id", "member_id", "role"
            )
        )
        people = {m["member_id"] for m in memberships} | {t["lead_id"] for t in teams if t["lead_id"]}
        names = _users(people)

        def portfolio_label(pid):
            if pid is None:
                return "Outside portfolios"
            return self.workspaces[pid]["name"] if pid in self.workspaces else "Another portfolio"

        def split(by_portfolio):
            return sorted(
                (
                    {
                        "portfolio_id": _str(pid),
                        "name": portfolio_label(pid),
                        "open": v["open"],
                        "hours": round(v["hours"], 1),
                    }
                    for pid, v in by_portfolio.items()
                ),
                key=lambda s: (s["portfolio_id"] is None, s["name"].lower()),
            )

        out, over = [], {}
        for team in teams:
            mine = [m for m in memberships if m["team_id"] == team["id"]]
            totals = {"open": 0, "overdue": 0, "silent": 0, "hours": 0.0, "unestimated": 0}
            by_portfolio = {}
            members = []
            for m in mine:
                load = self.person_load.get(m["member_id"]) or {
                    "open": 0,
                    "overdue": 0,
                    "silent": 0,
                    "hours": 0.0,
                    "unestimated": 0,
                    "by_portfolio": {},
                }
                for key in totals:
                    totals[key] += load[key]
                for pid, share in load["by_portfolio"].items():
                    slot = by_portfolio.setdefault(pid, {"open": 0, "hours": 0.0})
                    slot["open"] += share["open"]
                    slot["hours"] += share["hours"]
                name = person_name(names.get(m["member_id"]))
                member = {
                    "id": str(m["member_id"]),
                    "name": name,
                    "role": m["role"],
                    "open": load["open"],
                    "overdue": load["overdue"],
                    "silent": load["silent"],
                    "hours": round(load["hours"], 1),
                    "unestimated": load["unestimated"],
                    "capacity_hours": capacity,
                    "over_capacity": load["hours"] > capacity,
                }
                members.append(member)
                if member["over_capacity"]:
                    entry = over.setdefault(
                        m["member_id"],
                        {
                            "id": member["id"],
                            "name": name,
                            "hours": member["hours"],
                            "capacity_hours": capacity,
                            "teams": [],
                        },
                    )
                    entry["teams"].append(team["name"])
            members.sort(key=lambda x: x["name"].lower())
            team_capacity = capacity * len(mine)
            problems = []
            if not team["lead_id"]:
                problems.append(rules._p("no_lead", "No team lead."))
            if not mine:
                problems.append(rules._p("no_members", "No members yet."))
            out.append(
                {
                    "id": str(team["id"]),
                    "name": team["name"],
                    "lead": _person(names, team["lead_id"]),
                    "members": members,
                    "load": {
                        **{k: (round(v, 1) if k == "hours" else v) for k, v in totals.items()},
                        "capacity_hours": team_capacity,
                        "over_capacity": totals["hours"] > team_capacity,
                        "by_portfolio": split(by_portfolio),
                    },
                    "problems": problems,
                }
            )
        coverage["people_over_capacity"] = sorted(over.values(), key=lambda p: p["name"].lower())
        covered = set(
            WorkspaceMember.objects.filter(
                member_id__in=[m["member_id"] for m in memberships],
                is_active=True,
                workspace_id__in=list(self.workspaces),
            ).values_list("workspace_id", flat=True)
        )
        coverage["portfolios_without_team"] = [
            {"id": p["id"], "slug": p["slug"], "name": p["name"]}
            for p in portfolios
            if not ({_uuid(p["id"])} | {_uuid(w["id"]) for w in p["merged_workspaces"]}) & covered
        ]
        coverage["missing_core_teams"] = [
            label for key, label in CORE_TEAMS if key not in {core_team_key(t["name"]) for t in teams}
        ]
        return out, coverage

    # ---------------------------------------------------------------- assembly
    def build(self):
        self.load()
        self.load_program_details()
        self.users = _users(self.user_ids)
        self.finish_program_details()
        self.analyse_items()

        roles = {ws_id: self.role(ws_id) for ws_id in self.workspaces}
        folded = {}
        for ws_id, role in roles.items():
            if role == "merged":
                folded.setdefault(self.profiles[ws_id].merged_into_id, []).append(ws_id)
        portfolios = [
            self.portfolio_entry(ws_id, folded.get(ws_id, [])) for ws_id, role in roles.items() if role == "portfolio"
        ]
        outside = [self.outside_entry(ws_id) for ws_id, role in roles.items() if role == "outside"]
        closed = [self.closed_entry(ws_id) for ws_id, role in roles.items() if role == "closed"]
        listed = {ws_id for ws_id, role in roles.items() if role != "closed"}
        listed -= {
            ws_id
            for ws_id in listed
            if self.profiles.get(ws_id) and self.profiles[ws_id].kind == PortfolioKind.TEMPLATE
        }
        projects = [self.project_entry(pid) for pid, row in self.projects.items() if row["workspace_id"] in listed]
        programs = [self.program_entry(p) for p in self.programs if roles.get(p.workspace_id) != "closed"]
        programs.sort(key=lambda g: (g["status"] != ProgramStatus.ACTIVE, g["code"].lower()))
        teams, coverage = self.teams(portfolios)
        return {
            "generated_at": self.now.isoformat(),
            "today": self.today.isoformat(),
            "scope": {"admin": self.admin, "workspaces": len(self.workspaces)},
            "baseline": self.baseline(roles, len(teams)),
            "portfolios": portfolios,
            "outside_portfolios": outside,
            "closed": closed,
            "programs": programs,
            "projects": projects,
            "teams": teams,
            "team_coverage": coverage,
            "ad_hoc": self.ad_hoc(),
        }

    def baseline(self, roles, team_count):
        counted = [pid for pid, row in self.projects.items() if self.counted(row["workspace_id"])]
        totals = self.sum_counts(counted)
        kinds = {"portfolio": 0, "personal": 0, "intake": 0, "template": 0, "unclassified": 0}
        for ws_id in self.workspaces:
            profile = self.profiles.get(ws_id)
            kinds[profile.kind if profile else "unclassified"] += 1
        project_kinds = {"project": 0, "ops": 0, "unclassified": 0}
        for pid in self.projects:
            profile = self.project_profiles.get(pid)
            project_kinds[profile.kind if profile else "unclassified"] += 1
        noise = {"template_open": 0, "closed_open": 0}
        for pid, row in self.projects.items():
            profile = self.profiles.get(row["workspace_id"])
            if profile and profile.status in CLOSED_PORTFOLIO:
                noise["closed_open"] += (self.counts.get(pid) or {}).get("open", 0)
            elif profile and profile.kind == PortfolioKind.TEMPLATE:
                noise["template_open"] += (self.counts.get(pid) or {}).get("open", 0)
        noise["archived_project_open"] = sum(self.archived_open.values())
        return {
            "open": totals["open"],
            "in_progress": totals["in_progress"],
            "overdue": totals["overdue"],
            "silent": totals["silent"],
            "unassigned_open": totals["unassigned_open"],
            "unassigned_pct": rules.completion_pct(totals["unassigned_open"], totals["open"]),
            "no_due_date_open": totals["no_due_date_open"],
            "total": totals["total"],
            "gate_conformance": {
                "active": totals["active_work"],
                "passing": totals["active_passing_gate"],
                "pct": rules.completion_pct(totals["active_passing_gate"], totals["active_work"]),
            },
            "workspaces": {
                "total": len(self.workspaces),
                **kinds,
                "merged": sum(1 for r in roles.values() if r == "merged"),
                "closed": sum(1 for r in roles.values() if r == "closed"),
            },
            "projects": {"total": len(self.projects), **project_kinds, "archived": len(self.archived_projects)},
            "programs": len(self.programs),
            "teams": team_count,
            # left out of the numbers above, so template boilerplate can't pose as workload (audit §2)
            "excluded_open": noise,
        }

    def ad_hoc(self):
        """Unsorted incoming work (audit §5: nothing is pulled from it into a cycle without being
        attached to a Portfolio or approved as ops). Intake workspaces only."""
        rows = []
        for ws_id, profile in self.profiles.items():
            if profile.kind != PortfolioKind.INTAKE or ws_id not in self.workspaces:
                continue
            counts = self.sum_counts(self.workspace_projects({ws_id}))
            workspace = self.workspaces[ws_id]
            rows.append(
                {
                    "id": str(ws_id),
                    "slug": workspace["slug"],
                    "name": workspace["name"],
                    "open": counts["open"],
                    "overdue": counts["overdue"],
                    "unassigned_open": counts["unassigned_open"],
                    "total": counts["total"],
                }
            )
        rows.sort(key=lambda r: r["name"].lower())
        return {
            "open": sum(r["open"] for r in rows),
            "overdue": sum(r["overdue"] for r in rows),
            "total": sum(r["total"] for r in rows),
            "workspaces": rows,
        }


def _empty_counts():
    return {
        "total": 0,
        "open": 0,
        "in_progress": 0,
        "completed": 0,
        "cancelled": 0,
        "overdue": 0,
        "silent": 0,
        "unassigned_open": 0,
        "no_due_date_open": 0,
    }


def _str(value):
    return str(value) if value else None


def decision_changes(changes, admin):
    """A decision's {field: [old, new]}, without what names other workspaces unless the reader is a
    PMO admin (ADMIN_ONLY_CHANGES)."""
    changes = dict(changes or {})
    if not admin:
        for key in ADMIN_ONLY_CHANGES:
            changes.pop(key, None)
    return changes


def serialize_decision_row(d, users, admin=True):
    """A Decision as JSON, from a .values() row (the rollup) — decisions.serialize does model rows.
    admin: whether the reader is a PMO admin (decision_changes)."""
    return {
        "id": str(d["id"]),
        "kind": d["kind"],
        "note": d["note"],
        "changes": decision_changes(d["changes"], admin),
        "decided_by": _person(users, d["decided_by_id"]),
        "created_at": _iso(d["created_at"]),
        "workspace_id": _str(d["workspace_id"]),
        "program_id": _str(d["program_id"]),
        "project_id": _str(d["project_id"]),
    }
