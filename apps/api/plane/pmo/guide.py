# Fork addition: the guide — so the first principles hold without anyone keeping them in mind.
#
# A rule people have to remember is a rule that holds on good days. The audit's own numbers
# show what that looks like after a year: 70% of open work with no owner, 0 teams, programs
# that exist only in people's heads. So the PMO does the remembering:
#
#   at the moment someone acts      it fills the gaps it safely can, and asks for the rest
#                                   in a nudge on the page they are already on
#   when nobody acted               the daily steward (steward.py) asks the gap's owner, and
#                                   escalates to their Plane inbox if the nudge sat for a day
#   when the gap is fixed anywhere  the nudge resolves itself — no one has to close it
#
# A nudge carries its own fixes as buttons ("Assign to me", "Due Friday", "Finite project"),
# so following the rule is one click from wherever the person is. Every change a button or
# an auto-fix makes goes through Plane's activity pipeline, so the item's history says who
# did what, the same as any other edit.
#
# Everything here runs after the user's own change has committed (signals.py uses
# transaction.on_commit) and is wrapped so that a failure in the guide can never turn a saved
# edit into an error page. Guidance is help; it must not be a new way for work to fail.
import contextvars
import datetime
import json
import logging
from contextlib import contextmanager
from zoneinfo import ZoneInfo

from crum import get_current_request, get_current_user
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone

from plane.db.models import (
    Cycle,
    Decision,
    DecisionKind,
    Issue,
    IssueAssignee,
    Notification,
    Nudge,
    NudgeLevel,
    PortfolioKind,
    PortfolioProfile,
    PortfolioStatus,
    Program,
    ProgramStatus,
    Project,
    ProjectKind,
    ProjectMember,
    ProjectProfile,
    State,
    User,
    Workspace,
    WorkspaceMember,
)
from plane.license.models import InstanceAdmin

from . import gate, rules

log = logging.getLogger("plane.api")

# A dismissed nudge stays quiet this long before the steward may ask again.
SNOOZE = datetime.timedelta(days=3)
# Notices ("this is yours now") fade on their own; nothing is left to decide.
INFO_TTL = datetime.timedelta(hours=48)
# A refusal only needs to outlive the toast it explains.
REFUSAL_TTL = datetime.timedelta(minutes=30)
# Most open nudges returned to the banner at once (the count of the rest is returned too).
LIST_LIMIT = 20
# Up to this many items entering a cycle at once each get their own nudge; more get a summary.
BATCH_DETAIL = 3

_acting = contextvars.ContextVar("pmo_acting", default=None)


class ActionError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


# ---------------------------------------------------------------------------------------
# who is acting
# ---------------------------------------------------------------------------------------
@contextmanager
def acting_as(user_id, via_api=True):
    """Name who is acting where there is no request: the PMO's own management commands, run by
    the dashboard and the admin connector for a manager. via_api, because a manager planning
    through a connector is not the person doing the work."""
    token = _acting.set((user_id, via_api))
    try:
        yield
    finally:
        _acting.reset(token)


def current_actor():
    """(user id or None, whether the change came through an API key or a command).

    Background tasks have no user. API-key callers are told apart because an integration acting
    for someone is not that someone doing the work: the PMO does not make it the owner of what
    it starts.
    """
    override = _acting.get()
    if override is not None:
        return override
    user = get_current_user()
    request = get_current_request()
    actor_id = user.id if user is not None and getattr(user, "is_authenticated", False) else None
    via_api = bool(
        request is not None
        and (request.headers.get("X-Api-Key") or (getattr(request, "path", "") or "").startswith("/api/v1/"))
    )
    return actor_id, via_api


def is_instance_admin(user_id):
    return bool(user_id) and InstanceAdmin.objects.filter(user_id=user_id).exists()


def can_manage_project(user_id, project):
    if not user_id:
        return False
    return (
        project.project_lead_id == user_id
        or is_instance_admin(user_id)
        or ProjectMember.objects.filter(project=project, member_id=user_id, is_active=True, role=20).exists()
        or WorkspaceMember.objects.filter(
            workspace_id=project.workspace_id, member_id=user_id, is_active=True, role=20
        ).exists()
    )


def can_manage_workspace(user_id, workspace_id):
    if not user_id:
        return False
    return is_instance_admin(user_id) or WorkspaceMember.objects.filter(
        workspace_id=workspace_id, member_id=user_id, is_active=True, role=20
    ).exists()


# ---------------------------------------------------------------------------------------
# links and small helpers
# ---------------------------------------------------------------------------------------
def issue_url(issue):
    return f"/{issue.workspace.slug}/projects/{issue.project_id}/issues/{issue.id}"


def cycle_url(cycle):
    return f"/{cycle.workspace.slug}/projects/{cycle.project_id}/cycles/{cycle.id}"


def project_url(project):
    return f"/{project.workspace.slug}/projects/{project.id}/issues"


def workspace_url(workspace):
    return f"/{workspace.slug}/"


def display(user_id):
    user = User.objects.filter(id=user_id).only("display_name", "first_name", "email").first()
    if not user:
        return "someone"
    return user.display_name or user.first_name or user.email


def cycle_last_day(cycle):
    """The cycle's end as a calendar date where the project keeps time."""
    if not cycle or not cycle.end_date:
        return None
    zone = getattr(cycle, "timezone", None) or getattr(cycle.project, "timezone", None) or "UTC"
    try:
        tz = ZoneInfo(zone)
    except Exception:  # an unknown zone name must not cost the nudge
        tz = ZoneInfo("UTC")
    end = cycle.end_date
    if timezone.is_naive(end):
        end = timezone.make_aware(end, datetime.timezone.utc)
    return end.astimezone(tz).date()


def committed_cycle(issue):
    """The running or upcoming cycle the item is committed to, or None."""
    return gate.live_cycle(issue.id)


def is_committed(issue):
    """Active work, in the audit's sense: in progress, or in a running or upcoming cycle."""
    group = issue.state.group if issue.state_id and issue.state else None
    if group not in rules.OPEN_GROUPS:
        return False
    return group == rules.STARTED or committed_cycle(issue) is not None


def _today():
    return timezone.localdate()


def _activity(issue, actor_id, requested, current):
    """Record a change in the item's history through Plane's own pipeline."""
    from plane.bgtasks.issue_activities_task import issue_activity

    try:
        issue_activity.delay(
            type="issue.activity.updated",
            requested_data=json.dumps(requested),
            actor_id=str(actor_id) if actor_id else None,
            issue_id=str(issue.id),
            project_id=str(issue.project_id),
            current_instance=json.dumps(current),
            epoch=int(timezone.now().timestamp()),
            notification=False,
        )
    except Exception:  # history is worth having, not worth failing the change for
        log.exception("pmo guide: could not record activity for %s", issue.id)


