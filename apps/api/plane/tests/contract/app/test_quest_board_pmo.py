# Fork addition: the Quest Board's PMO chips (app/views/backlog.py).
#
#   GET  /api/my-backlog/                 each quest that is active work carries "pmo_needs":
#                                         what it still lacks to count ("No Orphan Work")
#   POST /api/my-backlog/<issue>/due/     the one-click due date behind the "No due date" chip
#
# The chips must say exactly what the entry gate would say (same rules, same words), cost the
# same few queries however long the board is, and the due date button must be as careful about
# who may use it as the guide's own "Due Friday" button.
import datetime

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from plane.db.models import Issue, PortfolioProfile, Program, ProgramProject, ProjectMember
from plane.pmo import guide
from plane.tests import pmo_guide_world as world

pytestmark = [pytest.mark.contract, pytest.mark.django_db]

BOARD = "/api/my-backlog/"


def due_url(issue):
    return f"/api/my-backlog/{issue.id}/due/"


@pytest.fixture(autouse=True)
def quiet():
    with world.Quiet() as queues:
        yield queues


@pytest.fixture
def lead(create_user):
    return create_user


@pytest.fixture
def mate(db):
    return world.person("sam", "Sam")


@pytest.fixture
def acme(lead, mate):
    space = world.workspace(lead, slug="acme", name="Acme")
    world.join_workspace(space, mate)
    return space


@pytest.fixture
def project(acme, lead, mate):
    return world.project(acme, lead, identifier="ACM", members=[mate])


