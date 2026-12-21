# Fork addition: the "No Orphan Work" gate and the guide, driven through Plane's real write
# paths (plane/pmo/gate.py, guide.py, signals.py).
#
# The guide runs a moment a few seconds after a write commits, in the worker. Here the queueing
# is captured (guide_calls) and the moments are run by hand afterwards (run_guide), which is the
# same order of events as production: the request finishes, then the guide reads what it wrote.
import datetime
import json

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from plane.db.models import (
    Cycle,
    CycleIssue,
    Issue,
    IssueAssignee,
    Notification,
    Nudge,
    PortfolioProfile,
    Program,
    ProgramProject,
    Project,
    ProjectMember,
    State,
    User,
    Workspace,
    WorkspaceMember,
)
from plane.pmo import guide, rules

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def web_url(settings):
    # Plane's own views build activity links from this; the test settings leave it unset.
    settings.WEB_URL = "http://localhost"


@pytest.fixture
def guide_calls(monkeypatch):
    calls = []
    from plane.bgtasks import pmo_guide_task

    monkeypatch.setattr(
        pmo_guide_task.pmo_guide, "apply_async", lambda args=None, countdown=None, **kw: calls.append(list(args))
    )
    return calls


def run_guide(calls):
    while calls:
        guide.run_moment(*calls.pop(0))


@pytest.fixture
def mate(db, workspace):
    user = User.objects.create(email="mate@example.com", username="mate", first_name="Sam", display_name="sam")
    WorkspaceMember.objects.create(workspace=workspace, member=user, role=15)
    return user


def make_project(workspace, lead, members=(), identifier="ACM", default_group="backlog"):
    project = Project.objects.create(
        name=f"Project {identifier}", identifier=identifier, workspace=workspace, created_by=lead, project_lead=lead
    )
    ProjectMember.objects.create(project=project, member=lead, role=20, is_active=True)
    for member in members:
        ProjectMember.objects.create(project=project, member=member, role=15, is_active=True)
    states = {}
    groups = (("Backlog", "backlog"), ("Todo", "unstarted"), ("In Progress", "started"), ("Done", "completed"))
    for name, group in groups:
        states[group] = State.objects.create(
            project=project, workspace=workspace, name=name, group=group, color="#000", default=group == default_group
        )
    project.states = states
    return project


@pytest.fixture
def project(workspace, create_user, mate):
    return make_project(workspace, create_user, members=[mate])


def portfolio(workspace, mode="guide", **extra):
    kind = extra.pop("kind", "portfolio")
    return PortfolioProfile.objects.create(workspace=workspace, kind=kind, work_gate=mode, **extra)


def item(project, state="unstarted", owners=(), due=None, name="Write the brief"):
    issue = Issue.objects.create(
        name=name, project=project, workspace=project.workspace, state=project.states[state], target_date=due
    )
    for owner in owners:
        IssueAssignee.objects.create(issue=issue, assignee=owner, project=project, workspace=project.workspace)
    return issue


def live_cycle(project, owner, days=7, name="AC-S1"):
    now = timezone.now()
    return Cycle.objects.create(
        name=name,
        project=project,
        workspace=project.workspace,
        owned_by=owner,
        start_date=now - datetime.timedelta(days=1),
        end_date=now + datetime.timedelta(days=days),
    )


def issue_url(project, issue=None):
    base = f"/api/workspaces/{project.workspace.slug}/projects/{project.id}/issues/"
    return f"{base}{issue.id}/" if issue else base


def owners_of(issue):
    return set(IssueAssignee.objects.filter(issue=issue).values_list("assignee_id", flat=True))


def open_nudges(user, kind=None):
    qs = Nudge.objects.filter(user=user, resolved_at__isnull=True, dismissed_at__isnull=True)
    return qs.filter(kind=kind) if kind else qs


TOMORROW = (timezone.localdate() + datetime.timedelta(days=1)).isoformat()


# ---------------------------------------------------------------------------------------
# guide (the default): nothing refused, safe gaps filled, the rest asked for
# ---------------------------------------------------------------------------------------
class TestGuideMode:
    def test_starting_an_unowned_item_makes_the_starter_its_owner_and_asks_for_a_due_date(
        self, session_client, create_user, workspace, project, guide_calls, django_capture_on_commit_callbacks
    ):
        portfolio(workspace, "guide")
        issue = item(project)
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.patch(
                issue_url(project, issue), {"state_id": str(project.states["started"].id)}, format="json"
            )
        assert response.status_code == 204, response.content
        assert guide_calls == [["item_started", str(issue.id), str(create_user.id), False]]

        run_guide(guide_calls)
        assert owners_of(issue) == {create_user.id}
        autofix = open_nudges(create_user, "autofix").get()
        assert autofix.title == f"ACM-{issue.sequence_id} is yours now"
        gate_nudge = open_nudges(create_user, "gate").get()
        assert "it has no due date" in gate_nudge.message
        assert [a["id"] for a in gate_nudge.actions].count("set_due") >= 2

    def test_gate_nudge_resolves_itself_when_the_gap_is_fixed_anywhere(self, create_user, workspace, project):
        portfolio(workspace, "guide")
        issue = item(project, "started", owners=[create_user])
        nudge = guide.raise_gate_nudge(issue)
        assert nudge.user_id == create_user.id
        shown, total = guide.open_nudges(create_user)
        assert total == 1
        Issue.objects.filter(pk=issue.pk).update(target_date=timezone.localdate())
        shown, total = guide.open_nudges(create_user)
        assert total == 0
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None

    def test_dismissed_nudge_is_not_raised_again_during_the_snooze(self, create_user, workspace, project):
        portfolio(workspace, "guide")
        issue = item(project, "started", owners=[create_user])
        guide.dismiss(guide.raise_gate_nudge(issue))
        assert guide.raise_gate_nudge(issue) is None
        # an explicit ask (someone is acting on it now) still comes through
        assert guide.raise_gate_nudge(issue, respect_snooze=False) is not None

    def test_edit_that_removes_the_only_owner_of_active_work_is_flagged_to_the_editor(
        self, session_client, create_user, workspace, project, mate, guide_calls, django_capture_on_commit_callbacks
    ):
        portfolio(workspace, "guide")
        issue = item(project, "started", owners=[mate], due=timezone.localdate())
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.patch(issue_url(project, issue), {"assignee_ids": []}, format="json")
        assert response.status_code == 204
        assert guide_calls and guide_calls[0][0] == "item_edited"
        run_guide(guide_calls)
        assert "nobody owns it" in open_nudges(create_user, "gate").get().message

    def test_unrelated_edit_queues_nothing(
        self, session_client, workspace, project, create_user, guide_calls, django_capture_on_commit_callbacks
    ):
        portfolio(workspace, "guide")
        issue = item(project, "started", owners=[create_user])
        with django_capture_on_commit_callbacks(execute=True):
            session_client.patch(issue_url(project, issue), {"name": "Renamed"}, format="json")
        assert guide_calls == []

    def test_items_put_in_a_cycle_get_its_last_day_and_a_batch_gets_one_summary(
        self, create_user, workspace, project, mate
    ):
        portfolio(workspace, "guide")
        cycle = live_cycle(project, create_user)
        items = [item(project, name=f"Task {n}") for n in range(5)]
        for issue in items:
            CycleIssue.objects.create(cycle=cycle, issue=issue, project=project, workspace=workspace)
        guide.on_items_entered_cycle([str(i.id) for i in items], str(cycle.id), str(create_user.id), False)

        last_day = guide.cycle_last_day(cycle)
        assert set(Issue.objects.filter(id__in=[i.id for i in items]).values_list("target_date", flat=True)) == {
            last_day
        }
        # all five still lack an owner: one summary for the planner, not five cards
        assert open_nudges(create_user, "gate").count() == 0
        summary = open_nudges(create_user, "cycle_gaps").get()
        assert summary.title == f"5 items in {cycle.name} can't count yet"
        assert open_nudges(create_user, "autofix").get().title.startswith("Due ")
        # the project isn't classified yet: its lead (the planner here) is asked at the same moment
        assert open_nudges(create_user, "classify_project").exists()
        # once owned, the summary resolves itself
        for issue in items:
            IssueAssignee.objects.create(issue=issue, assignee=mate, project=project, workspace=workspace)
        shown, _ = guide.open_nudges(create_user)
        assert "cycle_gaps" not in {n.kind for n in shown}

    def test_seeded_project_without_an_actor_asks_nobody(self, workspace, create_user, guide_calls):
        make_project(workspace, create_user, identifier="SEED")
        assert guide_calls == []

    def test_a_failing_guide_never_fails_the_write(
        self, session_client, workspace, project, monkeypatch, django_capture_on_commit_callbacks
    ):
        portfolio(workspace, "guide")
        issue = item(project)

        def boom(*args, **kwargs):
            raise RuntimeError("guide is down")

        monkeypatch.setattr(guide, "later", boom)
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.patch(
                issue_url(project, issue), {"state_id": str(project.states["started"].id)}, format="json"
            )
        assert response.status_code == 204
        issue.refresh_from_db()
        assert issue.state.group == "started"

    def test_off_mode_does_nothing(self, create_user, workspace, project):
        portfolio(workspace, "off")
        issue = item(project, "started", owners=[create_user])
        assert guide.raise_gate_nudge(issue) is None
        guide.on_item_started(str(issue.id), str(create_user.id), False)
        assert not Nudge.objects.exists()