def _assign(issue, user_id, actor_id):
    before = [str(a) for a in gate.live_assignee_ids(issue.id, issue.project_id)]
    IssueAssignee.objects.create(
        issue=issue, assignee_id=user_id, project_id=issue.project_id, workspace_id=issue.workspace_id
    )
    _activity(issue, actor_id, {"assignee_ids": before + [str(user_id)]}, {"assignee_ids": before})


def _set_due(issue, day, actor_id):
    before = issue.target_date.isoformat() if issue.target_date else None
    issue.target_date = day
    issue.save(update_fields=["target_date", "updated_at"])
    _activity(issue, actor_id, {"target_date": day.isoformat()}, {"target_date": before})


def safely(fn, *args, **kwargs):
    """Run guidance; log and swallow anything it raises (see the note at the top)."""
    try:
        return fn(*args, **kwargs)
    except Exception:
        log.exception("pmo guide: %s failed", getattr(fn, "__name__", fn))
        return None


# ---------------------------------------------------------------------------------------
# raising nudges
# ---------------------------------------------------------------------------------------
def raise_nudge(
    user_id,
    key,
    kind,
    title,
    message="",
    actions=(),
    level=NudgeLevel.ACTION,
    url="",
    workspace_id=None,
    project_id=None,
    issue_id=None,
    program_id=None,
    respect_snooze=True,
):
    """Create the open nudge for (user, key), or refresh the one already there.

    A nudge dismissed within SNOOZE is left alone: the person said "not now", and asking again
    the same hour would teach them to ignore the PMO. The steward asks again once it lapses.
    """
    if not user_id:
        return None
    now = timezone.now()
    if respect_snooze and Nudge.objects.filter(user_id=user_id, key=key, dismissed_at__gte=now - SNOOZE).exists():
        return None
    fields = {
        "kind": kind,
        "level": level,
        "title": title[:255],
        "message": message,
        "actions": list(actions),
        "url": url[:1024],
        "workspace_id": workspace_id,
        "project_id": project_id,
        "issue_id": issue_id,
        "program_id": program_id,
    }
    existing = Nudge.objects.filter(user_id=user_id, key=key, resolved_at__isnull=True, dismissed_at__isnull=True).first()
    if existing:
        for name, value in fields.items():
            setattr(existing, name, value)
        existing.save(update_fields=[*fields.keys(), "updated_at"])
        return existing
    try:
        with transaction.atomic():
            return Nudge.objects.create(user_id=user_id, key=key, **fields)
    except IntegrityError:  # raised twice at once: the other one won, which is the same nudge
        return Nudge.objects.filter(user_id=user_id, key=key, resolved_at__isnull=True, dismissed_at__isnull=True).first()


def _gate_actions(issue, verdict, receiver_id, cycle=None):
    actions = []
    violations = verdict["violations"]
    if rules.NO_ASSIGNEE in violations and gate.is_member(receiver_id, issue.project_id):
        actions.append({"id": "assign_me", "label": "Assign to me"})
    if rules.MANY_ASSIGNEES in violations:
        for uid in verdict["assignee_ids"][:4]:
            actions.append({"id": "keep_only", "label": f"Only {display(uid)}", "value": str(uid)})
    if rules.NO_DUE_DATE in violations:
        cycle = cycle or committed_cycle(issue)
        for label, day in rules.due_choices(_today(), cycle_last_day(cycle)):
            actions.append({"id": "set_due", "label": label, "value": day.isoformat()})
    actions.append({"id": "open", "label": "Open", "url": issue_url(issue)})
    return actions


def raise_gate_nudge(issue, ctx=None, receiver_id=None, cycle=None, respect_snooze=True):
    """Ask for whatever the item still lacks to count as active work. Returns the nudge or None.

    It goes to the person acting when there is one (they are looking at the item right now),
    else to its one owner, else to the project lead: whoever is best placed to settle it.
    """
    ctx = ctx or gate.item_context(issue)
    if ctx["mode"] == "off":
        return None
    verdict = gate.evaluate(issue, ctx)
    if not verdict["violations"]:
        return None
    if receiver_id is None:
        if len(verdict["assignee_ids"]) == 1:
            receiver_id = verdict["assignee_ids"][0]
        else:
            receiver_id = issue.project.project_lead_id
    cycle = cycle or committed_cycle(issue)
    if issue.state and issue.state.group == rules.STARTED:
        where = "It's in progress"
    elif cycle:
        where = f"It's in {cycle.name}"
    else:
        where = "It's active work"
    reasons = rules.join_words(
        [rules.describe(v, len(verdict["assignee_ids"]), ctx) for v in verdict["violations"]]
    )
    message = f"{where}, but it can't count yet: {reasons}."
    if rules.NOT_IN_PORTFOLIO in verdict["violations"]:
        message += " Shared work belongs in its client's Portfolio workspace."
    if rules.NOT_ACTIVE in verdict["violations"]:
        message += " A paused or closed portfolio or program takes no new active work until it's resumed."
    return raise_nudge(
        receiver_id,
        f"gate:{issue.id}",
        "gate",
        f"{gate.ref(issue)} · {issue.name}",
        message,
        _gate_actions(issue, verdict, receiver_id, cycle),
        url=issue_url(issue),
        workspace_id=issue.workspace_id,
        project_id=issue.project_id,
        issue_id=issue.id,
        respect_snooze=respect_snooze,
    )


def raise_refusal(actor_id, project, issue, message):
    """Explain an enforced refusal, because Plane's UI will only say "failed"."""
    if not actor_id:
        return None
    return safely(
        raise_nudge,
        actor_id,
        f"refused:{issue.id if issue else project.id}",
        "refused",
        "The PMO stopped that change",
        message,
        [{"id": "open", "label": "Open", "url": issue_url(issue)}] if issue else [],
        url=issue_url(issue) if issue else project_url(project),
        workspace_id=project.workspace_id,
        project_id=project.id,
        issue_id=issue.id if issue else None,
        respect_snooze=False,
    )


# ---------------------------------------------------------------------------------------
# the moments people act (called from signals.py after commit, and from cycle views)
# ---------------------------------------------------------------------------------------
def route_classification(project, actor_id):
    """Work is moving in a project or workspace nobody has placed in the hierarchy yet. The
    person moving it often can't place it, so ask whoever can: the actor if they may, else the
    project lead or the workspace owner. Snoozes are respected — this fires on every start."""
    if not ProjectProfile.objects.filter(project=project).exists():
        receiver = actor_id if can_manage_project(actor_id, project) else project.project_lead_id
        if receiver:
            raise_classify_project(project, receiver)
    workspace = project.workspace
    if not PortfolioProfile.objects.filter(workspace=workspace).exists():
        receiver = actor_id if can_manage_workspace(actor_id, workspace.id) else workspace.owner_id
        if receiver:
            raise_classify_workspace(workspace, receiver)


