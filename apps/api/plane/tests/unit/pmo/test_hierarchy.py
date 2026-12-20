# Fork addition: tests for the hierarchy rollup and synchronized cycles (plane/pmo/hierarchy.py).
import datetime
import json

import pytest
from django.test import override_settings
from django.utils import timezone

from plane.db.models import (
    Cycle,
    Issue,
    IssueAssignee,
    PortfolioProfile,
    Project,
    ProjectMember,
    Team,
    TeamMember,
    Workspace,
)
from plane.pmo import hierarchy, rules
from plane.tests.unit.pmo import hierarchy_world as w

DAY = datetime.timedelta(days=1)


@pytest.fixture(autouse=True)
def quiet():
    with w.Quiet() as q:
        yield q


@pytest.fixture
def today():
    return timezone.localdate()


@pytest.fixture
def lead_person(db):
    return w.person("alex", "Alex")


@pytest.fixture
def acme(lead_person):
    return w.space(lead_person, "acme", "Acme", owner=lead_person)


def _by_id(entries, obj):
    return next(e for e in entries if e["id"] == str(obj.id))


# ---------------------------------------------------------------------------------------
# program_facts
# ---------------------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
class TestProgramFacts:
    def test_sound_program_has_no_problems(self, acme, lead_person):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        listing = w.project(acme, "Listing", "LIST", lead=lead_person)
        anchor = w.item(booking, "All engines live", owners=[lead_person])
        program = w.program(acme, "BL", [booking, listing], lead_project=booking, anchor=anchor, owner=lead_person)

        facts = hierarchy.program_facts(program)

        assert facts["project_count"] == 2
        assert facts["lead_project_in_program"] is True
        assert facts["anchor"] == {"in_lead_project": True, "state_group": "unstarted", "done": False}
        assert rules.program_problems(facts) == []

    def test_ops_foreign_archived_and_lead_outside(self, acme, lead_person):
        nova = w.space(lead_person, "nova", "Nova")
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        desk = w.project(acme, "Weekly Desk", "DESK", lead=lead_person, kind="ops")
        foreign = w.project(nova, "Nova Site", "NOVA", lead=lead_person)
        retired = w.project(acme, "Old Track", "OLD", lead=lead_person)
        Project.objects.filter(pk=retired.pk).update(archived_at=timezone.now())
        outsider = w.project(acme, "Elsewhere", "ELSE", lead=lead_person)
        program = w.program(acme, "BL", [booking, desk, foreign, retired], lead_project=outsider, owner=lead_person)

        facts = hierarchy.program_facts(program)

        assert facts["project_count"] == 3  # the archived project no longer counts
        assert facts["ops_project_ids"] == [str(desk.id)]
        assert facts["foreign_project_ids"] == [str(foreign.id)]
        assert facts["lead_project_in_program"] is False
        assert facts["anchor"] is None
        codes = {p["code"] for p in rules.program_problems(facts)}
        assert {"ops_in_program", "project_outside_portfolio", "lead_project_outside", "no_anchor"} <= codes

    def test_project_in_a_folded_duplicate_is_not_foreign(self, acme, lead_person):
        duplicate = w.space(lead_person, "acme-group", "Acme Group", merged_into=acme)
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        listing = w.project(duplicate, "Listing", "LIST", lead=lead_person)
        program = w.program(acme, "BL", [booking, listing], lead_project=booking)

        assert hierarchy.program_facts(program)["foreign_project_ids"] == []

    def test_no_lead_project_is_none_and_anchor_done(self, acme, lead_person):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        anchor = w.item(booking, "Outcome", group="completed")
        program = w.program(acme, "BL", [booking], anchor=anchor)

        facts = hierarchy.program_facts(program)

        assert facts["lead_project_in_program"] is None
        assert facts["anchor"]["done"] is True
        assert facts["anchor"]["in_lead_project"] is True  # nothing to compare with; reported as no_lead_project
        codes = {p["code"] for p in rules.program_problems(facts)}
        assert "no_lead_project" in codes and "anchor_outside_lead" not in codes


