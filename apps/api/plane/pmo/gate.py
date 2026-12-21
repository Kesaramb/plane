# Fork addition: the "No Orphan Work" entry gate (audit §6.2).
#
#   Every work item that enters active work has exactly one named assignee, an explicit due
#   date, and lives in an established Portfolio workspace.
#
# "Enters active work" means two moments: its state moves into the started group, or it is
# added to a cycle that is running or about to. Those are the moments a person is already
# looking at the item, so they are where the PMO speaks up — not a weekly report nobody reads
# after the fact. Once an item is active work, the criteria keep holding: an edit that would
# take away its only owner or its due date is the same gap arriving by another door.
#
# THREE MODES, CHOSEN PER WORKSPACE (PortfolioProfile.work_gate, default PMO_WORK_GATE)
#   off      nothing happens. The instance default, so deploying changes nothing until a
#            workspace opts in (the hierarchy plan sets it for the pilot portfolios).
#   guide    nothing is refused. After the change is saved, the PMO fills what it safely can
#            and asks for the rest in a nudge (guide.py). Where a workspace should start.
#   enforce  as guide, and a change that would leave a gap the PMO can't fill is refused
#            with a message that says exactly what is missing.
#
# WHY GUIDE COMES BEFORE ENFORCE
# Plane's web UI throws away the server's error text and shows "Failed to update work item"
# (apps/web/core/components/issues/issue-detail/root.tsx), and this fork does not rebuild the
# web bundle. A refusal on its own therefore reads as a bug, which is how the fork's earlier
# estimate rule died (note in app/serializers/issue.py). An enforced refusal also raises a
# nudge, so the banner explains the toast within seconds — but a workspace should be switched
# to enforce only after guiding has made the rule familiar. Two known rough edges under
# enforce, both from the web UI we don't rebuild: quick-add inside a cycle creates the item
# and then adds it in a second request, so a refused add leaves the new item outside the
# cycle; and the cycle "add existing" toast says "please try again". Handing active work to
# someone else works: the web picker adds the new owner first (one click per request), and a
# second owner on an item that had exactly one is let through for that, then asked about.
#
# WHAT IS FILLED AUTOMATICALLY, AND WHY ONLY THIS
#   started with nobody assigned      → the person who started it. Starting work is claiming it.
#                                       Not done for API-key callers or the PMO's own commands
#                                       (an integration acting for a manager is not the person
#                                       doing the work).
#   put in a cycle with no due date   → the cycle's last day. That is already the promise a
#                                       cycle makes about its items.
# Enforce lets these two gaps through only when the fill will really happen: the autofix setting
# is on and the guide is running (PMO_GUIDE_ENABLED). With the guide switched off, nothing would
# fill them, so enforce refuses them like any other gap.
# Never filled: which of several assignees owns it, a due date for an item outside a cycle (any
# date we picked would be a guess), and the workspace (Plane can't move items). Those are asked.
#
# PATHS THAT CHECK (enforce) — every way work enters active work in this fork:
#   app API create/update        IssueCreateSerializer.validate → guard_issue_write
#   public API create/update     IssueSerializer.validate       → guard_issue_write
#   app + public cycle add       guard_cycle_add, before anything is written
#   draft → item with a cycle    guard_new_item_in_cycle, before the item is created
#   pmo_create / pmo_update      guard_new_item_in_cycle / check_planned, as a CommandError
# Deliberately not checked: end-of-cycle transfer (it carries unfinished work forward; refusing
# would strand legacy items — guide mode still nudges), intake acceptance and a state's group
# being edited to "started" (no single item is being acted on), and Plane's onboarding seed.
# Items that become active only because an upcoming cycle's start date passes are caught by
# the daily steward (steward.py), since no request happens at that moment.
import datetime
import uuid

from django.conf import settings
from django.db.models import Count, Max, Q
from django.utils import timezone
from rest_framework import serializers

from plane.db.models import (
    CycleIssue,
    Decision,
    DecisionKind,
    Issue,
    IssueAssignee,
    PortfolioProfile,
    ProgramProject,
    Project,
    ProjectMember,
    ProjectProfile,
    State,
    User,
    Workspace,
)

from . import rules

MEMBER_ROLE = 15  # Plane's Member role: can be assigned and can edit work
_UNSET = object()