# ---------------------------------------------------------------------------------------
# enforce: refuse what can't be filled, and say exactly why
# ---------------------------------------------------------------------------------------
class TestEnforceMode:
    def test_starting_without_a_due_date_is_refused_with_the_reason_and_a_nudge(
        self, session_client, create_user, workspace, project
    ):
        portfolio(workspace, "enforce")
        issue = item(project, owners=[create_user])
        response = session_client.patch(
            issue_url(project, issue), {"state_id": str(project.states["started"].id)}, format="json"
        )
        assert response.status_code == 400
        body = response.json()
        assert "it has no due date" in json.dumps(body["error"])
        assert body["pmo_gate"] == [rules.NO_DUE_DATE]
        issue.refresh_from_db()
        assert issue.state.group == "unstarted"
        # Plane's UI will only say "failed": the banner explains it
        assert "no due date" in open_nudges(create_user, "refused").get().message

    def test_member_starting_an_unowned_dated_item_is_let_through_and_becomes_owner(
        self, session_client, create_user, workspace, project, guide_calls, django_capture_on_commit_callbacks
    ):
        portfolio(workspace, "enforce")
        issue = item(project, due=timezone.localdate())
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.patch(
                issue_url(project, issue), {"state_id": str(project.states["started"].id)}, format="json"
            )
        assert response.status_code == 204, response.content
        run_guide(guide_calls)
        assert owners_of(issue) == {create_user.id}

    def test_api_key_start_of_an_unowned_item_is_refused(self, api_key_client, workspace, project):
        portfolio(workspace, "enforce")
        issue = item(project, due=timezone.localdate())
        url = f"/api/v1/workspaces/{workspace.slug}/projects/{project.id}/issues/{issue.id}/"
        response = api_key_client.patch(url, {"state": str(project.states["started"].id)}, format="json")
        assert response.status_code == 400, response.content
        assert "nobody owns it" in json.dumps(response.json())

    @pytest.mark.parametrize(
        "change, reason",
        [
            ({"assignee_ids": []}, "nobody owns it"),
            ({"target_date": None}, "no due date"),
        ],
    )
    def test_active_work_cannot_lose_its_owner_or_due_date(
        self, session_client, create_user, workspace, project, change, reason
    ):
        portfolio(workspace, "enforce")
        issue = item(project, "started", owners=[create_user], due=timezone.localdate())
        response = session_client.patch(issue_url(project, issue), change, format="json")
        assert response.status_code == 400
        assert reason in json.dumps(response.json())
        assert "can't lose that" in json.dumps(response.json())

    def test_unowned_active_work_cannot_be_given_two_owners_at_once(
        self, session_client, create_user, mate, workspace, project
    ):
        portfolio(workspace, "enforce")
        issue = item(project, "started", due=timezone.localdate())
        response = session_client.patch(
            issue_url(project, issue), {"assignee_ids": [str(create_user.id), str(mate.id)]}, format="json"
        )
        assert response.status_code == 400
        assert "2 owners" in json.dumps(response.json())

    def test_legacy_gap_does_not_block_other_edits(self, session_client, create_user, mate, workspace, project):
        portfolio(workspace, "enforce")
        issue = item(project, "started", owners=[create_user])  # already lacks a due date
        assert session_client.patch(issue_url(project, issue), {"name": "x"}, format="json").status_code == 204
        handover = session_client.patch(issue_url(project, issue), {"assignee_ids": [str(mate.id)]}, format="json")
        assert handover.status_code == 204, handover.content
        assert owners_of(issue) == {mate.id}

    def test_create_straight_into_progress(self, session_client, create_user, workspace, project):
        portfolio(workspace, "enforce")
        started = str(project.states["started"].id)
        refused = session_client.post(issue_url(project), {"name": "No date", "state_id": started}, format="json")
        assert refused.status_code == 400
        assert not Issue.objects.filter(name="No date").exists()
        ok = session_client.post(
            issue_url(project),
            {"name": "Dated", "state_id": started, "target_date": TOMORROW, "assignee_ids": [str(create_user.id)]},
            format="json",
        )
        assert ok.status_code == 201, ok.content

    def test_create_without_a_state_is_judged_by_the_default_state(self, session_client, workspace, create_user):
        portfolio(workspace, "enforce")
        project = make_project(workspace, create_user, identifier="DEF", default_group="started")
        response = session_client.post(issue_url(project), {"name": "Implicitly started"}, format="json")
        assert response.status_code == 400
        assert "no due date" in json.dumps(response.json())

    def test_cycle_add_is_all_or_nothing_and_lists_each_item(self, session_client, create_user, workspace, project):
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        owned = item(project, owners=[create_user], name="Owned")
        orphan = item(project, name="Orphan")
        url = f"/api/workspaces/{workspace.slug}/projects/{project.id}/cycles/{cycle.id}/cycle-issues/"
        response = session_client.post(url, {"issues": [str(owned.id), str(orphan.id)]}, format="json")
        assert response.status_code == 400
        assert f"ACM-{orphan.sequence_id}" in response.json()["error"]
        assert not CycleIssue.objects.filter(cycle=cycle).exists()

    def test_cycle_add_lets_an_undated_owned_item_in_and_dates_it(
        self, session_client, create_user, workspace, project, guide_calls, django_capture_on_commit_callbacks
    ):
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        owned = item(project, owners=[create_user])
        url = f"/api/workspaces/{workspace.slug}/projects/{project.id}/cycles/{cycle.id}/cycle-issues/"
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.post(url, {"issues": [str(owned.id)]}, format="json")
        assert response.status_code == 201, response.content
        assert guide_calls == [["items_entered_cycle", [str(owned.id)], str(cycle.id), str(create_user.id), False]]
        run_guide(guide_calls)
        owned.refresh_from_db()
        assert owned.target_date == guide.cycle_last_day(cycle)

    def test_public_api_cycle_add_is_gated(self, api_key_client, create_user, workspace, project):
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        orphan = item(project)
        url = f"/api/v1/workspaces/{workspace.slug}/projects/{project.id}/cycles/{cycle.id}/cycle-issues/"
        response = api_key_client.post(url, {"issues": [str(orphan.id)]}, format="json")
        assert response.status_code == 400
        assert response.json()["code"] == "PMO_ENTRY_GATE"

    def test_draft_cycle_and_done_items_are_not_gated(self, session_client, create_user, workspace, project):
        portfolio(workspace, "enforce")
        draft = Cycle.objects.create(name="Someday", project=project, workspace=workspace, owned_by=create_user)
        orphan = item(project)
        url = f"/api/workspaces/{workspace.slug}/projects/{project.id}/cycles/{draft.id}/cycle-issues/"
        assert session_client.post(url, {"issues": [str(orphan.id)]}, format="json").status_code == 201


