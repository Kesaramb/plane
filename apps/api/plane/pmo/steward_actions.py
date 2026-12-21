# Fork addition: card kinds and buttons that belong to the nightly steward (plane/pmo/steward.py).
# guide.refresh() and guide.act() fall back to these maps for any kind or action id they don't
# define themselves, so a steward pass can bring its own card without editing guide.py.
#
#   project_late   a finite project past its end date with work still open → its lead: pick a new end
#                  date (recorded as a retarget Decision, as the Portfolio Review would) or finish it
#   teams          the five core teams (audit §6.1) missing, or without a lead → the PMO admins, in
#                  one card: teams are how the rollup balances work, and only the PMO can set them up
#   paused_work    a paused or closed portfolio or program where owned, dated work is still under way →
#                  whoever decides there, once per pause: "Let them finish", or move it, or resume
#
# Each card settles itself the moment its gap is gone, wherever it was fixed.
import datetime
from types import SimpleNamespace

from django.conf import settings
from django.db.models import Count, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from plane.db.models import (
    Cycle,
    CycleIssue,
    Decision,
    DecisionKind,
    Issue,
    IssueActivity,
    Nudge,
    PortfolioKind,
    PortfolioProfile,
    PortfolioStatus,
    Program,
    ProgramProject,
    Project,
    ProjectKind,
    ProjectProfile,
    State,
    Team,
    Workspace,
)

from . import guide, hierarchy, routing, rules


# ---------------------------------------------------------------------------------------
# project_late: finite work that ran past its end date
# ---------------------------------------------------------------------------------------
def is_late(profile, today):
    """A finite project (audit §3: a clear done state) whose end date has passed."""
    return bool(profile and profile.kind == ProjectKind.PROJECT and profile.target_date and profile.target_date < today)


def end_date_choices(today):
    """A few honest new end dates: this Friday, two weeks on, four weeks on. Never one picked for
    anyone; the lead chooses, and any later date sent with the button is taken too."""
    friday = rules.next_friday(today)
    return [friday, friday + datetime.timedelta(days=14), friday + datetime.timedelta(days=28)]


def raise_project_late(project, user_id, today=None, open_count=None, respect_snooze=True):
    """Ask the lead of a finite project that ran past its end date to finish it or set a new end."""
    today = today or guide.today_for(project)
    profile = ProjectProfile.objects.filter(project=project).first()
    if not is_late(profile, today):
        return None
    open_count = guide.open_item_count(project.id) if open_count is None else open_count
    if not open_count:
        return None
    url = guide.project_url(project)
    actions = [
        {"id": "retarget_project", "label": f"New end: {day:%a %d %b}", "value": day.isoformat()}
        for day in end_date_choices(today)
        if not profile.start_date or day >= profile.start_date
    ]
    actions.append({"id": "open", "label": "Open", "url": url})
    items = f"{open_count} open item{'s' if open_count != 1 else ''}"
    return guide.raise_nudge(
        user_id,
        f"project_late:{project.id}",
        "project_late",
        f"{project.name} was due to end {profile.target_date:%a %d %b}"[:255],
        f"It still has {items}. If it's finished, close them; if not, pick an end date the team can "
        "really make, so the review sees the real plan.",
        actions,
        url=url,
        workspace_id=project.workspace_id,
        project_id=project.id,
        respect_snooze=respect_snooze,
    )


def _resolve_project_late(nudge):
    """Settled when the project is archived or gone, no longer a finite project, has an end date
    from today on, holds no open work, or sits where the steward is quiet."""
    project = Project.objects.filter(id=nudge.project_id, archived_at__isnull=True).select_related("workspace").first()
    if project is None or guide._steward_quiet(project.workspace_id):
        return True
    profile = ProjectProfile.objects.filter(project=project).first()
    open_count = guide.open_item_count(project.id)
    if not open_count or not is_late(profile, guide.today_for(project)):
        return True
    # still late: keep the dates offered and the count current
    raise_project_late(project, nudge.user_id, open_count=open_count, respect_snooze=False)
    return False