def default_mode():
    return rules.resolve_mode(getattr(settings, "PMO_WORK_GATE", rules.DEFAULT_MODE))


def autofix_enabled():
    return bool(getattr(settings, "PMO_GUIDE_AUTOFIX", True))


def autofix_will_run():
    """Whether the two safe gaps (owner on start, due date in a cycle) will really be filled.

    Fork addition: enforce lets those gaps through on the promise that the guide fills them a few
    seconds later. That promise only holds when the autofix setting is on AND the guide is
    running: with PMO_GUIDE_ENABLED=0 no moment runs, so waiving the gap would leave unowned or
    undated work in an enforcing workspace. Then enforce refuses it like any other gap.
    """
    from . import guide  # local: guide imports this module

    return autofix_enabled() and guide.guidance_enabled()


def workspace_mode(workspace_id):
    """The gate mode in force in one workspace, in one small query. Checked first on every write,
    so a workspace that hasn't opted in (or only guides) pays almost nothing for the PMO."""
    own = PortfolioProfile.objects.filter(workspace_id=workspace_id).values_list("work_gate", flat=True).first()
    return rules.resolve_mode(own, default_mode())


def merged_at(profile):
    """When a folded duplicate was folded (PortfolioProfile.merged_at). Work created before then is
    not "new work" (rules.py).

    Fork addition: the stored time, which nothing but a fold moves. A profile folded before the field
    existed and never filled falls back to its latest "merge" decision, and to nothing else: the
    profile's updated_at moves with every unrelated edit, which would un-flag new work. With neither,
    the fold time is unknown and existing work is not held against it (rules._merged_before)."""
    if profile.merged_at:
        return profile.merged_at
    return latest_merges([profile.workspace_id]).get(profile.workspace_id)


def latest_merges(workspace_ids):
    """{workspace id: when its latest "merge" decision was recorded}, in one query. Only for folded
    profiles whose merged_at is empty (see merged_at)."""
    ids = list(workspace_ids)
    if not ids:
        return {}
    return dict(
        Decision.objects.filter(workspace_id__in=ids, kind=DecisionKind.MERGE)
        .order_by()
        .values("workspace_id")
        .annotate(latest=Max("created_at"))
        .values_list("workspace_id", "latest")
    )


def merge_times(profiles):
    """{workspace id: fold time} for the folded ones among `profiles` (merged_at, else the latest
    "merge" decision). The rollup, the steward and the backlog read many profiles at once; the
    decision log is only read for profiles whose merged_at is empty."""
    folded = [p for p in profiles if p.merged_into_id and p.merged_into_id != p.workspace_id]
    times = {p.workspace_id: p.merged_at for p in folded if p.merged_at}
    times.update(latest_merges(p.workspace_id for p in folded if not p.merged_at))
    return times


def place_context(workspace_id, project_id=None):
    """Where work sits in the hierarchy, and the gate mode in force there.

    {kind, status, merged_into, merged_into_name, merged_into_kind, merged_at, program_status,
     program_code, project_kind, in_portfolio, mode}. Read with .filter(), never a reverse
    one-to-one accessor: profiles soft-delete, and only the live row counts.
    project_kind is only looked up in an intake workspace, the one place it decides anything
    (an Ops Desk there holds approved ops).
    """
    profile = PortfolioProfile.objects.filter(workspace_id=workspace_id).first()
    place = {
        "kind": profile.kind if profile else None,
        "status": profile.status if profile else None,
        "merged_into": None,
        "merged_into_name": None,
        "merged_into_kind": None,
        "merged_at": None,
        "program_status": None,
        "program_code": None,
        "project_kind": None,
    }
    if profile and profile.merged_into_id and profile.merged_into_id != profile.workspace_id:
        target = PortfolioProfile.objects.filter(workspace_id=profile.merged_into_id).first()
        place["merged_into"] = str(profile.merged_into_id)
        place["merged_into_kind"] = target.kind if target and not target.merged_into_id else None
        place["merged_into_name"] = (
            Workspace.objects.filter(id=profile.merged_into_id).values_list("name", flat=True).first()
        )
        place["merged_at"] = merged_at(profile)
    if project_id:
        link = (
            ProgramProject.objects.filter(project_id=project_id, program__deleted_at__isnull=True)
            .select_related("program")
            .first()
        )
        if link:
            place["program_status"] = link.program.status
            place["program_code"] = link.program.code
        if place["kind"] == "intake":
            place["project_kind"] = (
                ProjectProfile.objects.filter(project_id=project_id).values_list("kind", flat=True).first()
            )
    place["in_portfolio"] = rules.in_portfolio(place["kind"], place["merged_into_kind"])
    place["mode"] = rules.resolve_mode(profile.work_gate if profile else None, default_mode())
    return place


