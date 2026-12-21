# Fork addition: recording what a review meeting decided (audit §5).
#
#   Portfolio Review   start, pause, reallocate or kill a portfolio
#   Program Sync       pause, resume, retarget, close a program — done only when its outcome happened
#
# A status field says where things stand; it can't say who moved it, when, or why, and a weekly
# review that leaves no trace can't be checked next week. So the meeting records a Decision, and
# recording it is the same act as making it: the effect is applied in the same transaction, and
# the Decision row keeps {field: [old, new]} with the person who decided.
#
# WHAT A PAUSE OR A KILL REALLY DOES
# It changes the status the entry gate reads, and what that means depends on the workspace's gate
# mode (gate.py): in "enforce" new work there can't start or join a cycle; in "guide" nothing is
# refused, and the PMO asks the person who decides (the Portfolio owner, the Program Lead) about new
# work started or planned there; with the gate "off" it is a record only. The message returned to
# the meeting says which of these happened, so nobody leaves believing work stopped when it didn't.
# It stops new work, not what's already under way: the message also says how many items are still
# in progress or in a cycle there, that they may finish, and that the person who decides is asked
# about them once (steward_actions "paused_work"), not once per item.
#
# Any decision is also a review: the portfolio's or program's last_reviewed_at moves with it, so
# "reviewed, no change" is only needed when nothing changed.
#
# WHO MAY DECIDE
#   a portfolio   its owner, a workspace admin, or a PMO (instance) admin
#   a program     its Program Lead, an admin of its workspace, or a PMO admin
#   a project     its lead, a project or workspace admin, or a PMO admin
# Someone who can't see the workspace (or, for a project, can't read its work) is told it doesn't
# exist, the same as everywhere else.
import datetime

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from plane.db.models import (
    Decision,
    DecisionKind,
    Issue,
    PortfolioKind,
    PortfolioProfile,
    PortfolioStatus,
    Program,
    ProgramStatus,
    Project,
    ProjectProfile,
    Workspace,
)

from . import gate, hierarchy, rules

# What each decision does to a portfolio's or a program's status.
PORTFOLIO_STATUS = {
    DecisionKind.START: PortfolioStatus.ACTIVE,
    DecisionKind.RESUME: PortfolioStatus.ACTIVE,
    DecisionKind.PAUSE: PortfolioStatus.PAUSED,
    DecisionKind.KILL: PortfolioStatus.KILLED,
    DecisionKind.ARCHIVE: PortfolioStatus.ARCHIVED,
}
PROGRAM_STATUS = {
    DecisionKind.START: ProgramStatus.ACTIVE,
    DecisionKind.RESUME: ProgramStatus.ACTIVE,
    DecisionKind.PAUSE: ProgramStatus.PAUSED,
    DecisionKind.DONE: ProgramStatus.DONE,
    DecisionKind.KILL: ProgramStatus.CANCELLED,
}
PORTFOLIO_KINDS = (*PORTFOLIO_STATUS, DecisionKind.REALLOCATE, DecisionKind.REVIEWED)
PROGRAM_KINDS = (*PROGRAM_STATUS, DecisionKind.RETARGET, DecisionKind.REALLOCATE, DecisionKind.REVIEWED)
PROJECT_KINDS = (DecisionKind.RETARGET, DecisionKind.REALLOCATE, DecisionKind.REVIEWED)
NOTE_LIMIT = 5000


class DecisionError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def _names(kinds):
    return rules.join_words([str(k) for k in kinds])


def _date(value):
    try:
        return datetime.date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise DecisionError("target_date must be a date like 2027-01-17.")


def _visible(scope, workspace_id):
    ids = scope.get("workspace_ids")
    return ids is None or workspace_id in ids


def _project_visible(scope, project):
    """The workspace is in scope, and the caller may read the project's work (hierarchy.scope_for)."""
    ids = scope.get("project_ids")
    return _visible(scope, project.workspace_id) and (ids is None or project.id in ids)


def gate_mode(workspace_id):
    """The entry gate's mode in a workspace, as the gate resolves it. A workspace whose gate guides
    while the guide itself is switched off (PMO_GUIDE_ENABLED=0) asks nobody: that reads as "off"."""
    from . import guide

    own = PortfolioProfile.objects.filter(workspace_id=workspace_id).values_list("work_gate", flat=True).first()
    mode = rules.resolve_mode(own, gate.default_mode())
    if mode == "guide" and not guide.guidance_enabled():
        return "off"
    return mode