def on_item_started(issue_id, actor_id, via_api):
    issue = Issue.issue_objects.filter(id=issue_id).select_related("project", "workspace", "state").first()
    if not issue or not issue.state or issue.state.group != rules.STARTED:
        return
    ctx = gate.item_context(issue)
    if ctx["mode"] == "off":
        return
    route_classification(issue.project, actor_id)
    if not gate.live_assignee_ids(issue.id, issue.project_id) and gate.can_autoassign(
        actor_id, via_api, issue.project_id
    ):
        _assign(issue, actor_id, actor_id)
        raise_nudge(
            actor_id,
            f"autofix_owner:{issue.id}",
            "autofix",
            f"{gate.ref(issue)} is yours now",
            "You started it and nobody owned it, so you do — whoever starts the work owns it. "
            "If someone else is doing it, reassign it to them.",
            [{"id": "open", "label": "Open", "url": issue_url(issue)}],
            level=NudgeLevel.INFO,
            url=issue_url(issue),
            workspace_id=issue.workspace_id,
            project_id=issue.project_id,
            issue_id=issue.id,
            respect_snooze=False,
        )
    raise_gate_nudge(issue, ctx, receiver_id=actor_id)


def on_item_edited(issue_id, actor_id, before):
    """An edit to an item that is already active work. If it opened an ownership gap the item
    didn't have — took away its only owner, added a second, cleared its due date — say so now,
    to the person who made the edit. Old gaps are the steward's business, not this edit's."""
    issue = Issue.issue_objects.filter(id=issue_id).select_related("project", "workspace", "state").first()
    if not issue or not is_committed(issue):
        return
    ctx = gate.item_context(issue)
    if ctx["mode"] == "off":
        return
    now_count = len(gate.live_assignee_ids(issue.id, issue.project_id))
    before = before or {}
    count_before = before.get("assignee_count", now_count)
    due_before = before.get("target_date", issue.target_date.isoformat() if issue.target_date else None)
    broken = rules.newly_broken(
        rules.ownership_violations(count_before, bool(due_before)),
        rules.ownership_violations(now_count, bool(issue.target_date)),
    )
    if broken:
        raise_gate_nudge(issue, ctx, receiver_id=actor_id or None, respect_snooze=False)


def on_items_entered_cycle(issue_ids, cycle_id, actor_id, via_api):
    cycle = Cycle.objects.filter(id=cycle_id).select_related("project", "workspace").first()
    if not cycle or not gate.is_live_cycle(cycle):
        return
    ctx = gate.place_context(cycle.workspace_id, cycle.project_id)
    if ctx["mode"] == "off":
        return
    route_classification(cycle.project, actor_id)
    last_day = cycle_last_day(cycle)
    dated = []
    items = Issue.issue_objects.filter(id__in=issue_ids, state__group__in=rules.OPEN_GROUPS).select_related(
        "project", "workspace", "state"
    )
    failing = []
    for issue in items:
        if (
            not issue.target_date
            and last_day
            and gate.autofix_enabled()
            and (not issue.start_date or issue.start_date <= last_day)
        ):
            _set_due(issue, last_day, actor_id)
            dated.append(gate.ref(issue))
        verdict = gate.evaluate(issue, ctx, action=rules.CYCLE)
        if verdict["violations"]:
            failing.append((issue, verdict))
    if len(failing) <= BATCH_DETAIL:
        for issue, _ in failing:
            raise_gate_nudge(issue, ctx, receiver_id=actor_id, cycle=cycle)
    else:
        # A whole batch (planning a sprint, rolling one over): one summary, not a wall of cards.
        # Each item's own owner still hears from the steward if it stays unsettled.
        raise_cycle_gaps(cycle, ctx, failing, actor_id or cycle.owned_by_id)
    if dated and actor_id:
        shown = ", ".join(dated[:6]) + (" …" if len(dated) > 6 else "")
        raise_nudge(
            actor_id,
            f"autofix_due:{cycle.id}",
            "autofix",
            f"Due {last_day:%a %d %b}: the end of {cycle.name}",
            f"{len(dated)} item{'s' if len(dated) != 1 else ''} had no due date, so each is now due when the "
            f"cycle ends ({shown}). Bring any forward that should land sooner.",
            [],
            level=NudgeLevel.INFO,
            workspace_id=cycle.workspace_id,
            project_id=cycle.project_id,
            respect_snooze=False,
        )


def raise_cycle_gaps(cycle, ctx, failing, receiver_id):
    if not receiver_id:
        return None
    parts = []
    for issue, verdict in failing[:8]:
        reasons = rules.join_words(
            [rules.describe(v, len(verdict["assignee_ids"]), ctx) for v in verdict["violations"]]
        )
        parts.append(f"{gate.ref(issue)}: {reasons}")
    more = f" …and {len(failing) - 8} more." if len(failing) > 8 else ""
    return raise_nudge(
        receiver_id,
        f"cycle_gaps:{cycle.id}",
        "cycle_gaps",
        f"{len(failing)} items in {cycle.name} can't count yet",
        "Each needs exactly one owner and a due date. " + "; ".join(parts) + "." + more,
        [{"id": "open", "label": "Open the cycle", "url": cycle_url(cycle)}],
        url=cycle_url(cycle),
        workspace_id=cycle.workspace_id,
        project_id=cycle.project_id,
    )


def cycle_gap_count(cycle):
    """Open items in the cycle that lack one owner or a due date: one aggregate query, cheap
    enough to re-check on every banner poll."""
    items = Issue.issue_objects.filter(
        issue_cycle__cycle_id=cycle.id,
        issue_cycle__deleted_at__isnull=True,
        state__group__in=rules.OPEN_GROUPS,
    ).annotate(
        owners=Count(
            "issue_assignee",
            filter=Q(
                issue_assignee__deleted_at__isnull=True,
                issue_assignee__assignee_id__in=gate.active_member_ids(cycle.project_id),
            ),
            distinct=True,
        )
    )
    return items.filter(Q(target_date__isnull=True) | ~Q(owners=1)).count()


KIND_ACTIONS = [
    {"id": "set_project_kind", "label": "Finite project", "value": ProjectKind.PROJECT},
    {"id": "set_project_kind", "label": "Ops Desk (recurring)", "value": ProjectKind.OPS},
]


