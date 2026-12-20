# Fork addition: a small world for testing the hierarchy rollup, cycle sync and review decisions
# (plane/pmo/hierarchy.py, plane/pmo/decisions.py) and their endpoints.
#
# Plain builder functions, not fixtures, so the unit tests and the endpoint tests share them
# without a conftest that other test packages would also pick up. Names are generic on purpose
# (Acme, Nova, Orchid, "Alex Lead"): this repository is public.
import datetime
from unittest import mock

from django.utils import timezone

from plane.db.models import (
    Cycle,
    Estimate,
    EstimatePoint,
    Issue,
    IssueAssignee,
    IssueRelation,
    PortfolioProfile,
    Program,
    ProgramProject,
    Project,
    ProjectMember,
    ProjectProfile,
    State,
    User,
    Workspace,
    WorkspaceMember,
)
from plane.license.models import Instance, InstanceAdmin
from plane.utils.timezone_converter import convert_to_utc

GROUPS = (
    ("Backlog", "backlog"),
    ("Todo", "unstarted"),
    ("In Progress", "started"),
    ("Done", "completed"),
    ("Cancelled", "cancelled"),
)


class Quiet:
    """Stands in for the Celery queues writes reach: the guide's moments, Plane's activity
    pipeline and the soft-delete cascade. Tests have no worker; calls are collected instead."""

    def __init__(self):
        self.moments = []
        self._patches = [
            mock.patch(
                "plane.bgtasks.pmo_guide_task.pmo_guide.apply_async",
                side_effect=lambda args=None, **kw: self.moments.append(list(args or [])),
            ),
            mock.patch("plane.bgtasks.issue_activities_task.issue_activity.delay"),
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


def make_admin(user):
    instance = Instance.objects.first() or Instance.objects.create(
        instance_name="PMO test",
        instance_id="pmo-test-instance",
        current_version="0.0.0",
        last_checked_at=timezone.now(),
    )
    InstanceAdmin.objects.create(user=user, instance=instance, role=20)
    return user


def space(creator, slug="acme", name="Acme", kind="portfolio", **profile):
    """A workspace its creator administers, with a portfolio profile unless kind is None.
    profile: PortfolioProfile fields (owner, status, merged_into, ...)."""
    workspace = Workspace.objects.create(name=name, slug=slug, owner=creator)
    WorkspaceMember.objects.create(workspace=workspace, member=creator, role=20)
    if kind:
        PortfolioProfile.objects.create(workspace=workspace, kind=kind, **profile)
    return workspace


def join(workspace, user, role=15):
    return WorkspaceMember.objects.create(workspace=workspace, member=user, role=role)


def project(workspace, name, identifier, lead=None, kind="project", tz="UTC", members=(), **profile):
    created = Project.objects.create(
        name=name, identifier=identifier, workspace=workspace, project_lead=lead, timezone=tz
    )
    for label, group in GROUPS:
        State.objects.create(
            name=label, group=group, project=created, workspace=workspace, color="#000", default=group == "backlog"
        )
    for user in {u for u in [lead, *members] if u}:
        ProjectMember.objects.create(project=created, workspace=workspace, member=user, role=20, is_active=True)
    if kind:
        today = timezone.localdate()
        defaults = {
            "start_date": today - datetime.timedelta(days=7),
            "target_date": today + datetime.timedelta(days=30),
            "deliverable": "A thing that exists",
        }
        if kind == "project":
            defaults.update(profile)
        else:
            defaults = profile
        ProjectProfile.objects.create(project=created, kind=kind, **defaults)
    return created


def state(target, group):
    return State.objects.get(project=target, group=group)


def hours_point(target, value):
    estimate = Estimate.objects.filter(project=target, name="Hours").first() or Estimate.objects.create(
        project=target, name="Hours", type="points", last_used=True
    )
    return EstimatePoint.objects.create(
        estimate=estimate, project=target, workspace=target.workspace, key=int(float(value)), value=str(value)
    )


def item(target, name, group="unstarted", owners=(), due=None, hours=None, silent_days=None):
    issue = Issue.objects.create(
        name=name,
        project=target,
        workspace=target.workspace,
        state=state(target, group),
        target_date=due,
        estimate_point=hours_point(target, hours) if hours is not None else None,
    )
    for owner in owners:
        IssueAssignee.objects.create(issue=issue, assignee=owner, project=target, workspace=target.workspace)
    if silent_days is not None:
        Issue.objects.filter(pk=issue.pk).update(updated_at=timezone.now() - datetime.timedelta(days=silent_days))
        issue.refresh_from_db()
    return issue


def cycle(target, owner, start, end, name, archived=False):
    """A cycle on local calendar dates, stored the way Plane's cycle serializer stores them."""
    return Cycle.objects.create(
        name=name,
        project=target,
        workspace=target.workspace,
        start_date=convert_to_utc(date=str(start), project_id=target.id, is_start_date=True),
        end_date=convert_to_utc(date=str(end), project_id=target.id),
        owned_by=owner,
        archived_at=timezone.now() if archived else None,
    )


def program(workspace, code, projects, lead_project=None, anchor=None, owner=None, **fields):
    defaults = {
        "name": f"{code} launch",
        "outcome_metric": "First booking confirmed",
        "target_date": timezone.localdate() + datetime.timedelta(days=60),
    }
    defaults.update(fields)
    created = Program.objects.create(
        workspace=workspace,
        code=code,
        owner=owner,
        lead_project=lead_project,
        anchor_issue=anchor,
        **defaults,
    )
    for member in projects:
        ProgramProject.objects.create(program=created, project=member)
    return created


def relate(issue, related_issue, relation_type="blocked_by"):
    """Stored the way Plane stores it: the row reads "issue <relation_type> related_issue"."""
    return IssueRelation.objects.create(
        issue=issue,
        related_issue=related_issue,
        relation_type=relation_type,
        project=issue.project,
        workspace=issue.workspace,
    )
