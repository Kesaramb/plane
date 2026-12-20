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
#   off      nothing happens.
#   guide    nothing is refused. After the change is saved, the PMO fills what it safely can
#            and asks for the rest in a nudge (guide.py). The default.
#   enforce  as guide, and a change that would leave a gap the PMO can't fill is refused
#            with a message that says exactly what is missing.
#
# WHY GUIDE IS THE DEFAULT
# Plane's web UI throws away the server's error text and shows "Failed to update work item"
# (apps/web/core/components/issues/issue-detail/root.tsx), and this fork does not rebuild the
# web bundle. A refusal on its own therefore reads as a bug, which is how the fork's earlier
# estimate rule died (note in app/serializers/issue.py). An enforced refusal also raises a
# nudge, so the banner explains the toast within seconds — but a workspace should be switched
# to enforce only after guiding has made the rule familiar. Two known rough edges under
# enforce, both from the web UI we don't rebuild: quick-add inside a cycle creates the item
# and then adds it in a second request, so a refused add leaves the new item outside the
# cycle; and the cycle "add existing" toast says "please try again".
#
# WHAT IS FILLED AUTOMATICALLY, AND WHY ONLY THIS
#   started with nobody assigned      → the person who started it. Starting work is claiming it.
#                                       Not done for API-key callers or the PMO's own commands
#                                       (an integration acting for a manager is not the person
#                                       doing the work).
#   put in a cycle with no due date   → the cycle's last day. That is already the promise a
#                                       cycle makes about its items.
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
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers

from plane.db.models import (
    CycleIssue,
    Issue,
    IssueAssignee,
    PortfolioProfile,
    ProgramProject,
    Project,
    ProjectMember,
    State,
    Workspace,
)

from . import rules

MEMBER_ROLE = 15  # Plane's Member role: can be assigned and can edit work
_UNSET = object()


def default_mode():
    return rules.resolve_mode(getattr(settings, "PMO_WORK_GATE", rules.DEFAULT_MODE))


def autofix_enabled():
    return bool(getattr(settings, "PMO_GUIDE_AUTOFIX", True))


def place_context(workspace_id, project_id=None):
    """Where work sits in the hierarchy, and the gate mode in force there.

    {kind, status, merged_into, merged_into_name, merged_into_kind, program_status, program_code,
     in_portfolio, mode}. Read with .filter(), never a reverse one-to-one accessor: profiles
    soft-delete, and only the live row counts.
    """
    profile = PortfolioProfile.objects.filter(workspace_id=workspace_id).first()
    place = {
        "kind": profile.kind if profile else None,
        "status": profile.status if profile else None,
        "merged_into": None,
        "merged_into_name": None,
        "merged_into_kind": None,
        "program_status": None,
        "program_code": None,
    }
    if profile and profile.merged_into_id and profile.merged_into_id != profile.workspace_id:
        target = PortfolioProfile.objects.filter(workspace_id=profile.merged_into_id).first()
        place["merged_into"] = str(profile.merged_into_id)
        place["merged_into_kind"] = target.kind if target and not target.merged_into_id else None
        place["merged_into_name"] = (
            Workspace.objects.filter(id=profile.merged_into_id).values_list("name", flat=True).first()
        )
    if project_id:
        link = (
            ProgramProject.objects.filter(project_id=project_id, program__deleted_at__isnull=True)
            .select_related("program")
            .first()
        )
        if link:
            place["program_status"] = link.program.status
            place["program_code"] = link.program.code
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
        "violations": rules.gate_violations(len(assignees), bool(due), ctx, action),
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
    return autofix_enabled() and actor_id is not None and not via_api and is_member(actor_id, project_id)


def _refuse(actor_id, project, issue, message, violations):
    from . import guide  # local: guide imports this module

    guide.raise_refusal(actor_id, project, issue, message)
    raise serializers.ValidationError({"error": message, "pmo_gate": violations})