# ---------------------------------------------------------------------------------------
# synchronized cycles
# ---------------------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
class TestCycleSync:
    def _setup(self, acme, owner, today, lead_tz="UTC", other_tz="UTC", ref_name="BL-S1"):
        booking = w.project(acme, "Booking", "BOOK", lead=owner, tz=lead_tz)
        listing = w.project(acme, "Listing", "LIST", lead=owner, tz=other_tz)
        reference = w.cycle(booking, owner, today - 3 * DAY, today + 10 * DAY, ref_name)
        program = w.program(acme, "BL", [booking, listing], lead_project=booking, owner=owner)
        return program, booking, listing, reference

    def test_creates_the_missing_cycle_on_the_same_local_dates(self, acme, lead_person, today):
        program, _, listing, _ = self._setup(acme, lead_person, today)
        other = w.person("bo")

        created = hierarchy.sync_program_cycles(program, actor_id=other.id)

        assert len(created) == 1
        cycle = created[0]
        assert cycle.project_id == listing.id
        assert cycle.name == "BL-S1"
        assert cycle.owned_by_id == other.id
        assert hierarchy.local_date(cycle.start_date, "UTC") == today - 3 * DAY
        assert hierarchy.local_date(cycle.end_date, "UTC") == today + 10 * DAY
        assert Project.objects.get(pk=listing.pk).cycle_view is True
        # a second sync finds everything in step and creates nothing
        assert hierarchy.sync_program_cycles(program, actor_id=other.id) == []
        assert hierarchy.sync_plan(program)["in_sync"][0]["cycle"] == "BL-S1"

    def test_owner_falls_back_to_program_lead(self, acme, lead_person, today):
        program, *_ = self._setup(acme, lead_person, today)
        created = hierarchy.sync_program_cycles(program)
        assert created[0].owned_by_id == lead_person.id

    def test_no_owner_at_all_is_skipped_not_failed(self, acme, lead_person, today):
        program, *_ = self._setup(acme, lead_person, today)
        program.owner = None
        program.save()

        result = hierarchy.sync_program(program)

        assert result["created"] == []
        assert "Program Lead" in result["skipped"][0]["reason"]

    def test_local_dates_follow_each_projects_timezone(self, acme, lead_person, today):
        program, booking, listing, reference = self._setup(
            acme, lead_person, today, lead_tz="Asia/Colombo", other_tz="America/Los_Angeles"
        )
        ref_start = hierarchy.local_date(reference.start_date, "Asia/Colombo")
        ref_end = hierarchy.local_date(reference.end_date, "Asia/Colombo")

        cycle = hierarchy.sync_program_cycles(program)[0]

        assert hierarchy.local_date(cycle.start_date, "America/Los_Angeles") == ref_start
        assert hierarchy.local_date(cycle.end_date, "America/Los_Angeles") == ref_end
        # the same wall-clock days, so not the same instants
        assert cycle.start_date != reference.start_date
        from plane.utils.timezone_converter import convert_to_utc

        assert cycle.end_date == convert_to_utc(date=str(ref_end), project_id=listing.id)
        assert cycle.timezone == "America/Los_Angeles"

    def test_never_creates_on_top_of_an_overlapping_cycle(self, acme, lead_person, today):
        program, _, listing, _ = self._setup(acme, lead_person, today)
        w.cycle(listing, lead_person, today - 10 * DAY, today + 1 * DAY, "Sprint 4")

        result = hierarchy.sync_program(program)

        assert result["created"] == []
        assert Cycle.objects.filter(project=listing).count() == 1
        conflict = result["conflicts"][0]
        assert conflict["project_id"] == str(listing.id)
        assert conflict["cycles"][0]["name"] == "Sprint 4"
        assert "Sprint 4" in conflict["reason"]

    def test_archived_cycle_does_not_block_and_keeps_its_number(self, acme, lead_person, today):
        program, _, listing, _ = self._setup(acme, lead_person, today)
        w.cycle(listing, lead_person, today - 5 * DAY, today + 5 * DAY, "BL-S1", archived=True)

        created = hierarchy.sync_program_cycles(program)

        assert [c.name for c in created] == ["BL-S2"]  # S1 is taken in this project, even archived

    def test_reference_number_is_used_when_free_else_next(self):
        assert hierarchy.next_cycle_name("BL", [], 3) == "BL-S3"
        assert hierarchy.next_cycle_name("BL", ["bl-s3", "BL-S1"], 3) == "BL-S4"
        assert hierarchy.next_cycle_name("BL", ["Sprint 9", "BL-S2"], None) == "BL-S3"

    def test_upcoming_reference_when_lead_has_no_current_cycle(self, acme, lead_person, today):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        listing = w.project(acme, "Listing", "LIST", lead=lead_person)
        w.cycle(booking, lead_person, today + 4 * DAY, today + 17 * DAY, "Sprint A")
        program = w.program(acme, "BL", [booking, listing], lead_project=booking, owner=lead_person)

        plan = hierarchy.sync_plan(program)

        assert plan["reference"]["start_date"] == (today + 4 * DAY).isoformat()
        assert plan["to_create"][0]["name"] == "BL-S1"

    def test_no_lead_or_no_reference_cycle_is_skipped(self, acme, lead_person, today):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        listing = w.project(acme, "Listing", "LIST", lead=lead_person)
        program = w.program(acme, "BL", [booking, listing], owner=lead_person)
        assert "no lead project" in hierarchy.sync_plan(program)["skipped"][0]["reason"]
        program.lead_project = booking
        program.save()
        assert "no current or upcoming cycle" in hierarchy.sync_plan(program)["skipped"][0]["reason"]
        assert hierarchy.sync_program_cycles(program) == []