def _is_workspace_admin(user_id, workspace_id):
    return workspace_id in hierarchy.admin_workspace_ids(user_id)


def can_decide_portfolio(user, workspace_id, profile=None):
    if hierarchy.is_instance_admin(user.id) or _is_workspace_admin(user.id, workspace_id):
        return True
    return bool(profile and profile.owner_id == user.id)


def can_decide_program(user, program):
    return (
        hierarchy.is_instance_admin(user.id)
        or program.owner_id == user.id
        or _is_workspace_admin(user.id, program.workspace_id)
    )


def can_decide_project(user, project):
    from . import guide

    return guide.can_manage_project(user.id, project)


def record(user, data, scope):
    """Record one decision and apply its effect. Returns (decision, message).

    data: {"workspace": slug | "program": id | "project": id, "kind", "note",
           "status" (optional, must agree with kind), "target_date" (retarget),
           "portfolio_kind" (only to classify a workspace that has no profile yet)}.
    scope: hierarchy.scope_for(...) for the caller. Raises DecisionError with a plain message.
    """
    kind = str(data.get("kind") or "").strip().lower()
    if kind not in DecisionKind.values:
        raise DecisionError(f"Say what was decided: one of {_names(DecisionKind.values)}.")
    note = str(data.get("note") or "").strip()[:NOTE_LIMIT]
    targets = [key for key in ("workspace", "program", "project") if data.get(key)]
    if len(targets) != 1:
        raise DecisionError("Say what the decision is about: one workspace, program or project.")
    if kind == DecisionKind.REALLOCATE and not note:
        raise DecisionError("Say in the note who or what moves where: a reallocation is only useful written down.")
    target = targets[0]
    with transaction.atomic():
        if target == "workspace":
            return _portfolio(user, data, scope, kind, note)
        if target == "program":
            return _program(user, data, scope, kind, note)
        return _project(user, data, scope, kind, note)


def _check_status(data, kind, implied):
    wanted = data.get("status")
    if wanted not in (None, "") and wanted != implied:
        raise DecisionError(f'A "{kind}" decision sets the status to {implied}, not {wanted}.')


def _portfolio(user, data, scope, kind, note):
    workspace = Workspace.objects.filter(slug=str(data["workspace"])).first()
    if workspace is None or not _visible(scope, workspace.id):
        raise DecisionError("No workspace you can see has that address.", 404)
    profile = PortfolioProfile.objects.select_for_update().filter(workspace=workspace).first()
    if not can_decide_portfolio(user, workspace.id, profile):
        raise DecisionError("Only the Portfolio owner, a workspace admin or a PMO admin can record this.", 403)
    if kind not in PORTFOLIO_KINDS:
        raise DecisionError(f"For a Portfolio, record one of: {_names(PORTFOLIO_KINDS)}.")

    now = timezone.now()
    changes = {}
    if profile is None and kind != DecisionKind.REALLOCATE:
        portfolio_kind = data.get("portfolio_kind")
        if portfolio_kind not in PortfolioKind.values:
            raise DecisionError(
                f"{workspace.name} isn't classified yet. Say what it is with the decision "
                f"(portfolio_kind: {_names(PortfolioKind.values)})."
            )
        profile = PortfolioProfile(workspace=workspace, kind=portfolio_kind)
        changes["kind"] = [None, portfolio_kind]

    if kind in PORTFOLIO_STATUS:
        new = PORTFOLIO_STATUS[kind]
        _check_status(data, kind, new)
        old = None if profile._state.adding else profile.status
        if old == new:
            raise DecisionError(
                f'{workspace.name} is already {new}. Record "reviewed" to note a review with no change.', 409
            )
        profile.status = new
        changes["status"] = [old, new]

    if profile is not None:
        changes["last_reviewed_at"] = [hierarchy._iso(profile.last_reviewed_at), now.isoformat()]
        profile.last_reviewed_at = now
        profile.save()

    decision = Decision.objects.create(workspace=workspace, kind=kind, note=note, changes=changes, decided_by=user)
    mode, running, missing = None, 0, 0
    if kind in (DecisionKind.PAUSE, DecisionKind.KILL):
        mode = gate_mode(workspace.id)
        # Fork addition: only a Portfolio's status holds its work back (rules.placement_violation), so
        # only there is the work under way counted, and only there does a card about it follow
        if profile is not None and profile.kind == PortfolioKind.PORTFOLIO:
            running, missing = _running("portfolio", workspace.id, mode)
    return decision, _portfolio_message(workspace.name, kind, mode, running, missing)


