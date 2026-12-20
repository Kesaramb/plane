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
    for name, group in (("Backlog", "backlog"), ("Todo", "unstarted"), ("In Progress", "started"), ("Done", "completed")):
        states[group] = State.objects.create(
            project=project, workspace=workspace, name=name, group=group, color="#000", default=group == default_group
        )
    project.states = states
    return project


@pytest.fixture
def project(workspace, create_user, mate):
    return make_project(workspace, create_user, members=[mate])


def portfolio(workspace, mode="guide", **extra):
    return PortfolioProfile.objects.create(workspace=workspace, kind=extra.pop("kind", "portfolio"), work_gate=mode, **extra)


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

    def test_active_work_cannot_gain_a_second_owner(self, session_client, create_user, mate, workspace, project):
        portfolio(workspace, "enforce")
        issue = item(project, "started", owners=[create_user], due=timezone.localdate())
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
    def test_personal_workspace_may_start_but_not_commit_to_a_cycle(self, session_client, create_user, workspace, project):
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
        assert "Portfolio is paused" in json.dumps(session_client.patch(issue_url(project, issue), payload, format="json").json())
        profile.status = "active"
        profile.save()
        program = Program.objects.create(workspace=workspace, code="AC", name="Launch", status="paused")
        ProgramProject.objects.create(program=program, project=project)
        assert "program is paused" in json.dumps(session_client.patch(issue_url(project, issue), payload, format="json").json())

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
        payload = {"workspace": workspace.slug, "project_id": str(project.id), "name": "Orphan", "cycle_id": str(cycle.id)}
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