class TestWhereWorkSits:
    def test_personal_workspace_may_start_but_not_commit_to_a_cycle(
        self, session_client, create_user, workspace, project
    ):
        portfolio(workspace, "enforce", kind="personal")
        issue = item(project, owners=[create_user], due=timezone.localdate())
        started = session_client.patch(
            issue_url(project, issue), {"state_id": str(project.states["started"].id)}, format="json"
        )
        assert started.status_code == 204
        cycle = live_cycle(project, create_user)
        other = item(project, owners=[create_user], due=timezone.localdate(), name="Other")
        url = f"/api/workspaces/{workspace.slug}/projects/{project.id}/cycles/{cycle.id}/cycle-issues/"
        response = session_client.post(url, {"issues": [str(other.id)]}, format="json")
        assert response.status_code == 400
        assert "personal workspace" in response.json()["error"]

    def test_merged_duplicate_points_new_work_to_the_canonical_portfolio(
        self, session_client, create_user, workspace, project
    ):
        canonical = Workspace.objects.create(name="Acme", slug="acme", owner=create_user)
        portfolio(canonical, "guide")
        portfolio(workspace, "enforce", merged_into=canonical)
        issue = item(project, owners=[create_user], due=timezone.localdate())
        response = session_client.patch(
            issue_url(project, issue), {"state_id": str(project.states["started"].id)}, format="json"
        )
        assert response.status_code == 400
        assert "folded into Acme" in json.dumps(response.json())

    def test_paused_portfolio_and_paused_program(self, session_client, create_user, workspace, project):
        profile = portfolio(workspace, "enforce", status="paused")
        issue = item(project, owners=[create_user], due=timezone.localdate())
        payload = {"state_id": str(project.states["started"].id)}
        response = session_client.patch(issue_url(project, issue), payload, format="json")
        assert "Portfolio is paused" in json.dumps(response.json())
        profile.status = "active"
        profile.save()
        program = Program.objects.create(workspace=workspace, code="AC", name="Launch", status="paused")
        ProgramProject.objects.create(program=program, project=project)
        response = session_client.patch(issue_url(project, issue), payload, format="json")
        assert "program is paused" in json.dumps(response.json())

    def test_unclassified_workspace_and_project_are_routed_to_whoever_can_classify(
        self, create_user, mate, workspace, project
    ):
        # no PortfolioProfile, no ProjectProfile; the starter is a plain member
        issue = item(project, "started", owners=[mate], due=timezone.localdate())
        guide.on_item_started(str(issue.id), str(mate.id), False)
        assert open_nudges(create_user, "classify_project").exists()  # the project lead
        assert open_nudges(create_user, "classify_workspace").exists()  # the workspace owner
        assert not open_nudges(mate).filter(kind__startswith="classify").exists()


# ---------------------------------------------------------------------------------------
# the buttons on a nudge
# ---------------------------------------------------------------------------------------
class TestActions:
    def test_assign_me_set_due_and_keep_only(self, create_user, mate, workspace, project):
        portfolio(workspace, "guide")
        issue = item(project, "started")
        nudge = guide.raise_gate_nudge(issue, receiver_id=create_user.id)
        assert guide.act(nudge, create_user, "assign_me") == f"ACM-{issue.sequence_id} is yours."
        due = next(a for a in nudge.actions if a["id"] == "set_due")
        nudge = open_nudges(create_user, "gate").get()
        guide.act(nudge, create_user, "set_due", due["value"])
        issue.refresh_from_db()
        assert issue.target_date.isoformat() == due["value"]
        assert not open_nudges(create_user, "gate").exists()

        IssueAssignee.objects.create(issue=issue, assignee=mate, project=project, workspace=workspace)
        nudge = guide.raise_gate_nudge(issue, receiver_id=create_user.id, respect_snooze=False)
        keep = [a for a in nudge.actions if a["id"] == "keep_only"]
        assert len(keep) == 2
        guide.act(nudge, create_user, "keep_only", str(mate.id))
        assert owners_of(issue) == {mate.id}

    def test_only_offered_values_and_own_nudges(self, create_user, mate, workspace, project):
        portfolio(workspace, "guide")
        issue = item(project, "started", owners=[create_user, mate], due=timezone.localdate())
        nudge = guide.raise_gate_nudge(issue, receiver_id=create_user.id)
        with pytest.raises(guide.ActionError):
            guide.act(nudge, create_user, "keep_only", "00000000-0000-0000-0000-000000000000")
        with pytest.raises(guide.ActionError) as err:
            guide.act(nudge, mate, "keep_only", str(mate.id))
        assert err.value.status == 403

    def test_non_member_cannot_change_work(self, create_user, workspace, project):
        portfolio(workspace, "guide")
        stranger = User.objects.create(email="x@example.com", username="x")
        issue = item(project, "started")
        nudge = guide.raise_nudge(
            stranger.id, f"gate:{issue.id}", "gate", "t", actions=[{"id": "assign_me", "label": "Assign to me"}],
            issue_id=issue.id,
        )
        with pytest.raises(guide.ActionError) as err:
            guide.act(nudge, stranger, "assign_me")
        assert err.value.status == 403

    def test_classifying_a_project_then_asks_for_its_setup(self, create_user, workspace, project):
        portfolio(workspace, "guide")
        nudge = guide.raise_classify_project(project, create_user.id)
        guide.act(nudge, create_user, "set_project_kind", "project")
        setup = open_nudges(create_user, "project_setup").get()
        assert "an end date" in setup.title and "a deliverable" in setup.title
        guide.act(
            setup, create_user, "set_project_setup",
            {"start_date": "2026-12-21", "target_date": "2027-01-03", "deliverable": "Signed-off launch plan"},
        )
        assert guide.open_nudges(create_user)[1] == 0

    def test_merge_is_for_pmo_admins_only(self, create_user, workspace):
        nudge = guide.raise_nudge(
            create_user.id, "duplicates:x", "duplicates", "t",
            actions=[{"id": "merge_into", "label": "Into Acme", "value": "11111111-1111-1111-1111-111111111111"}],
            workspace_id=workspace.id,
        )
        with pytest.raises(guide.ActionError) as err:
            guide.act(nudge, create_user, "merge_into", "11111111-1111-1111-1111-111111111111")
        assert err.value.status == 403


# ---------------------------------------------------------------------------------------
# the PMO's own commands, and the inbox
# ---------------------------------------------------------------------------------------
class TestCommandsAndInbox:
    def test_pmo_update_refuses_a_combined_change_that_leaves_a_gap(self, create_user, workspace, project):
        portfolio(workspace, "enforce")
        issue = item(project, owners=[create_user])
        payload = {"ref": f"ACM-{issue.sequence_id}", "workspace": workspace.slug, "state": "In Progress"}
        with pytest.raises(CommandError) as err:
            call_command("pmo_update", kind="work_item", payload=json.dumps(payload))
        assert "no due date" in str(err.value)
        issue.refresh_from_db()
        assert issue.state.group == "unstarted"
        # the same change with a due date goes through
        payload["target_date"] = TOMORROW
        call_command("pmo_update", kind="work_item", payload=json.dumps(payload))
        issue.refresh_from_db()
        assert issue.state.group == "started"

    def test_pmo_create_refuses_an_orphan_straight_into_a_cycle(self, create_user, workspace, project):
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        payload = {
            "workspace": workspace.slug,
            "project_id": str(project.id),
            "name": "Orphan",
            "cycle_id": str(cycle.id),
        }
        with pytest.raises(CommandError) as err:
            call_command("pmo_create", kind="work_item", payload=json.dumps(payload))
        assert "nobody owns it" in str(err.value)
        assert not Issue.objects.filter(name="Orphan").exists()

    def test_inbox_escalation_has_the_shape_plane_renders_and_posts_once(self, create_user, workspace, project):
        portfolio(workspace, "guide")
        issue = item(project, "started", owners=[create_user])
        nudge = guide.raise_gate_nudge(issue)
        assert guide.post_to_inbox(nudge) is True
        nudge.refresh_from_db()
        assert guide.post_to_inbox(nudge) is False
        note = Notification.objects.get(receiver=create_user)
        assert note.entity_name == "issue" and note.sender == "in_app:pmo:guide"
        assert note.data["issue"]["identifier"] == "ACM"
        assert note.data["issue_activity"]["field"] == "comment"
        assert "no due date" in note.message_stripped


