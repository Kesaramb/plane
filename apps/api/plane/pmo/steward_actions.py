# Fork addition: card kinds and buttons that belong to the nightly steward (plane/pmo/steward.py).
# guide.refresh() and guide.act() fall back to these maps for any kind or action id they don't
# define themselves, so a steward pass can bring its own card without editing guide.py.
#
#   project_late   a finite project past its end date with work still open → its lead: pick a new end
#                  date (recorded as a retarget Decision, as the Portfolio Review would) or finish it
#   teams          the five core teams (audit §6.1) missing, or without a lead → the PMO admins, in
#                  one card: teams are how the rollup balances work, and only the PMO can set them up
#
# Each card settles itself the moment its gap is gone, wherever it was fixed.
import datetime

from django.conf import settings

from plane.db.models import DecisionKind, Project, ProjectKind, ProjectProfile, Team, Workspace

from . import guide, hierarchy, rules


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


# kind -> resolver(nudge) -> True when the gap is gone (the card then leaves everyone's list)
RESOLVERS = {
    "project_late": _resolve_project_late,
    "teams": _resolve_teams,
}

# action id -> handler(nudge, user, value) -> short confirmation; raise guide.ActionError to refuse
ACTIONS = {
    "retarget_project": _act_retarget_project,
}