def raise_classify_project(project, user_id, respect_snooze=True):
    ctx = gate.place_context(project.workspace_id)
    if ctx["mode"] == "off" or ProjectProfile.objects.filter(project=project).exists():
        return None
    message = (
        "A finite Project has an end date and a deliverable that says when it's done. An Ops Desk is "
        "recurring work that is never done, so it stays out of completion %."
    )
    if not ctx["in_portfolio"]:
        message += f" Note: it's in {rules.WHERE.get(ctx['kind'], rules.WHERE[None])} — shared client work belongs in its Portfolio."
    return raise_nudge(
        user_id,
        f"classify_project:{project.id}",
        "classify_project",
        f"What kind of work is {project.name}?",
        message,
        KIND_ACTIONS,
        url=project_url(project),
        workspace_id=project.workspace_id,
        project_id=project.id,
        respect_snooze=respect_snooze,
    )


def setup_gaps(project, profile):
    """What a classified project still needs (audit §3): owner; and for a finite project, dates
    and a deliverable."""
    gaps = []
    if not project.project_lead_id:
        gaps.append("an owner")
    if profile and profile.kind == ProjectKind.PROJECT:
        if not profile.start_date:
            gaps.append("a start date")
        if not profile.target_date:
            gaps.append("an end date")
        if not (profile.deliverable or "").strip():
            gaps.append("a deliverable")
    return gaps


def raise_project_setup(project, user_id, respect_snooze=True):
    profile = ProjectProfile.objects.filter(project=project).first()
    if not profile:
        return None
    gaps = setup_gaps(project, profile)
    if not gaps:
        return None
    actions = []
    if not project.project_lead_id and gate.is_member(user_id, project.id):
        actions.append({"id": "claim_project", "label": "I own it"})
    if profile.kind == ProjectKind.PROJECT and len(gaps) > (0 if project.project_lead_id else 1):
        # the banner renders this one as a small form: start, end, deliverable
        actions.append(
            {
                "id": "set_project_setup",
                "label": "Save",
                "form": {
                    "start_date": profile.start_date.isoformat() if profile.start_date else "",
                    "target_date": profile.target_date.isoformat() if profile.target_date else "",
                    "deliverable": profile.deliverable or "",
                },
            }
        )
    noun = "project" if profile.kind == ProjectKind.PROJECT else "desk"
    return raise_nudge(
        user_id,
        f"project_setup:{project.id}",
        "project_setup",
        f"{project.name} needs {rules.join_words(gaps)}",
        f"Every {noun} has a single owner"
        + (", a start and end date, and a concrete deliverable that says when it's done." if noun == "project" else "."),
        actions,
        url=project_url(project),
        workspace_id=project.workspace_id,
        project_id=project.id,
        respect_snooze=respect_snooze,
    )


def on_project_created(project_id, actor_id):
    if not actor_id:
        return  # seeded by a background task (Plane's starter project): nothing to ask anyone
    project = Project.objects.filter(id=project_id).select_related("workspace").first()
    if project:
        raise_classify_project(project, actor_id)
        if not PortfolioProfile.objects.filter(workspace_id=project.workspace_id).exists():
            if can_manage_workspace(actor_id, project.workspace_id):
                raise_classify_workspace(project.workspace, actor_id)


WORKSPACE_KIND_ACTIONS = [
    {"id": "set_workspace_kind", "label": "Portfolio (client, venture or function)", "value": PortfolioKind.PORTFOLIO},
    {"id": "set_workspace_kind", "label": "Just my scratchpad", "value": PortfolioKind.PERSONAL},
]


def similar_portfolios(workspace):
    """Existing portfolios this workspace's name clusters with (audit §2: duplicate portfolios)."""
    portfolio_ids = list(
        PortfolioProfile.objects.filter(kind=PortfolioKind.PORTFOLIO, merged_into__isnull=True)
        .exclude(workspace_id=workspace.id)
        .values_list("workspace_id", flat=True)
    )
    others = list(Workspace.objects.filter(id__in=portfolio_ids).values_list("id", "name"))
    clusters = rules.duplicate_clusters([(workspace.id, workspace.name), *others])
    for cluster in clusters:
        if workspace.id in cluster["ids"]:
            return [(wid, name) for wid, name in zip(cluster["ids"], cluster["names"]) if wid != workspace.id]
    return []


def raise_classify_workspace(workspace, user_id, respect_snooze=True):
    if PortfolioProfile.objects.filter(workspace=workspace).exists():
        return None
    message = (
        "One Portfolio per client, venture or core function — never one per person or per spelling. "
        "A personal workspace is for private drafts only, never shared deliverables."
    )
    similar = similar_portfolios(workspace)
    if similar:
        message += (
            f" It looks like {rules.join_words([n for _, n in similar])} — if it's the same client, "
            "keep the work there; an admin can fold this one into it."
        )
    return raise_nudge(
        user_id,
        f"classify_workspace:{workspace.id}",
        "classify_workspace",
        f"What is {workspace.name}?",
        message,
        WORKSPACE_KIND_ACTIONS,
        url=workspace_url(workspace),
        workspace_id=workspace.id,
        respect_snooze=respect_snooze,
    )


def on_workspace_created(workspace_id, actor_id):
    if not actor_id:
        return
    workspace = Workspace.objects.filter(id=workspace_id).first()
    if workspace:
        raise_classify_workspace(workspace, actor_id)


# ---------------------------------------------------------------------------------------
# resolving: is the gap behind each nudge still there?
# ---------------------------------------------------------------------------------------
def _resolve_gate(nudge):
    issue = Issue.issue_objects.filter(id=nudge.issue_id).select_related("project", "workspace", "state").first()
    if not issue or not is_committed(issue):
        return True
    ctx = gate.item_context(issue)
    if ctx["mode"] == "off" or not gate.evaluate(issue, ctx)["violations"]:
        return True
    # still a gap: refresh the wording and buttons, which may have changed since it was raised
    raise_gate_nudge(issue, ctx, receiver_id=nudge.user_id, respect_snooze=False)
    return False


def _resolve_project_classified(nudge):
    project = Project.objects.filter(id=nudge.project_id, archived_at__isnull=True).first()
    return project is None or ProjectProfile.objects.filter(project=project).exists()


def _resolve_project_setup(nudge):
    project = Project.objects.filter(id=nudge.project_id, archived_at__isnull=True).first()
    if project is None:
        return True
    profile = ProjectProfile.objects.filter(project=project).first()
    return profile is None or not setup_gaps(project, profile)


def _resolve_workspace_classified(nudge):
    return nudge.workspace_id is None or PortfolioProfile.objects.filter(workspace_id=nudge.workspace_id).exists()