class TestOtherDoors:
    def test_draft_conversion_into_a_cycle_is_refused_before_the_item_exists(
        self, session_client, create_user, workspace, project
    ):
        from plane.db.models import DraftIssue

        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        draft = DraftIssue.objects.create(name="From a draft", project=project, workspace=workspace)
        url = f"/api/workspaces/{workspace.slug}/draft-to-issue/{draft.id}/"
        response = session_client.post(url, {"name": "From a draft", "cycle_id": str(cycle.id)}, format="json")
        assert response.status_code == 400, response.content
        assert "nobody owns it" in response.json()["error"]
        assert not Issue.objects.filter(name="From a draft").exists()

    def test_end_of_cycle_transfer_is_never_refused_but_is_guided(
        self, session_client, create_user, workspace, project, guide_calls, django_capture_on_commit_callbacks
    ):
        portfolio(workspace, "enforce")
        now = timezone.now()
        ended = Cycle.objects.create(
            name="AC-S1", project=project, workspace=workspace, owned_by=create_user,
            start_date=now - datetime.timedelta(days=14), end_date=now - datetime.timedelta(days=1),
        )
        orphan = item(project)  # would be refused by an ordinary cycle add
        CycleIssue.objects.create(cycle=ended, issue=orphan, project=project, workspace=workspace)
        nxt = live_cycle(project, create_user, name="AC-S2")
        url = f"/api/workspaces/{workspace.slug}/projects/{project.id}/cycles/{ended.id}/transfer-issues/"
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.post(url, {"new_cycle_id": str(nxt.id)}, format="json")
        assert response.status_code == 200, response.content
        assert CycleIssue.objects.get(issue=orphan).cycle_id == nxt.id
        assert guide_calls == [["items_entered_cycle", [str(orphan.id)], str(nxt.id), str(create_user.id), False]]
        run_guide(guide_calls)
        orphan.refresh_from_db()
        assert orphan.target_date == guide.cycle_last_day(nxt)
        assert "nobody owns it" in open_nudges(create_user, "gate").get().message

    def test_public_api_create_counts_distinct_owners(self, api_key_client, create_user, mate, workspace, project):
        portfolio(workspace, "enforce")
        url = f"/api/v1/workspaces/{workspace.slug}/projects/{project.id}/issues/"
        started = str(project.states["started"].id)
        base = {"state": started, "target_date": TOMORROW}
        same_person_twice = api_key_client.post(
            url, {**base, "name": "Once", "assignees": [str(create_user.id), str(create_user.id)]}, format="json"
        )
        assert same_person_twice.status_code == 201, same_person_twice.content
        two_people = api_key_client.post(
            url, {**base, "name": "Twice", "assignees": [str(create_user.id), str(mate.id)]}, format="json"
        )
        assert two_people.status_code == 400
        assert "2 owners" in json.dumps(two_people.json())


# ---------------------------------------------------------------------------------------
# enforce, at the edges of active work (review fixes)
# ---------------------------------------------------------------------------------------
def cycle_add_url(project, cycle):
    return f"/api/workspaces/{project.workspace.slug}/projects/{project.id}/cycles/{cycle.id}/cycle-issues/"


class TestLeavingActiveWork:
    def test_moving_out_of_progress_and_unassigning_in_one_write_is_allowed(
        self, session_client, create_user, workspace, project
    ):
        # the refusal says "or move it out of progress first": doing both at once must work
        portfolio(workspace, "enforce")
        issue = item(project, "started", owners=[create_user], due=timezone.localdate())
        response = session_client.patch(
            issue_url(project, issue),
            {"state_id": str(project.states["unstarted"].id), "assignee_ids": []},
            format="json",
        )
        assert response.status_code == 204, response.content
        issue.refresh_from_db()
        assert issue.state.group == "unstarted"
        assert owners_of(issue) == set()

    def test_work_still_in_a_live_cycle_keeps_its_owner_and_is_told_how_to_leave(
        self, session_client, create_user, workspace, project
    ):
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        issue = item(project, "started", owners=[create_user], due=timezone.localdate())
        CycleIssue.objects.create(cycle=cycle, issue=issue, project=project, workspace=workspace)
        response = session_client.patch(
            issue_url(project, issue),
            {"state_id": str(project.states["unstarted"].id), "assignee_ids": []},
            format="json",
        )
        assert response.status_code == 400
        text = json.dumps(response.json())
        assert "nobody owns it" in text and "take it out of the cycle first" in text
        assert owners_of(issue) == {create_user.id}

    def test_pmo_update_can_take_work_out_of_progress_and_unassign_it_at_once(self, create_user, workspace, project):
        portfolio(workspace, "enforce")
        issue = item(project, "started", owners=[create_user], due=timezone.localdate())
        payload = {"ref": f"ACM-{issue.sequence_id}", "workspace": workspace.slug, "state": "Todo", "assignees": []}
        call_command("pmo_update", kind="work_item", payload=json.dumps(payload))
        issue.refresh_from_db()
        assert issue.state.group == "unstarted"
        assert owners_of(issue) == set()

    def test_pmo_update_still_keeps_an_owner_on_work_that_stays_active(self, create_user, workspace, project):
        portfolio(workspace, "enforce")
        issue = item(project, "started", owners=[create_user], due=timezone.localdate())
        payload = {"ref": f"ACM-{issue.sequence_id}", "workspace": workspace.slug, "assignees": []}
        with pytest.raises(CommandError) as err:
            call_command("pmo_update", kind="work_item", payload=json.dumps(payload))
        assert "nobody owns it" in str(err.value) and "move it out of progress first" in str(err.value)


class TestHandingWorkOver:
    def test_web_reassignment_one_click_at_a_time(
        self, session_client, create_user, mate, workspace, project, guide_calls, django_capture_on_commit_callbacks
    ):
        # Plane's picker sends one request per click: add the new owner, then remove the old one
        portfolio(workspace, "enforce")
        issue = item(project, "started", owners=[create_user], due=timezone.localdate())
        with django_capture_on_commit_callbacks(execute=True):
            add = session_client.patch(
                issue_url(project, issue), {"assignee_ids": [str(create_user.id), str(mate.id)]}, format="json"
            )
        assert add.status_code == 204, add.content
        # the guide asks the person who made the edit which one keeps it
        run_guide(guide_calls)
        nudge = open_nudges(create_user, "gate").get()
        assert "2 owners" in nudge.message
        assert {a["value"] for a in nudge.actions if a["id"] == "keep_only"} == {str(create_user.id), str(mate.id)}
        handover = session_client.patch(issue_url(project, issue), {"assignee_ids": [str(mate.id)]}, format="json")
        assert handover.status_code == 204, handover.content
        assert owners_of(issue) == {mate.id}

    def test_removing_the_only_owner_is_still_refused(self, session_client, create_user, workspace, project):
        portfolio(workspace, "enforce")
        issue = item(project, "started", owners=[create_user], due=timezone.localdate())
        response = session_client.patch(issue_url(project, issue), {"assignee_ids": []}, format="json")
        assert response.status_code == 400
        assert "nobody owns it" in json.dumps(response.json())