def _act_retarget_project(nudge, user, value):
    """The "New end" buttons: recorded as a retarget Decision with the same permissions and checks as
    the review endpoints (plane/pmo/decisions.py), so the next review sees who moved it and when."""
    from . import decisions

    project = Project.objects.filter(id=nudge.project_id).select_related("workspace").first()
    if project is None:
        raise guide.ActionError("That project no longer exists.", 404)
    day = guide._parse_date(value)
    if day < guide.today_for(project):
        raise guide.ActionError("Pick an end date from today on.")
    data = {
        "project": str(project.id),
        "kind": DecisionKind.RETARGET.value,
        "target_date": day.isoformat(),
        "note": "New end date, set from the PMO's card about the project running past its end.",
    }
    try:
        _, message = decisions.record(user, data, hierarchy.scope_for(user))
    except decisions.DecisionError as error:
        raise guide.ActionError(error.message, error.status)
    return message


# ---------------------------------------------------------------------------------------
# teams: the five core teams (audit §6.1)
# ---------------------------------------------------------------------------------------
def team_gaps():
    """What the PMO's teams still lack: {"slug", "workspace" (None when missing), "problems"}.

    The teams live in one workspace (settings.PMO_TEAMS_WORKSPACE), the same one the rollup and the
    audit read; a team counts as a core team by the first word of its name (hierarchy.core_team_key).
    """
    slug = getattr(settings, "PMO_TEAMS_WORKSPACE", "pmo")
    workspace = Workspace.objects.filter(slug=slug).first()
    if workspace is None:
        return {
            "slug": slug,
            "workspace": None,
            "problems": [
                f'The teams workspace "{slug}" doesn\'t exist yet. Create it in Plane (or set '
                "PMO_TEAMS_WORKSPACE), then add the five core teams: "
                f"{rules.join_words([label for _, label in hierarchy.CORE_TEAMS])}."
            ],
        }
    teams = list(Team.objects.filter(workspace=workspace).values("name", "lead_id").order_by("name"))
    have = {hierarchy.core_team_key(t["name"]) for t in teams}
    problems = []
    missing = [label for key, label in hierarchy.CORE_TEAMS if key not in have]
    if missing:
        problems.append(f"Core team{'s' if len(missing) != 1 else ''} still to create: {rules.join_words(missing)}.")
    leaderless = [t["name"] for t in teams if not t["lead_id"]]
    if leaderless:
        problems.append(f"No lead yet: {rules.join_words(leaderless)}.")
    return {"slug": slug, "workspace": workspace, "problems": problems}


def raise_teams(user_id, gaps=None, respect_snooze=True):
    """One card for a PMO admin about everything the teams still lack."""
    gaps = gaps if gaps is not None else team_gaps()
    if not gaps["problems"]:
        return None
    workspace = gaps["workspace"]
    url = guide.workspace_url(workspace) if workspace else ""
    actions = [{"id": "open", "label": "Open", "url": url}] if url else []
    count = len(gaps["problems"])
    return guide.raise_nudge(
        user_id,
        "teams",
        "teams",
        "Set up the PMO's teams" if workspace is None else f"The teams need {count} thing{'s' if count != 1 else ''}",
        " ".join(gaps["problems"])
        + " The rollup balances work by team, so anyone outside a team isn't counted there yet.",
        actions,
        url=url,
        workspace_id=workspace.id if workspace else None,
        respect_snooze=respect_snooze,
    )


def _resolve_teams(nudge):
    """Settled when the teams lack nothing, when the PMO guide is switched off, or when the person is
    no longer a PMO admin (only they can set the teams up)."""
    if not guide.guidance_enabled() or not guide.is_instance_admin(nudge.user_id):
        return True
    gaps = team_gaps()
    if not gaps["problems"]:
        return True
    raise_teams(nudge.user_id, gaps, respect_snooze=False)  # keep the list current
    return False