def workspace_context(workspace_id):
    return place_context(workspace_id)


def item_context(issue):
    return place_context(issue.workspace_id, issue.project_id)


def active_member_ids(project_id):
    return ProjectMember.objects.filter(project_id=project_id, is_active=True, role__gte=MEMBER_ROLE).values(
        "member_id"
    )


def live_assignee_ids(issue_id, project_id=None):
    """The item's assignees who can actually own it: live rows (the default manager drops the
    soft-deleted ones Plane leaves behind on every reassignment — the M2M accessor does not)
    held by active members of the project. A departed member is not a named owner."""
    if project_id is None:
        project_id = Issue.all_objects.filter(id=issue_id).values_list("project_id", flat=True).first()
    return list(
        IssueAssignee.objects.filter(issue_id=issue_id, assignee_id__in=active_member_ids(project_id))
        .order_by("created_at")
        .values_list("assignee_id", flat=True)
    )


def is_member(user_id, project_id, role=MEMBER_ROLE):
    return bool(user_id) and ProjectMember.objects.filter(
        project_id=project_id, member_id=user_id, is_active=True, role__gte=role
    ).exists()


def ref(issue):
    return f"{issue.project.identifier}-{issue.sequence_id}"


def live_cycle(issue_id):
    """The running or upcoming cycle the item is in, or None. A draft cycle (no dates) is
    planning, not a commitment; an ended one is history."""
    link = (
        CycleIssue.objects.filter(
            issue_id=issue_id,
            cycle__deleted_at__isnull=True,
            cycle__archived_at__isnull=True,
            cycle__end_date__gte=timezone.now(),
        )
        .select_related("cycle", "cycle__project")
        .first()
    )
    return link.cycle if link else None


def is_live_cycle(cycle):
    return bool(cycle and cycle.end_date and cycle.end_date >= timezone.now() and not cycle.archived_at)


def evaluate(issue, ctx=None, assignee_ids=None, target_date=_UNSET, action=None):
    """The gate's verdict on an item as it stands (or as it would, given overrides)."""
    ctx = ctx or item_context(issue)
    assignees = live_assignee_ids(issue.id, issue.project_id) if assignee_ids is None else list(assignee_ids)
    due = issue.target_date if target_date is _UNSET else target_date
    if action is None:
        action = rules.CYCLE if live_cycle(issue.id) else rules.START
    return {
        "violations": rules.gate_violations(
            len(assignees), bool(due), ctx, action, created_at=getattr(issue, "created_at", None)
        ),
        "assignee_ids": assignees,
        "workspace_kind": ctx["kind"],
        "mode": ctx["mode"],
        "action": action,
    }


def _group(state):
    return state.group if state is not None else None


def default_state(project_id):
    """The state Issue.save() will give an item created without one."""
    states = State.objects.filter(~Q(is_triage=True), project_id=project_id)
    return states.filter(default=True).first() or states.first()


def can_autoassign(actor_id, via_api, project_id):
    """Whether the person starting an unowned item will be made its owner (see the top note)."""
    return actor_id is not None and not via_api and autofix_will_run() and is_member(actor_id, project_id)


# Fork addition: Plane's onboarding seed is left alone. Every new workspace gets a starter project,
# two cycles and a handful of "1. Create Projects 🎯" items from a background task, with no one
# acting. The guide doesn't fill or ask about these (dating them would leave every new workspace
# with overdue boilerplate a few weeks later), so enforce must not let a gap through on the promise
# that the guide fills it. Both sides ask is_seed_item(), so they can't disagree. An ordinary title
# costs no query; the bot lookup runs only when nobody is acting, which a person's request never is.
def bot_ids(user_ids):
    ids = [uid for uid in user_ids if uid]
    return set(User.objects.filter(id__in=ids, is_bot=True).values_list("id", flat=True)) if ids else set()