def guard_issue_write(serializer, attrs, assignee_field):
    """Check a create/update against the gate. Call as the LAST step of validate().

    By then Plane has narrowed the assignees to active project members, so this sees what would
    actually be saved. App API: field "assignee_ids"; public API: "assignees".

    In every mode it notes the item's ownership before an assignee edit (`_pmo_before`), so the
    guide can tell an edit that opens a gap from one that leaves an old gap alone. Refusing is
    for enforce mode only.
    """
    instance = serializer.instance
    if instance is not None and assignee_field in attrs:
        instance._pmo_before = {"assignee_count": len(live_assignee_ids(instance.id, instance.project_id))}

    project_id = instance.project_id if instance is not None else serializer.context.get("project_id")
    if not project_id:
        return attrs

    if attrs.get("state") is not None:
        new_state = attrs["state"]
    elif instance is not None and instance.state_id:
        new_state = instance.state
    else:
        new_state = default_state(project_id)
    previous = _group(instance.state) if instance is not None and instance.state_id else None
    entering = rules.enters_active_work(previous, _group(new_state))
    touches_ownership = assignee_field in attrs or "target_date" in attrs
    if not entering and not touches_ownership:
        return attrs

    project = Project.objects.filter(pk=project_id).select_related("workspace").first()
    if project is None:
        return attrs
    ctx = place_context(project.workspace_id, project_id)
    if ctx["mode"] != "enforce":
        return attrs

    # what the item will hold once saved
    given = list(attrs[assignee_field]) if attrs.get(assignee_field) is not None else None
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
        violations = rules.gate_violations(len(assignees), bool(due), ctx, action)
        # An unowned item started by a member is not refused: the guide makes the starter its owner.
        if rules.NO_ASSIGNEE in violations and can_autoassign(actor_id, via_api, project_id):
            violations.remove(rules.NO_ASSIGNEE)
        if violations:
            label = ref(instance) if instance is not None else f'"{attrs.get("name") or "new item"}"'
            message = rules.refusal_message(label, violations, len(assignees), ctx, action=action)
            _refuse(actor_id, project, instance, message, violations)
        return attrs

    # already active work: refuse only an edit that opens an ownership gap it didn't have
    if instance is None or _group(new_state) not in rules.OPEN_GROUPS:
        return attrs
    if previous != rules.STARTED and not live_cycle(instance.id):
        return attrs
    before = rules.ownership_violations(len(live_assignee_ids(instance.id, project_id)), bool(instance.target_date))
    broken = rules.newly_broken(before, rules.ownership_violations(len(assignees), bool(due)))
    if broken:
        message = rules.refusal_message(ref(instance), broken, len(assignees), ctx, action="keep")
        _refuse(actor_id, project, instance, message, broken)
    return attrs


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


def guard_cycle_add(cycle, issue_ids):
    """For an enforcing workspace: the refusal message for adding these items to `cycle`, or None.

    Only items newly entering a running or upcoming cycle are checked: ones already in it, done
    ones, and draft or ended cycles are left alone. An item that only lacks a due date is let
    through — the guide gives it the cycle's last day. Everything else has to be there already:
    adding to a cycle is planning, and the planner is often not the person who will do the work,
    so they are not made its owner.
    """
    if not is_live_cycle(cycle):
        return None
    ctx = place_context(cycle.workspace_id, cycle.project_id)
    if ctx["mode"] != "enforce":
        return None
    from . import guide

    cycle_end = guide.cycle_last_day(cycle)
    already = set(CycleIssue.objects.filter(cycle_id=cycle.id).values_list("issue_id", flat=True))
    refused = []
    items = Issue.issue_objects.filter(id__in=issue_ids, state__group__in=rules.OPEN_GROUPS).select_related(
        "project"
    )
    for issue in items:
        if issue.id in already:
            continue
        verdict = evaluate(issue, ctx, action=rules.CYCLE)
        violations = list(verdict["violations"])
        if rules.NO_DUE_DATE in violations and cycle_end and autofix_enabled():
            violations.remove(rules.NO_DUE_DATE)
        if violations:
            refused.append((ref(issue), violations, len(verdict["assignee_ids"])))
    if not refused:
        return None
    message = cycle_refusal(cycle, refused)
    actor_id, _ = guide.current_actor()
    guide.raise_refusal(actor_id, cycle.project, None, message)
    return message


def guard_new_item_in_cycle(cycle, project, assignee_count, target_date, label):
    """Draft conversion and pmo_create: the refusal for a not-yet-created item that would go
    straight into `cycle`, or None. Checked before anything is written, so a refusal never
    leaves the item created outside the cycle."""
    if not is_live_cycle(cycle):
        return None
    ctx = place_context(project.workspace_id, project.id)
    if ctx["mode"] != "enforce":
        return None
    from . import guide

    violations = rules.gate_violations(assignee_count, bool(target_date), ctx, rules.CYCLE)
    if rules.NO_DUE_DATE in violations and guide.cycle_last_day(cycle) and autofix_enabled():
        violations.remove(rules.NO_DUE_DATE)
    return cycle_refusal(cycle, [(label, violations, assignee_count)]) if violations else None


def check_planned(issue, new_state, assignee_ids, target_date, cycle=None):
    """The PMO's own commands (pmo_update): the refusal for this combined change, or None.

    pmo_update applies state, dates, assignees and cycle one after another, so the gate is asked
    once about the final result before anything is written. Commands act for a manager through
    the admin connector, so nobody is made the owner automatically.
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
    entering_cycle = (
        cycle is not None
        and is_live_cycle(cycle)
        and not CycleIssue.objects.filter(cycle_id=cycle.id, issue_id=issue.id).exists()
    )
    if rules.enters_active_work(previous, new_group) or entering_cycle:
        action = rules.CYCLE if (entering_cycle or live_cycle(issue.id)) else rules.START
        violations = rules.gate_violations(count, bool(target_date), ctx, action)
        if entering_cycle and rules.NO_DUE_DATE in violations and autofix_enabled():
            from . import guide

            if guide.cycle_last_day(cycle):
                violations.remove(rules.NO_DUE_DATE)
        return rules.refusal_message(label, violations, count, ctx, action=action) if violations else None
    if previous == rules.STARTED or live_cycle(issue.id):
        before = rules.ownership_violations(
            len(live_assignee_ids(issue.id, issue.project_id)), bool(issue.target_date)
        )
        broken = rules.newly_broken(before, rules.ownership_violations(count, bool(target_date)))
        if broken:
            return rules.refusal_message(label, broken, count, ctx, action="keep")
    return None