# ---------------------------------------------------------------------------------------
# paused_work: work already under way where a portfolio or program was paused or closed
# ---------------------------------------------------------------------------------------
# Fork addition: pausing stops NEW work, not what is already under way. The steward used to raise a
# card per item still in progress there, to the person who paused it, every night for as long as the
# pause lasted: a dozen cards for one decision they had already made. So work that is owned and dated
# (the pause is all that holds it back) is asked about once per pause, for the whole portfolio or
# program. Someone starting or planning work there after the pause is still asked about that item at
# that moment (guide.py): that is new work, and the decider should hear about it.
#
# A "scope" is the program when the item's program is paused or cancelled, else its portfolio
# workspace. A pause "episode" is the latest pause or kill Decision recorded for the scope (its status
# when none was recorded), so a new pause after a resume asks again, and one answer lasts the pause.
PAUSE_DECISIONS = (DecisionKind.PAUSE, DecisionKind.KILL)
STATUS_WORDS = {
    PortfolioStatus.PAUSED: "is paused",
    PortfolioStatus.KILLED: "is closed",
    PortfolioStatus.ARCHIVED: "is archived",
    "cancelled": "is cancelled",
}
WHAT_IT_STOPS = {
    PortfolioStatus.PAUSED: "Pausing it",
    PortfolioStatus.KILLED: "Closing it",
    PortfolioStatus.ARCHIVED: "Archiving it",
    "cancelled": "Cancelling it",
}


def paused_work_key(kind, scope_id, episode):
    return f"paused_work:{kind}:{scope_id}:{episode}"


def episodes(portfolio_ids=(), program_ids=()):
    """{(kind, scope id): (decision id, when it was recorded)} for the latest pause or kill Decision of
    each scope, in at most two queries. A portfolio's are the ones about the workspace itself (no
    program or project named); a program's name the program (decisions.py and plan.py record both so)."""
    out = {}
    rows = Decision.objects.filter(kind__in=PAUSE_DECISIONS).order_by("created_at")
    portfolio_ids, program_ids = list(portfolio_ids), list(program_ids)
    if portfolio_ids:
        for decision_id, scope_id, at in rows.filter(
            workspace_id__in=portfolio_ids, program__isnull=True, project__isnull=True
        ).values_list("id", "workspace_id", "created_at"):
            out[("portfolio", scope_id)] = (decision_id, at)  # oldest first, so the latest is kept
    if program_ids:
        for decision_id, scope_id, at in rows.filter(program_id__in=program_ids).values_list(
            "id", "program_id", "created_at"
        ):
            out[("program", scope_id)] = (decision_id, at)
    return out


def _scope(kind, scope_id, workspace_id, name, status, url, decided, program=None, profile=None):
    episode, since = (str(decided[0]), decided[1]) if decided else (str(status), None)
    return SimpleNamespace(
        kind=kind,
        id=scope_id,
        workspace_id=workspace_id,
        name=name,
        status=status,
        url=url,
        program=program,
        profile=profile,
        episode=episode,
        since=since,  # when this pause began; None when no decision recorded it
        key=paused_work_key(kind, scope_id, episode),
    )


def portfolio_scope(workspace, profile, decided=None):
    """workspace: anything with id, name and slug; profile: its PortfolioProfile."""
    return _scope(
        "portfolio",
        workspace.id,
        workspace.id,
        workspace.name,
        profile.status,
        guide.workspace_url(workspace),
        decided,
        profile=profile,
    )


def program_scope(program, profile=None, decided=None):
    """program: loaded with its workspace and lead project; profile: its workspace's PortfolioProfile."""
    lead = program.lead_project if program.lead_project_id else None
    url = guide.project_url(lead) if lead else guide.workspace_url(program.workspace)
    return _scope(
        "program",
        program.id,
        program.workspace_id,
        f"[{program.code}] {program.name}",
        program.status,
        url,
        decided,
        program=program,
        profile=profile,
    )


def load_scope(kind, scope_id):
    """The scope as it stands now, or None when it is gone or no longer holds new work back."""
    if kind == "program":
        program = (
            Program.objects.filter(id=scope_id)
            .select_related("workspace", "lead_project", "lead_project__workspace")
            .first()
        )
        if program is None or program.status not in rules.CLOSED_PROGRAM:
            return None
        profile = PortfolioProfile.objects.filter(workspace_id=program.workspace_id).first()
        return program_scope(program, profile, episodes(program_ids=[program.id]).get(("program", program.id)))
    if kind != "portfolio":
        return None
    profile = PortfolioProfile.objects.filter(workspace_id=scope_id).select_related("workspace").first()
    if profile is None or profile.kind != PortfolioKind.PORTFOLIO or profile.status == PortfolioStatus.ACTIVE:
        return None
    ws_id = profile.workspace_id
    return portfolio_scope(profile.workspace, profile, episodes(portfolio_ids=[ws_id]).get(("portfolio", ws_id)))