def _running(kind, scope_id, mode):
    """(how many items are still in progress or in a running or upcoming cycle in a scope just paused
    or closed, how many of those lack an owner or a due date) (steward_actions.under_way: the count
    its card will show). Not looked up with the gate off: the confirmation says nothing about them
    then."""
    if mode not in ("guide", "enforce"):
        return 0, 0
    from . import steward_actions

    counts = steward_actions.under_way(kind, scope_id, ready=True)
    return counts["total"], counts["total"] - counts["ready"]


def _new_work(mode, who, where="there", until="", running=0, asked=True, missing=0):
    """What a pause or a kill means for new work, by the workspace's gate mode (see the note at the
    top), and for the work already under way there. It follows the sentence that says what was decided.

    Fork addition: pausing stops new work, not what's already under way. Saying how much is still
    running, and that it may finish, tells the meeting what the pause leaves alone; the person who
    decides is then asked about it once (steward_actions "paused_work"), not once per item. asked=False
    where the steward stays quiet (a closed Portfolio), so the confirmation doesn't promise a card.
    missing: how many of the running items still need an owner or a due date. The steward asks for
    those first, one by one, and raises the card once something there is owned and dated, so the
    confirmation says so instead of promising a card that won't come yet."""
    if mode == "enforce":
        said = f"New work {where} can't start or join a cycle{until}."
    elif mode == "guide":
        said = f"Nothing is blocked: when someone starts or plans new work {where}, the PMO asks {who} about it."
    else:
        return "The work gate is off for this workspace, so this is a record only: nobody is stopped or asked."
    if not running:
        return said
    one = running == 1
    items = f"{running} item{'' if one else 's'} {where} {'is' if one else 'are'} still in progress or in a cycle"
    they, them = ("It", "it") if one else ("They", "them")
    if not asked:
        left = "a closed Portfolio leaves the PMO's lists, so nobody is asked about"
        return f"{said} {items}. {they} can finish; {left} {them}."
    if missing >= running:
        need = "It still needs" if one else "They still need"
        return (
            f"{said} {items}: {they.lower()} can finish. {need} an owner or a due date, so the PMO asks "
            f"for that first, then asks {who} about {them} once."
        )
    if missing:
        some = f"{missing} of them still {'needs' if missing == 1 else 'need'} an owner or a due date"
        return (
            f"{said} {items}: {they.lower()} can finish, and the PMO will ask {who} about {them} once. "
            f"{some}; the PMO asks for that first."
        )
    return f"{said} {items}: {they.lower()} can finish, and the PMO will ask {who} about {them} once."


def _portfolio_message(name, kind, mode=None, running=0, missing=0):
    if kind == DecisionKind.PAUSE:
        return f"{name} is paused. " + _new_work(
            mode, "the Portfolio owner", until=" until it's resumed", running=running, missing=missing
        )
    if kind == DecisionKind.KILL:
        # the steward stays quiet in a closed Portfolio (steward.Steward.excluded): nobody will be asked
        return f"{name} is closed and leaves the review lists. " + _new_work(
            mode, "the Portfolio owner", running=running, asked=False
        )
    return {
        DecisionKind.START: f"{name} is active. Work there can enter cycles.",
        DecisionKind.RESUME: f"{name} is active again. Work there can enter cycles.",
        DecisionKind.ARCHIVE: f"{name} is archived and leaves the review lists.",
        DecisionKind.REALLOCATE: f"Reallocation recorded for {name}.",
        DecisionKind.REVIEWED: f"{name} marked as reviewed.",
    }[kind]