# ---------------------------------------------------------------------------------------
# the rollup
# ---------------------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
class TestRollup:
    def test_handoff_direction_and_overdue(self, acme, lead_person, today):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        listing = w.project(acme, "Listing", "LIST", lead=lead_person)
        other = w.project(acme, "Other", "OTH", lead=lead_person)
        engine_url = w.item(booking, "Engine URL final", due=today - 2 * DAY, owners=[lead_person])
        button = w.item(listing, "Action button live", due=today + 5 * DAY)
        w.relate(button, engine_url, "blocked_by")  # the button waits for the URL
        # same-project and out-of-program relations are not handoffs
        w.relate(w.item(booking, "A"), w.item(booking, "B"))
        w.relate(w.item(listing, "C"), w.item(other, "D"))
        kickoff = w.item(listing, "Kick-off", group="completed")
        w.relate(kickoff, w.item(booking, "Build"), "start_before")
        program = w.program(acme, "BL", [booking, listing], lead_project=booking, owner=lead_person)

        entry = _by_id(hierarchy.build_hierarchy()["programs"], program)

        handoffs = {h["kind"]: h for h in entry["handoffs"]}
        assert set(handoffs) == {"blocked_by", "start_before"}
        blocked = handoffs["blocked_by"]
        assert blocked["from"]["ref"] == f"BOOK-{engine_url.sequence_id}"  # the blocker sends
        assert blocked["to"]["ref"] == f"LIST-{button.sequence_id}"
        assert blocked["from"]["assignee"] == "alex"
        assert blocked["overdue"] is True and blocked["done"] is False
        started = handoffs["start_before"]
        assert started["from"]["ref"] == f"LIST-{kickoff.sequence_id}"  # "issue start_before related"
        assert started["done"] is True and started["overdue"] is False
        assert entry["handoff_counts"] == {"total": 2, "open": 1, "overdue": 1}
        codes = {p["code"] for p in entry["problems"]}
        assert "handoffs_overdue" in codes and "no_handoffs" not in codes

    def test_program_without_handoffs_is_flagged(self, acme, lead_person):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        listing = w.project(acme, "Listing", "LIST", lead=lead_person)
        program = w.program(acme, "BL", [booking, listing], lead_project=booking, owner=lead_person)

        entry = _by_id(hierarchy.build_hierarchy()["programs"], program)

        assert "no_handoffs" in {p["code"] for p in entry["problems"]}

    def test_progress_is_the_anchor_and_ops_never_count(self, acme, lead_person):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        listing = w.project(acme, "Listing", "LIST", lead=lead_person)
        desk = w.project(acme, "Weekly Desk", "DESK", lead=lead_person, kind="ops")
        anchor = w.item(booking, "Outcome confirmed", group="started", owners=[lead_person])
        w.item(booking, "Done 1", group="completed")
        w.item(listing, "Done 2", group="completed")
        w.item(listing, "Open 1")
        w.item(listing, "Dropped", group="cancelled")
        for n in range(4):
            w.item(desk, f"Weekly post {n}")
        program = w.program(
            acme, "BL", [booking, listing, desk], lead_project=booking, anchor=anchor, owner=lead_person
        )

        data = hierarchy.build_hierarchy()
        entry = _by_id(data["programs"], program)

        assert entry["progress"]["anchor"]["ref"] == f"BOOK-{anchor.sequence_id}"
        assert entry["progress"]["anchor"]["state_group"] == "started"
        assert entry["progress"]["anchor"]["assignee"] == "alex"
        assert entry["progress"]["anchor"]["done"] is False
        # 2 completed of 4 non-cancelled items in the finite projects; the desk's 4 are left out
        assert entry["progress"]["tasks_closed_pct"] == 50
        portfolio = _by_id(data["portfolios"], acme)
        assert portfolio["completion_pct"] == 50
        assert portfolio["counts"]["ops_desks"] == 1
        assert _by_id(data["projects"], desk)["completion_pct"] is None
        assert _by_id(data["projects"], listing)["completion_pct"] == 50

    def test_anchor_and_status_disagreeing_is_flagged(self, acme, lead_person):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        anchor = w.item(booking, "Outcome", group="completed")
        active = w.program(acme, "BL", [booking], lead_project=booking, anchor=anchor, owner=lead_person)
        other = w.project(acme, "Other", "OTH", lead=lead_person)
        open_anchor = w.item(other, "Outcome 2")
        closed = w.program(acme, "GM", [other], lead_project=other, anchor=open_anchor, status="done")

        programs = hierarchy.build_hierarchy()["programs"]

        assert "anchor_done_program_active" in {p["code"] for p in _by_id(programs, active)["problems"]}
        assert "done_without_anchor" in {p["code"] for p in _by_id(programs, closed)["problems"]}

    def test_counts_read_like_the_gate(self, acme, lead_person, today):
        departed = w.person("sam")
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person, members=[departed])
        ProjectMember.objects.filter(project=booking, member=departed).update(is_active=False)
        owned = w.item(booking, "Owned", owners=[lead_person], due=today - DAY)  # overdue
        w.item(booking, "Departed owner", owners=[departed])  # nobody who can own it
        reassigned = w.item(booking, "Reassigned", owners=[lead_person])
        IssueAssignee.objects.get(issue=reassigned).delete()  # soft-deleted row: no owner
        w.item(booking, "Stalled", group="started", owners=[lead_person], due=today + DAY, silent_days=6)
        draft = w.item(booking, "Draft", owners=[lead_person])
        Issue.objects.filter(pk=draft.pk).update(is_draft=True)
        archived = w.item(booking, "Archived")
        Issue.objects.filter(pk=archived.pk).update(archived_at=today)

        entry = _by_id(hierarchy.build_hierarchy()["projects"], booking)

        counts = entry["counts"]
        assert counts["open"] == 4
        assert counts["unassigned_open"] == 2
        assert counts["overdue"] == 1
        assert counts["silent"] == 1
        assert counts["in_progress"] == 1
        assert {i["name"] for i in entry["items"]["unassigned"]} == {"Departed owner", "Reassigned"}
        assert [i["ref"] for i in entry["items"]["overdue"]] == [f"BOOK-{owned.sequence_id}"]
        assert entry["items"]["overdue"][0]["url"] == f"/acme/projects/{booking.id}/issues/{owned.id}"
        assert [i["name"] for i in entry["items"]["silent"]] == ["Stalled"]
        # one active item (the started one), and it passes the gate: one owner, a due date
        assert counts["active_work"] == 1 and counts["active_passing_gate"] == 1

    def test_lists_are_capped(self, acme, lead_person, today):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        for n in range(hierarchy.LIST_CAP + 5):
            w.item(booking, f"Late {n}", due=today - DAY)
        entry = _by_id(hierarchy.build_hierarchy()["projects"], booking)
        assert len(entry["items"]["overdue"]) == hierarchy.LIST_CAP
        assert entry["counts"]["overdue"] == hierarchy.LIST_CAP + 5

    def test_gate_conformance_baseline(self, acme, lead_person, today):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        w.item(booking, "Good", group="started", owners=[lead_person], due=today)
        w.item(booking, "No owner", group="started", due=today)
        in_cycle = w.item(booking, "No date, in cycle", owners=[lead_person])
        cycle = w.cycle(booking, lead_person, today - DAY, today + 7 * DAY, "Sprint 1")
        from plane.db.models import CycleIssue

        CycleIssue.objects.create(cycle=cycle, issue=in_cycle, project=booking, workspace=acme)
        w.item(booking, "Backlog, not active")

        data = hierarchy.build_hierarchy()

        assert data["baseline"]["gate_conformance"] == {"active": 3, "passing": 1, "pct": 33}
        entry = _by_id(data["projects"], booking)
        assert entry["current_cycle"]["name"] == "Sprint 1"
        assert entry["current_cycle"]["open"] == 1 and entry["current_cycle"]["gaps"] == 1
        assert entry["items"]["no_due_date"][0]["in_current_cycle"] is True  # active first

    def test_merged_duplicate_folds_into_its_portfolio(self, acme, lead_person):
        duplicate = w.space(lead_person, "acme-2", "Acme 2", merged_into=acme)
        w.item(w.project(acme, "Booking", "BOOK", lead=lead_person), "One")
        w.item(w.project(duplicate, "Site", "SITE", lead=lead_person), "Two")

        data = hierarchy.build_hierarchy()

        assert [p["slug"] for p in data["portfolios"]] == ["acme"]
        portfolio = data["portfolios"][0]
        assert [m["slug"] for m in portfolio["merged_workspaces"]] == ["acme-2"]
        assert portfolio["counts"]["open"] == 2
        assert data["baseline"]["workspaces"]["merged"] == 1
        assert not any(o["slug"] == "acme-2" for o in data["outside_portfolios"])

    def test_outside_closed_and_archived_work(self, acme, lead_person):
        personal = w.space(lead_person, "alex-space", "Alex Space", kind="personal")
        w.item(w.project(personal, "Client site", "CS", lead=lead_person), "Shared work")
        w.space(lead_person, "unsorted", "Unsorted", kind=None)
        killed = w.space(lead_person, "orchid", "Orchid", status="killed")
        w.item(w.project(killed, "Orchid Web", "ORW", lead=lead_person), "Still open")
        shelf = w.project(acme, "Shelf", "SHF", lead=lead_person)
        w.item(shelf, "Forgotten")
        Project.objects.filter(pk=shelf.pk).update(archived_at=timezone.now())
        template = w.space(lead_person, "starter", "Starter", kind="template")
        w.item(w.project(template, "Starter", "ST", lead=lead_person), "Welcome")

        data = hierarchy.build_hierarchy()

        outside = {o["slug"]: o for o in data["outside_portfolios"]}
        assert "shared_work_in_personal" in {p["code"] for p in outside["alex-space"]["problems"]}
        assert "unclassified" in {p["code"] for p in outside["unsorted"]["problems"]}
        assert [c["slug"] for c in data["closed"]] == ["orchid"]
        assert data["closed"][0]["open"] == 1
        assert "open_in_archived_projects" in {p["code"] for p in _by_id(data["portfolios"], acme)["problems"]}
        project_ids = {p["id"] for p in data["projects"]}
        assert str(shelf.id) not in project_ids  # archived projects are out of the lists
        assert data["baseline"]["excluded_open"] == {"template_open": 1, "closed_open": 1, "archived_project_open": 1}
        assert data["baseline"]["open"] == 1  # the personal workspace's item; templates and closed don't count

    def test_cycle_sync_accepts_an_upcoming_synced_cycle(self, acme, lead_person, today):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person, tz="Asia/Colombo")
        listing = w.project(acme, "Listing", "LIST", lead=lead_person, tz="Europe/London")
        w.cycle(booking, lead_person, today + 3 * DAY, today + 16 * DAY, "BL-S2")
        w.cycle(listing, lead_person, today + 3 * DAY, today + 16 * DAY, "BL-S2")
        program = w.program(acme, "BL", [booking, listing], lead_project=booking, owner=lead_person)

        sync = _by_id(hierarchy.build_hierarchy()["programs"], program)["cycle_sync"]

        assert sync["ok"] is True
        assert {e["status"] for e in sync["projects"]} == {"upcoming"}

    def test_cycle_sync_flags_drift_names_and_doubles(self, acme, lead_person, today):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        listing = w.project(acme, "Listing", "LIST", lead=lead_person)
        w.cycle(booking, lead_person, today - 2 * DAY, today + 5 * DAY, "BL-S1")
        w.cycle(listing, lead_person, today - 1 * DAY, today + 6 * DAY, "Sprint 7")
        w.cycle(listing, lead_person, today - 3 * DAY, today + 2 * DAY, "Hotfix week")
        program = w.program(acme, "BL", [booking, listing], lead_project=booking, owner=lead_person)

        data = hierarchy.build_hierarchy()
        sync = _by_id(data["programs"], program)["cycle_sync"]

        codes = {p["code"] for p in sync["problems"]}
        assert {"cycles_out_of_sync", "many_current_cycles", "cycle_names"} <= codes
        assert "many_current_cycles" in {p["code"] for p in _by_id(data["projects"], listing)["problems"]}

    @override_settings(PMO_TEAMS_WORKSPACE="pmo")
    def test_team_load_capacity_and_coverage(self, acme, lead_person, today):
        bo = w.person("bo", "Bo")
        nova = w.space(lead_person, "nova", "Nova")
        Workspace.objects.filter(pk=nova.pk)  # Nova: a portfolio no team member belongs to
        from plane.db.models import WorkspaceMember

        WorkspaceMember.objects.filter(workspace=nova).delete()
        home = w.space(lead_person, "pmo", "PMO", kind="template")
        engineering = Team.objects.create(name="Engineering", workspace=home, lead=lead_person)
        TeamMember.objects.create(team=engineering, member=lead_person, workspace=home, role="lead")
        TeamMember.objects.create(team=engineering, member=bo, workspace=home)
        w.join(acme, bo)
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person, members=[bo])
        for n in range(3):
            w.item(booking, f"Big {n}", owners=[lead_person], due=today, hours=16)
        w.item(booking, "Later", owners=[lead_person], due=today + 40 * DAY, hours=16)  # outside the window
        w.item(booking, "Small", owners=[bo], due=today, hours=8)
        w.item(booking, "Unsized", owners=[bo], group="started")

        data = hierarchy.build_hierarchy()

        team = data["teams"][0]
        assert team["name"] == "Engineering" and team["lead"]["name"] == "alex"
        assert [m["name"] for m in team["members"]] == ["alex", "bo"]  # by name, never by load
        alex = team["members"][0]
        assert alex["hours"] == 48 and alex["capacity_hours"] == 40 and alex["over_capacity"] is True
        assert alex["open"] == 4
        bo_entry = team["members"][1]
        assert bo_entry["hours"] == 8 and bo_entry["unestimated"] == 1 and bo_entry["over_capacity"] is False
        assert team["load"]["capacity_hours"] == 80
        assert team["load"]["by_portfolio"][0]["name"] == "Acme"
        coverage = data["team_coverage"]
        assert [p["name"] for p in coverage["people_over_capacity"]] == ["alex"]
        assert [p["slug"] for p in coverage["portfolios_without_team"]] == ["nova"]
        assert "Engineering" not in coverage["missing_core_teams"]
        assert "Design/Brand" in coverage["missing_core_teams"]

    def test_core_team_names(self):
        assert hierarchy.core_team_key("Design & Brand") == "design"
        assert hierarchy.core_team_key("Ops") == "operations"
        assert hierarchy.core_team_key("Content/Community") == "content"

    def test_ad_hoc_is_the_intake_workspaces(self, lead_person, today):
        intake = w.space(lead_person, "ad-hoc", "Ad-Hoc Work", kind="intake")
        requests = w.project(intake, "Requests", "REQ", lead=lead_person, kind=None)
        w.item(requests, "Late ask", due=today - DAY)
        w.item(requests, "Ask")
        w.item(requests, "Old ask", group="completed")

        ad_hoc = hierarchy.build_hierarchy()["ad_hoc"]

        assert (ad_hoc["open"], ad_hoc["overdue"], ad_hoc["total"]) == (2, 1, 3)