def decider(scope):
    """Who is asked about the scope's work under way (routing.not_active_decider): the Program Lead,
    else the Portfolio owner, else a workspace admin, as for every other card about a pause."""
    return routing.not_active_decider(scope.workspace_id, scope.program, scope.profile)


def _scope_projects(kind, scope_id):
    """The scope's live projects. A portfolio's leave out projects in a paused or cancelled program:
    those are the program's to decide (its own card)."""
    if kind == "program":
        return ProgramProject.objects.filter(
            program_id=scope_id, project__deleted_at__isnull=True, project__archived_at__isnull=True
        ).values("project_id")
    closed = ProgramProject.objects.filter(
        program__deleted_at__isnull=True, program__status__in=rules.CLOSED_PROGRAM
    ).values("project_id")
    return Project.objects.filter(workspace_id=scope_id, archived_at__isnull=True).exclude(id__in=closed).values("id")


def under_way(kind, scope_id, now=None, ready=False):
    """{"total", "started"}: the scope's open items that are in progress or in a running or upcoming
    cycle, and how many of them are in progress. One query. ready=True adds "ready": how many of them
    have exactly one owner and a due date, so the pause alone holds them back (routing.paused_only):
    the ones this scope's card is raised for."""
    now = now or timezone.now()
    projects = _scope_projects(kind, scope_id)
    live = CycleIssue.objects.filter(
        cycle__deleted_at__isnull=True,
        cycle__archived_at__isnull=True,
        cycle__end_date__gte=now,
        issue__project_id__in=projects,
    ).values("issue_id")
    started = Q(state__group=rules.STARTED)
    counts = {"total": Count("id"), "started": Count("id", filter=started)}
    items = Issue.issue_objects.filter(project_id__in=projects, state__group__in=rules.OPEN_GROUPS).filter(
        started | Q(id__in=live)
    )
    if ready:
        # Fork addition: the steward's own count of owners (hierarchy.live_owner_rows), so the pause
        # confirmation promises the scope card only for work the steward will raise it for
        owners = (
            hierarchy.live_owner_rows(Q(issue_id=OuterRef("id")))
            .order_by()
            .values("issue_id")
            .annotate(n=Count("assignee_id"))
            .values("n")
        )
        items = items.annotate(owners=Coalesce(Subquery(owners), 0))
        counts["ready"] = Count("id", filter=Q(owners=1, target_date__isnull=False))
    return items.aggregate(**counts)


def settled(user_id, key):
    """This person's card for this pause was already settled: "Let them finish", or settled before.
    One answer lasts the pause, so the steward doesn't raise it again."""
    return Nudge.objects.filter(user_id=user_id, key=key, resolved_at__isnull=False).exists()


def raise_paused_work(scope, user_id, counts=None, respect_snooze=True):
    """Ask whoever decides about a paused or closed scope, once, about the work still under way there."""
    counts = counts or under_way(scope.kind, scope.id)
    total = counts["total"]
    if not total or not user_id or settled(user_id, scope.key):
        return None
    one = total == 1
    items = f"{total} item{'' if one else 's'}"
    where = "in its projects" if scope.kind == "program" else "there"
    state = "in progress" if counts["started"] == total else "under way"
    them, their = ("it", "its") if one else ("them", "their")
    again = "resume" if scope.status == PortfolioStatus.PAUSED else "restart"
    title = f"{scope.name} {STATUS_WORDS.get(scope.status, 'is not active')}, but {items} {where} "
    title += f"{'is' if one else 'are'} still {state}"
    return guide.raise_nudge(
        user_id,
        scope.key,
        "paused_work",
        title,
        f"{WHAT_IT_STOPS.get(scope.status, 'Pausing it')} stops new work, not what's already under way. "
        f"Let {them} finish, move {them} out of progress (or out of {their} cycle), or {again} {scope.name}. "
        "The PMO asks about this once.",
        [
            {"id": "let_finish", "label": "Let it finish" if one else "Let them finish"},
            {"id": "open", "label": "Open", "url": scope.url},
        ],
        url=scope.url,
        workspace_id=scope.workspace_id,
        program_id=scope.program.id if scope.program is not None else None,
        respect_snooze=respect_snooze,
    )