class TestEnforceWithoutTheGuide:
    """Enforce lets the two safe gaps through only when the guide will really fill them."""

    @pytest.mark.parametrize("switch", ["PMO_GUIDE_ENABLED", "PMO_GUIDE_AUTOFIX"])
    def test_an_unowned_start_is_refused_when_nothing_will_assign_it(
        self, settings, switch, session_client, workspace, project
    ):
        setattr(settings, switch, False)
        portfolio(workspace, "enforce")
        issue = item(project, due=timezone.localdate())
        response = session_client.patch(
            issue_url(project, issue), {"state_id": str(project.states["started"].id)}, format="json"
        )
        assert response.status_code == 400, response.content
        assert "nobody owns it" in json.dumps(response.json())
        issue.refresh_from_db()
        assert issue.state.group == "unstarted"

    @pytest.mark.parametrize("switch", ["PMO_GUIDE_ENABLED", "PMO_GUIDE_AUTOFIX"])
    def test_undated_work_stays_out_of_cycles_when_nothing_will_date_it(
        self, settings, switch, session_client, create_user, workspace, project
    ):
        setattr(settings, switch, False)
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        owned = item(project, owners=[create_user])
        response = session_client.post(cycle_add_url(project, cycle), {"issues": [str(owned.id)]}, format="json")
        assert response.status_code == 400
        assert "no due date" in response.json()["error"]
        assert not CycleIssue.objects.filter(cycle=cycle).exists()

    def test_pmo_create_into_a_cycle_needs_a_date_when_the_guide_is_off(
        self, settings, create_user, workspace, project
    ):
        settings.PMO_GUIDE_ENABLED = False
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        payload = {
            "workspace": workspace.slug,
            "project_id": str(project.id),
            "name": "Undated",
            "assignees": [create_user.email],
            "cycle_id": str(cycle.id),
        }
        with pytest.raises(CommandError) as err:
            call_command("pmo_create", kind="work_item", payload=json.dumps(payload))
        assert "no due date" in str(err.value)
        assert not Issue.objects.filter(name="Undated").exists()

    def test_an_item_that_starts_after_the_cycle_ends_is_not_dated_so_not_waived(
        self, session_client, create_user, workspace, project
    ):
        # the guide never sets a due date before the start date, so it won't date this one
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user, days=3)
        late = item(project, owners=[create_user], name="Starts later")
        Issue.objects.filter(pk=late.pk).update(start_date=timezone.localdate() + datetime.timedelta(days=30))
        response = session_client.post(cycle_add_url(project, cycle), {"issues": [str(late.id)]}, format="json")
        assert response.status_code == 400
        assert "no due date" in response.json()["error"]


class TestStarterItems:
    """Plane's onboarding items, which the guide leaves alone. Enforce lets a gap through only on the
    promise that the guide fills it, so for these it must not: both sides ask gate.is_seed_item()."""

    SEED = "1. Create Projects 🎯"

    def test_an_unowned_starter_item_is_not_let_through_since_nothing_will_own_it(
        self, session_client, create_user, workspace, project, guide_calls, django_capture_on_commit_callbacks
    ):
        from plane.pmo import gate

        portfolio(workspace, "enforce")
        seed = item(project, due=timezone.localdate(), name=self.SEED)
        item(project, due=timezone.localdate(), name="2. Invite your team 🤜🤛")
        assert guide._is_seed(seed, create_user.id)  # the guide would leave it unowned
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.patch(
                issue_url(project, seed), {"state_id": str(project.states["started"].id)}, format="json"
            )
        assert response.status_code == 400, response.content
        assert "nobody owns it" in json.dumps(response.json())
        seed.refresh_from_db()
        assert seed.state.group == "unstarted" and not owners_of(seed)
        # once the project holds real work, the starter items are ordinary items: let through and owned
        item(project, name="Write the launch plan")
        assert not gate.is_seed_item(seed.name, project.id, seed.created_by_id, create_user.id)
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.patch(
                issue_url(project, seed), {"state_id": str(project.states["started"].id)}, format="json"
            )
        assert response.status_code == 204, response.content
        run_guide(guide_calls)
        assert owners_of(seed) == {create_user.id}

    def test_renaming_a_starter_item_as_it_starts_is_judged_by_its_new_name(
        self, session_client, create_user, workspace, project, guide_calls, django_capture_on_commit_callbacks
    ):
        portfolio(workspace, "enforce")
        seed = item(project, due=timezone.localdate(), name=self.SEED)
        payload = {"state_id": str(project.states["started"].id), "name": "Create the Acme projects"}
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.patch(issue_url(project, seed), payload, format="json")
        assert response.status_code == 204, response.content
        run_guide(guide_calls)
        assert owners_of(seed) == {create_user.id}

    def test_an_undated_starter_item_stays_out_of_a_cycle(self, session_client, create_user, workspace, project):
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        seed = item(project, owners=[create_user], name=self.SEED)
        response = session_client.post(cycle_add_url(project, cycle), {"issues": [str(seed.id)]}, format="json")
        assert response.status_code == 400
        assert "no due date" in response.json()["error"]
        assert not CycleIssue.objects.filter(cycle=cycle).exists()

    def test_pmo_create_of_a_starter_item_into_a_cycle_needs_a_date(self, create_user, workspace, project):
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        payload = {
            "workspace": workspace.slug,
            "project_id": str(project.id),
            "name": self.SEED,
            "assignees": [create_user.email],
            "cycle_id": str(cycle.id),
        }
        with pytest.raises(CommandError) as err:
            call_command("pmo_create", kind="work_item", payload=json.dumps(payload))
        assert "no due date" in str(err.value)
        assert not Issue.objects.filter(name=self.SEED).exists()

    def test_pmo_update_into_a_cycle_judges_the_starter_item_as_the_guide_will(self, create_user, workspace, project):
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        seed = item(project, owners=[create_user], name=self.SEED)
        payload = {"ref": f"ACM-{seed.sequence_id}", "workspace": workspace.slug, "cycle": cycle.name}
        with pytest.raises(CommandError) as err:
            call_command("pmo_update", kind="work_item", payload=json.dumps(payload))
        assert "no due date" in str(err.value)
        payload["name"] = "Create the Acme projects"  # no longer a starter item once renamed
        call_command("pmo_update", kind="work_item", payload=json.dumps(payload))
        assert CycleIssue.objects.filter(cycle=cycle, issue=seed).exists()

    def test_ordinary_items_cost_no_extra_query(
        self, monkeypatch, session_client, create_user, workspace, project, guide_calls
    ):
        from plane.pmo import gate

        def no(*args, **kwargs):
            raise AssertionError("an ordinary title must not look up the project's items")

        monkeypatch.setattr(gate, "starter_project", no)
        monkeypatch.setattr(gate, "bot_ids", no)
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        dated = item(project, due=timezone.localdate())
        response = session_client.patch(
            issue_url(project, dated), {"state_id": str(project.states["started"].id)}, format="json"
        )
        assert response.status_code == 204, response.content
        owned = item(project, owners=[create_user], name="Owned")
        response = session_client.post(cycle_add_url(project, cycle), {"issues": [str(owned.id)]}, format="json")
        assert response.status_code == 201, response.content


class TestNewItemsStraightIntoACycle:
    def test_pmo_create_counts_only_assignees_who_can_own_the_work(self, create_user, mate, workspace, project):
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        payload = {
            "workspace": workspace.slug,
            "project_id": str(project.id),
            "name": "Planned",
            "assignees": [mate.email],
            "target_date": TOMORROW,
            "cycle_id": str(cycle.id),
        }
        for change in ({"is_active": False}, {"is_active": True, "role": 5}):  # left the project; a guest
            ProjectMember.objects.filter(project=project, member=mate).update(**change)
            with pytest.raises(CommandError) as err:
                call_command("pmo_create", kind="work_item", payload=json.dumps(payload))
            assert "nobody owns it" in str(err.value)
            assert "sam can't own work in Project ACM yet" in str(err.value)
            assert not Issue.objects.filter(name="Planned").exists()
        # nobody was quietly let back in or promoted
        assert ProjectMember.objects.get(project=project, member=mate).role == 5
        ProjectMember.objects.filter(project=project, member=mate).update(role=15)
        call_command("pmo_create", kind="work_item", payload=json.dumps(payload))
        created = Issue.objects.get(name="Planned")
        assert CycleIssue.objects.filter(cycle=cycle, issue=created).exists()

    def test_someone_new_to_the_project_counts_because_they_are_added(self, create_user, workspace, project):
        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        newcomer = User.objects.create(email="new@example.com", username="new", display_name="nia")
        WorkspaceMember.objects.create(workspace=workspace, member=newcomer, role=15)
        payload = {
            "workspace": workspace.slug,
            "project_id": str(project.id),
            "name": "Welcome task",
            "assignees": [newcomer.email],
            "target_date": TOMORROW,
            "cycle_id": str(cycle.id),
        }
        call_command("pmo_create", kind="work_item", payload=json.dumps(payload))
        created = Issue.objects.get(name="Welcome task")
        assert guide.gate.live_assignee_ids(created.id, project.id) == [newcomer.id]

    def test_a_done_draft_can_join_a_live_cycle(self, session_client, create_user, workspace, project):
        from plane.db.models import DraftIssue

        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        draft = DraftIssue.objects.create(name="Already done", project=project, workspace=workspace)
        url = f"/api/workspaces/{workspace.slug}/draft-to-issue/{draft.id}/"
        response = session_client.post(
            url,
            {"name": "Already done", "cycle_id": str(cycle.id), "state_id": str(project.states["completed"].id)},
            format="json",
        )
        assert response.status_code == 201, response.content
        assert CycleIssue.objects.filter(cycle=cycle, issue__name="Already done").exists()