def client_for(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def quest(board, issue):
    return next(q for q in board["quests"] if q["id"] == str(issue.id))


class TestNeeds:
    def test_started_without_a_due_date(self, session_client, project, lead):
        issue = world.item(project, group="started", owners=[lead])
        shown = quest(session_client.get(BOARD).data, issue)
        assert shown["pmo_needs"] == [{"code": "no_due_date", "text": "it has no due date"}]
        assert shown["cycle_end"] is None

    def test_in_a_running_cycle_with_two_owners(self, session_client, project, lead, mate):
        cycle = world.live_cycle(project, lead)
        issue = world.item(project, group="unstarted", owners=[lead, mate], due=timezone.localdate())
        world.add_to_cycle(cycle, issue)

        shown = quest(session_client.get(BOARD).data, issue)

        assert shown["pmo_needs"] == [
            {"code": "many_assignees", "text": "it has 2 owners, and work needs exactly one", "count": 2}
        ]
        assert shown["cycle_end"] == guide.cycle_last_day(cycle).isoformat()

    def test_work_not_yet_active_has_nothing_to_ask(self, session_client, project, lead, mate):
        issue = world.item(project, group="backlog", owners=[lead, mate])
        shown = quest(session_client.get(BOARD).data, issue)
        assert shown["pmo_needs"] == []
        assert shown["cycle_end"] is None

    def test_a_departed_co_owner_is_not_counted(self, session_client, project, lead, mate):
        issue = world.item(project, group="started", owners=[lead, mate], due=timezone.localdate())
        ProjectMember.objects.filter(project=project, member=mate).update(is_active=False)
        assert quest(session_client.get(BOARD).data, issue)["pmo_needs"] == []

    def test_where_the_work_sits(self, session_client, lead):
        today = timezone.localdate()
        scratch = world.project(world.workspace(lead, slug="alex", name="Alex", kind="personal"), lead, "ALX")
        paused = world.project(world.workspace(lead, slug="orchid", name="Orchid", status="paused"), lead, "ORC")
        started_in_scratch = world.item(scratch, owners=[lead], due=today)
        cycled_in_scratch = world.item(scratch, group="unstarted", owners=[lead], due=today, name="Planned")
        world.add_to_cycle(world.live_cycle(scratch, lead), cycled_in_scratch)
        in_paused = world.item(paused, owners=[lead], due=today)

        board = session_client.get(BOARD).data

        # a personal scratchpad may hold a draft in progress; a committed cycle belongs in a Portfolio
        assert quest(board, started_in_scratch)["pmo_needs"] == []
        assert quest(board, cycled_in_scratch)["pmo_needs"] == [
            {"code": "not_in_portfolio", "text": "it sits in a personal workspace, not in a Portfolio"}
        ]
        assert quest(board, in_paused)["pmo_needs"] == [{"code": "not_active", "text": "its Portfolio is paused"}]

    def test_a_folded_duplicate_and_a_paused_program(self, session_client, lead):
        nova = world.workspace(lead, slug="nova", name="Nova")
        dup = world.workspace(lead, slug="nova-2", name="Nova 2", merged_into=nova)
        in_dup = world.item(world.project(dup, lead, "NV2"), owners=[lead], due=timezone.localdate())
        tracked = world.project(nova, lead, "NOV")
        program = Program.objects.create(workspace=nova, code="NV", name="Launch", status="paused")
        ProgramProject.objects.create(program=program, project=tracked)
        in_program = world.item(tracked, owners=[lead], due=timezone.localdate())

        board = session_client.get(BOARD).data

        assert quest(board, in_dup)["pmo_needs"] == [
            {"code": "merged_duplicate", "text": "this workspace was folded into Nova, so new work belongs there"}
        ]
        assert quest(board, in_program)["pmo_needs"] == [{"code": "not_active", "text": "its program is paused"}]

    def test_nothing_is_asked_where_the_gate_is_off(self, session_client, lead):
        quiet_space = world.project(world.workspace(lead, slug="lab", name="Lab", mode="off"), lead, "LAB")
        issue = world.item(quiet_space, owners=[lead])
        assert quest(session_client.get(BOARD).data, issue)["pmo_needs"] == []

    def test_the_board_still_loads_if_the_chips_fail(self, session_client, project, lead, monkeypatch):
        from plane.app.views import backlog

        issue = world.item(project, owners=[lead])
        monkeypatch.setattr(backlog, "_places", lambda items: 1 / 0)
        response = session_client.get(BOARD)
        assert response.status_code == 200
        assert quest(response.data, issue)["pmo_needs"] == []

    def test_the_cost_does_not_grow_with_the_board(self, session_client, lead):
        nova = world.workspace(lead, slug="nova", name="Nova")
        first, second = world.project(nova, lead, "NOV"), world.project(nova, lead, "NVB")

        def board_queries():
            with CaptureQueriesContext(connection) as queries:
                assert session_client.get(BOARD).status_code == 200
            return len(queries.captured_queries)

        for proj in (first, second):
            world.item(proj, owners=[lead], name="Started")
        small = board_queries()
        for n in range(8):
            world.item(first if n % 2 else second, owners=[lead], name=f"Started {n}")
        assert board_queries() == small


class TestDueDate:
    def test_a_member_sets_it_in_one_click(self, project, lead, mate, quiet):
        issue = world.item(project, owners=[lead])
        day = timezone.localdate() + datetime.timedelta(days=1)

        response = client_for(mate).post(due_url(issue), {"date": day.isoformat()}, format="json")

        assert response.status_code == 200
        assert response.data == {"ok": True, "due": day.isoformat(), "message": f"ACM-1 is due {day:%a %d %b}."}
        assert Issue.objects.get(pk=issue.pk).target_date == day
        [activity] = quiet.activities
        assert activity["requested_data"] == f'{{"target_date": "{day.isoformat()}"}}'
        assert activity["current_instance"] == '{"target_date": null}'
        assert activity["actor_id"] == str(mate.id)

    def test_the_chip_goes_away_and_so_does_the_card(self, session_client, project, lead):
        issue = world.item(project, owners=[lead])
        guide.raise_gate_nudge(issue, receiver_id=lead.id)
        assert session_client.get("/api/pmo/nudges/").data["open"] == 1

        session_client.post(due_url(issue), {"date": timezone.localdate().isoformat()}, format="json")

        assert quest(session_client.get(BOARD).data, issue)["pmo_needs"] == []
        assert session_client.get("/api/pmo/nudges/").data["open"] == 0

    @pytest.mark.parametrize("role", [None, 5, "inactive"])
    def test_only_an_active_member_may(self, project, lead, role):
        issue = world.item(project, owners=[lead])
        visitor = world.person("alex", "Alex")
        if role == 5:
            ProjectMember.objects.create(project=project, member=visitor, role=5, is_active=True)
        elif role == "inactive":
            ProjectMember.objects.create(project=project, member=visitor, role=15, is_active=False)

        response = client_for(visitor).post(due_url(issue), {"date": "2027-01-29"}, format="json")

        assert response.status_code == 403
        assert response.data == {"error": "You need to be a member of this project to change its work."}
        assert Issue.objects.get(pk=issue.pk).target_date is None

    @pytest.mark.parametrize("value", [None, "", "tomorrow", "2027-02-30", 20270129])
    def test_it_must_be_a_date(self, session_client, project, lead, value):
        issue = world.item(project, owners=[lead])
        response = session_client.post(due_url(issue), {"date": value}, format="json")
        assert response.status_code == 400
        assert Issue.objects.get(pk=issue.pk).target_date is None

    def test_not_before_the_item_starts(self, session_client, project, lead):
        issue = world.item(project, owners=[lead], start=datetime.date(2027, 3, 1))
        response = session_client.post(due_url(issue), {"date": "2027-02-26"}, format="json")
        assert response.status_code == 400
        assert response.data == {"error": "That's before the item's start date."}

    def test_an_item_that_is_gone_is_not_found(self, session_client, project, lead):
        issue = world.item(project, owners=[lead])
        Issue.objects.filter(pk=issue.pk).update(archived_at=timezone.now())
        assert session_client.post(due_url(issue), {"date": "2027-01-29"}, format="json").status_code == 404
        missing = "/api/my-backlog/00000000-0000-4000-8000-000000000000/due/"
        assert session_client.post(missing, {"date": "2027-01-29"}, format="json").status_code == 404


def test_profiles_are_read_live_only(session_client, project, lead):
    """A soft-deleted profile is history: the chips follow the live one, as the gate does."""
    issue = world.item(project, group="unstarted", owners=[lead], due=timezone.localdate())
    world.add_to_cycle(world.live_cycle(project, lead), issue)
    old = PortfolioProfile.objects.get(workspace=project.workspace)
    old.deleted_at = timezone.now()
    old.save()
    PortfolioProfile.objects.create(workspace=project.workspace, kind="intake", work_gate="guide")

    assert quest(session_client.get(BOARD).data, issue)["pmo_needs"] == [
        {"code": "not_in_portfolio", "text": "it sits in the intake workspace, not in a Portfolio"}
    ]
