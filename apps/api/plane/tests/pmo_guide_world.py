# Fork addition: a small world for testing the PMO guide's surfaces — the nudge endpoints the
# banner's guide cards call, and the Quest Board's "pmo_needs" chips (app/views/pmo_guide.py,
# app/views/backlog.py).
#
# Plain builder functions rather than fixtures, so the endpoint tests and the unit tests can share
# them without a conftest that other test packages would also pick up. Names are generic on
# purpose (Acme, Nova, "Alex Lead"): this repository is public.
import datetime
from unittest import mock

from django.utils import timezone

from plane.db.models import (
    Cycle,
    CycleIssue,
    Issue,
    IssueAssignee,
    PortfolioProfile,
    Project,
    ProjectMember,
    State,
    User,
    Workspace,
    WorkspaceMember,
)

GROUPS = (("Backlog", "backlog"), ("Todo", "unstarted"), ("In Progress", "started"), ("Done", "completed"))


class Quiet:
    """Stands in for the Celery queues the guide and Plane's activity pipeline write to.

    guide.later() queues a moment with pmo_guide.apply_async; an item's history goes through
    issue_activity.delay; a soft delete queues soft_delete_related_objects.delay. Tests have no
    worker, so each call is collected here instead, to be asserted on (or run by hand).
    """

    def __init__(self):
        self.moments = []
        self.activities = []
        self._patches = [
            mock.patch(
                "plane.bgtasks.pmo_guide_task.pmo_guide.apply_async",
                side_effect=lambda args=None, **kw: self.moments.append(list(args or [])),
            ),
            mock.patch(
                "plane.bgtasks.issue_activities_task.issue_activity.delay",
                side_effect=lambda *a, **kw: self.activities.append(kw),
            ),
            mock.patch("plane.bgtasks.deletion_task.soft_delete_related_objects.delay"),
        ]

    def __enter__(self):
        for patch in self._patches:
            patch.start()
        return self

    def __exit__(self, *exc):
        for patch in reversed(self._patches):
            patch.stop()
        return False


def person(handle, first_name=None):
    return User.objects.create(
        email=f"{handle}@example.com",
        username=handle,
        first_name=first_name or handle.title(),
        display_name=handle,
    )


def workspace(owner, slug="acme", name="Acme", kind="portfolio", mode="guide", **profile):
    space = Workspace.objects.create(name=name, slug=slug, owner=owner)
    WorkspaceMember.objects.create(workspace=space, member=owner, role=20)
    if kind:
        PortfolioProfile.objects.create(workspace=space, kind=kind, work_gate=mode, **profile)
    return space


def join_workspace(space, user, role=15):
    return WorkspaceMember.objects.create(workspace=space, member=user, role=role)


def project(space, lead, identifier="ACM", name=None, members=(), guests=()):
    built = Project.objects.create(
        name=name or f"Project {identifier}",
        identifier=identifier,
        workspace=space,
        created_by=lead,
        project_lead=lead,
    )
    ProjectMember.objects.create(project=built, member=lead, role=20, is_active=True)
    for user in members:
        ProjectMember.objects.create(project=built, member=user, role=15, is_active=True)
    for user in guests:
        ProjectMember.objects.create(project=built, member=user, role=5, is_active=True)
    built.states = {
        group: State.objects.create(
            project=built, workspace=space, name=label, group=group, color="#000", default=group == "backlog"
        )
        for label, group in GROUPS
    }
    return built


def item(proj, group="started", owners=(), due=None, name="Write the brief", start=None):
    issue = Issue.objects.create(
        name=name,
        project=proj,
        workspace=proj.workspace,
        state=proj.states[group],
        target_date=due,
        start_date=start,
    )
    for owner in owners:
        IssueAssignee.objects.create(issue=issue, assignee=owner, project=proj, workspace=proj.workspace)
    return Issue.issue_objects.select_related("project", "workspace", "state").get(pk=issue.pk)


def live_cycle(proj, owner, days_left=6, name="AC-S1"):
    now = timezone.now()
    return Cycle.objects.create(
        name=name,
        project=proj,
        workspace=proj.workspace,
        owned_by=owner,
        start_date=now - datetime.timedelta(days=1),
        end_date=now + datetime.timedelta(days=days_left),
    )


def add_to_cycle(cycle, issue):
    return CycleIssue.objects.create(cycle=cycle, issue=issue, project=cycle.project, workspace=cycle.workspace)


def age(nudge, seconds=None):
    """Make a nudge look last checked `seconds` ago, so the next poll re-checks it.

    The default is just past the guide's re-check interval, whatever that is set to.
    """
    if seconds is None:
        from plane.pmo import guide

        seconds = guide.RECHECK_AFTER.total_seconds() + 60
    type(nudge).objects.filter(pk=nudge.pk).update(updated_at=timezone.now() - datetime.timedelta(seconds=seconds))