def _steward_quiet(workspace_id):
    """Where the daily steward says nothing (steward.Steward.excluded): the workspace's gate is off,
    or it is a template, or a killed or archived portfolio. What the steward asked there earlier
    settles too, so no card outlives the PMO going quiet."""
    profile = PortfolioProfile.objects.filter(workspace_id=workspace_id).values("work_gate", "kind", "status").first()
    if rules.resolve_mode(profile["work_gate"] if profile else None, gate.default_mode()) == "off":
        return True
    return bool(
        profile
        and (
            profile["kind"] == PortfolioKind.TEMPLATE
            or profile["status"] in (PortfolioStatus.KILLED, PortfolioStatus.ARCHIVED)
        )
    )


def _resolve_silent(nudge):
    issue = Issue.issue_objects.filter(id=nudge.issue_id).select_related("state").first()
    return (
        issue is None
        or not issue.state
        or issue.state.group != rules.STARTED
        or issue.updated_at > nudge.created_at
        or _steward_quiet(issue.workspace_id)
    )


def _resolve_overdue(nudge):
    issue = Issue.issue_objects.filter(id=nudge.issue_id).select_related("project", "workspace", "state").first()
    if (
        issue is None
        or not issue.state
        or issue.state.group not in rules.OPEN_GROUPS
        or not issue.target_date
        or issue.target_date >= _today()
        or _steward_quiet(issue.workspace_id)
    ):
        return True
    from . import steward

    # still overdue: yesterday's "Today" button is today's overdue date, so keep the choices current
    steward.refresh_overdue(nudge, issue)
    return False


def _resolve_program(nudge):
    """An active program still has something for the Program Sync to settle (steward.program_gaps:
    its structure, its anchor, and whether its projects share one cycle)."""
    from . import steward

    program = (
        Program.objects.filter(id=nudge.program_id, status=ProgramStatus.ACTIVE)
        .select_related("workspace", "lead_project", "lead_project__workspace")
        .first()
    )
    if program is None or _steward_quiet(program.workspace_id):
        return True
    problems, plan = steward.program_gaps(program)
    if not problems:
        return True
    # still open: keep the wording and the sync button in step with what is left
    steward.raise_program(program, nudge.user_id, problems, plan, respect_snooze=False)
    return False


def _resolve_portfolio(nudge):
    profile = PortfolioProfile.objects.filter(workspace_id=nudge.workspace_id).first()
    return bool(
        profile is None
        or profile.kind != PortfolioKind.PORTFOLIO
        or profile.merged_into_id
        or profile.owner_id
        or profile.status in (PortfolioStatus.KILLED, PortfolioStatus.ARCHIVED)
        or _steward_quiet(nudge.workspace_id)
    )


def _resolve_duplicates(nudge):
    """A duplicates nudge asks whether to fold nudge.workspace into one of the Portfolios in its
    merge_into buttons (steward.raise_duplicates). Settled when that workspace was folded, closed
    or set aside as a template; when an admin said it is a different client from every one of
    them; or when everyone involved is classified and at most one standing Portfolio is left."""
    targets = [
        str(a.get("value"))
        for a in nudge.actions
        if isinstance(a, dict) and a.get("id") == "merge_into" and a.get("value")
    ]
    if nudge.workspace_id:
        if not Workspace.objects.filter(id=nudge.workspace_id).exists():
            return True
        fold = PortfolioProfile.objects.filter(workspace_id=nudge.workspace_id).first()
        if fold and (
            (fold.merged_into_id and fold.merged_into_id != fold.workspace_id)
            or fold.status in (PortfolioStatus.KILLED, PortfolioStatus.ARCHIVED)
            or fold.kind == PortfolioKind.TEMPLATE
        ):
            return True
        if targets:
            from .steward import distinct_pairs

            pairs = distinct_pairs([nudge.workspace_id])
            if all(frozenset((str(nudge.workspace_id), t)) in pairs for t in targets):
                return True
    ids = targets + ([str(nudge.workspace_id)] if nudge.workspace_id else [])
    profiles = list(PortfolioProfile.objects.filter(workspace_id__in=ids))
    if len(profiles) < len(set(ids)):
        return False
    standing = [
        p
        for p in profiles
        if p.kind == PortfolioKind.PORTFOLIO
        and not p.merged_into_id
        and p.status not in (PortfolioStatus.KILLED, PortfolioStatus.ARCHIVED)
    ]
    return len(standing) <= 1


def _resolve_review(nudge):
    """The weekly review the nudge asked for has happened (any Decision counts as a review), or
    there is nothing left to review: the program isn't active, or the workspace isn't a standing
    Portfolio any more."""
    from .steward import review_due

    if nudge.program_id:
        program = Program.objects.filter(id=nudge.program_id, status=ProgramStatus.ACTIVE).first()
        return program is None or not review_due(program.last_reviewed_at) or _steward_quiet(program.workspace_id)
    profile = PortfolioProfile.objects.filter(workspace_id=nudge.workspace_id).first()
    return bool(
        profile is None
        or profile.kind != PortfolioKind.PORTFOLIO
        or (profile.merged_into_id and profile.merged_into_id != profile.workspace_id)
        or profile.status in (PortfolioStatus.KILLED, PortfolioStatus.ARCHIVED)
        or not review_due(profile.last_reviewed_at)
        or _steward_quiet(nudge.workspace_id)
    )


def _resolve_after(ttl):
    return lambda nudge: nudge.created_at < timezone.now() - ttl


def _resolve_cycle_gaps(nudge):
    cycle_id = nudge.key.split(":", 1)[1]
    cycle = Cycle.objects.filter(id=cycle_id).first()
    return cycle is None or not gate.is_live_cycle(cycle) or cycle_gap_count(cycle) == 0


RESOLVERS = {
    "cycle_gaps": _resolve_cycle_gaps,
    "gate": _resolve_gate,
    "autofix": _resolve_after(INFO_TTL),
    "refused": _resolve_after(REFUSAL_TTL),
    "classify_project": _resolve_project_classified,
    "project_setup": _resolve_project_setup,
    "classify_workspace": _resolve_workspace_classified,
    "silent": _resolve_silent,
    "overdue": _resolve_overdue,
    "program": _resolve_program,
    "portfolio": _resolve_portfolio,
    "duplicates": _resolve_duplicates,
    "review": _resolve_review,
}


def refresh(nudge):
    """Resolve the nudge if its gap is gone. Returns True when it is resolved."""
    resolver = RESOLVERS.get(nudge.kind, _resolve_after(INFO_TTL))
    if safely(resolver, nudge):
        Nudge.objects.filter(pk=nudge.pk).update(resolved_at=timezone.now())
        nudge.resolved_at = timezone.now()
        return True
    return False