# ---------------------------------------------------------------------------------------
# cycle adds take only the project's own items
# ---------------------------------------------------------------------------------------
class TestOtherProjectsItems:
    @pytest.fixture
    def foreign(self, db):
        riley = User.objects.create(email="riley@example.com", username="riley", display_name="riley")
        theirs = Workspace.objects.create(name="Nova", slug="nova", owner=riley)
        WorkspaceMember.objects.create(workspace=theirs, member=riley, role=20)
        their_project = make_project(theirs, riley, identifier="NOV")
        return item(their_project, name="Nova's private plan")

    def test_an_item_from_another_workspace_is_refused_and_left_untouched(
        self, session_client, create_user, workspace, project, foreign, guide_calls, django_capture_on_commit_callbacks
    ):
        portfolio(workspace, "guide")
        cycle = live_cycle(project, create_user)
        mine = item(project, owners=[create_user], name="Mine")
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.post(
                cycle_add_url(project, cycle), {"issues": [str(mine.id), str(foreign.id)]}, format="json"
            )
        assert response.status_code == 400
        assert "aren't in this project" in response.json()["error"]
        assert "Nova" not in response.json()["error"]
        # nothing written, nothing queued, the other item untouched
        assert not CycleIssue.objects.filter(cycle=cycle).exists()
        assert guide_calls == []
        foreign.refresh_from_db()
        assert foreign.target_date is None
        assert not Nudge.objects.filter(user=create_user).exists()

    def test_a_malformed_id_is_a_plain_refusal(self, session_client, create_user, workspace, project):
        cycle = live_cycle(project, create_user)
        response = session_client.post(cycle_add_url(project, cycle), {"issues": ["not-an-id"]}, format="json")
        assert response.status_code == 400
        assert "aren't in this project" in response.json()["error"]

    def test_public_api_cycle_add_refuses_them_too(self, api_key_client, create_user, workspace, project, foreign):
        cycle = live_cycle(project, create_user)
        url = f"/api/v1/workspaces/{workspace.slug}/projects/{project.id}/cycles/{cycle.id}/cycle-issues/"
        response = api_key_client.post(url, {"issues": [str(foreign.id)]}, format="json")
        assert response.status_code == 400, response.content
        assert response.json()["code"] == "WORK_ITEMS_NOT_IN_PROJECT"
        assert not CycleIssue.objects.filter(issue=foreign).exists()

    def test_the_gate_never_reads_or_names_another_projects_item(self, create_user, workspace, project, foreign):
        from plane.pmo import gate

        portfolio(workspace, "enforce")
        cycle = live_cycle(project, create_user)
        assert gate.guard_cycle_add(cycle, [str(foreign.id)]) is None
        assert not Nudge.objects.exists()


# ---------------------------------------------------------------------------------------
# where work sits: folded duplicates, done programs, intake (review fixes)
# ---------------------------------------------------------------------------------------
class TestPlacementEdges:
    def test_work_in_flight_when_a_duplicate_is_folded_is_left_to_finish(
        self, session_client, create_user, workspace, project
    ):
        from plane.db.models import Decision
        from plane.pmo import gate

        canonical = Workspace.objects.create(name="Acme", slug="acme", owner=create_user)
        portfolio(canonical, "guide")
        profile = portfolio(workspace, "enforce")
        before_fold = item(project, "started", owners=[create_user], due=timezone.localdate(), name="In flight")
        waiting = item(project, owners=[create_user], due=timezone.localdate(), name="Planned before")
        Issue.objects.filter(pk__in=[before_fold.pk, waiting.pk]).update(
            created_at=timezone.now() - datetime.timedelta(days=10)
        )
        Decision.objects.create(workspace=workspace, kind="merge", changes={"merged_into": [None, "acme"]})
        profile.merged_into = canonical
        profile.save()
        before_fold.refresh_from_db()
        # not nagged: nobody can move it, and finishing it where it is is right
        assert gate.evaluate(before_fold)["violations"] == []
        assert guide.raise_gate_nudge(before_fold) is None
        # and work planned before the fold may still start there
        started = session_client.patch(
            issue_url(project, waiting), {"state_id": str(project.states["started"].id)}, format="json"
        )
        assert started.status_code == 204, started.content
        # new work goes to the canonical portfolio
        refused = session_client.post(
            issue_url(project),
            {
                "name": "Brand new",
                "state_id": str(project.states["started"].id),
                "target_date": TOMORROW,
                "assignee_ids": [str(create_user.id)],
            },
            format="json",
        )
        assert refused.status_code == 400
        assert "folded into Acme" in json.dumps(refused.json())

    def test_merged_at_is_the_stored_fold_time_else_the_merge_decision(self, create_user, workspace):
        from plane.db.models import Decision
        from plane.pmo import gate

        canonical = Workspace.objects.create(name="Acme", slug="acme", owner=create_user)
        portfolio(canonical)
        profile = portfolio(workspace, merged_into=canonical)
        assert profile.merged_at is not None
        assert gate.place_context(workspace.id)["merged_at"] == profile.merged_at
        # a profile folded before the field existed falls back to its merge decision, and never to
        # updated_at, which moves with every unrelated edit
        PortfolioProfile.objects.filter(pk=profile.pk).update(merged_at=None)
        assert gate.place_context(workspace.id)["merged_at"] is None
        decision = Decision.objects.create(workspace=workspace, kind="merge")
        assert gate.place_context(workspace.id)["merged_at"] == decision.created_at

    def test_a_done_program_does_not_freeze_its_projects(self, session_client, create_user, workspace, project):
        portfolio(workspace, "enforce")
        program = Program.objects.create(workspace=workspace, code="AC", name="Launch", status="done")
        ProgramProject.objects.create(program=program, project=project)
        issue = item(project, owners=[create_user], due=timezone.localdate(), name="Fix a bug after launch")
        response = session_client.patch(
            issue_url(project, issue), {"state_id": str(project.states["started"].id)}, format="json"
        )
        assert response.status_code == 204, response.content

    def test_closed_places_name_the_person_who_can_decide(self, session_client, create_user, workspace, project):
        profile = portfolio(workspace, "enforce")
        program = Program.objects.create(workspace=workspace, code="AC", name="Launch", status="paused")
        ProgramProject.objects.create(program=program, project=project)
        issue = item(project, owners=[create_user], due=timezone.localdate())
        payload = {"state_id": str(project.states["started"].id)}
        text = json.dumps(session_client.patch(issue_url(project, issue), payload, format="json").json())
        assert "program is paused" in text and "Ask the Program Lead to resume the program" in text
        assert "Portfolio owner" not in text
        program.status = "active"
        program.save()
        profile.status = "paused"
        profile.save()
        text = json.dumps(session_client.patch(issue_url(project, issue), payload, format="json").json())
        assert "Ask the Portfolio owner to resume the Portfolio" in text

    def test_an_intake_ops_desk_is_approved_ops(self, session_client, create_user, workspace, project):
        from plane.db.models import ProjectProfile

        portfolio(workspace, "enforce", kind="intake")
        ProjectProfile.objects.create(project=project, kind="ops")
        issue = item(project, owners=[create_user], due=timezone.localdate())
        started = session_client.patch(
            issue_url(project, issue), {"state_id": str(project.states["started"].id)}, format="json"
        )
        assert started.status_code == 204, started.content
        cycle = live_cycle(project, create_user)
        other = item(project, owners=[create_user], due=timezone.localdate(), name="Weekly report")
        added = session_client.post(cycle_add_url(project, cycle), {"issues": [str(other.id)]}, format="json")
        assert added.status_code == 201, added.content

    def test_other_intake_work_is_asked_to_find_its_portfolio_first(
        self, session_client, create_user, workspace, project
    ):
        portfolio(workspace, "enforce", kind="intake")
        issue = item(project, owners=[create_user], due=timezone.localdate())
        response = session_client.patch(
            issue_url(project, issue), {"state_id": str(project.states["started"].id)}, format="json"
        )
        assert response.status_code == 400
        text = json.dumps(response.json())
        assert "intake workspace" in text and "Ops Desk project if it's approved ops" in text