def starter_project(project_id, exclude_id=None, plus_seeds=0):
    """Whether every item in the project is Plane's onboarding boilerplate. exclude_id and plus_seeds
    let the gate ask before a write: leave out the item being saved, and count it as a seed item."""
    items = Issue.issue_objects.filter(project_id=project_id)
    if exclude_id:
        items = items.exclude(pk=exclude_id)
    counts = items.aggregate(total=Count("id"), seeds=Count("id", filter=Q(name__in=sorted(rules.SEED_ISSUE_TITLES))))
    return rules.is_starter_project((counts["total"] or 0) + plus_seeds, (counts["seeds"] or 0) + plus_seeds)


def is_seed_item(name, project_id, created_by_id, actor_id, bots=None, unsaved=False, item_id=None):
    """Plane's onboarding seed, which the guide leaves alone: put in place by a bot with nobody acting,
    or one of the starter items in a project that holds nothing else.

    unsaved: asked by the gate before the write, about an item that will be saved under `name`
    (item_id: its id when it exists already, else None for a new one).
    """
    if not actor_id and created_by_id and created_by_id in (bots if bots is not None else bot_ids([created_by_id])):
        return True
    if not rules.is_seed_title(name):
        return False
    if unsaved:
        return starter_project(project_id, exclude_id=item_id, plus_seeds=1)
    return starter_project(project_id)


def is_seed_cycle(cycle, actor_id, bots=None):
    """A cycle Plane's onboarding seed made, with nobody acting: the guide leaves its items alone."""
    if actor_id or not cycle.created_by_id:
        return False
    return cycle.created_by_id in (bots if bots is not None else bot_ids([cycle.created_by_id]))


def _as_date(value):
    """A date from a date or an ISO string (the PMO's commands pass dates as text)."""
    if isinstance(value, datetime.datetime):
        return value.date()
    if value is None or isinstance(value, datetime.date):
        return value
    try:
        return datetime.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def can_autodate(cycle_end, start_date=None):
    """Whether the guide will give an undated item the cycle's last day: the autofix runs, the
    cycle has an end, and the item doesn't start after it (the guide never sets a due date before
    the start date). Only then may enforce let an undated item into a cycle."""
    start = _as_date(start_date)
    return bool(cycle_end) and (start is None or start <= cycle_end) and autofix_will_run()


def _refuse(actor_id, project, issue, message, violations):
    from . import guide  # local: guide imports this module

    guide.raise_refusal(actor_id, project, issue, message)
    raise serializers.ValidationError({"error": message, "pmo_gate": violations})