# The banner polls the list every ~30 seconds from every open tab, and checking one gate nudge
# against live data costs a dozen queries. So on that path (throttle=True) a nudge is re-checked at
# most once a minute — or straight away when the item or project it is about has changed since it
# was last checked, so a gap fixed in Plane's own UI still leaves the cards on the next poll. A
# nudge's updated_at is when it was last checked (raise_nudge also bumps it when it rewrites the
# wording).
RECHECK_AFTER = datetime.timedelta(seconds=60)
# At most this many re-checks in one poll, least recently checked first; the rest wait their turn,
# so someone with a long list of open nudges never gets one slow request.
RECHECK_BATCH = 10


def _open_rows(user, workspace_slug=None, kinds=None):
    rows = Nudge.objects.filter(user=user, resolved_at__isnull=True, dismissed_at__isnull=True)
    if workspace_slug:
        rows = rows.filter(workspace__slug=workspace_slug)
    if kinds is not None:
        rows = rows.filter(kind__in=list(kinds))
    return rows


def open_nudges(user, workspace_slug=None, kinds=None, throttle=False):
    """The person's open nudges, re-checked against live data first.

    Returns (shown, total_open): at most LIST_LIMIT nudges, the ones that need a decision first,
    newest first within each level. workspace_slug narrows to one workspace; kinds to some kinds.
    Every open nudge is checked first, unless throttle=True (the banner's poll): then only the ones
    due a check, at most RECHECK_BATCH of them, and the steady state is two or three queries
    whatever the number of open nudges.
    """
    from django.db.models import Case, F, IntegerField, When

    rows = _open_rows(user, workspace_slug, kinds)
    if throttle:
        due = rows.filter(
            Q(updated_at__lte=timezone.now() - RECHECK_AFTER)
            | Q(issue__updated_at__gt=F("updated_at"))
            | Q(project__updated_at__gt=F("updated_at"))
        ).order_by("updated_at")[:RECHECK_BATCH]
    else:
        due = rows.order_by("updated_at")
    still_open = [nudge.pk for nudge in due if not refresh(nudge)]
    if still_open:
        Nudge.objects.filter(pk__in=still_open).update(updated_at=timezone.now())
    ranked = rows.annotate(
        rank=Case(When(level=NudgeLevel.ACTION, then=0), default=1, output_field=IntegerField())
    ).order_by("rank", "-created_at")
    shown = list(ranked[:LIST_LIMIT])
    total = len(shown) if len(shown) < LIST_LIMIT else rows.count()
    return shown, total


def serialize(nudge):
    return {
        "id": str(nudge.id),
        "kind": nudge.kind,
        "level": nudge.level,
        "title": nudge.title,
        "message": nudge.message,
        "actions": nudge.actions,
        "url": nudge.url,
        "created_at": nudge.created_at.isoformat(),
        "seen": nudge.seen_at is not None,
    }


# ---------------------------------------------------------------------------------------
# acting: the buttons on a nudge
# ---------------------------------------------------------------------------------------
def _issue_for(nudge, user_id):
    issue = Issue.issue_objects.filter(id=nudge.issue_id).select_related("project", "workspace", "state").first()
    if not issue:
        raise ActionError("That item no longer exists.", 404)
    if not gate.is_member(user_id, issue.project_id):
        raise ActionError("You need to be a member of this project to change its work.", 403)
    return issue


def _project_for(nudge, user_id):
    project = Project.objects.filter(id=nudge.project_id).select_related("workspace").first()
    if not project:
        raise ActionError("That project no longer exists.", 404)
    if not can_manage_project(user_id, project):
        raise ActionError("Only the project's owner or an admin can set this.", 403)
    return project


def _parse_date(value):
    try:
        return datetime.date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise ActionError("That isn't a date.")


def _act_assign_me(nudge, user, value):
    issue = _issue_for(nudge, user.id)
    current = gate.live_assignee_ids(issue.id, issue.project_id)
    if user.id in current:
        return "It's already yours."
    if current:
        raise ActionError("Someone already owns it.")
    _assign(issue, user.id, user.id)
    return f"{gate.ref(issue)} is yours."


def _act_keep_only(nudge, user, value):
    issue = _issue_for(nudge, user.id)
    current = gate.live_assignee_ids(issue.id, issue.project_id)
    keep = next((uid for uid in current if str(uid) == str(value)), None)
    if keep is None:
        raise ActionError("That person isn't assigned to it any more.")
    before = [str(uid) for uid in current]
    for link in IssueAssignee.objects.filter(issue_id=issue.id).exclude(assignee_id=keep):
        link.delete()
    _activity(issue, user.id, {"assignee_ids": [str(keep)]}, {"assignee_ids": before})
    return f"{display(keep)} owns {gate.ref(issue)}."


def _act_set_due(nudge, user, value):
    issue = _issue_for(nudge, user.id)
    day = _parse_date(value)
    if issue.start_date and day < issue.start_date:
        raise ActionError("That's before the item's start date.")
    _set_due(issue, day, user.id)
    return f"{gate.ref(issue)} is due {day:%a %d %b}."


def _move_to_group(issue, group, user_id):
    state = (
        State.objects.filter(project_id=issue.project_id, group=group, default=True).first()
        or State.objects.filter(project_id=issue.project_id, group=group).order_by("sequence").first()
    )
    if not state:
        raise ActionError(f"This project has no {group} state.")
    before = str(issue.state_id)
    issue.state = state
    fields = ["state", "updated_at"]
    if group == "completed":
        issue.completed_at = timezone.now()
        fields.append("completed_at")
    issue.save(update_fields=fields)
    _activity(issue, user_id, {"state_id": str(state.id)}, {"state_id": before})
    return state


def _act_complete(nudge, user, value):
    issue = _issue_for(nudge, user.id)
    _move_to_group(issue, "completed", user.id)
    return f"{gate.ref(issue)} is done."


def _act_to_todo(nudge, user, value):
    issue = _issue_for(nudge, user.id)
    _move_to_group(issue, "unstarted", user.id)
    return f"{gate.ref(issue)} is back in Todo."


def _act_set_project_kind(nudge, user, value):
    project = _project_for(nudge, user.id)
    if value not in ProjectKind.values:
        raise ActionError("Pick Project or Ops Desk.")
    profile = ProjectProfile.objects.filter(project=project).first()
    if profile:
        profile.kind = value
        profile.save(update_fields=["kind", "updated_at"])
    else:
        ProjectProfile.objects.create(project=project, kind=value)
    raise_project_setup(project, user.id, respect_snooze=False)
    return f"{project.name} is {'an Ops Desk' if value == ProjectKind.OPS else 'a finite project'}."