class TestFoldTime:
    """PortfolioProfile.merged_at: set by a fold, kept by every other save."""

    @pytest.fixture
    def acme(self, create_user):
        target = Workspace.objects.create(name="Acme", slug="acme", owner=create_user)
        portfolio(target)
        return target

    def test_set_on_fold_kept_on_unrelated_saves_cleared_on_unfold(self, create_user, workspace, acme):
        profile = portfolio(workspace)
        assert profile.merged_at is None
        profile.merged_into = acme
        profile.save()
        folded_at = profile.merged_at
        assert folded_at is not None
        again = PortfolioProfile.objects.get(pk=profile.pk)
        assert again.merged_at == folded_at
        again.work_gate = "enforce"
        again.save()
        again.notes = "Reviewed."
        again.save(update_fields=["notes"])
        assert PortfolioProfile.objects.get(pk=profile.pk).merged_at == folded_at
        again.merged_into = None
        again.save(update_fields=["merged_into"])
        assert PortfolioProfile.objects.get(pk=profile.pk).merged_at is None

    def test_re_set_when_the_target_changes(self, create_user, workspace, acme):
        nova = Workspace.objects.create(name="Nova", slug="nova", owner=create_user)
        portfolio(nova)
        profile = portfolio(workspace, merged_into=acme)
        first = profile.merged_at
        PortfolioProfile.objects.filter(pk=profile.pk).update(merged_at=first - datetime.timedelta(days=30))
        profile = PortfolioProfile.objects.get(pk=profile.pk)
        profile.merged_into = nova
        profile.save()
        assert PortfolioProfile.objects.get(pk=profile.pk).merged_at > first - datetime.timedelta(days=1)

    def test_a_profile_loaded_without_the_field_does_not_guess(self, create_user, workspace, acme):
        profile = portfolio(workspace, merged_into=acme)
        folded_at = profile.merged_at
        partial = PortfolioProfile.objects.only("id", "work_gate").get(pk=profile.pk)
        partial.work_gate = "enforce"
        partial.save(update_fields=["work_gate"])
        assert PortfolioProfile.objects.get(pk=profile.pk).merged_at == folded_at

    def test_the_migration_fills_it_from_the_merge_decision_else_the_last_change(self, create_user, workspace, acme):
        import importlib

        from django.apps import apps

        from plane.db.models import Decision

        migration = importlib.import_module("plane.db.migrations.0131_portfolioprofile_merged_at")
        decided = portfolio(workspace, merged_into=acme)
        nova = Workspace.objects.create(name="Nova", slug="nova", owner=create_user)
        undecided = portfolio(nova, merged_into=acme)
        PortfolioProfile.objects.filter(pk__in=[decided.pk, undecided.pk]).update(merged_at=None)
        Decision.objects.create(workspace=workspace, kind="merge")
        latest = Decision.objects.create(workspace=workspace, kind="merge")
        Decision.objects.create(workspace=workspace, kind="merge", deleted_at=timezone.now())
        migration.fill_merged_at(apps, None)
        assert PortfolioProfile.objects.get(pk=decided.pk).merged_at == latest.created_at
        undecided = PortfolioProfile.objects.get(pk=undecided.pk)
        assert undecided.merged_at == undecided.updated_at
        assert PortfolioProfile.objects.get(workspace=acme).merged_at is None

    def test_folding_by_the_button_is_stable_after_later_profile_edits(
        self, session_client, create_user, workspace, acme, project
    ):
        """The reviewer's case: fold a duplicate with the card's button, start new work there, then
        save the profile again. The new work must still read as work in a folded duplicate."""
        from plane.db.models import Decision
        from plane.pmo import gate
        from plane.tests.unit.pmo.hierarchy_world import make_admin

        admin = make_admin(create_user)
        profile = portfolio(workspace, kind="intake")
        nudge = Nudge.objects.create(
            user=admin,
            key=f"merge_into:{workspace.id}",
            kind="merge_into",
            title="Fold it",
            workspace=workspace,
        )
        guide._act_merge_into(nudge, admin, str(acme.id))
        profile.refresh_from_db()
        assert profile.merged_into_id == acme.id and profile.merged_at is not None
        decision = Decision.objects.get(workspace=workspace, kind="merge")
        assert decision.changes == {"merged_into": [None, "acme"]} and decision.decided_by_id == admin.id
        later = item(project, owners=[admin], due=timezone.localdate())
        profile.notes = "Checked after the fold."
        profile.save()
        ctx = gate.place_context(workspace.id, project.id)
        assert rules.gate_violations(1, True, ctx, rules.START, created_at=later.created_at) == [rules.MERGED_DUPLICATE]


# ---------------------------------------------------------------------------------------
# the rollout default: off, so deploying guides nobody
# ---------------------------------------------------------------------------------------
class TestRolloutDefault:
    def test_the_shipped_default_is_off(self):
        import os

        from plane.settings import common

        if "PMO_WORK_GATE" not in os.environ:
            assert common.PMO_WORK_GATE == "off"
        assert rules.DEFAULT_MODE == "off"

    def test_with_the_default_off_nobody_is_guided(
        self, settings, session_client, create_user, workspace, project, guide_calls, django_capture_on_commit_callbacks
    ):
        import crum

        from plane.pmo import steward

        settings.PMO_WORK_GATE = "off"
        # no PortfolioProfile: the workspace follows the instance default
        issue = item(project)
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.patch(
                issue_url(project, issue), {"state_id": str(project.states["started"].id)}, format="json"
            )
        assert response.status_code == 204
        with django_capture_on_commit_callbacks(execute=True), crum.impersonate(create_user):
            make_project(workspace, create_user, identifier="NEW")
            Workspace.objects.create(name="Fresh", slug="fresh", owner=create_user)
        assert guide_calls == []
        assert owners_of(issue) == set()
        steward.run()
        assert not Nudge.objects.exists()

    def test_a_workspace_that_opted_in_is_guided_while_the_default_is_off(
        self, settings, session_client, create_user, workspace, project, guide_calls, django_capture_on_commit_callbacks
    ):
        settings.PMO_WORK_GATE = "off"
        portfolio(workspace, "guide")
        issue = item(project)
        with django_capture_on_commit_callbacks(execute=True):
            session_client.patch(
                issue_url(project, issue), {"state_id": str(project.states["started"].id)}, format="json"
            )
        assert guide_calls == [["item_started", str(issue.id), str(create_user.id), False]]
        run_guide(guide_calls)
        assert owners_of(issue) == {create_user.id}