# ---------------------------------------------------------------------------------------
# who sees what
# ---------------------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
class TestScope:
    def test_member_sees_only_their_workspaces(self, acme, lead_person):
        outsider = w.person("riley", "Riley")
        orchid = w.space(outsider, "orchid", "Orchid")
        w.item(w.project(orchid, "Orchid Web", "ORW", lead=outsider), "Secret item")
        member = w.person("casey")
        w.join(acme, member)
        w.item(w.project(acme, "Booking", "BOOK", lead=lead_person), "Visible item")

        scope = hierarchy.scope_for(member)
        data = hierarchy.build_hierarchy(viewer=member, workspace_ids=scope["workspace_ids"])

        assert scope["workspace_ids"] == {acme.id} and scope["admin"] is False
        text = json.dumps(data)
        assert "Orchid" not in text and "riley" not in text and "Secret item" not in text
        assert data["scope"] == {"admin": False, "workspaces": 1}
        assert data["teams"] == [] and data["team_coverage"]["visible"] is False
        assert data["portfolios"][0]["can_decide"] is False

    def test_admin_sees_everything_and_can_narrow(self, acme, lead_person):
        boss = w.make_admin(w.person("morgan"))
        orchid = w.space(lead_person, "orchid", "Orchid")
        w.space(lead_person, "orchid-2", "Orchid 2", merged_into=orchid)

        assert hierarchy.scope_for(boss) == {
            "workspace_ids": None,
            "project_ids": None,
            "admin": True,
            "token_workspace_id": None,
        }
        narrowed = hierarchy.scope_for(boss, slug="orchid")["workspace_ids"]
        assert narrowed == {orchid.id, Workspace.objects.get(slug="orchid-2").id}
        data = hierarchy.build_hierarchy(viewer=boss, workspace_ids=narrowed)
        assert [p["slug"] for p in data["portfolios"]] == ["orchid"]
        assert data["portfolios"][0]["can_decide"] is True

    def test_unknown_and_invisible_slugs_answer_the_same(self, acme):
        member = w.person("casey")
        w.join(acme, member)
        w.space(w.person("riley"), "orchid", "Orchid")
        for slug in ("orchid", "no-such-place"):
            with pytest.raises(hierarchy.ScopeError) as error:
                hierarchy.scope_for(member, slug=slug)
            assert error.value.status == 404
            assert error.value.message == "No workspace you can see has that address."

    def test_workspace_token_sees_only_its_workspace(self, acme, lead_person):
        boss = w.make_admin(w.person("morgan"))
        orchid = w.space(lead_person, "orchid", "Orchid")
        assert hierarchy.scope_for(boss, token_workspace_id=orchid.id)["workspace_ids"] == {orchid.id}
        member = w.person("casey")
        w.join(acme, member)
        assert hierarchy.scope_for(member, token_workspace_id=orchid.id)["workspace_ids"] == set()

    def test_inactive_membership_sees_nothing(self, acme):
        member = w.person("casey")
        w.join(acme, member).__class__.objects.filter(member=member).update(is_active=False)
        assert hierarchy.scope_for(member)["workspace_ids"] == set()
        assert PortfolioProfile.objects.filter(workspace=acme).exists()