def _program(user, data, scope, kind, note):
    program_id = hierarchy._uuid(data["program"])
    program = Program.objects.select_for_update().filter(id=program_id).first() if program_id else None
    if program is None or not _visible(scope, program.workspace_id):
        raise DecisionError("No program you can see has that id.", 404)
    if not can_decide_program(user, program):
        raise DecisionError("Only the Program Lead, a workspace admin or a PMO admin can record this.", 403)
    if kind not in PROGRAM_KINDS:
        raise DecisionError(f"For a program, record one of: {_names(PROGRAM_KINDS)}.")

    now = timezone.now()
    changes = {}
    label = f"[{program.code}] {program.name}"
    if kind in PROGRAM_STATUS:
        new = PROGRAM_STATUS[kind]
        _check_status(data, kind, new)
        if program.status == new:
            raise DecisionError(f'{label} is already {new}. Record "reviewed" to note a review with no change.', 409)
        if kind == DecisionKind.DONE:
            _require_anchor_done(program)
        changes["status"] = [program.status, new]
        program.status = new
    elif kind == DecisionKind.RETARGET:
        if not data.get("target_date"):
            raise DecisionError("A retarget needs the new target_date.")
        day = _date(data["target_date"])
        if program.start_date and day < program.start_date:
            raise DecisionError(f"That's before the program starts ({program.start_date:%d %b %Y}).")
        if day == program.target_date:
            raise DecisionError(f"{label} already targets {day:%d %b %Y}.", 409)
        changes["target_date"] = [hierarchy._iso(program.target_date), day.isoformat()]
        program.target_date = day
    changes["last_reviewed_at"] = [hierarchy._iso(program.last_reviewed_at), now.isoformat()]
    program.last_reviewed_at = now
    program.save()

    decision = Decision.objects.create(
        workspace_id=program.workspace_id, program=program, kind=kind, note=note, changes=changes, decided_by=user
    )
    mode, running, missing, asked = None, 0, 0, True
    if kind in (DecisionKind.PAUSE, DecisionKind.KILL):
        mode = gate_mode(program.workspace_id)
        running, missing = _running("program", program.id, mode)
        if running:
            from . import guide

            # Fork addition: in a closed Portfolio the steward is quiet, so no card will follow
            asked = not guide._steward_quiet(program.workspace_id)
    return decision, _program_message(label, kind, program, mode, running, asked, missing)


def _require_anchor_done(program):
    """A program is done when its outcome happened, and the anchor item is how anyone knows that
    (audit §4 Part 3) — not when enough of its tasks closed."""
    anchor = (
        Issue.objects.filter(id=program.anchor_issue_id).select_related("state", "project").first()
        if program.anchor_issue_id
        else None
    )
    if anchor is None:
        raise DecisionError(
            "A program is done when its outcome happened, and its anchor item is how the PMO knows. "
            "This program has no anchor item yet: add one in the lead project, complete it, then record done."
        )
    group = anchor.state.group if anchor.state_id and anchor.state else None
    if group not in rules.DONE_GROUPS:
        state = anchor.state.name if anchor.state_id and anchor.state else "open"
        raise DecisionError(
            f'Its anchor {anchor.project.identifier}-{anchor.sequence_id} ("{anchor.name}") is still {state}. '
            "A program is done when its outcome happened: complete the anchor first, then record done."
        )


def _program_message(label, kind, program, mode=None, running=0, asked=True, missing=0):
    if kind == DecisionKind.PAUSE:
        return f"{label} is paused. " + _new_work(
            mode, "the Program Lead", "in its projects", " until it's resumed", running, asked, missing
        )
    if kind == DecisionKind.KILL:
        return f"{label} is cancelled. " + _new_work(
            mode, "the Program Lead", "in its projects", running=running, asked=asked, missing=missing
        )
    return {
        DecisionKind.START: f"{label} is active.",
        DecisionKind.RESUME: f"{label} is active again.",
        DecisionKind.DONE: f"{label} is done: its outcome happened.",
        DecisionKind.RETARGET: f"{label} now targets {program.target_date:%d %b %Y}." if program.target_date else "",
        DecisionKind.REALLOCATE: f"Reallocation recorded for {label}.",
        DecisionKind.REVIEWED: f"{label} marked as reviewed.",
    }[kind]