def _act_claim_project(nudge, user, value):
    project = _project_for(nudge, user.id)
    if not gate.is_member(user.id, project.id):
        raise ActionError("Join the project first: its owner has to be a member.")
    project.project_lead_id = user.id
    project.save(update_fields=["project_lead", "updated_at"])
    return f"You own {project.name}."


def _act_set_project_setup(nudge, user, value):
    project = _project_for(nudge, user.id)
    if not isinstance(value, dict):
        raise ActionError("Fill in the dates and the deliverable.")
    profile = ProjectProfile.objects.filter(project=project).first() or ProjectProfile(
        project=project, kind=ProjectKind.PROJECT
    )
    if value.get("start_date"):
        profile.start_date = _parse_date(value["start_date"])
    if value.get("target_date"):
        profile.target_date = _parse_date(value["target_date"])
    if "deliverable" in value:
        profile.deliverable = str(value.get("deliverable") or "").strip()[:2000]
    if profile.start_date and profile.target_date and profile.start_date > profile.target_date:
        raise ActionError("The start date is after the end date.")
    profile.save()
    return f"{project.name} is set up."


def _act_set_workspace_kind(nudge, user, value):
    if not can_manage_workspace(user.id, nudge.workspace_id):
        raise ActionError("Only a workspace admin can set this.", 403)
    if value not in PortfolioKind.values:
        raise ActionError("Pick one of the offered kinds.")
    profile = PortfolioProfile.objects.filter(workspace_id=nudge.workspace_id).first()
    if profile:
        profile.kind = value
        profile.save(update_fields=["kind", "updated_at"])
    else:
        PortfolioProfile.objects.create(workspace_id=nudge.workspace_id, kind=value)
    return "Saved."


def _act_merge_into(nudge, user, value):
    """Fold the nudge's workspace into the chosen portfolio. Instance admins only: it changes
    where a whole workspace's work is counted."""
    if not is_instance_admin(user.id):
        raise ActionError("Only a PMO admin can merge portfolios.", 403)
    target = PortfolioProfile.objects.filter(
        workspace_id=value, kind=PortfolioKind.PORTFOLIO, merged_into__isnull=True
    ).first()
    if not target or str(value) == str(nudge.workspace_id):
        raise ActionError("Merge into a standing Portfolio.")
    profile = PortfolioProfile.objects.filter(workspace_id=nudge.workspace_id).first() or PortfolioProfile(
        workspace_id=nudge.workspace_id, kind=PortfolioKind.PORTFOLIO
    )
    profile.kind = PortfolioKind.PORTFOLIO
    profile.merged_into_id = target.workspace_id
    profile.save()
    # anything already folded into this one now points straight at the canonical portfolio
    PortfolioProfile.objects.filter(merged_into_id=nudge.workspace_id).update(merged_into_id=target.workspace_id)
    return "Merged."


def _act_sync_cycle(nudge, user, value):
    from .hierarchy import sync_program

    program = Program.objects.filter(id=nudge.program_id).first()
    if not program:
        raise ActionError("That program no longer exists.", 404)
    if program.owner_id != user.id and not is_instance_admin(user.id):
        raise ActionError("Only the Program Lead or an admin can do this.", 403)
    result = sync_program(program, actor_id=user.id)
    created = result["created"]
    said = f"Created {len(created)} cycle{'s' if len(created) != 1 else ''}." if created else "Already in sync."
    # a cycle that couldn't be added (overlapping dates, no one to own it) is said, not swallowed
    blocked = [row["reason"] for row in result["conflicts"] + result["skipped"]]
    if blocked:
        said = " ".join(([said] if created else []) + blocked)
    return said


def _act_mark_reviewed(nudge, user, value):
    """The "Reviewed, no change" button on a stale weekly review. Recorded as a Decision like any
    other, with the same permissions as the review endpoints (plane/pmo/decisions.py), so next week
    can see it happened."""
    from . import decisions, hierarchy

    if nudge.program_id:
        data = {"program": str(nudge.program_id), "kind": DecisionKind.REVIEWED.value}
    else:
        slug = Workspace.objects.filter(id=nudge.workspace_id).values_list("slug", flat=True).first()
        if not slug:
            raise ActionError("That workspace no longer exists.", 404)
        data = {"workspace": slug, "kind": DecisionKind.REVIEWED.value}
    try:
        _, message = decisions.record(user, data, hierarchy.scope_for(user))
    except decisions.DecisionError as error:
        raise ActionError(error.message, error.status)
    return message


def _act_set_portfolio_owner(nudge, user, value):
    """Name the Portfolio's owner in leadership: the person pressing ("I do"), or one of the
    workspace admins the card offered."""
    from . import decisions

    offered = {
        str(a.get("value"))
        for a in nudge.actions
        if isinstance(a, dict) and a.get("id") == "set_portfolio_owner" and a.get("value")
    }
    if str(value) not in offered:
        raise ActionError("That isn't one of this nudge's options.")
    profile = PortfolioProfile.objects.select_for_update().filter(workspace_id=nudge.workspace_id).first()
    if profile is None or profile.kind != PortfolioKind.PORTFOLIO:
        raise ActionError("That workspace isn't a Portfolio any more.", 409)
    if not decisions.can_decide_portfolio(user, nudge.workspace_id, profile):
        raise ActionError("Only a workspace admin or a PMO admin can name the owner.", 403)
    owner = User.objects.filter(id=value, is_active=True).first()
    if owner is None:
        raise ActionError("That person can't own it: their account isn't active.", 409)
    profile.owner = owner
    profile.save(update_fields=["owner", "updated_at"])
    name = Workspace.objects.filter(id=nudge.workspace_id).values_list("name", flat=True).first() or "it"
    return f"You own {name}." if owner.id == user.id else f"{display(owner.id)} owns {name}."


def _act_not_duplicates(nudge, user, value):
    """The "Different clients" button on a duplicates nudge. Kept as a Decision on the workspace,
    so the PMO doesn't suggest the merge again and the review can see who said so."""
    if not is_instance_admin(user.id):
        raise ActionError("Only a PMO admin can settle this.", 403)
    targets = [
        str(a.get("value"))
        for a in nudge.actions
        if isinstance(a, dict) and a.get("id") == "merge_into" and a.get("value")
    ]
    if not targets or not nudge.workspace_id:
        raise ActionError("That option isn't available any more.", 409)
    names = list(Workspace.objects.filter(id__in=targets).values_list("name", flat=True))
    Decision.objects.create(
        workspace_id=nudge.workspace_id,
        kind=DecisionKind.REVIEWED,
        note=f"Not the same client as {rules.join_words(sorted(names))}.",
        changes={"distinct_from": [[], targets]},
        decided_by=user,
    )
    return "Noted: they're different clients, and the PMO won't suggest merging them again."