def guard_issue_write(serializer, attrs, assignee_field):
    """Check a create/update against the gate. Call as the LAST step of validate().

    By then Plane has narrowed the assignees to active project members, so this sees what would
    actually be saved. App API: field "assignee_ids"; public API: "assignees".

    Wherever the gate is on, it notes the item's ownership before an assignee edit
    (`_pmo_before`), so the guide can tell an edit that opens a gap from one that leaves an old
    gap alone. Refusing is for enforce mode only.

    Fork addition (cost): every issue write passes through here, so the cheap answers come
    first. An edit that changes neither the state, the owners nor the due date returns at once;
    otherwise one lookup of the workspace's mode decides whether anything more is read. The item's
    state and due date before the write are noted on the instance (`_pmo_prev`, `_pmo_mode`), so
    the signals that follow the save don't read them back (signals.py).
    """
    instance = serializer.instance
    project_id = instance.project_id if instance is not None else serializer.context.get("project_id")
    if not project_id:
        return attrs

    new_state = attrs.get("state")
    moves = new_state is not None and (instance is None or new_state.id != instance.state_id)
    touches_ownership = assignee_field in attrs or "target_date" in attrs
    if instance is not None:
        instance._pmo_prev = {"state_id": instance.state_id, "target_date": instance.target_date}
        if not moves and not touches_ownership:
            return attrs  # e.g. a name or description edit: nothing the gate looks at changes

    workspace_id = instance.workspace_id if instance is not None else serializer.context.get("workspace_id")
    if not workspace_id:
        workspace_id = Project.objects.filter(pk=project_id).values_list("workspace_id", flat=True).first()
    mode = workspace_mode(workspace_id) if workspace_id else "off"
    if instance is not None:
        instance._pmo_mode = mode
    if mode == "off":
        return attrs

    # what the item will hold once saved
    given = list(attrs[assignee_field]) if attrs.get(assignee_field) is not None else None
    count_before = None
    if instance is not None and assignee_field in attrs:
        count_before = len(live_assignee_ids(instance.id, project_id))
        instance._pmo_before = {"assignee_count": count_before, "assignee_count_after": len(set(given or []))}
    if mode != "enforce":
        return attrs

    project = Project.objects.filter(pk=project_id).select_related("workspace").first()
    if project is None:
        return attrs
    previous = None
    if instance is not None and instance.state_id:
        previous = _group(instance.state)  # the state before this write: the serializer hasn't saved yet
        instance._pmo_prev["state__group"] = previous
    if new_state is None:
        new_state = instance.state if instance is not None and instance.state_id else default_state(project_id)
    new_group = _group(new_state)
    entering = rules.enters_active_work(previous, new_group)
    if not entering and not touches_ownership:
        return attrs

    ctx = place_context(project.workspace_id, project_id)
    if given:
        assignees = given
    elif instance is not None:
        assignees = [] if assignee_field in attrs else live_assignee_ids(instance.id, project_id)
    else:
        # create with no (valid) assignees: Plane falls back to the project's default assignee
        default_assignee = serializer.context.get("default_assignee_id") or project.default_assignee_id
        assignees = [default_assignee] if default_assignee and is_member(default_assignee, project_id) else []
    due = attrs["target_date"] if "target_date" in attrs else (instance.target_date if instance else None)

    from . import guide

    actor_id, via_api = guide.current_actor()
    if entering:
        action = rules.CYCLE if instance is not None and live_cycle(instance.id) else rules.START
        created_at = instance.created_at if instance is not None else None
        violations = rules.gate_violations(len(assignees), bool(due), ctx, action, created_at=created_at)
        # An unowned item started by a member is not refused: the guide makes the starter its owner.
        # Fork addition: unless it is one of Plane's starter items, which the guide leaves alone.
        if (
            rules.NO_ASSIGNEE in violations
            and can_autoassign(actor_id, via_api, project_id)
            and not _seed_before_write(attrs, instance, project_id, actor_id)
        ):
            violations.remove(rules.NO_ASSIGNEE)
        if violations:
            label = ref(instance) if instance is not None else f'"{attrs.get("name") or "new item"}"'
            message = rules.refusal_message(label, violations, len(assignees), ctx, action=action)
            _refuse(actor_id, project, instance, message, violations)
        return attrs

    # Already active work: refuse only an edit that opens an ownership gap it didn't have — and
    # only if the item is still active work once this write is saved. Moving it out of progress
    # and unassigning it in one request is exactly what the refusal below suggests doing.
    if instance is None or new_group not in rules.OPEN_GROUPS:
        return attrs
    started = new_group == rules.STARTED
    in_cycle = live_cycle(instance.id) is not None
    if not started and not in_cycle:
        return attrs
    if count_before is None:
        count_before = len(live_assignee_ids(instance.id, project_id))
    before = rules.ownership_violations(count_before, bool(instance.target_date))
    broken = rules.newly_broken(before, rules.ownership_violations(len(assignees), bool(due)))
    if broken == [rules.MANY_ASSIGNEES] and count_before == 1:
        # Plane's web picker hands work over one click per request: add the new owner, then
        # remove the old one. Refusing the first step would make reassignment impossible, so a
        # second owner is let through here and the guide asks which one keeps it.
        return attrs
    if broken:
        active_in = "both" if started and in_cycle else ("progress" if started else "cycle")
        message = rules.refusal_message(
            ref(instance), broken, len(assignees), ctx, action="keep", active_in=active_in
        )
        _refuse(actor_id, project, instance, message, broken)
    return attrs


def _seed_before_write(attrs, instance, project_id, actor_id):
    """is_seed_item() for the item a create or update is about to save, under the name it will have."""
    name = attrs["name"] if "name" in attrs else (instance.name if instance is not None else None)
    created_by_id = instance.created_by_id if instance is not None else actor_id
    item_id = instance.pk if instance is not None else None
    return is_seed_item(name, project_id, created_by_id, actor_id, unsaved=True, item_id=item_id)


