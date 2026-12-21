# Fork addition: who should hear about a gap that the person doing the work cannot fix.
#
# Owner and due-date gaps belong to the item's owner (or the project lead). Placement gaps do not:
# a worker cannot resume a paused Portfolio, restart a paused Program, or move an item out of the
# intake workspace. Sending them those cards only teaches people to ignore the PMO, so both the
# guide (at the moment of acting) and the nightly steward route placement-only gaps here, to the
# person who can settle them.
from plane.db.models import ProgramProject, WorkspaceMember
from plane.db.models.pmo import PortfolioProfile, PortfolioStatus, ProgramStatus

from . import rules

ADMIN_ROLE = 20
_UNSET = object()
PLACEMENT = (rules.NOT_ACTIVE, rules.NOT_IN_PORTFOLIO, rules.MERGED_DUPLICATE)


def placement_only(codes):
    """True when every gap is about where the work sits, none about owner or due date."""
    codes = set(codes)
    return bool(codes) and codes <= set(PLACEMENT)


def _active_in(user_id, workspace_id):
    return bool(user_id) and WorkspaceMember.objects.filter(
        workspace_id=workspace_id, member_id=user_id, is_active=True
    ).exists()


def workspace_admin(workspace_id):
    """The workspace's longest-standing active admin, else its owner if still a member."""
    admin = (
        WorkspaceMember.objects.filter(workspace_id=workspace_id, is_active=True, role=ADMIN_ROLE)
        .order_by("created_at")
        .values_list("member_id", flat=True)
        .first()
    )
    if admin:
        return admin
    from plane.db.models import Workspace

    owner = Workspace.objects.filter(id=workspace_id).values_list("owner_id", flat=True).first()
    return owner if _active_in(owner, workspace_id) else None


def paused_only(codes):
    """True when the only gap is that the work's portfolio or program is paused or closed: the item
    itself is owned and dated. Work like that already under way is asked about once per pause, for
    the whole portfolio or program (steward_actions "paused_work"), not one card per item."""
    return set(codes) == {rules.NOT_ACTIVE}


def not_active_decider(workspace_id, program=None, profile=_UNSET):
    """Who decides about work in a paused or closed place: the Program Lead of a paused or cancelled
    program; else the owner of a portfolio that isn't active; else a workspace admin. Only people
    still active in the workspace in question. `profile`: the workspace's PortfolioProfile, when the
    caller already has it (None for none)."""
    if (
        program is not None
        and program.status in (ProgramStatus.PAUSED, ProgramStatus.CANCELLED)
        and _active_in(program.owner_id, program.workspace_id)
    ):
        return program.owner_id
    if profile is _UNSET:
        profile = PortfolioProfile.objects.filter(workspace_id=workspace_id).first()
    if profile and profile.status != PortfolioStatus.ACTIVE and _active_in(profile.owner_id, workspace_id):
        return profile.owner_id
    return workspace_admin(workspace_id)


def placement_decider(workspace_id, project_id, codes):
    """The person who can settle a placement gap, or None.

    - NOT_ACTIVE: the Program Lead of a paused or cancelled program; else the Portfolio owner of a
      paused, killed or archived portfolio; else a workspace admin.
    - MERGED_DUPLICATE: the owner of the canonical Portfolio the workspace was folded into; else an
      admin of either workspace.
    - NOT_IN_PORTFOLIO (personal, intake, template, unclassified): the workspace's Portfolio owner if
      it has one, else a workspace admin.
    Only people who are still active members of the workspace in question are returned.
    """
    codes = set(codes)
    profile = PortfolioProfile.objects.filter(workspace_id=workspace_id).first()
    if rules.NOT_ACTIVE in codes:
        program = None
        if project_id:
            link = (
                ProgramProject.objects.filter(project_id=project_id, program__deleted_at__isnull=True)
                .select_related("program")
                .first()
            )
            program = link.program if link else None
        return not_active_decider(workspace_id, program, profile)
    if rules.MERGED_DUPLICATE in codes and profile and profile.merged_into_id:
        target = PortfolioProfile.objects.filter(workspace_id=profile.merged_into_id).first()
        if target and _active_in(target.owner_id, profile.merged_into_id):
            return target.owner_id
        return workspace_admin(profile.merged_into_id) or workspace_admin(workspace_id)
    if profile and _active_in(profile.owner_id, workspace_id):
        return profile.owner_id
    return workspace_admin(workspace_id)