# ---------------------------------------------------------------------------------------
# what the PMO costs each write (review fixes)
# ---------------------------------------------------------------------------------------
class TestQuietMoments:
    def test_auto_dating_a_cycle_queues_no_follow_up_work(
        self, create_user, workspace, project, guide_calls, django_capture_on_commit_callbacks
    ):
        portfolio(workspace, "guide")
        cycle = live_cycle(project, create_user)
        items = [item(project, owners=[create_user], name=f"Task {n}") for n in range(4)]
        for issue in items:
            CycleIssue.objects.create(cycle=cycle, issue=issue, project=project, workspace=workspace)
        with django_capture_on_commit_callbacks(execute=True):
            guide.on_items_entered_cycle([str(i.id) for i in items], str(cycle.id), str(create_user.id), False)
        assert set(Issue.objects.filter(id__in=[i.id for i in items]).values_list("target_date", flat=True)) == {
            guide.cycle_last_day(cycle)
        }
        assert [call[0] for call in guide_calls if call[0] == "item_edited"] == []

    @pytest.mark.parametrize(
        "owners, change, queued",
        [
            ("one", {"target_date": None}, True),  # a due date cleared: a gap may have opened
            ("one", {"target_date": TOMORROW}, False),  # a due date set: it can only close one
            ("none", {"assignee_ids": ["mate"]}, False),  # first owner: closes a gap
            ("one", {"assignee_ids": []}, True),  # only owner removed
            ("one", {"assignee_ids": ["me", "mate"]}, True),  # second owner added
            ("one", {"assignee_ids": ["mate"]}, False),  # handed over: still one owner
        ],
    )
    def test_an_edit_to_active_work_queues_a_look_only_when_it_could_open_a_gap(
        self,
        owners,
        change,
        queued,
        session_client,
        create_user,
        mate,
        workspace,
        project,
        guide_calls,
        django_capture_on_commit_callbacks,
    ):
        portfolio(workspace, "guide")
        issue = item(
            project, "started", owners=[create_user] if owners == "one" else [], due=timezone.localdate()
        )
        ids = {"me": str(create_user.id), "mate": str(mate.id)}
        if "assignee_ids" in change:
            change = {"assignee_ids": [ids[who] for who in change["assignee_ids"]]}
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.patch(issue_url(project, issue), change, format="json")
        assert response.status_code == 204, response.content
        assert [call[0] for call in guide_calls] == (["item_edited"] if queued else [])

    def test_the_onboarding_seed_is_left_alone(
        self, monkeypatch, create_user, guide_calls, django_capture_on_commit_callbacks
    ):
        from plane.bgtasks import issue_activities_task
        from plane.bgtasks.workspace_seed_task import workspace_seed

        monkeypatch.setattr(issue_activities_task.issue_activity, "delay", lambda *a, **k: None)
        space = Workspace.objects.create(name="Newco", slug="newco", owner=create_user)
        WorkspaceMember.objects.create(workspace=space, member=create_user, role=20)
        with django_capture_on_commit_callbacks(execute=True):
            workspace_seed(str(space.id))  # what the worker runs right after a workspace is created
        assert Issue.issue_objects.filter(workspace=space).exists()
        assert guide_calls == []
        assert not Issue.issue_objects.filter(workspace=space, target_date__isnull=False).exists()
        assert not Nudge.objects.exists()

    @pytest.mark.parametrize(
        "mode, budget",
        [
            ("guide", {"description": 0, "name": 0, "due": 1, "assignees": 2, "start": 2}),
            ("off", {"description": 0, "name": 0, "due": 1, "assignees": 1, "start": 1}),
        ],
    )
    def test_edits_that_the_gate_does_not_look_at_cost_no_queries(
        self, mode, budget, create_user, mate, workspace, project
    ):
        """Every issue write passes through the gate and the signals. A rename or a description
        edit costs the PMO nothing; a due date, an owner or a start costs a couple of lookups, and
        just the one (is this workspace guided?) where the gate is off."""
        import crum
        from unittest import mock

        from django.db import connection
        from django.db.models.signals import post_save, pre_save
        from django.test.utils import CaptureQueriesContext

        from plane.app.serializers import IssueCreateSerializer
        from plane.pmo import signals

        portfolio(workspace, mode)

        def write(issue, data):
            issue = Issue.issue_objects.get(pk=issue.pk)
            with crum.impersonate(mate), CaptureQueriesContext(connection) as ctx, mock.patch.object(guide, "later"):
                serializer = IssueCreateSerializer(issue, data=data, partial=True, context={"project_id": project.id})
                assert serializer.is_valid(), serializer.errors
                serializer.save()
            return len(ctx.captured_queries)

        def without_pmo(issue, data):
            pre_save.disconnect(dispatch_uid="pmo_issue_pre_save", sender=Issue)
            post_save.disconnect(dispatch_uid="pmo_issue_post_save", sender=Issue)
            try:
                with mock.patch("plane.app.serializers.issue.guard_issue_write", side_effect=lambda s, a, f: a):
                    return write(issue, data)
            finally:
                pre_save.connect(signals.remember_previous, sender=Issue, dispatch_uid="pmo_issue_pre_save")
                post_save.connect(signals.item_saved, sender=Issue, dispatch_uid="pmo_issue_post_save")

        changes = {
            "description": lambda: {"description_html": "<p>notes</p>"},
            "name": lambda: {"name": "Renamed"},
            "due": lambda: {"target_date": TOMORROW},
            "assignees": lambda: {"assignee_ids": [str(mate.id)]},
            "start": lambda: {"state_id": str(project.states["started"].id)},
        }
        added = {}
        for label, change in changes.items():
            baseline = without_pmo(item(project, name=f"A {label}"), change())
            added[label] = write(item(project, name=f"B {label}"), change()) - baseline
        assert all(added[label] <= budget[label] for label in budget), added
        assert all(added[label] >= 0 for label in budget), added


# ---------------------------------------------------------------------------------------
# work moved into a live cycle after a pause, through Plane's own endpoint (round-2 re-review)
# ---------------------------------------------------------------------------------------
class TestMovedIntoALiveCycleAfterAPause:
    def test_the_steward_keeps_the_card_raised_when_it_was_moved(
        self,
        session_client,
        create_user,
        workspace,
        project,
        guide_calls,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        # Plane moves an item from one cycle to another by re-pointing its CycleIssue row, so the row
        # keeps its old created_at; the steward reads the move from Plane's activity log instead
        from plane.app.views.cycle import issue as cycle_views
        from plane.db.models import Decision, IssueActivity, Nudge
        from plane.pmo import steward

        # Plane's activity task, run in place of the worker
        monkeypatch.setattr(cycle_views.issue_activity, "delay", cycle_views.issue_activity.run)

        portfolio(workspace, "guide", status="paused", owner=create_user)
        long_ago = timezone.now() - datetime.timedelta(days=10)
        finished = Cycle.objects.create(
            name="AC-S0",
            project=project,
            workspace=workspace,
            owned_by=create_user,
            start_date=long_ago,
            end_date=long_ago + datetime.timedelta(days=4),
        )
        live = live_cycle(project, create_user)
        running = item(project, "started", owners=[create_user], due=timezone.localdate() + datetime.timedelta(days=3))
        rolled = item(project, owners=[create_user], due=timezone.localdate() + datetime.timedelta(days=5))
        Issue.objects.filter(pk__in=[running.pk, rolled.pk]).update(created_at=long_ago)
        row = CycleIssue.objects.create(cycle=finished, issue=rolled, project=project, workspace=workspace)
        CycleIssue.objects.filter(pk=row.pk).update(created_at=long_ago)
        decision = Decision.objects.create(workspace=workspace, kind="pause", decided_by=create_user)
        Decision.objects.filter(pk=decision.pk).update(created_at=timezone.now() - datetime.timedelta(days=2))
        with django_capture_on_commit_callbacks(execute=True):
            response = session_client.post(cycle_add_url(project, live), {"issues": [str(rolled.id)]}, format="json")
        assert response.status_code == 201, response.content
        row.refresh_from_db()
        assert row.cycle_id == live.id and row.created_at <= long_ago  # re-pointed, not re-created
        assert IssueActivity.objects.filter(issue=rolled, field="cycles", new_identifier=live.id).exists()
        run_guide(guide_calls)
        moment = Nudge.objects.get(key=f"gate:{rolled.id}")
        assert moment.is_open
        steward.run()
        moment.refresh_from_db()
        assert moment.is_open  # planned since the pause: its own card stays
        assert Nudge.objects.filter(kind="paused_work", resolved_at__isnull=True).exists()