def _short_reasons(violations, count, ctx):
    return rules.join_words([rules.describe(v, count, ctx) for v in violations])


def cycle_refusal(cycle, items):
    """items: [(label, violations, assignee_count)] that can't join. The 400 text: every item
    and what each lacks, so a batch is all-or-nothing and nothing is left half-added."""
    ctx = place_context(cycle.workspace_id, cycle.project_id)
    if len(items) == 1:
        label, violations, count = items[0]
        return rules.refusal_message(label, violations, count, ctx, action=rules.CYCLE)
    shown = "; ".join(f"{label} ({_short_reasons(v, n, ctx)})" for label, v, n in items[:8])
    more = f"; and {len(items) - 8} more" if len(items) > 8 else ""
    return (
        f"PMO entry gate: {len(items)} items can't join {cycle.name} yet — {shown}{more}. Each needs "
        "exactly one owner and a due date, in an active Portfolio. Nothing was added. (Rule: No Orphan Work)"
    )


NOT_IN_PROJECT = (
    "Some of these work items aren't in this project, so nothing was added. "
    "A cycle can only hold work items from its own project."
)


def not_in_project(project_id, issue_ids):
    """The requested ids that are not live work items of this project (malformed ids included).

    Fork addition: upstream Plane's cycle-add endpoints link whatever ids they are sent. An id
    from another project, or another workspace, would then be dated and described by the PMO
    guide to someone who can't see the item. Both cycle-add views refuse such a request before
    anything is written.
    """
    wanted = set()
    unknown = []
    for raw in issue_ids if isinstance(issue_ids, (list, tuple)) else [issue_ids]:
        try:
            wanted.add(uuid.UUID(str(raw)))
        except (TypeError, ValueError, AttributeError):
            unknown.append(raw)
    found = set(Issue.issue_objects.filter(project_id=project_id, id__in=wanted).values_list("id", flat=True))
    return unknown + [str(i) for i in wanted - found]


def guard_cycle_add(cycle, issue_ids):
    """For an enforcing workspace: the refusal message for adding these items to `cycle`, or None.

    Only the cycle's own project's items newly entering a running or upcoming cycle are checked:
    ones already in it, done ones, and draft or ended cycles are left alone. An item that only
    lacks a due date is let through when the guide will give it the cycle's last day. Everything
    else has to be there already: adding to a cycle is planning, and the planner is often not the
    person who will do the work, so they are not made its owner.
    """
    if not is_live_cycle(cycle):
        return None
    ctx = place_context(cycle.workspace_id, cycle.project_id)
    if ctx["mode"] != "enforce":
        return None
    from . import guide

    cycle_end = guide.cycle_last_day(cycle)
    actor_id, _ = guide.current_actor()
    already = set(CycleIssue.objects.filter(cycle_id=cycle.id).values_list("issue_id", flat=True))
    refused = []
    items = list(
        Issue.issue_objects.filter(
            id__in=issue_ids, project_id=cycle.project_id, state__group__in=rules.OPEN_GROUPS
        ).select_related("project")
    )
    bots = None
    for issue in items:
        if issue.id in already:
            continue
        verdict = evaluate(issue, ctx, action=rules.CYCLE)
        violations = list(verdict["violations"])
        if rules.NO_DUE_DATE in violations and can_autodate(cycle_end, issue.start_date):
            # Fork addition: the guide won't date Plane's starter items (is_seed_item), so neither
            # may the gate let them in undated. With nobody acting, one lookup covers the batch.
            if bots is None:
                creators = {cycle.created_by_id} | {item.created_by_id for item in items}
                bots = bot_ids(creators) if not actor_id else set()
            seed = is_seed_cycle(cycle, actor_id, bots) or is_seed_item(
                issue.name, issue.project_id, issue.created_by_id, actor_id, bots
            )
            if not seed:
                violations.remove(rules.NO_DUE_DATE)
        if violations:
            refused.append((ref(issue), violations, len(verdict["assignee_ids"])))
    if not refused:
        return None
    message = cycle_refusal(cycle, refused)
    guide.raise_refusal(actor_id, cycle.project, None, message)
    return message