# ---------------------------------------------------------------------------------------
# privacy: what a member who isn't a PMO admin may read (review findings S1, S5, S6, S8)
# ---------------------------------------------------------------------------------------
def _private(target):
    Project.objects.filter(pk=target.pk).update(network=0)


@pytest.mark.unit
@pytest.mark.django_db
class TestWhoReadsWhat:
    def test_a_workspace_guest_sees_nothing(self, acme, lead_person):
        guest = w.person("gina", "Gina")
        w.join(acme, guest, role=5)
        secret = w.project(acme, "Secret Merger", "SEC", lead=lead_person)
        _private(secret)
        w.item(secret, "Fire the whole design team", group="started")

        scope = hierarchy.scope_for(guest)
        data = hierarchy.build_hierarchy(viewer=guest, scope=scope)

        assert scope["workspace_ids"] == set() and scope["project_ids"] == set()
        text = json.dumps(data)
        assert "Secret Merger" not in text and "Fire the whole design team" not in text
        assert data["portfolios"] == [] and data["projects"] == []

    def test_a_member_reads_only_the_projects_they_belong_to(self, acme, lead_person, today):
        casey = w.person("casey", "Casey")
        w.join(acme, casey)
        mine = w.project(acme, "Booking", "BOOK", lead=lead_person, members=[casey])
        payroll = w.project(acme, "Payroll", "PAY", lead=lead_person)
        _private(payroll)
        w.item(mine, "Visible work", group="started", owners=[casey], due=today)
        w.item(payroll, "Salary review for Casey", group="started", owners=[lead_person], due=today - DAY)
        program = w.program(acme, "BL", [mine, payroll], lead_project=mine, owner=lead_person)
        from plane.db.models import Decision

        Decision.objects.create(workspace=acme, project=payroll, kind="reviewed", note="Payroll reviewed")
        Decision.objects.create(workspace=acme, project=mine, kind="reviewed", note="Booking reviewed")

        scope = hierarchy.scope_for(casey)
        data = hierarchy.build_hierarchy(viewer=casey, scope=scope)

        assert scope["project_ids"] == {mine.id}
        text = json.dumps(data)
        assert "Payroll" not in text and "Salary review" not in text and str(payroll.id) not in text
        assert [p["id"] for p in data["projects"]] == [str(mine.id)]
        portfolio = _by_id(data["portfolios"], acme)
        assert portfolio["counts"]["open"] == 1 and portfolio["counts"]["overdue"] == 0
        assert data["baseline"]["open"] == 1
        entry = _by_id(data["programs"], program)
        assert [p["id"] for p in entry["projects"]] == [str(mine.id)]
        assert [d["note"] for d in portfolio["decisions"]] == ["Booking reviewed"]
        listed = [d["note"] for d in __import__("plane.pmo.decisions").pmo.decisions.recent(scope)]
        assert listed == ["Booking reviewed"]
        # the admin, and the system, still read everything
        assert len(hierarchy.build_hierarchy()["projects"]) == 2

    def test_a_workspace_admin_who_is_a_project_guest_reads_it_as_plane_lets_them(self, acme, lead_person):
        boss = w.person("bo")
        w.join(acme, boss, role=20)
        quiet_project = w.project(acme, "Quiet", "QT", lead=lead_person)
        ProjectMember.objects.create(project=quiet_project, member=boss, role=5, is_active=True)
        assert hierarchy.scope_for(boss)["project_ids"] == {quiet_project.id}
        casey = w.person("casey")
        w.join(acme, casey)
        ProjectMember.objects.create(project=quiet_project, member=casey, role=5, is_active=True)
        assert hierarchy.scope_for(casey)["project_ids"] == set()

    def test_a_projects_decisions_are_not_recorded_by_someone_who_cant_read_it(self, acme, lead_person):
        from plane.pmo import decisions

        casey = w.person("casey")
        w.join(acme, casey)
        payroll = w.project(acme, "Payroll", "PAY", lead=lead_person)
        with pytest.raises(decisions.DecisionError) as error:
            decisions.record(casey, {"project": str(payroll.id), "kind": "reviewed"}, hierarchy.scope_for(casey))
        assert error.value.status == 404

    def test_an_anchor_in_a_project_the_viewer_cant_read_shows_only_whether_it_is_done(self, acme, lead_person):
        casey = w.person("casey")
        riley = w.person("riley")
        w.join(acme, casey)
        hidden_space = w.space(riley, "acme-co", "Acme Co Hidden", owner=riley, merged_into=acme)
        web = w.project(acme, "Web", "WEB", lead=lead_person, members=[casey])
        hidden = w.project(hidden_space, "Hidden Ops", "HID", lead=riley)
        anchor = w.item(hidden, "Hidden anchor: buyout closes", owners=[riley])
        program = w.program(acme, "AC", [web, hidden], lead_project=hidden, anchor=anchor, owner=lead_person)

        data = hierarchy.build_hierarchy(viewer=casey, scope=hierarchy.scope_for(casey))

        entry = _by_id(data["programs"], program)
        assert entry["progress"]["anchor"] == {"done": False}
        text = json.dumps(data)
        assert "Hidden anchor" not in text and "acme-co" not in text and "riley" not in text
        # whoever may read the anchor's project still sees it in full
        full = _by_id(hierarchy.build_hierarchy()["programs"], program)
        assert full["progress"]["anchor"]["name"] == "Hidden anchor: buyout closes"

    @override_settings(PMO_TEAMS_WORKSPACE="pmo")
    def test_a_token_for_one_workspace_is_never_the_pmo_admin(self, acme, lead_person):
        boss = w.make_admin(w.person("morgan"))
        home = w.space(boss, "pmo", "PMO", kind=None)
        dana = w.person("dana_staff", "Dana")
        team = Team.objects.create(name="Engineering", workspace=home, lead=dana)
        TeamMember.objects.create(team=team, member=dana, workspace=home)

        scope = hierarchy.scope_for(boss, token_workspace_id=acme.id)
        data = hierarchy.build_hierarchy(viewer=boss, scope=scope)

        assert scope["admin"] is False and scope["workspace_ids"] == {acme.id}
        assert data["scope"] == {"admin": False, "workspaces": 1}
        assert data["teams"] == [] and data["team_coverage"]["visible"] is False
        assert "dana_staff" not in json.dumps(data)
        # what the person may decide doesn't depend on how they signed in (decisions.py agrees)
        assert _by_id(data["portfolios"], acme)["can_decide"] is True
        # signed in, the same admin sees the PMO's own view
        signed_in = hierarchy.build_hierarchy(viewer=boss, scope=hierarchy.scope_for(boss))
        assert signed_in["scope"]["admin"] is True and [t["name"] for t in signed_in["teams"]] == ["Engineering"]

    @override_settings(PMO_TEAMS_WORKSPACE="pmo")
    def test_a_guest_of_the_teams_workspace_does_not_see_the_teams(self, acme, lead_person):
        home = w.space(lead_person, "pmo", "PMO", kind=None)
        Team.objects.create(name="Engineering", workspace=home, lead=lead_person)
        guest = w.person("gina")
        w.join(home, guest, role=5)
        w.join(acme, guest)
        data = hierarchy.build_hierarchy(viewer=guest, scope=hierarchy.scope_for(guest))
        assert data["teams"] == [] and data["team_coverage"]["visible"] is False

    def test_changes_naming_other_workspaces_are_for_pmo_admins_only(self, acme, lead_person):
        from plane.db.models import Decision
        from plane.pmo import decisions

        boss = w.make_admin(w.person("morgan"))
        casey = w.person("casey")
        w.join(acme, casey)
        other = w.space(boss, "acme-holdings", "Acme Holdings", owner=boss)
        Decision.objects.create(
            workspace=acme,
            kind="reviewed",
            note="A PMO admin checked: this is a different client.",
            changes={"distinct_from": [[], [str(other.id)]], "last_reviewed_at": [None, "2026-12-01"]},
            decided_by=boss,
        )
        Decision.objects.create(workspace=acme, kind="merge", changes={"merged_into": [None, "acme-holdings"]})

        member_view = json.dumps(
            [hierarchy.build_hierarchy(viewer=casey, scope=hierarchy.scope_for(casey))]
            + decisions.recent(hierarchy.scope_for(casey))
        )
        assert str(other.id) not in member_view and "acme-holdings" not in member_view
        assert "Acme Holdings" not in member_view
        assert "last_reviewed_at" in member_view  # only what names other workspaces is left out

        admin_view = decisions.recent(hierarchy.scope_for(boss))
        assert {k for d in admin_view for k in d["changes"]} == {"distinct_from", "last_reviewed_at", "merged_into"}