def _project(user, data, scope, kind, note):
    project_id = hierarchy._uuid(data["project"])
    project = Project.objects.filter(id=project_id).select_related("workspace").first() if project_id else None
    if project is None or not _project_visible(scope, project):
        raise DecisionError("No project you can see has that id.", 404)
    if not can_decide_project(user, project):
        raise DecisionError("Only the project's lead, an admin or a PMO admin can record this.", 403)
    if kind not in PROJECT_KINDS:
        raise DecisionError(
            f"For a project, record one of: {_names(PROJECT_KINDS)}. Archive or close a project in Plane itself."
        )
    changes = {}
    if kind == DecisionKind.RETARGET:
        if not data.get("target_date"):
            raise DecisionError("A retarget needs the new target_date.")
        profile = ProjectProfile.objects.select_for_update().filter(project=project).first()
        if profile is None:
            raise DecisionError(
                f"{project.name} isn't classified yet: say whether it's a finite Project or an Ops Desk first."
            )
        day = _date(data["target_date"])
        if profile.start_date and day < profile.start_date:
            raise DecisionError(f"That's before the project starts ({profile.start_date:%d %b %Y}).")
        changes["target_date"] = [hierarchy._iso(profile.target_date), day.isoformat()]
        profile.target_date = day
        profile.save(update_fields=["target_date", "updated_at"])
    decision = Decision.objects.create(
        workspace_id=project.workspace_id, project=project, kind=kind, note=note, changes=changes, decided_by=user
    )
    message = {
        DecisionKind.RETARGET: f"{project.name} now ends {data.get('target_date')}.",
        DecisionKind.REALLOCATE: f"Reallocation recorded for {project.name}.",
        DecisionKind.REVIEWED: f"{project.name} marked as reviewed.",
    }[kind]
    return decision, message


def serialize(decision, admin=True):
    """A Decision (model instance, with workspace/program/project/decided_by loaded) as JSON.
    admin: whether the reader is a PMO admin; for anyone else the changes that name other
    workspaces are left out (hierarchy.decision_changes)."""
    by = decision.decided_by
    return {
        "id": str(decision.id),
        "kind": decision.kind,
        "note": decision.note,
        "changes": hierarchy.decision_changes(decision.changes, admin),
        "decided_by": (
            {
                "id": str(by.id),
                "name": hierarchy.person_name(
                    {"display_name": by.display_name, "first_name": by.first_name, "last_name": by.last_name}
                ),
            }
            if by
            else None
        ),
        "created_at": hierarchy._iso(decision.created_at),
        "workspace": {
            "id": str(decision.workspace_id),
            "slug": decision.workspace.slug,
            "name": decision.workspace.name,
        },
        "program": (
            {"id": str(decision.program_id), "code": decision.program.code, "name": decision.program.name}
            if decision.program_id
            else None
        ),
        "project": (
            {"id": str(decision.project_id), "name": decision.project.name, "identifier": decision.project.identifier}
            if decision.project_id
            else None
        ),
    }


def recent(scope, workspace_slug=None, program_id=None, limit=50):
    """Recent decisions the caller may see, newest first. ?workspace narrows to a workspace and the
    duplicates folded into it; ?program to one program. A decision about a project is shown only
    to people who may read that project's work."""
    qs = Decision.objects.select_related("workspace", "program", "project", "decided_by").order_by("-created_at")
    ids = scope.get("workspace_ids")
    if ids is not None:
        qs = qs.filter(workspace_id__in=ids)
    project_ids = scope.get("project_ids")
    if project_ids is not None:
        qs = qs.filter(Q(project_id__isnull=True) | Q(project_id__in=project_ids))
    if workspace_slug:
        workspace_id = Workspace.objects.filter(slug=workspace_slug).values_list("id", flat=True).first()
        if workspace_id is None or not _visible(scope, workspace_id):
            raise DecisionError("No workspace you can see has that address.", 404)
        folded = PortfolioProfile.objects.filter(merged_into_id=workspace_id).values_list("workspace_id", flat=True)
        qs = qs.filter(workspace_id__in=[workspace_id, *folded])
    if program_id:
        qs = qs.filter(program_id=hierarchy._uuid(program_id))
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 50
    admin = bool(scope.get("admin"))
    return [serialize(d, admin=admin) for d in qs[:limit]]