def guard_new_item_in_cycle(
    cycle, project, assignee_count, target_date, label, state_group=None, start_date=None, name=None, actor_id=_UNSET
):
    """Draft conversion and pmo_create: the refusal for a not-yet-created item that would go
    straight into `cycle`, or None. Checked before anything is written, so a refusal never
    leaves the item created outside the cycle.

    state_group: the group of the state the item will be created in, when known. A done or
    cancelled item joining a cycle is history, not active work, as in guard_cycle_add.
    name: the item's title, and actor_id: who will be acting when it joins the cycle (by default
    whoever is acting now), so a starter item the guide won't date isn't let in undated either.
    """
    if not is_live_cycle(cycle):
        return None
    if state_group is not None and state_group not in rules.OPEN_GROUPS:
        return None
    ctx = place_context(project.workspace_id, project.id)
    if ctx["mode"] != "enforce":
        return None
    from . import guide

    violations = rules.gate_violations(assignee_count, bool(target_date), ctx, rules.CYCLE)
    if rules.NO_DUE_DATE in violations and can_autodate(guide.cycle_last_day(cycle), start_date):
        if actor_id is _UNSET:
            actor_id = guide.current_actor()[0]
        # the new item is created by whoever is acting (see is_seed_item)
        seed = is_seed_cycle(cycle, actor_id) or (
            name is not None and is_seed_item(name, project.id, actor_id, actor_id, unsaved=True)
        )
        if not seed:
            violations.remove(rules.NO_DUE_DATE)
    return cycle_refusal(cycle, [(label, violations, assignee_count)]) if violations else None


def check_planned(
    issue, new_state, assignee_ids, target_date, cycle=None, start_date=_UNSET, name=_UNSET, actor_id=_UNSET
):
    """The PMO's own commands (pmo_update): the refusal for this combined change, or None.

    pmo_update applies state, dates, assignees and cycle one after another, so the gate is asked
    once about the final result before anything is written. Commands act for a manager through
    the admin connector, so nobody is made the owner automatically. `cycle` is the cycle the
    command moves the item into (out of any other); start_date its start date after the change,
    name its title after the change, and actor_id who the command acts as when it moves the item.
    """
    ctx = item_context(issue)
    if ctx["mode"] != "enforce":
        return None
    label = ref(issue)
    previous = _group(issue.state) if issue.state_id else None
    new_group = _group(new_state) if new_state is not None else previous
    count = len(assignee_ids)
    if new_group not in rules.OPEN_GROUPS:
        return None
    start = issue.start_date if start_date is _UNSET else start_date
    if cycle is not None:
        in_cycle_after = is_live_cycle(cycle)
        entering_cycle = (
            in_cycle_after and not CycleIssue.objects.filter(cycle_id=cycle.id, issue_id=issue.id).exists()
        )
    else:
        in_cycle_after = live_cycle(issue.id) is not None
        entering_cycle = False
    if rules.enters_active_work(previous, new_group) or entering_cycle:
        action = rules.CYCLE if in_cycle_after else rules.START
        violations = rules.gate_violations(count, bool(target_date), ctx, action, created_at=issue.created_at)
        if entering_cycle and rules.NO_DUE_DATE in violations:
            from . import guide

            if can_autodate(guide.cycle_last_day(cycle), start):
                # Fork addition: not for Plane's starter items, which the guide won't date.
                if actor_id is _UNSET:
                    actor_id = guide.current_actor()[0]
                final_name = issue.name if name is _UNSET else name
                seed = is_seed_cycle(cycle, actor_id) or is_seed_item(
                    final_name, issue.project_id, issue.created_by_id, actor_id, unsaved=True, item_id=issue.pk
                )
                if not seed:
                    violations.remove(rules.NO_DUE_DATE)
        return rules.refusal_message(label, violations, count, ctx, action=action) if violations else None
    # Already active work: only an item that is still active once the change is applied has to
    # keep its owner and due date (taking it out of progress and unassigning it at once is fine).
    started = new_group == rules.STARTED
    if started or in_cycle_after:
        before = rules.ownership_violations(
            len(live_assignee_ids(issue.id, issue.project_id)), bool(issue.target_date)
        )
        broken = rules.newly_broken(before, rules.ownership_violations(count, bool(target_date)))
        if broken:
            active_in = "both" if started and in_cycle_after else ("progress" if started else "cycle")
            return rules.refusal_message(label, broken, count, ctx, action="keep", active_in=active_in)
    return None