def _resolve_paused_work(nudge):
    """Settled when "Let them finish" was pressed for this pause, when the portfolio or program is
    active again (or paused anew: that pause asks for itself), when nothing is under way there any
    more, when someone else now decides about it, or where the steward is quiet."""
    if settled(nudge.user_id, nudge.key):
        return True
    parts = nudge.key.split(":")
    if len(parts) != 4:
        return True
    _, kind, scope_id, episode = parts
    scope = load_scope(kind, scope_id)
    if scope is None or scope.episode != episode or guide._steward_quiet(scope.workspace_id):
        return True
    if str(nudge.user_id) != str(decider(scope)):
        return True
    counts = under_way(scope.kind, scope.id)
    if not counts["total"]:
        return True
    raise_paused_work(scope, nudge.user_id, counts, respect_snooze=False)  # keep the count current
    return False


def _act_let_finish(nudge, user, value):
    """The "Let them finish" button: what's already under way there may finish where it is. Nothing is
    recorded and no work is blocked or changed; the card is settled for this pause, so it isn't raised
    again until the next one. New work started there is still asked about as it starts."""
    guide._close(nudge)
    return "Okay: the work already under way there can finish, and the PMO won't ask about it again."


def entered_since(items, since):
    """Of `items` ([(item id, created_at)]), the ids that entered active work after `since`: created
    after it, moved into progress from outside it after it, or put in a running or upcoming cycle
    after it. Three queries at most. Fork addition: how the steward tells work that was already under
    way when a scope was paused (its scope card covers it) from work someone started or planned there
    since (its own card, raised at that moment, stays).

    Fork addition: both lookups read Plane's activity log, not the rows' own timestamps. Plane moves
    an item from one cycle to another (cycle add, "Transfer work items") by re-pointing its existing
    CycleIssue row, so that row keeps its old created_at; the activity log records the move as it
    happens. And a move between two started states ("In Progress" to "In Review") is logged too, but
    it isn't entering active work (rules.enters_active_work), so only a move from outside the
    started group counts."""
    items = list(items)
    new = {item_id for item_id, created_at in items if created_at and created_at > since}
    rest = [item_id for item_id, _ in items if item_id not in new]
    if not rest:
        return new
    started_states = State.objects.filter(group=rules.STARTED).values("id")
    new.update(
        IssueActivity.objects.filter(
            issue_id__in=rest, field="state", created_at__gt=since, new_identifier__in=started_states
        )
        .filter(Q(old_identifier__isnull=True) | ~Q(old_identifier__in=started_states))
        .values_list("issue_id", flat=True)
    )
    rest = [item_id for item_id in rest if item_id not in new]
    if not rest:
        return new
    live = Cycle.objects.filter(deleted_at__isnull=True, archived_at__isnull=True, end_date__gte=timezone.now()).values(
        "id"
    )
    new.update(
        IssueActivity.objects.filter(
            issue_id__in=rest, field="cycles", created_at__gt=since, new_identifier__in=live
        ).values_list("issue_id", flat=True)
    )
    # a row created since: the same move seen from the cycle's side, which counts even in the moment
    # before Plane's activity task (it runs just after the write) has logged it
    new.update(
        CycleIssue.objects.filter(
            issue_id__in=rest,
            created_at__gt=since,
            cycle__deleted_at__isnull=True,
            cycle__archived_at__isnull=True,
            cycle__end_date__gte=timezone.now(),
        ).values_list("issue_id", flat=True)
    )
    return new


# kind -> resolver(nudge) -> True when the gap is gone (the card then leaves everyone's list)
RESOLVERS = {
    "project_late": _resolve_project_late,
    "teams": _resolve_teams,
    "paused_work": _resolve_paused_work,
}

# action id -> handler(nudge, user, value) -> short confirmation; raise guide.ActionError to refuse
ACTIONS = {
    "retarget_project": _act_retarget_project,
    "let_finish": _act_let_finish,
}