ACTIONS = {
    "assign_me": _act_assign_me,
    "keep_only": _act_keep_only,
    "set_due": _act_set_due,
    "complete": _act_complete,
    "to_todo": _act_to_todo,
    "set_project_kind": _act_set_project_kind,
    "claim_project": _act_claim_project,
    "set_project_setup": _act_set_project_setup,
    "set_workspace_kind": _act_set_workspace_kind,
    "merge_into": _act_merge_into,
    "sync_cycle": _act_sync_cycle,
    "mark_reviewed": _act_mark_reviewed,
    "set_portfolio_owner": _act_set_portfolio_owner,
    "not_duplicates": _act_not_duplicates,
}


def act(nudge, user, action_id, value=None):
    """Press a button on one of your own nudges. Returns a short confirmation.

    The gap is checked against live data before anything is written: a card on screen can be a
    poll old, and a button must never undo a fix someone has just made elsewhere — a due date
    typed in Plane, an owner picked there. The change itself is all-or-nothing.
    """
    if nudge.user_id != user.id:
        raise ActionError("Not your nudge.", 403)
    if not nudge.is_open:
        raise ActionError("This is already settled.", 409)
    if action_id == "snooze":
        dismiss(nudge)
        return "Okay — the PMO will ask again in a few days."
    if action_id not in ACTIONS:
        raise ActionError("That isn't one of this nudge's options.")
    if refresh(nudge):
        raise ActionError("That's already been settled, so there's nothing left to do here.", 409)
    nudge.refresh_from_db()  # the check may have rewritten its wording and buttons
    offered = [a for a in nudge.actions if isinstance(a, dict) and a.get("id") == action_id]
    if not offered:
        if nudge.issue_id:
            _issue_for(nudge, user.id)  # someone who can no longer change the item hears why (403)
        raise ActionError("That option isn't available any more.", 409)
    # fixed choices must be one of the offered values; dates and forms are checked by the handler
    if action_id in ("keep_only", "set_project_kind", "set_workspace_kind", "merge_into"):
        if str(value) not in {str(a.get("value")) for a in offered}:
            raise ActionError("That isn't one of this nudge's options.")
    with transaction.atomic():
        result = ACTIONS[action_id](nudge, user, value)
    refresh(nudge)
    return result


def dismiss(nudge):
    """Snooze an open nudge ("Not now"). Returns False for one already settled, and leaves it
    alone: a dismissed row is what raise_nudge reads as "snoozed", so marking a resolved nudge
    dismissed would silence the next gap with the same key for days."""
    if not nudge.is_open:
        return False
    nudge.dismissed_at = timezone.now()
    nudge.save(update_fields=["dismissed_at", "updated_at"])
    return True


def mark_seen(nudges):
    ids = [n.id for n in nudges if n.seen_at is None]
    if ids:
        Nudge.objects.filter(id__in=ids).update(seen_at=timezone.now())


# ---------------------------------------------------------------------------------------
# the inbox: the steward's second ask, for a nudge that sat unanswered for a day
# ---------------------------------------------------------------------------------------
def post_to_inbox(nudge):
    """Put an item-level nudge in the person's Plane inbox, once.

    Shown by Plane's inbox as a comment on the item from the PMO, so it opens the item it is
    about. Only nudges about a work item go here: the inbox is built around items.
    """
    if nudge.notified_at or not nudge.issue_id:
        return False
    issue = Issue.issue_objects.filter(id=nudge.issue_id).select_related("project", "workspace", "state").first()
    if not issue:
        return False
    bot = None
    bot_email = getattr(settings, "PMO_GUIDE_SENDER_EMAIL", "")
    if bot_email:
        bot = User.objects.filter(email=bot_email).first()
    text = f"PMO: {nudge.message}"
    Notification.objects.create(
        workspace_id=issue.workspace_id,
        project_id=issue.project_id,
        sender="in_app:pmo:guide",
        triggered_by=bot,
        receiver_id=nudge.user_id,
        entity_identifier=issue.id,
        entity_name="issue",
        title=text[:500],
        message={"text": text},
        message_html=f"<p>{_escape(text)}</p>",
        message_stripped=text,
        data={
            "issue": {
                "id": str(issue.id),
                "name": issue.name,
                "identifier": issue.project.identifier,
                "sequence_id": issue.sequence_id,
                "state_name": issue.state.name if issue.state else "",
                "state_group": issue.state.group if issue.state else "",
            },
            "issue_activity": {
                "id": str(nudge.id),
                "verb": "created",
                "field": "comment",
                "actor": str(bot.id) if bot else "",
                "new_value": f"<p>{_escape(text)}</p>",
                "old_value": "",
                "old_identifier": None,
                "new_identifier": None,
            },
        },
    )
    Nudge.objects.filter(pk=nudge.pk).update(notified_at=timezone.now())
    return True


def _escape(text):
    return (
        str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


# ---------------------------------------------------------------------------------------
# running the moments after the write is finished
# ---------------------------------------------------------------------------------------
MOMENTS = {
    "item_started": on_item_started,
    "item_edited": on_item_edited,
    "items_entered_cycle": on_items_entered_cycle,
    "project_created": on_project_created,
    "workspace_created": on_workspace_created,
}


def run_moment(name, *args):
    handler = MOMENTS.get(name)
    if handler is None:
        log.warning("pmo guide: unknown moment %s", name)
        return None
    return safely(handler, *args)


def later(name, *args):
    """Run a moment shortly after the current transaction commits, in the worker.

    Not inline: Plane writes an item's assignees after the item itself (in its own create
    transaction), so a check made the instant the item is saved would see an unowned item that
    is about to get its owner. A few seconds later the request has finished and what the guide
    reads is what the person actually did. The banner polls, so the nudge still appears while
    they are on the page.
    """
    if not guidance_enabled():
        return

    def send():
        try:
            from plane.bgtasks.pmo_guide_task import pmo_guide

            pmo_guide.apply_async(args=[name, *args], countdown=delay_seconds())
        except Exception:
            log.exception("pmo guide: could not queue %s", name)

    transaction.on_commit(send)


def guidance_enabled():
    """PMO_GUIDE_ENABLED=False silences the guide entirely (the gate's enforce refusals still
    apply). Otherwise it runs unless the instance default is "off" and no workspace opted in."""
    if not getattr(settings, "PMO_GUIDE_ENABLED", True):
        return False
    return gate.default_mode() != "off" or any_workspace_opted_in()


def any_workspace_opted_in():
    # The instance default can be "off" while single workspaces opt in to guide or enforce.
    return PortfolioProfile.objects.filter(work_gate__in=("guide", "enforce")).exists()


def delay_seconds():
    return int(getattr(settings, "PMO_GUIDE_DELAY_SECONDS", 3))