# ---------------------------------------------------------------------------------------
# the rollup judges placement exactly as the gate does (shared decisions D3, D4, D5)
# ---------------------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
class TestConformanceAgreesWithTheGate:
    def _conformance(self, workspace):
        entry = next(p for p in hierarchy.build_hierarchy()["portfolios"] if p["id"] == str(workspace.id))
        return entry["counts"]["active_work"], entry["counts"]["active_passing_gate"]

    def test_work_already_in_a_duplicate_when_it_was_folded_still_counts(self, lead_person, today):
        from plane.db.models import Decision
        from plane.pmo import gate

        canon = w.space(lead_person, "acme", "Acme", owner=lead_person)
        dup = w.space(lead_person, "acme-co", "Acme Co")
        board = w.project(dup, "Old board", "OLD", lead=lead_person)
        before = w.item(board, "Started before the fold", group="started", owners=[lead_person], due=today)
        PortfolioProfile.objects.filter(workspace=dup).update(merged_into=canon)
        Decision.objects.create(workspace=dup, kind="merge", changes={"merged_into": [None, "acme"]})

        assert self._conformance(canon) == (1, 1)
        assert gate.evaluate(before)["violations"] == []

        after = w.item(board, "Started after the fold", group="started", owners=[lead_person], due=today)
        assert self._conformance(canon) == (2, 1)
        assert gate.evaluate(after)["violations"] == [rules.MERGED_DUPLICATE]

    def test_approved_ops_in_an_intake_workspace_counts(self, lead_person, today):
        intake = w.space(lead_person, "ad-hoc", "Ad-Hoc Work", kind="intake")
        desk = w.project(intake, "Approved ops", "OPS", lead=lead_person, kind="ops")
        inbox = w.project(intake, "Requests", "REQ", lead=lead_person, kind=None)
        w.item(desk, "Monthly report", group="started", owners=[lead_person], due=today)
        w.item(inbox, "Unsorted ask", group="started", owners=[lead_person], due=today)

        data = hierarchy.build_hierarchy()

        assert _by_id(data["projects"], desk)["counts"]["active_passing_gate"] == 1
        assert _by_id(data["projects"], inbox)["counts"]["active_passing_gate"] == 0

    def test_a_done_programs_projects_carry_on(self, acme, lead_person, today):
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)
        w.program(acme, "BL", [booking], lead_project=booking, status="done")
        w.item(booking, "Post-launch fix", group="started", owners=[lead_person], due=today)
        assert self._conformance(acme) == (1, 1)


# ---------------------------------------------------------------------------------------
# whose calendar "overdue" is on (shared decision D10)
# ---------------------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
class TestProjectCalendars:
    """A due date is a calendar date, so overdue is measured against the project's own today, not
    the server's. Two zones 25 hours apart: at any hour of the day at least one of them is on a
    different date from UTC, so the server's date would get one of these wrong."""

    def test_overdue_and_days_left_follow_each_projects_today(self, acme, lead_person):
        east_today = rules.local_today("Pacific/Kiritimati")
        west_today = rules.local_today("Pacific/Pago_Pago")
        east = w.project(acme, "East", "EST", lead=lead_person, tz="Pacific/Kiritimati", target_date=east_today)
        west = w.project(acme, "West", "WST", lead=lead_person, tz="Pacific/Pago_Pago", target_date=west_today)
        w.item(east, "Due yesterday in the east", owners=[lead_person], due=east_today - DAY)
        w.item(west, "Due today in the west", owners=[lead_person], due=west_today)

        data = hierarchy.build_hierarchy()

        east_entry, west_entry = _by_id(data["projects"], east), _by_id(data["projects"], west)
        assert east_entry["counts"]["overdue"] == 1 and len(east_entry["items"]["overdue"]) == 1
        assert west_entry["counts"]["overdue"] == 0 and west_entry["items"]["overdue"] == []
        assert east_entry["days_left"] == 0 and west_entry["days_left"] == 0
        assert data["baseline"]["overdue"] == 1

    def test_a_utc_project_is_on_the_pmo_calendar(self, acme, lead_person, settings):
        settings.PMO_TIME_ZONE = "Pacific/Kiritimati"
        today = rules.local_today("Pacific/Kiritimati")
        booking = w.project(acme, "Booking", "BOOK", lead=lead_person)  # Plane's default: "UTC"
        w.item(booking, "Due yesterday on the PMO's calendar", owners=[lead_person], due=today - DAY)

        data = hierarchy.build_hierarchy()

        assert _by_id(data["projects"], booking)["counts"]["overdue"] == 1
        assert data["today"] == today.isoformat()

    def test_a_given_today_pins_every_project(self, acme, lead_person):
        day = datetime.date(2027, 1, 15)
        east = w.project(acme, "East", "EST", lead=lead_person, tz="Pacific/Kiritimati")
        w.item(east, "Due on the day", owners=[lead_person], due=day)
        assert _by_id(hierarchy.build_hierarchy(today=day)["projects"], east)["counts"]["overdue"] == 0
        assert _by_id(hierarchy.build_hierarchy(today=day + DAY)["projects"], east)["counts"]["overdue"] == 1
