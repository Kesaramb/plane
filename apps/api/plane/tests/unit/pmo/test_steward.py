# Fork addition: tests for the daily steward (plane/pmo/steward.py), the PMO's second ask about the
# gaps nobody fixed at the moment of acting; its escalation to the Plane inbox; the buttons it adds
# to the guide (plane/pmo/guide.py); its management command; and the worker task that runs it daily.
#
# Built with the hierarchy test builders. Names are generic on purpose (Acme, Nova, Orchid): this
# repository is public. Celery is never reached: Quiet collects the guide's queued moments and
# Plane's activity writes.
import datetime
import io
import json
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from plane.db.models import (
    Cycle,
    CycleIssue,
    Decision,
    Issue,
    Notification,
    Nudge,
    NudgeLevel,
    PortfolioProfile,
    Program,
    ProjectMember,
    ProjectProfile,
    Team,
    WorkspaceMember,
)
from plane.pmo import guide, hierarchy, steward
from plane.tests.unit.pmo import hierarchy_world as w

DAY = datetime.timedelta(days=1)
pytestmark = [pytest.mark.unit, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def quiet():
    with w.Quiet() as q:
        yield q


@pytest.fixture
def today():
    return timezone.localdate()


@pytest.fixture
def acme(db):
    """A sound portfolio: owned, reviewed this week, one fully set-up project.

    Alex runs it (workspace owner, Portfolio owner, project lead); Sam works in it. On its own it
    gives the steward nothing to ask, so each test adds exactly the gap it is about."""
    lead = w.person("alex", "Alex")
    dev = w.person("sam", "Sam")
    space = w.space(lead, "acme", "Acme", owner=lead, last_reviewed_at=timezone.now())
    w.join(space, dev)
    proj = w.project(space, "Acme Launch", "ACM", lead=lead, members=[dev])
    return SimpleNamespace(lead=lead, dev=dev, space=space, proj=proj)


def age(nudge, hours):
    """Make a nudge look raised `hours` ago."""
    Nudge.objects.filter(pk=nudge.pk).update(created_at=timezone.now() - datetime.timedelta(hours=hours))


def open_keys(user=None):
    rows = Nudge.objects.filter(resolved_at__isnull=True, dismissed_at__isnull=True)
    if user is not None:
        rows = rows.filter(user=user)
    return sorted(rows.values_list("key", flat=True))


def ref(issue):
    return f"ACM-{issue.sequence_id}"


# ---------------------------------------------------------------------------------------
# 1. active work failing the gate
# ---------------------------------------------------------------------------------------
class TestGatePass:
    def test_a_sound_portfolio_gives_the_steward_nothing_to_ask(self, acme):
        summary = steward.run()
        assert summary["ok"] and summary["raised"] == 0 and summary["errors"] == 0
        assert not Nudge.objects.exists()

    def test_active_work_failing_the_gate_asks_its_one_owner(self, acme):
        issue = w.item(acme.proj, "Draft the brief", group="started", owners=[acme.dev])
        summary = steward.run()
        nudge = Nudge.objects.get(key=f"gate:{issue.id}")
        assert nudge.user_id == acme.dev.id and nudge.kind == "gate" and nudge.level == NudgeLevel.ACTION
        assert nudge.issue_id == issue.id and "no due date" in nudge.message
        assert {"set_due", "open"} <= {a["id"] for a in nudge.actions}
        assert summary["by_kind"] == {"gate": 1} and summary["people"] == 1

    def test_unowned_active_work_goes_to_the_project_lead(self, acme, today):
        issue = w.item(acme.proj, "Fix the footer", group="started", due=today + DAY)
        steward.run()
        nudge = Nudge.objects.get(key=f"gate:{issue.id}")
        assert nudge.user_id == acme.lead.id and "nobody owns it" in nudge.message
        assert any(a["id"] == "assign_me" for a in nudge.actions)

    def test_work_with_two_owners_goes_to_the_project_lead_to_keep_one(self, acme, today):
        issue = w.item(acme.proj, "Pick the font", group="started", owners=[acme.lead, acme.dev], due=today)
        steward.run()
        nudge = Nudge.objects.get(key=f"gate:{issue.id}")
        assert nudge.user_id == acme.lead.id
        assert sorted(a["value"] for a in nudge.actions if a["id"] == "keep_only") == sorted(
            [str(acme.lead.id), str(acme.dev.id)]
        )

    def test_work_that_became_active_when_its_cycle_started_is_caught(self, acme, today):
        # planned into a cycle that was upcoming at the time and is running now: no request checked it
        issue = w.item(acme.proj, "Ship the landing page", group="unstarted", owners=[acme.dev])
        # ends after any "Friday" choice, so "End of cycle" is a choice of its own
        sprint = w.cycle(acme.proj, acme.lead, today - DAY, today + 9 * DAY, "AC-S1")
        CycleIssue.objects.create(cycle=sprint, issue=issue, project=acme.proj, workspace=acme.space)
        steward.run()
        nudge = Nudge.objects.get(key=f"gate:{issue.id}")
        assert nudge.user_id == acme.dev.id and "AC-S1" in nudge.message
        assert any(a["id"] == "set_due" and a["label"] == "End of cycle" for a in nudge.actions)

    def test_work_that_isnt_active_yet_is_left_alone(self, acme):
        w.item(acme.proj, "Someday", group="backlog")
        w.item(acme.proj, "Next week", group="unstarted", owners=[acme.dev])
        w.item(acme.proj, "Finished", group="completed")
        assert steward.run()["raised"] == 0

    @pytest.mark.parametrize(
        "profile", [{"work_gate": "off"}, {"kind": "template"}, {"status": "killed"}, {"status": "archived"}]
    )
    def test_quiet_where_the_gate_is_off_or_the_workspace_is_a_template_or_closed(self, acme, profile):
        PortfolioProfile.objects.filter(workspace=acme.space).update(**profile)
        w.item(acme.proj, "Orphan", group="started")
        w.item(acme.proj, "Late", group="unstarted", owners=[acme.dev], due=timezone.localdate() - DAY)
        summary = steward.run()
        assert summary["raised"] == 0 and not Nudge.objects.exists()

    def test_plane_seed_items_in_a_starter_workspace_are_not_chased(self, db):
        owner = w.person("olive", "Olive")
        space = w.space(owner, "orchid", "Orchid", kind=None)
        proj = w.project(space, "Orchid Start", "ORC", lead=owner, kind=None)
        w.item(proj, "Welcome to Plane 👋", group="started")
        w.item(proj, "2. Invite your team 🤜🤛", group="started")
        summary = steward.run()
        assert summary["raised"] == 0 and not Nudge.objects.exists()

    def test_shared_work_outside_a_portfolio_is_asked_about(self, db, today):
        owner = w.person("olive", "Olive")
        space = w.space(owner, "intake", "Requests", kind="intake", owner=owner)
        proj = w.project(space, "Requests Board", "REQ", lead=owner)
        issue = w.item(proj, "Banner for the sale", group="started", owners=[owner], due=today + DAY)
        steward.run()
        nudge = Nudge.objects.get(key=f"gate:{issue.id}")
        assert "not in a Portfolio" in nudge.message and "client's Portfolio workspace" in nudge.message


# ---------------------------------------------------------------------------------------
# 2–3. silent and overdue work
# ---------------------------------------------------------------------------------------
class TestSilentAndOverdue:
    def test_work_gone_quiet_asks_its_owner_if_they_are_still_on_it(self, acme, today):
        issue = w.item(acme.proj, "Edit the video", "started", owners=[acme.dev], due=today + 3 * DAY, silent_days=6)
        steward.run()
        nudge = Nudge.objects.get(key=f"silent:{issue.id}")
        assert nudge.user_id == acme.dev.id and nudge.title == f"Still on {ref(issue)}?"
        # "Still on it" answers the question; the banner's own "Not now" is the snooze
        assert [a["id"] for a in nudge.actions] == ["complete", "to_todo", "still_on_it", "open"]

    def test_recently_touched_work_is_not_silent(self, acme, today):
        w.item(acme.proj, "Edit the video", "started", owners=[acme.dev], due=today + 3 * DAY, silent_days=2)
        assert steward.run()["raised"] == 0

    def test_quiet_work_settles_as_soon_as_anyone_updates_it(self, acme, today):
        issue = w.item(acme.proj, "Edit the video", "started", owners=[acme.dev], due=today + 3 * DAY, silent_days=6)
        steward.run()
        Issue.objects.filter(pk=issue.pk).update(updated_at=timezone.now())
        summary = steward.run()
        assert summary["resolved"] == 1 and summary["raised"] == 0
        assert Nudge.objects.get(key=f"silent:{issue.id}").resolved_at is not None

    def test_still_on_it_back_to_todo_moves_the_item(self, acme, today):
        issue = w.item(acme.proj, "Edit the video", "started", owners=[acme.dev], due=today + 3 * DAY, silent_days=6)
        steward.run()
        nudge = Nudge.objects.get(key=f"silent:{issue.id}")
        assert guide.act(nudge, acme.dev, "to_todo") == f"{ref(issue)} is back in Todo."
        issue.refresh_from_db()
        nudge.refresh_from_db()
        assert issue.state.group == "unstarted" and nudge.resolved_at is not None

    def test_overdue_work_asks_its_owner_for_a_date_it_can_really_land(self, acme, today):
        issue = w.item(acme.proj, "Send the invoice", owners=[acme.dev], due=today - 2 * DAY)
        steward.run()
        nudge = Nudge.objects.get(key=f"overdue:{issue.id}")
        assert nudge.user_id == acme.dev.id and nudge.level == NudgeLevel.ACTION
        dates = [a["value"] for a in nudge.actions if a["id"] == "set_due"]
        assert dates[:2] == [today.isoformat(), (today + DAY).isoformat()]
        assert {"complete", "open"} <= {a["id"] for a in nudge.actions}
        assert guide.act(nudge, acme.dev, "set_due", (today + DAY).isoformat()).startswith(f"{ref(issue)} is due")
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None

    def test_an_open_overdue_nudge_keeps_its_dates_current(self, acme, today):
        # raised yesterday: today is still among its dates ("Due tomorrow"), but its "Due today" is past
        issue = w.item(acme.proj, "Send the invoice", owners=[acme.dev], due=today - 5 * DAY)
        nudge = steward.raise_overdue(issue, acme.dev.id, today=today - DAY)
        assert steward.offered_dates(nudge)[:2] == [(today - DAY).isoformat(), today.isoformat()]
        assert guide.refresh(nudge) is False
        nudge.refresh_from_db()
        assert nudge.actions[0] == {"id": "set_due", "label": "Due today", "value": today.isoformat()}

    def test_the_next_run_brings_yesterdays_overdue_dates_up_to_today(self, acme, today):
        issue = w.item(acme.proj, "Send the invoice", owners=[acme.dev], due=today - 5 * DAY)
        steward.run(today=today - DAY)
        nudge = Nudge.objects.get(key=f"overdue:{issue.id}")
        assert steward.offered_dates(nudge)[0] == (today - DAY).isoformat()
        summary = steward.run()
        nudge.refresh_from_db()
        assert nudge.is_open and steward.offered_dates(nudge)[0] == today.isoformat()
        assert summary["raised"] == 0 and summary["resolved"] == 0

    def test_overdue_work_nobody_owns_is_not_asked_of_anyone_until_it_is_active(self, acme, today):
        w.item(acme.proj, "Unowned and late", due=today - DAY)
        assert steward.run()["raised"] == 0

    @pytest.mark.parametrize("profile", [{"work_gate": "off"}, {"kind": "template"}, {"status": "killed"}])
    def test_where_the_steward_goes_quiet_what_it_asked_there_settles(self, acme, today, profile):
        quiet = w.item(acme.proj, "Edit the video", "started", owners=[acme.dev], due=today + DAY, silent_days=6)
        late = w.item(acme.proj, "Send the invoice", owners=[acme.dev], due=today - DAY)
        PortfolioProfile.objects.filter(workspace=acme.space).update(last_reviewed_at=None)
        steward.run()
        assert open_keys() == sorted([f"overdue:{late.id}", f"review:{acme.space.id}", f"silent:{quiet.id}"])
        PortfolioProfile.objects.filter(workspace=acme.space).update(**profile)
        summary = steward.run()
        assert open_keys() == [] and summary["resolved"] == 3


# ---------------------------------------------------------------------------------------
# 4–5. projects and workspaces nobody has placed
# ---------------------------------------------------------------------------------------
class TestProjectsAndWorkspaces:
    def test_unclassified_project_with_open_work_asks_its_lead(self, acme):
        proj = w.project(acme.space, "Acme Retainer", "RET", lead=acme.dev, kind=None)
        w.item(proj, "Monthly report")
        steward.run()
        nudge = Nudge.objects.get(key=f"classify_project:{proj.id}")
        assert nudge.user_id == acme.dev.id
        assert {a["value"] for a in nudge.actions if a["id"] == "set_project_kind"} == {"project", "ops", "folder"}

    def test_a_project_without_a_lead_goes_to_whoever_runs_the_workspace(self, acme):
        proj = w.project(acme.space, "Acme Ops", "OPS", lead=None, kind=None)
        w.item(proj, "Renew the domain")
        steward.run()
        assert Nudge.objects.get(key=f"classify_project:{proj.id}").user_id == acme.lead.id

    def test_a_project_with_no_open_work_is_not_asked_about(self, acme):
        proj = w.project(acme.space, "Acme Archive", "ARC", lead=acme.dev, kind=None)
        w.item(proj, "Old thing", group="completed")
        assert steward.run()["raised"] == 0

    def test_classified_project_missing_its_setup_asks_its_lead(self, acme):
        proj = w.project(acme.space, "Acme Rebrand", "REB", lead=acme.dev, deliverable="", target_date=None)
        w.item(proj, "Logo options")
        steward.run()
        nudge = Nudge.objects.get(key=f"project_setup:{proj.id}")
        assert nudge.user_id == acme.dev.id
        assert nudge.title == "Acme Rebrand needs an end date and a deliverable"

    def test_workspace_with_real_work_but_no_place_in_the_hierarchy_asks_its_owner(self, db):
        owner = w.person("olive", "Olive")
        space = w.space(owner, "orchid", "Orchid", kind=None)
        proj = w.project(space, "Orchid Site", "ORC", lead=owner)
        w.item(proj, "Homepage copy")
        steward.run()
        nudge = Nudge.objects.get(key=f"classify_workspace:{space.id}")
        assert nudge.user_id == owner.id and nudge.workspace_id == space.id


# ---------------------------------------------------------------------------------------
# 6. programs
# ---------------------------------------------------------------------------------------
def build_program(acme, today, reviewed=True):
    """[BL]: two projects, Booking leading with a running BL-S1; Listing has no cycle yet. One
    handoff links them (Booking's checkout waits on Listing's feed), so cycles are the only gap."""
    booking = w.project(acme.space, "Booking", "BOOK", lead=acme.lead)
    listing = w.project(acme.space, "Listing", "LIST", lead=acme.lead)
    anchor = w.item(booking, "First booking confirmed")
    w.relate(w.item(booking, "Checkout"), w.item(listing, "Listing feed", due=today + 5 * DAY))
    w.cycle(booking, acme.lead, today - DAY, today + 12 * DAY, "BL-S1")
    program = w.program(
        acme.space,
        "BL",
        [booking, listing],
        lead_project=booking,
        anchor=anchor,
        owner=acme.lead,
        last_reviewed_at=timezone.now() if reviewed else None,
    )
    return program, booking, listing


class TestPrograms:
    def test_cycles_out_of_step_are_one_button_for_the_program_lead(self, acme, today):
        program, _, listing = build_program(acme, today)
        steward.run()
        nudge = Nudge.objects.get(key=f"program:{program.id}")
        assert nudge.user_id == acme.lead.id and nudge.program_id == program.id
        assert "Listing needs a cycle" in nudge.message and "BL-S1" in nudge.message
        assert nudge.actions[0] == {"id": "sync_cycle", "label": "Add 1 matching cycle"}
        assert guide.act(nudge, acme.lead, "sync_cycle") == "Created 1 cycle."
        assert Cycle.objects.filter(project=listing, name="BL-S1").exists()
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None

    def test_structural_gaps_are_asked_without_a_sync_button(self, acme):
        booking = w.project(acme.space, "Booking", "BOOK", lead=acme.lead)
        program = w.program(
            acme.space,
            "BK",
            [booking],
            lead_project=booking,
            owner=acme.dev,
            outcome_metric="",
            last_reviewed_at=timezone.now(),
        )
        steward.run()
        nudge = Nudge.objects.get(key=f"program:{program.id}")
        assert nudge.user_id == acme.dev.id
        assert "2+ projects" in nudge.message and "outcome metric" in nudge.message
        assert all(a["id"] != "sync_cycle" for a in nudge.actions)

    def test_a_paused_program_is_left_for_its_review(self, acme, today):
        program, _, _ = build_program(acme, today)
        Program.objects.filter(pk=program.pk).update(status="paused")
        steward.run()
        assert not Nudge.objects.filter(kind="program").exists()


# ---------------------------------------------------------------------------------------
# 7. duplicate portfolios
# ---------------------------------------------------------------------------------------
@pytest.fixture
def nova(acme):
    """Nova OS, a standing Portfolio, and NovaOS, a stray second workspace for the same client."""
    standing = w.space(acme.lead, "nova", "Nova OS", owner=acme.lead, last_reviewed_at=timezone.now())
    stray = w.space(acme.dev, "novaos", "NovaOS", kind=None)
    return SimpleNamespace(standing=standing, stray=stray)


class TestDuplicates:
    def test_one_client_in_two_workspaces_asks_the_pmo_admins_to_fold_one(self, acme, nova):
        admin = w.make_admin(w.person("pat", "Pat"))
        steward.run()
        nudge = Nudge.objects.get(user=admin, kind="duplicates")
        assert nudge.key == f"duplicates:{nova.stray.id}" and nudge.workspace_id == nova.stray.id
        assert nudge.title == "Is NovaOS the same client as Nova OS?"
        assert [a["value"] for a in nudge.actions if a["id"] == "merge_into"] == [str(nova.standing.id)]
        assert any(a["id"] == "not_duplicates" for a in nudge.actions)
        assert guide.act(nudge, admin, "merge_into", str(nova.standing.id)) == "Merged."
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None
        assert PortfolioProfile.objects.get(workspace=nova.stray).merged_into_id == nova.standing.id
        steward.run()
        assert Nudge.objects.filter(kind="duplicates").count() == 1

    def test_different_clients_is_recorded_and_never_asked_again(self, acme, nova):
        admin = w.make_admin(w.person("pat", "Pat"))
        steward.run()
        nudge = Nudge.objects.get(user=admin, kind="duplicates")
        guide.act(nudge, admin, "not_duplicates")
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None
        decision = Decision.objects.get(workspace=nova.stray)
        assert decision.kind == "reviewed" and decision.decided_by_id == admin.id
        assert decision.changes["distinct_from"][-1] == [str(nova.standing.id)]
        steward.run()
        assert Nudge.objects.filter(kind="duplicates").count() == 1

    def test_without_pmo_admins_nobody_is_asked_to_merge(self, acme, nova):
        steward.run()
        assert not Nudge.objects.filter(kind="duplicates").exists()


# ---------------------------------------------------------------------------------------
# 8. portfolio owners and weekly reviews
# ---------------------------------------------------------------------------------------
class TestPortfoliosAndReviews:
    def test_a_portfolio_nobody_owns_asks_the_pmo_admins(self, acme):
        admin = w.make_admin(w.person("pat", "Pat"))
        PortfolioProfile.objects.filter(workspace=acme.space).update(owner=None)
        steward.run()
        nudge = Nudge.objects.get(key=f"portfolio:{acme.space.id}")
        assert nudge.user_id == admin.id and nudge.title == "Who owns Acme?"
        choices = [a for a in nudge.actions if a["id"] == "set_portfolio_owner"]
        assert choices[0] == {"id": "set_portfolio_owner", "label": "I do", "value": str(admin.id)}
        assert str(acme.lead.id) in {a["value"] for a in choices}  # the workspace's admin is offered
        assert guide.act(nudge, admin, "set_portfolio_owner", str(acme.lead.id)) == "alex owns Acme."
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None
        assert PortfolioProfile.objects.get(workspace=acme.space).owner_id == acme.lead.id

    def test_without_pmo_admins_whoever_runs_the_workspace_is_asked(self, acme):
        PortfolioProfile.objects.filter(workspace=acme.space).update(owner=None)
        steward.run()
        nudge = Nudge.objects.get(key=f"portfolio:{acme.space.id}")
        assert nudge.user_id == acme.lead.id
        assert guide.act(nudge, acme.lead, "set_portfolio_owner", str(acme.lead.id)) == "You own Acme."

    def test_an_owner_can_only_be_one_of_the_offered_people(self, acme):
        PortfolioProfile.objects.filter(workspace=acme.space).update(owner=None)
        steward.run()
        nudge = Nudge.objects.get(key=f"portfolio:{acme.space.id}")
        with pytest.raises(guide.ActionError):
            guide.act(nudge, acme.lead, "set_portfolio_owner", str(acme.dev.id))
        assert PortfolioProfile.objects.get(workspace=acme.space).owner_id is None

    @pytest.mark.parametrize("last_reviewed", [None, 9])
    def test_a_stale_weekly_review_is_one_click_to_record(self, acme, last_reviewed):
        when = None if last_reviewed is None else timezone.now() - last_reviewed * DAY
        PortfolioProfile.objects.filter(workspace=acme.space).update(last_reviewed_at=when)
        steward.run()
        nudge = Nudge.objects.get(key=f"review:{acme.space.id}")
        assert nudge.user_id == acme.lead.id and nudge.title == "Weekly review for Acme"
        assert ("hasn't been reviewed yet" in nudge.message) == (last_reviewed is None)
        assert nudge.actions[0] == {"id": "mark_reviewed", "label": "Reviewed, no change"}
        assert guide.act(nudge, acme.lead, "mark_reviewed") == "Acme marked as reviewed."
        decision = Decision.objects.get(workspace=acme.space)
        assert decision.kind == "reviewed" and decision.decided_by_id == acme.lead.id
        reviewed = PortfolioProfile.objects.get(workspace=acme.space).last_reviewed_at
        assert reviewed > timezone.now() - datetime.timedelta(minutes=1)
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None

    def test_a_review_held_this_week_is_not_asked_for(self, acme):
        PortfolioProfile.objects.filter(workspace=acme.space).update(last_reviewed_at=timezone.now() - 7 * DAY)
        assert steward.run()["raised"] == 0

    def test_a_stale_program_sync_asks_the_program_lead(self, acme, today):
        program, _, _ = build_program(acme, today, reviewed=False)
        steward.run()
        nudge = Nudge.objects.get(key=f"review:program:{program.id}")
        assert nudge.user_id == acme.lead.id and nudge.program_id == program.id
        assert guide.act(nudge, acme.lead, "mark_reviewed") == "[BL] BL launch marked as reviewed."
        program.refresh_from_db()
        assert program.last_reviewed_at is not None
        assert Decision.objects.filter(program=program, kind="reviewed").exists()
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None

    def test_mark_reviewed_is_for_people_who_may_decide(self, acme):
        PortfolioProfile.objects.filter(workspace=acme.space).update(last_reviewed_at=None)
        steward.run()
        nudge = Nudge.objects.get(key=f"review:{acme.space.id}")
        # the owner stepped down as workspace admin and handed the Portfolio on
        WorkspaceMember.objects.filter(workspace=acme.space, member=acme.lead).update(role=15)
        PortfolioProfile.objects.filter(workspace=acme.space).update(owner=acme.dev)
        with pytest.raises(guide.ActionError) as err:
            guide.act(nudge, acme.lead, "mark_reviewed")
        assert err.value.status == 403
        assert not Decision.objects.exists()


# ---------------------------------------------------------------------------------------
# 9. escalation to the Plane inbox
# ---------------------------------------------------------------------------------------
class TestEscalation:
    def test_a_nudge_unanswered_for_a_day_goes_to_the_inbox_once(self, acme):
        issue = w.item(acme.proj, "Draft the brief", group="started", owners=[acme.dev])
        steward.run()
        nudge = Nudge.objects.get(key=f"gate:{issue.id}")
        assert not Notification.objects.exists()  # the card on the page comes first
        age(nudge, hours=25)
        assert steward.run()["escalated"] == 1
        note = Notification.objects.get()
        assert note.receiver_id == acme.dev.id and note.sender == "in_app:pmo:guide"
        assert note.entity_name == "issue" and note.entity_identifier == issue.id
        assert note.workspace_id == acme.space.id and note.project_id == acme.proj.id
        assert note.data["issue"] == {
            "id": str(issue.id),
            "name": "Draft the brief",
            "identifier": "ACM",
            "sequence_id": issue.sequence_id,
            "state_name": "In Progress",
            "state_group": "started",
        }
        activity = note.data["issue_activity"]
        assert activity["verb"] == "created" and activity["field"] == "comment"
        assert {"id", "actor", "new_value", "old_value"} <= set(activity)
        assert "no due date" in activity["new_value"] and note.message_stripped.startswith("PMO: ")
        nudge.refresh_from_db()
        assert nudge.notified_at is not None
        steward.run()
        steward.run()
        assert Notification.objects.count() == 1

    def test_not_before_a_day_has_passed(self, acme):
        issue = w.item(acme.proj, "Draft the brief", group="started", owners=[acme.dev])
        steward.run()
        # a day less the hour's slack (steward.ESCALATE_SLACK) is what the next daily run posts
        age(Nudge.objects.get(key=f"gate:{issue.id}"), hours=22)
        assert steward.run()["escalated"] == 0
        assert not Notification.objects.exists()

    def test_notices_and_nudges_without_a_work_item_are_never_escalated(self, acme, today):
        issue = w.item(acme.proj, "Settled", group="started", owners=[acme.dev], due=today + DAY)
        notice = guide.raise_nudge(
            acme.dev.id,
            f"autofix_owner:{issue.id}",
            "autofix",
            f"{ref(issue)} is yours now",
            level=NudgeLevel.INFO,
            workspace_id=acme.space.id,
            project_id=acme.proj.id,
            issue_id=issue.id,
        )
        proj = w.project(acme.space, "Acme Retainer", "RET", lead=acme.dev, kind=None)
        w.item(proj, "Monthly report")
        steward.run()
        age(notice, hours=30)
        age(Nudge.objects.get(key=f"classify_project:{proj.id}"), hours=30)
        assert steward.run()["escalated"] == 0
        assert not Notification.objects.exists()

    def test_a_gap_fixed_in_the_meantime_is_not_posted(self, acme, today):
        issue = w.item(acme.proj, "Draft the brief", group="started", owners=[acme.dev])
        steward.run()
        age(Nudge.objects.get(key=f"gate:{issue.id}"), hours=30)
        Issue.objects.filter(pk=issue.pk).update(target_date=today + DAY)
        assert steward.run()["escalated"] == 0
        assert not Notification.objects.exists()

    def test_nothing_is_posted_from_where_the_steward_is_quiet(self, acme):
        # raised by the guide when Sam started it; the workspace was set aside as a template since
        issue = w.item(acme.proj, "Draft the brief", group="started", owners=[acme.dev])
        nudge = guide.raise_gate_nudge(issue)
        PortfolioProfile.objects.filter(workspace=acme.space).update(kind="template")
        age(nudge, hours=30)
        assert steward.run()["escalated"] == 0
        assert not Notification.objects.exists()

    def test_a_failed_snapshot_is_reported_not_raised(self, acme, monkeypatch):
        monkeypatch.setattr(steward.Steward, "load", lambda self: 1 / 0)
        summary = steward.run()
        assert summary["ok"] is False and summary["errors"] == 1 and summary["raised"] == 0

    def test_inbox_posts_are_capped_per_person_too(self, acme):
        for n in range(3):
            w.item(acme.proj, f"Gap {n}", group="started", owners=[acme.dev])
        steward.run()
        for nudge in Nudge.objects.all():
            age(nudge, hours=30)
        summary = steward.run(per_user_cap=2)
        assert summary["escalated"] == 2 and summary["escalation_held"] == 1
        assert steward.run(per_user_cap=2)["escalated"] == 1
        assert Notification.objects.filter(receiver=acme.dev).count() == 3


# ---------------------------------------------------------------------------------------
# 10. housekeeping, the cap, snoozes and repeat runs
# ---------------------------------------------------------------------------------------
class TestHousekeeping:
    def test_two_runs_in_a_row_raise_nothing_new(self, acme, today):
        w.item(acme.proj, "Owned, undated", group="started", owners=[acme.dev])
        w.item(acme.proj, "Unowned", group="started", due=today)
        w.item(acme.proj, "Late", owners=[acme.dev], due=today - DAY)
        first = steward.run()
        assert first["raised"] == 3
        before = sorted(Nudge.objects.values_list("user_id", "key"))
        second = steward.run()
        assert sorted(Nudge.objects.values_list("user_id", "key")) == before
        assert second["raised"] == 0 and second["kept"] == 3 and second["resolved"] == 0

    def test_a_gap_fixed_anywhere_is_settled_by_the_next_run(self, acme, today):
        issue = w.item(acme.proj, "Draft the brief", group="started", owners=[acme.dev])
        steward.run()
        Issue.objects.filter(pk=issue.pk).update(target_date=today + DAY)
        assert steward.run()["resolved"] == 1
        assert Nudge.objects.get(key=f"gate:{issue.id}").resolved_at is not None

    def test_a_snoozed_nudge_stays_quiet_until_the_snooze_lapses(self, acme):
        issue = w.item(acme.proj, "Draft the brief", group="started", owners=[acme.dev])
        steward.run()
        nudge = Nudge.objects.get(key=f"gate:{issue.id}")
        guide.dismiss(nudge)
        summary = steward.run()
        assert summary["snoozed"] == 1 and summary["raised"] == 0 and open_keys() == []
        Nudge.objects.filter(pk=nudge.pk).update(dismissed_at=timezone.now() - guide.SNOOZE - DAY)
        assert steward.run()["raised"] == 1
        assert open_keys(acme.dev) == [f"gate:{issue.id}"]

    def test_nobody_wakes_up_to_a_wall(self, acme, today):
        w.item(acme.proj, "Late", owners=[acme.dev], due=today - DAY)
        gaps = [w.item(acme.proj, f"Gap {n}", group="started", owners=[acme.dev]) for n in range(3)]
        summary = steward.run(per_user_cap=2)
        # the most important first: two of the three gate gaps; the third and the overdue item wait
        assert open_keys(acme.dev) == sorted(f"gate:{issue.id}" for issue in gaps[:2])
        assert summary["held"] == 2
        for nudge in Nudge.objects.all():
            age(nudge, hours=24)  # tomorrow
        steward.run(per_user_cap=2)
        kinds = Nudge.objects.filter(user=acme.dev).values_list("kind", flat=True)
        assert sorted(kinds) == ["gate", "gate", "gate", "overdue"]

    def test_no_new_nudges_while_a_full_list_is_still_open(self, acme, today, monkeypatch):
        monkeypatch.setattr(steward, "OPEN_CEILING", 2)
        first = [w.item(acme.proj, f"Gap {n}", group="started", owners=[acme.dev]) for n in range(2)]
        steward.run()
        later = [w.item(acme.proj, f"Later {n}", group="started", owners=[acme.dev]) for n in range(2)]
        summary = steward.run()
        assert summary["raised"] == 0 and summary["held"] == 2 and len(open_keys(acme.dev)) == 2
        Issue.objects.filter(pk=first[0].pk).update(target_date=today + DAY)  # Sam settles one
        steward.run()
        assert open_keys(acme.dev) == sorted([f"gate:{first[1].id}", f"gate:{later[0].id}"])

    def test_the_cap_is_per_person(self, acme, today):
        for n in range(3):
            w.item(acme.proj, f"Mine {n}", group="started", owners=[acme.dev])
            w.item(acme.proj, f"Nobody's {n}", group="started", due=today)
        steward.run(per_user_cap=1)
        assert len(open_keys(acme.dev)) == 1 and len(open_keys(acme.lead)) == 1

    def test_one_card_per_item_at_a_time(self, acme, today):
        issue = w.item(acme.proj, "Stuck", "started", owners=[acme.dev], due=today - 2 * DAY, silent_days=7)
        steward.run()
        assert list(Nudge.objects.filter(issue=issue).values_list("kind", flat=True)) == ["silent"]
        Issue.objects.filter(pk=issue.pk).update(updated_at=timezone.now())  # Sam answered the item
        steward.run()
        assert open_keys(acme.dev) == [f"overdue:{issue.id}"]

    def test_one_failing_pass_does_not_stop_the_others(self, acme, monkeypatch):
        issue = w.item(acme.proj, "Draft the brief", group="started", owners=[acme.dev])
        monkeypatch.setattr(steward.Steward, "pass_programs", lambda self: 1 / 0)
        summary = steward.run()
        assert summary["errors"] == 1 and summary["ok"] is False
        assert open_keys(acme.dev) == [f"gate:{issue.id}"]

    def test_nothing_runs_when_the_guide_is_switched_off(self, acme, settings):
        settings.PMO_GUIDE_ENABLED = False
        w.item(acme.proj, "Draft the brief", group="started", owners=[acme.dev])
        summary = steward.run()
        assert summary["skipped"] and not Nudge.objects.exists()

    def test_reads_in_bulk_whatever_the_number_of_items(self, acme, today):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                summary = steward.run(dry_run=True)
            assert summary["ok"]
            return len(captured.captured_queries)

        for n in range(3):
            w.item(acme.proj, f"Gap {n}", group="started", owners=[acme.dev])
        few = queries()
        for n in range(30):
            w.item(acme.proj, f"Quiet {n}", "started", owners=[acme.lead], due=today - DAY, silent_days=6)
            w.item(acme.proj, f"Orphan {n}", group="started")
        assert queries() == few


# ---------------------------------------------------------------------------------------
# 11. gaps only in where the work sits (F2 / D2)
# ---------------------------------------------------------------------------------------
class TestPlacementGaps:
    def test_the_card_goes_to_whoever_can_settle_it_and_never_to_an_inbox(self, acme, today):
        # Sam owns it and dated it: all that's wrong is where it sits, which Sam can't change. (Work
        # under way in a paused Portfolio is asked about once for the whole Portfolio: TestPausedWork.)
        PortfolioProfile.objects.filter(workspace=acme.space).update(kind="intake")
        issue = w.item(acme.proj, "Real work", group="started", owners=[acme.dev], due=today + 3 * DAY)
        steward.run()
        nudge = Nudge.objects.get(key=f"gate:{issue.id}")
        assert nudge.user_id == acme.lead.id  # the Portfolio owner
        assert not Nudge.objects.filter(user=acme.dev).exists()
        age(nudge, hours=25)
        summary = steward.run()
        assert summary["escalated"] == 0 and not Notification.objects.exists()
        nudge.refresh_from_db()
        assert nudge.is_open and nudge.notified_at is None
        assert steward.run(dry_run=True)["would_post"] == []

    def test_with_an_owner_or_date_gap_too_the_owner_hears_only_about_that(self, acme):
        PortfolioProfile.objects.filter(workspace=acme.space).update(status="paused")
        issue = w.item(acme.proj, "Undated", group="started", owners=[acme.dev])
        steward.run()
        nudge = Nudge.objects.get(key=f"gate:{issue.id}")
        assert nudge.user_id == acme.dev.id
        assert "no due date" in nudge.message and "paused" not in nudge.message

    def test_work_already_in_a_folded_duplicate_is_not_held_against_it(self, acme, today):
        # folded after the item was made: it is the Portfolio's work now, not "new work" in a duplicate
        stray = w.space(acme.lead, "acme-co", "Acme Co", merged_into=acme.space)
        w.join(stray, acme.dev)
        proj = w.project(stray, "Old board", "OLD", lead=acme.lead, members=[acme.dev])
        issue = w.item(proj, "Started before the fold", group="started", owners=[acme.dev], due=today + 3 * DAY)
        PortfolioProfile.objects.filter(workspace=stray).update(merged_at=timezone.now() + DAY)
        steward.run()
        assert not Nudge.objects.filter(key=f"gate:{issue.id}").exists()

    def test_work_started_in_a_folded_duplicate_after_the_fold_stays_flagged(self, acme, today):
        # the fold time is stored: saving the duplicate's profile later doesn't move it
        stray = w.space(acme.lead, "acme-co", "Acme Co", merged_into=acme.space)
        w.join(stray, acme.dev)
        proj = w.project(stray, "Old board", "OLD", lead=acme.lead, members=[acme.dev])
        issue = w.item(proj, "Started after the fold", group="started", owners=[acme.dev], due=today + 3 * DAY)
        profile = PortfolioProfile.objects.get(workspace=stray)
        PortfolioProfile.objects.filter(pk=profile.pk).update(merged_at=issue.created_at - DAY)
        profile.refresh_from_db()
        profile.notes = "Checked."
        profile.save()
        steward.run()
        assert Nudge.objects.filter(key=f"gate:{issue.id}", resolved_at__isnull=True).exists()


# ---------------------------------------------------------------------------------------
# 11b. work under way where a portfolio or program was paused: one card per pause, not per item
# ---------------------------------------------------------------------------------------
class TestPausedWork:
    """Pausing stops new work, not what is under way. The person who paused it is asked once about
    the work still going there (steward_actions "paused_work"), not once per item every night."""

    def pause(self, acme, at=None):
        PortfolioProfile.objects.filter(workspace=acme.space).update(status="paused")
        decision = Decision.objects.create(workspace=acme.space, kind="pause", decided_by=acme.lead)
        if at is not None:
            Decision.objects.filter(pk=decision.pk).update(created_at=at)
            decision.refresh_from_db()
        return decision

    def nights(self, count):
        summaries = []
        for _ in range(count):
            summaries.append(steward.run())
            for nudge in Nudge.objects.all():
                age(nudge, hours=25)
        return summaries

    def under_way(self, acme, today, count, prefix="Task"):
        return [
            w.item(acme.proj, f"{prefix} {n}", group="started", owners=[acme.dev], due=today + 3 * DAY)
            for n in range(count)
        ]

    def test_a_paused_portfolio_asks_its_decider_once_not_once_per_item(self, acme, today):
        # the reviewer's case: twelve items in progress, four nights of the steward
        decision = self.pause(acme)
        self.under_way(acme, today, 12)
        summaries = self.nights(4)
        key = f"paused_work:portfolio:{acme.space.id}:{decision.id}"
        assert open_keys() == [key]
        card = Nudge.objects.get(key=key)
        assert card.user_id == acme.lead.id and card.kind == "paused_work" and card.issue_id is None
        assert card.title == "Acme is paused, but 12 items there are still in progress"
        assert card.message.startswith("Pausing it stops new work, not what's already under way.")
        assert [a["id"] for a in card.actions] == ["let_finish", "open"]
        assert card.actions[0]["label"] == "Let them finish"
        assert not Nudge.objects.filter(kind="gate").exists()  # no card per item
        assert Nudge.objects.filter(kind="paused_work").count() == 1
        assert sum(s["escalated"] for s in summaries) == 0 and not Notification.objects.exists()

    def test_let_them_finish_settles_it_for_this_pause(self, acme, today):
        self.pause(acme)
        self.under_way(acme, today, 3)
        steward.run()
        card = Nudge.objects.get(kind="paused_work")
        said = guide.act(card, acme.lead, "let_finish")
        assert said == "Okay: the work already under way there can finish, and the PMO won't ask about it again."
        card.refresh_from_db()
        assert card.resolved_at is not None and card.dismissed_at is None
        self.nights(3)
        assert open_keys() == []
        assert Nudge.objects.filter(kind="paused_work").count() == 1

    def test_a_new_pause_after_a_resume_asks_again(self, acme, today):
        self.pause(acme)
        self.under_way(acme, today, 2)
        steward.run()
        guide.act(Nudge.objects.get(kind="paused_work"), acme.lead, "let_finish")
        PortfolioProfile.objects.filter(workspace=acme.space).update(status="active")
        Decision.objects.create(workspace=acme.space, kind="resume", decided_by=acme.lead)
        self.nights(1)
        assert open_keys() == []
        again = self.pause(acme)
        self.nights(1)
        assert open_keys() == [f"paused_work:portfolio:{acme.space.id}:{again.id}"]

    def test_work_started_after_the_pause_keeps_its_own_card(self, acme, today):
        from plane.db.models import IssueActivity

        long_ago = timezone.now() - 5 * DAY
        before = self.under_way(acme, today, 1, "Under way")[0]
        moved = w.item(acme.proj, "Moved into progress", owners=[acme.dev], due=today + 3 * DAY)
        Issue.objects.filter(pk__in=[before.pk, moved.pk]).update(created_at=long_ago)
        self.pause(acme, at=timezone.now() - 2 * DAY)
        # a card an earlier steward run raised about work already under way, one per item
        legacy = guide.raise_gate_nudge(Issue.objects.get(pk=before.pk))
        assert legacy.user_id == acme.lead.id
        # started since the pause: a new item, and an old one moved into progress (Plane's activity log)
        fresh = self.under_way(acme, today, 1, "Started since")[0]
        started = w.state(acme.proj, "started")
        Issue.objects.filter(pk=moved.pk).update(state=started)
        IssueActivity.objects.create(
            issue=moved,
            project=acme.proj,
            workspace=acme.space,
            verb="updated",
            field="state",
            new_identifier=started.id,
            actor=acme.dev,
        )
        moments = []
        for issue in (fresh, moved):
            guide.on_item_started(str(issue.id), str(acme.dev.id), False)
            moments.append(Nudge.objects.get(key=f"gate:{issue.id}"))
        assert {m.user_id for m in moments} == {acme.lead.id}
        steward.run()
        legacy.refresh_from_db()
        assert legacy.resolved_at is not None  # the Portfolio's card covers it now
        for moment in moments:
            moment.refresh_from_db()
            assert moment.is_open  # new work since the pause: its own card stays
        assert Nudge.objects.get(kind="paused_work").title == "Acme is paused, but 3 items there are still in progress"

    def test_resuming_or_finishing_the_work_settles_the_card(self, acme, today):
        self.pause(acme)
        items = self.under_way(acme, today, 2)
        steward.run()
        card = Nudge.objects.get(kind="paused_work")
        Issue.objects.filter(pk=items[0].pk).update(state=w.state(acme.proj, "completed"))
        steward.run()
        card.refresh_from_db()
        assert card.is_open and card.title == "Acme is paused, but 1 item there is still in progress"
        assert card.actions[0]["label"] == "Let it finish"
        PortfolioProfile.objects.filter(workspace=acme.space).update(status="active")
        summary = steward.run()
        card.refresh_from_db()
        assert card.resolved_at is not None and summary["resolved"] >= 1

    def test_it_waits_its_turn_behind_the_daily_cap(self, acme, today):
        self.pause(acme)
        self.under_way(acme, today, 2)
        for n in range(2):  # the decider already had their cards for today
            guide.raise_nudge(acme.lead.id, f"earlier:{n}", "classify_workspace", "Earlier ask")
        summary = steward.run(per_user_cap=2)
        assert not Nudge.objects.filter(kind="paused_work").exists() and summary["held"] >= 1
        for nudge in Nudge.objects.all():
            age(nudge, hours=25)  # tomorrow
        steward.run(per_user_cap=2)
        assert Nudge.objects.filter(kind="paused_work", resolved_at__isnull=True).count() == 1

    def test_a_cancelled_program_is_asked_about_as_a_program(self, acme, today):
        ops = w.project(acme.space, "Acme Ops", "OPS", lead=acme.lead, members=[acme.dev])
        program = w.program(acme.space, "AC", [acme.proj], lead_project=acme.proj, owner=acme.dev, status="cancelled")
        for n in range(3):
            w.item(acme.proj, f"Launch task {n}", group="started", owners=[acme.lead], due=today + 3 * DAY)
        w.item(ops, "Ops task", group="started", owners=[acme.dev], due=today + 3 * DAY)  # not paused
        steward.run()
        card = Nudge.objects.get(kind="paused_work")
        assert card.key == f"paused_work:program:{program.id}:cancelled"
        assert card.user_id == acme.dev.id and card.program_id == program.id  # the Program Lead
        assert card.title == "[AC] AC launch is cancelled, but 3 items in its projects are still in progress"
        assert "Cancelling it stops new work" in card.message and "restart [AC] AC launch" in card.message
        assert not Nudge.objects.filter(kind="gate").exists()

    def test_work_moved_into_a_live_cycle_after_the_pause_keeps_its_own_card(self, acme, today):
        # Plane's cycle add and "Transfer work items" move an item from another cycle by re-pointing its
        # CycleIssue row, so the row keeps its old created_at; Plane's activity log records the move
        from plane.db.models import IssueActivity

        long_ago = timezone.now() - 10 * DAY
        finished = w.cycle(acme.proj, acme.lead, today - 20 * DAY, today - 6 * DAY, "S1")
        live = w.cycle(acme.proj, acme.lead, today - DAY, today + 10 * DAY, "S2")
        running = self.under_way(acme, today, 1, "Running")[0]  # so the Portfolio's card exists too
        rolled = w.item(acme.proj, "Rolled over", group="unstarted", owners=[acme.dev], due=today + 5 * DAY)
        Issue.objects.filter(pk__in=[running.pk, rolled.pk]).update(created_at=long_ago)
        row = CycleIssue.objects.create(cycle=finished, issue=rolled, project=acme.proj, workspace=acme.space)
        CycleIssue.objects.filter(pk=row.pk).update(created_at=long_ago)
        self.pause(acme, at=timezone.now() - 2 * DAY)
        CycleIssue.objects.filter(pk=row.pk).update(cycle_id=live.id)  # what Plane's bulk_update does
        IssueActivity.objects.create(
            issue=rolled,
            project=acme.proj,
            workspace=acme.space,
            verb="updated",
            field="cycles",
            old_identifier=finished.id,
            new_identifier=live.id,
            actor=acme.dev,
        )
        guide.on_items_entered_cycle([str(rolled.id)], str(live.id), str(acme.dev.id), False)
        moment = Nudge.objects.get(key=f"gate:{rolled.id}")
        assert moment.is_open and moment.user_id == acme.lead.id
        self.nights(2)
        moment.refresh_from_db()
        assert moment.is_open  # planned since the pause: its own card stays
        assert Nudge.objects.filter(kind="paused_work", resolved_at__isnull=True).count() == 1

    def test_a_move_between_two_started_states_is_not_new_work(self, acme, today):
        # "In Progress" to "In Review" after the pause: the item was already under way, so an older
        # per-item card about it is covered by the Portfolio's card and settles
        from plane.db.models import IssueActivity, State

        item = self.under_way(acme, today, 1, "Under way")[0]
        Issue.objects.filter(pk=item.pk).update(created_at=timezone.now() - 10 * DAY)
        self.pause(acme, at=timezone.now() - 2 * DAY)
        legacy = guide.raise_gate_nudge(Issue.objects.get(pk=item.pk))
        assert legacy is not None and legacy.user_id == acme.lead.id
        in_progress = w.state(acme.proj, "started")
        review = State.objects.create(
            name="In Review", group="started", project=acme.proj, workspace=acme.space, color="#000000"
        )
        Issue.objects.filter(pk=item.pk).update(state=review)
        IssueActivity.objects.create(
            issue=item,
            project=acme.proj,
            workspace=acme.space,
            verb="updated",
            field="state",
            old_identifier=in_progress.id,
            new_identifier=review.id,
            actor=acme.dev,
        )
        self.nights(2)
        legacy.refresh_from_db()
        assert legacy.resolved_at is not None
        assert open_keys(acme.lead) == [Nudge.objects.get(kind="paused_work").key]

    def test_covered_cards_fill_the_list_until_the_card_that_replaces_them_exists(self, acme, today):
        # the night after deploy: a full list of older per-item cards about work under way, and more
        # important asks of the decider's own. The Portfolio's card goes first (it replaces the list),
        # and the person never ends the night above the ceiling.
        long_ago = timezone.now() - 10 * DAY
        items = self.under_way(acme, today, steward.OPEN_CEILING, "Under way")
        Issue.objects.filter(pk__in=[i.pk for i in items]).update(created_at=long_ago)
        self.pause(acme, at=timezone.now() - 2 * DAY)
        for item in items:
            guide.raise_gate_nudge(Issue.objects.get(pk=item.pk))
        for nudge in Nudge.objects.all():
            age(nudge, hours=48)
        mine = [w.item(acme.proj, f"Mine {n}", group="started", owners=[acme.lead]) for n in range(6)]
        Issue.objects.filter(pk__in=[i.pk for i in mine]).update(created_at=long_ago)
        summary = steward.run()
        still = Nudge.objects.filter(user=acme.lead, resolved_at__isnull=True, dismissed_at__isnull=True)
        assert still.count() <= steward.OPEN_CEILING
        assert still.filter(kind="paused_work").count() == 1
        assert summary["by_kind"]["paused_work"] == 1
        assert summary["by_kind"]["gate"] == steward.PER_USER_CAP - 1
        assert not still.filter(issue_id__in=[i.pk for i in items]).exists()  # covered, now settled

    def test_a_held_scope_card_leaves_the_covered_cards_counted(self, acme, today):
        # the older cards were all raised today, so the decider's cap is spent: the scope card waits for
        # tomorrow, and its covered cards stay open and still count meanwhile
        items = self.under_way(acme, today, steward.OPEN_CEILING, "Under way")
        Issue.objects.filter(pk__in=[i.pk for i in items]).update(created_at=timezone.now() - 10 * DAY)
        self.pause(acme, at=timezone.now() - 2 * DAY)
        for item in items:
            guide.raise_gate_nudge(Issue.objects.get(pk=item.pk))
        w.item(acme.proj, "Mine", group="started", owners=[acme.lead])
        summary = steward.run()
        still = Nudge.objects.filter(user=acme.lead, resolved_at__isnull=True, dismissed_at__isnull=True)
        assert summary["raised"] == 0 and summary["held"] >= 2
        assert still.count() == steward.OPEN_CEILING and not still.filter(kind="paused_work").exists()


# ---------------------------------------------------------------------------------------
# 12. one summary for a batch, not a card per item on top of it (F6)
# ---------------------------------------------------------------------------------------
class TestBatchSummaries:
    def plan_sprint(self, acme, today):
        sprint = w.cycle(acme.proj, acme.lead, today - DAY, today + 9 * DAY, "AC-S1")
        items = [w.item(acme.proj, f"Task {n}", group="unstarted") for n in range(6)]
        for item in items:
            CycleIssue.objects.create(cycle=sprint, issue=item, project=acme.proj, workspace=acme.space)
        guide.on_items_entered_cycle([str(i.id) for i in items], str(sprint.id), str(acme.lead.id), False)
        return items

    def test_the_planner_is_not_given_a_card_per_item_after_the_summary(self, acme, today):
        self.plan_sprint(acme, today)
        assert sorted(Nudge.objects.filter(user=acme.lead).values_list("kind", flat=True)) == [
            "autofix",
            "cycle_gaps",
        ]
        steward.run()
        open_kinds = Nudge.objects.filter(user=acme.lead, resolved_at__isnull=True, dismissed_at__isnull=True)
        assert sorted(open_kinds.values_list("kind", flat=True)) == ["autofix", "cycle_gaps"]
        for nudge in Nudge.objects.all():
            age(nudge, hours=25)
        assert steward.run()["escalated"] == 0  # a summary is about no one item: it stays on the page

    def test_a_snoozed_summary_snoozes_its_items_too(self, acme, today):
        self.plan_sprint(acme, today)
        guide.dismiss(Nudge.objects.get(user=acme.lead, kind="cycle_gaps"))
        summary = steward.run()
        assert not Nudge.objects.filter(kind="gate").exists()
        assert summary["snoozed"] == 6


# ---------------------------------------------------------------------------------------
# 13. "Still on it" is an answer, not a snooze (F7 / D8)
# ---------------------------------------------------------------------------------------
class TestStillOnIt:
    def test_the_answer_is_not_asked_again_nor_posted_to_the_inbox(self, acme, today):
        issue = w.item(acme.proj, "Long edit", "started", owners=[acme.dev], due=today + 20 * DAY, silent_days=6)
        steward.run()
        nudge = Nudge.objects.get(key=f"silent:{issue.id}")
        assert guide.act(nudge, acme.dev, "still_on_it").startswith("Noted.")
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None and nudge.dismissed_at is None
        Nudge.objects.filter(pk=nudge.pk).update(created_at=timezone.now() - 4 * DAY)  # days later
        summary = steward.run()
        assert summary["raised"] == 0 and summary["escalated"] == 0
        assert not Nudge.objects.filter(key=f"silent:{issue.id}", resolved_at__isnull=True).exists()
        assert not Notification.objects.exists()

    def test_a_card_from_before_gets_the_button_that_answers(self, acme, today):
        issue = w.item(acme.proj, "Long edit", "started", owners=[acme.dev], due=today + 20 * DAY, silent_days=6)
        old = steward.raise_silent(issue, acme.dev.id)
        legacy = [dict(a, id="snooze") if a["id"] == "still_on_it" else a for a in old.actions]
        Nudge.objects.filter(pk=old.pk).update(actions=legacy)
        steward.run()
        old.refresh_from_db()
        assert old.is_open and [a["id"] for a in old.actions] == ["complete", "to_todo", "still_on_it", "open"]

    def test_a_card_from_before_gets_it_on_its_next_check_too(self, acme, today):
        issue = w.item(acme.proj, "Long edit", "started", owners=[acme.dev], due=today + 20 * DAY, silent_days=6)
        old = steward.raise_silent(issue, acme.dev.id)
        legacy = [dict(a, id="snooze") if a["id"] == "still_on_it" else a for a in old.actions]
        Nudge.objects.filter(pk=old.pk).update(actions=legacy)
        old.refresh_from_db()
        assert guide.refresh(old) is False
        old.refresh_from_db()
        assert [a["id"] for a in old.actions] == ["complete", "to_todo", "still_on_it", "open"]


# ---------------------------------------------------------------------------------------
# 14. "today" is where the team works, not the server's UTC date (C8 / O5 / D10)
# ---------------------------------------------------------------------------------------
class TestCalendar:
    # the daily run fires at 23:07 UTC: already 04:37 the next morning at UTC+5:30
    RUN_AT = datetime.datetime(2027, 1, 5, 23, 7, tzinfo=datetime.timezone.utc)
    LOCAL_TODAY = datetime.date(2027, 1, 6)

    def run_at_night(self, proj, dev):
        due_yesterday = w.item(proj, "Was due yesterday there", owners=[dev], due=datetime.date(2027, 1, 5))
        due_before = w.item(proj, "Was due two days ago there", owners=[dev], due=datetime.date(2027, 1, 4))
        with mock.patch("django.utils.timezone.now", return_value=self.RUN_AT):
            steward.run()
        raised = {n.issue_id: n for n in Nudge.objects.filter(kind="overdue")}
        return raised, due_yesterday, due_before

    def test_the_projects_own_timezone_decides(self, acme):
        proj = w.project(acme.space, "Acme India", "IND", lead=acme.lead, members=[acme.dev], tz="Asia/Kolkata")
        raised, due_yesterday, due_before = self.run_at_night(proj, acme.dev)
        assert due_yesterday.id in raised  # not a day late
        dates = steward.offered_dates(raised[due_before.id])
        assert dates[0] == self.LOCAL_TODAY.isoformat()  # "Due today" is today there, not yesterday

    def test_a_project_left_at_utc_follows_the_pmos_calendar(self, acme, settings):
        settings.PMO_TIME_ZONE = "Asia/Kolkata"
        proj = w.project(acme.space, "Acme Default", "DEF", lead=acme.lead, members=[acme.dev], tz="UTC")
        raised, due_yesterday, _ = self.run_at_night(proj, acme.dev)
        assert due_yesterday.id in raised

    def test_a_given_day_pins_every_project(self, acme, today):
        proj = w.project(acme.space, "Acme Pacific", "PAC", lead=acme.lead, members=[acme.dev], tz="Pacific/Kiritimati")
        issue = w.item(proj, "Due soon", owners=[acme.dev], due=today + DAY)
        summary = steward.run(today=today + 2 * DAY, dry_run=True)
        assert summary["today"] == (today + 2 * DAY).isoformat()
        assert [row["key"] for row in summary["would_raise"]] == [f"overdue:{issue.id}"]


# ---------------------------------------------------------------------------------------
# 15. people who left; what a Program Lead is asked (S4, F12)
# ---------------------------------------------------------------------------------------
def leave(workspace, user):
    WorkspaceMember.objects.filter(workspace=workspace, member=user).update(is_active=False)
    ProjectMember.objects.filter(member=user, workspace=workspace).update(is_active=False)


class TestPeopleWhoLeft:
    def test_a_program_card_goes_to_the_portfolio_owner_when_its_lead_left(self, acme, today):
        program, _, _ = build_program(acme, today)
        Program.objects.filter(pk=program.pk).update(owner=acme.dev)
        leave(acme.space, acme.dev)
        steward.run()
        nudge = Nudge.objects.get(key=f"program:{program.id}")
        assert nudge.user_id == acme.lead.id
        assert all(a["id"] != "sync_cycle" for a in nudge.actions)  # the sync button is the lead's own
        assert not Nudge.objects.filter(user=acme.dev).exists()

    def test_no_sync_button_for_a_lead_who_left(self, acme, today):
        program, _, _ = build_program(acme, today)
        Program.objects.filter(pk=program.pk).update(owner=acme.dev)
        program.refresh_from_db()
        assert any(a["id"] == "sync_cycle" for a in steward.raise_program(program, acme.dev.id).actions)
        leave(acme.space, acme.dev)
        Nudge.objects.all().delete()
        assert all(a["id"] != "sync_cycle" for a in steward.raise_program(program, acme.dev.id).actions)

    def test_a_stale_review_goes_to_a_workspace_admin_when_its_owner_left(self, acme):
        PortfolioProfile.objects.filter(workspace=acme.space).update(owner=acme.dev, last_reviewed_at=None)
        leave(acme.space, acme.dev)
        steward.run()
        nudge = Nudge.objects.get(key=f"review:{acme.space.id}")
        assert nudge.user_id == acme.lead.id
        assert guide.act(nudge, acme.lead, "mark_reviewed") == "Acme marked as reviewed."

    def test_a_stale_program_sync_goes_to_a_workspace_admin_when_its_lead_left(self, acme, today):
        program, _, _ = build_program(acme, today, reviewed=False)
        Program.objects.filter(pk=program.pk).update(owner=acme.dev)
        leave(acme.space, acme.dev)
        steward.run()
        assert Nudge.objects.get(key=f"review:program:{program.id}").user_id == acme.lead.id

    def test_a_card_raised_before_they_left_is_closed_and_asked_of_the_next_person(self, acme):
        PortfolioProfile.objects.filter(workspace=acme.space).update(owner=acme.dev, last_reviewed_at=None)
        steward.run()
        theirs = Nudge.objects.get(key=f"review:{acme.space.id}")
        assert theirs.user_id == acme.dev.id
        leave(acme.space, acme.dev)
        steward.run()
        theirs.refresh_from_db()
        assert theirs.resolved_at is not None
        assert open_keys(acme.lead) == [f"review:{acme.space.id}"]


class TestProgramSyncSubjects:
    def program(self, acme, today, anchor_due=None):
        other = w.project(acme.space, "Acme GMB", "GMB", lead=acme.lead, members=[acme.dev])
        anchor = w.item(acme.proj, "All live", owners=[acme.lead], due=anchor_due or today + 30 * DAY)
        program = w.program(
            acme.space,
            "AC",
            [acme.proj, other],
            lead_project=acme.proj,
            anchor=anchor,
            owner=acme.lead,
            last_reviewed_at=timezone.now(),
        )
        for project in (acme.proj, other):
            w.cycle(project, acme.lead, today - DAY, today + 9 * DAY, "AC-S1")
        return program, other

    def test_the_lead_is_asked_about_missing_handoffs_as_the_rollup_shows_them(self, acme, today):
        program, other = self.program(acme, today)
        rolled = next(g for g in hierarchy.build_hierarchy()["programs"] if g["code"] == "AC")
        assert [p["code"] for p in rolled["problems"]] == ["no_handoffs"]
        problems, _ = steward.program_gaps(program)
        assert [p["code"] for p in problems] == ["no_handoffs"]
        steward.run()
        nudge = Nudge.objects.get(key=f"program:{program.id}")
        assert nudge.user_id == acme.lead.id and "No integration milestones" in nudge.message
        assert nudge.actions[-1]["label"] == "Open the lead project"
        # linking one project's output to the other settles it
        w.relate(w.item(acme.proj, "Launch", due=today + 9 * DAY), w.item(other, "Listings live", due=today + DAY))
        assert guide.refresh(nudge) is True

    def test_late_handoffs_are_asked_about(self, acme, today):
        program, other = self.program(acme, today)
        w.relate(w.item(acme.proj, "Launch"), w.item(other, "Listings live", owners=[acme.dev], due=today - DAY))
        problems, _ = steward.program_gaps(program)
        assert [(p["code"], p["text"]) for p in problems] == [("handoffs_overdue", "1 handoff is overdue.")]
        rolled = next(g for g in hierarchy.build_hierarchy()["programs"] if g["code"] == "AC")
        assert [p["code"] for p in rolled["problems"]] == ["handoffs_overdue"]

    def test_an_anchor_past_its_date_is_asked_about(self, acme, today):
        program, other = self.program(acme, today, anchor_due=today - 2 * DAY)
        w.relate(w.item(acme.proj, "Launch"), w.item(other, "Listings live", due=today + DAY))
        problems, _ = steward.program_gaps(program)
        assert [p["code"] for p in problems] == ["anchor_overdue"]
        assert f"{today - 2 * DAY:%a %d %b}" in problems[0]["text"]
        # the Program Sync's list says the same, in the same words
        rolled = next(g for g in hierarchy.build_hierarchy()["programs"] if g["code"] == "AC")
        assert [(p["code"], p["text"]) for p in rolled["problems"]] == [(p["code"], p["text"]) for p in problems]

    def test_an_anchor_due_today_is_not_late_yet(self, acme, today):
        program, other = self.program(acme, today, anchor_due=today)
        w.relate(w.item(acme.proj, "Launch"), w.item(other, "Listings live", due=today + DAY))
        assert steward.program_gaps(program)[0] == []
        rolled = next(g for g in hierarchy.build_hierarchy()["programs"] if g["code"] == "AC")
        assert rolled["problems"] == []

    def test_bulk_and_one_by_one_agree(self, acme, today):
        program, other = self.program(acme, today, anchor_due=today - DAY)
        w.relate(w.item(acme.proj, "Launch"), w.item(other, "Listings live", due=today - DAY))
        timing = steward.program_timing([program])[program.id]
        assert timing == {"handoffs": 1, "late_handoffs": 1, "anchor_due": today - DAY}
        assert steward.program_gaps(program) == steward.program_gaps(program, timing=timing)


# ---------------------------------------------------------------------------------------
# 16. finite projects past their end date (F13)
# ---------------------------------------------------------------------------------------
class TestLateProjects:
    def late(self, acme, today, **profile):
        fields = {"start_date": today - 40 * DAY, "target_date": today - 3 * DAY, **profile}
        proj = w.project(acme.space, "Acme Web", "WEB", lead=acme.dev, **fields)
        return proj

    def test_its_lead_is_asked_for_a_new_end_date(self, acme, today):
        proj = self.late(acme, today)
        w.item(proj, "Contact page")
        w.item(proj, "Footer", group="started", owners=[acme.dev], due=today + DAY)
        steward.run()
        nudge = Nudge.objects.get(key=f"project_late:{proj.id}")
        assert nudge.user_id == acme.dev.id and nudge.kind == "project_late"
        assert nudge.title == f"Acme Web was due to end {today - 3 * DAY:%a %d %b}"
        assert "2 open items" in nudge.message
        choices = [a["value"] for a in nudge.actions if a["id"] == "retarget_project"]
        assert len(choices) == 3 and all(day > today.isoformat() for day in choices)
        assert nudge.actions[-1]["id"] == "open"

        assert guide.act(nudge, acme.dev, "retarget_project", choices[1]) == f"Acme Web now ends {choices[1]}."
        assert ProjectProfile.objects.get(project=proj).target_date.isoformat() == choices[1]
        decision = Decision.objects.get(project=proj)
        assert decision.kind == "retarget" and decision.changes["target_date"][1] == choices[1]
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None

    def test_a_date_in_the_past_is_refused(self, acme, today):
        proj = self.late(acme, today)
        w.item(proj, "Contact page")
        steward.run()
        nudge = Nudge.objects.get(key=f"project_late:{proj.id}")
        with pytest.raises(guide.ActionError, match="from today on"):
            guide.act(nudge, acme.dev, "retarget_project", (today - DAY).isoformat())
        assert not Decision.objects.exists()

    def test_finishing_the_work_settles_it(self, acme, today):
        proj = self.late(acme, today)
        item = w.item(proj, "Contact page")
        steward.run()
        Issue.objects.filter(pk=item.pk).update(state=w.state(proj, "completed"))
        assert steward.run()["resolved"] == 1
        assert not Nudge.objects.filter(kind="project_late", resolved_at__isnull=True).exists()

    @pytest.mark.parametrize(
        "profile",
        [{"kind": "ops"}, {"target_date": None}, {"deliverable": ""}],
        ids=["ops desk", "no end date (asked by setup)", "setup gap (asked by setup)"],
    )
    def test_not_asked_where_it_doesnt_apply(self, acme, today, profile):
        proj = self.late(acme, today)
        ProjectProfile.objects.filter(project=proj).update(**profile)
        w.item(proj, "Contact page")
        steward.run()
        assert not Nudge.objects.filter(kind="project_late").exists()

    def test_not_asked_once_the_work_is_done(self, acme, today):
        proj = self.late(acme, today)
        w.item(proj, "Contact page", group="completed")
        steward.run()
        assert not Nudge.objects.filter(kind="project_late").exists()


# ---------------------------------------------------------------------------------------
# 17. the five core teams (F14)
# ---------------------------------------------------------------------------------------
class TestTeams:
    def test_without_a_teams_workspace_the_pmo_admins_are_asked_once(self, acme):
        admin = w.make_admin(w.person("pat", "Pat"))
        steward.run()
        nudge = Nudge.objects.get(kind="teams")
        assert nudge.user_id == admin.id and nudge.title == "Set up the PMO's teams"
        assert 'teams workspace "pmo"' in nudge.message and "Operations" in nudge.message
        assert nudge.level == NudgeLevel.ACTION and nudge.issue_id is None
        assert steward.run()["raised"] == 0  # one card, kept, not stacked

    def test_missing_core_teams_and_teams_without_a_lead_in_one_card(self, acme):
        admin = w.make_admin(w.person("pat", "Pat"))
        home = w.space(admin, "pmo", "PMO", kind=None)
        Team.objects.create(workspace=home, name="Engineering", lead=admin)
        Team.objects.create(workspace=home, name="Design & Brand")
        steward.run()
        nudge = Nudge.objects.get(user=admin, kind="teams")
        assert nudge.title == "The teams need 2 things" and nudge.workspace_id == home.id
        assert "Content/Community, Growth/Outreach and Operations" in nudge.message
        assert "No lead yet: Design & Brand." in nudge.message
        assert nudge.actions == [{"id": "open", "label": "Open", "url": "/pmo/"}]

    def test_settles_once_all_five_have_a_lead(self, acme):
        admin = w.make_admin(w.person("pat", "Pat"))
        home = w.space(admin, "pmo", "PMO", kind=None)
        steward.run()
        nudge = Nudge.objects.get(kind="teams")
        for name in ("Engineering", "Design", "Content", "Growth", "Operations"):
            Team.objects.create(workspace=home, name=name, lead=admin)
        assert guide.refresh(nudge) is True
        assert steward.run()["raised"] == 0

    def test_nobody_is_asked_without_pmo_admins(self, acme):
        steward.run()
        assert not Nudge.objects.filter(kind="teams").exists()


# ---------------------------------------------------------------------------------------
# 18. the cap is per day, one run at a time, and the inbox hears after one day (O3, O4)
# ---------------------------------------------------------------------------------------
class TestDailyCapAndLock:
    def test_a_second_run_the_same_day_tops_up_to_the_cap_only(self, acme):
        for n in range(8):
            w.item(acme.proj, f"Gap {n}", group="started", owners=[acme.dev])
        assert steward.run()["raised"] == 5
        again = steward.run()
        assert again["raised"] == 0 and again["held"] == 3
        for nudge in Nudge.objects.all():
            age(nudge, hours=24)  # tomorrow
        assert steward.run()["raised"] == 3

    def test_cards_the_guide_raised_today_count_too(self, acme):
        gaps = [w.item(acme.proj, f"Gap {n}", group="started", owners=[acme.dev]) for n in range(4)]
        for issue in gaps[:3]:
            guide.raise_gate_nudge(issue, receiver_id=acme.dev.id)
        assert steward.run(per_user_cap=4)["raised"] == 1

    def test_notices_dont_count(self, acme):
        issue = w.item(acme.proj, "Gap", group="started", owners=[acme.dev])
        for n in range(3):
            guide.raise_nudge(acme.dev.id, f"note:{n}", "autofix", "Noted", level=NudgeLevel.INFO)
        assert steward.run(per_user_cap=1)["raised"] == 1
        assert open_keys(acme.dev)[0] == f"gate:{issue.id}"

    def test_a_run_while_another_is_going_does_nothing_and_says_so(self, acme):
        w.item(acme.proj, "Gap", group="started", owners=[acme.dev])
        other = connections["default"].copy()
        try:
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(%s)", [steward.RUN_LOCK])
            summary = steward.run()
            assert summary["ok"] is False and "still going" in summary["skipped"] and summary["raised"] == 0
            assert not Nudge.objects.exists()
            assert steward.run(dry_run=True)["raised"] == 1  # a preview writes nothing, so it may look
        finally:
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [steward.RUN_LOCK])
            other.close()
        assert steward.run()["raised"] == 1

    def test_the_lock_is_let_go_after_a_run_even_when_it_fails(self, acme, monkeypatch):
        monkeypatch.setattr(steward.Steward, "load", lambda self: 1 / 0)
        assert steward.run()["ok"] is False
        monkeypatch.undo()
        w.item(acme.proj, "Gap", group="started", owners=[acme.dev])
        assert steward.run()["raised"] == 1

    def test_what_yesterdays_run_raised_is_posted_by_todays(self, acme):
        issue = w.item(acme.proj, "Draft", group="started", owners=[acme.dev])
        first = steward.Steward()
        first.run()
        assert Nudge.objects.get(key=f"gate:{issue.id}").created_at > first.now
        tomorrow = steward.Steward()
        tomorrow.now = first.now + datetime.timedelta(hours=24, milliseconds=20)  # same minute, a day on
        assert tomorrow.run()["escalated"] == 1
        assert Notification.objects.filter(receiver=acme.dev).count() == 1


# ---------------------------------------------------------------------------------------
# 19. admin folders (D9) and look-alike workspaces already settled (C6)
# ---------------------------------------------------------------------------------------
class TestSettledAnswers:
    def test_an_admin_folder_is_not_asked_what_kind_of_work_it_is(self, acme):
        proj = w.project(acme.space, "Invoices and Reports", "INV", lead=acme.dev, kind=None)
        w.item(proj, "March invoices")
        steward.run()
        nudge = Nudge.objects.get(key=f"classify_project:{proj.id}")
        Decision.objects.create(
            workspace=acme.space, project=proj, kind="archive", changes={"folder": [None, True]}, decided_by=acme.dev
        )
        steward.run()
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None
        assert not Nudge.objects.filter(key=f"classify_project:{proj.id}", resolved_at__isnull=True).exists()
        # and a workspace admin is asked to empty and archive it
        assert Nudge.objects.get(key=f"folder:{proj.id}").user_id == acme.lead.id

    def test_a_snoozed_folder_card_is_asked_again_once_the_snooze_lapses(self, acme):
        proj = w.project(acme.space, "Invoices and Reports", "INV", lead=acme.dev, kind=None)
        w.item(proj, "March invoices")
        Decision.objects.create(
            workspace=acme.space, project=proj, kind="archive", changes={"folder": [None, True]}, decided_by=acme.dev
        )
        folder = guide.raise_folder(proj)
        guide.dismiss(folder)
        assert steward.run()["snoozed"] == 1
        Nudge.objects.filter(pk=folder.pk).update(dismissed_at=timezone.now() - guide.SNOOZE - DAY)
        steward.run()
        assert open_keys(acme.lead) == [f"folder:{proj.id}"]

    def test_a_personal_namesake_is_not_asked_about_every_night(self, acme):
        admin = w.make_admin(w.person("pat", "Pat"))
        w.space(acme.lead, "nova", "Nova OS", owner=acme.lead, last_reviewed_at=timezone.now())
        w.space(acme.dev, "novaos", "NovaOS", kind="personal")
        for _ in range(3):
            steward.run()
            for nudge in Nudge.objects.filter(kind="duplicates", resolved_at__isnull=True):
                guide.refresh(nudge)  # what the admin's next banner poll does
        assert not Nudge.objects.filter(user=admin, kind="duplicates").exists()

    def test_two_standing_portfolios_and_a_personal_namesake_still_ask_about_the_pair(self, acme):
        admin = w.make_admin(w.person("pat", "Pat"))
        w.space(acme.lead, "nova", "Nova OS", owner=acme.lead, last_reviewed_at=timezone.now())
        w.space(acme.lead, "nova-os", "Nova-OS", owner=acme.lead, last_reviewed_at=timezone.now())
        w.space(acme.dev, "novaos", "NovaOS", kind="personal")
        steward.run()
        nudge = Nudge.objects.get(user=admin, kind="duplicates")
        assert guide.refresh(nudge) is False  # still a real question for the next poll too


# ---------------------------------------------------------------------------------------
# dry run, the command and the daily task
# ---------------------------------------------------------------------------------------
class TestDryRunCommandAndTask:
    def test_a_dry_run_writes_nothing_and_names_people_without_their_email(self, acme):
        issue = w.item(acme.proj, "Draft the brief", group="started", owners=[acme.dev])
        summary = steward.run(dry_run=True)
        assert not Nudge.objects.exists() and summary["dry_run"] is True and summary["raised"] == 1
        assert summary["would_raise"] == [
            {
                "user_id": str(acme.dev.id),
                "kind": "gate",
                "key": f"gate:{issue.id}",
                "subject": f"{ref(issue)} · Draft the brief",
                "name": "sam",
            }
        ]
        assert "@" not in json.dumps(summary, default=str)

    def test_a_dry_run_lists_what_it_would_post_and_posts_nothing(self, acme):
        issue = w.item(acme.proj, "Draft the brief", group="started", owners=[acme.dev])
        steward.run()
        nudge = Nudge.objects.get(key=f"gate:{issue.id}")
        age(nudge, hours=25)
        summary = steward.run(dry_run=True)
        assert [row["nudge_id"] for row in summary["would_post"]] == [str(nudge.id)]
        assert summary["would_post"][0]["name"] == "sam"
        assert not Notification.objects.exists()
        nudge.refresh_from_db()
        assert nudge.notified_at is None

    def test_the_command_prints_a_dry_run_as_json(self, acme, today):
        issue = w.item(acme.proj, "Send the invoice", owners=[acme.dev], due=today + DAY)
        out = io.StringIO()
        # previewing three days ahead, the invoice is overdue by then
        call_command("pmo_steward", "--dry-run", "--today", (today + 3 * DAY).isoformat(), stdout=out)
        summary = json.loads(out.getvalue())
        assert summary["dry_run"] is True and summary["today"] == (today + 3 * DAY).isoformat()
        assert [row["key"] for row in summary["would_raise"]] == [f"overdue:{issue.id}"]
        assert not Nudge.objects.exists()

    def test_the_command_runs_once_for_real_with_a_cap(self, acme):
        for n in range(3):
            w.item(acme.proj, f"Gap {n}", group="started", owners=[acme.dev])
        out = io.StringIO()
        call_command("pmo_steward", "--cap", "1", stdout=out)
        summary = json.loads(out.getvalue())
        assert summary["raised"] == 1 and summary["held"] == 2
        assert len(open_keys(acme.dev)) == 1

    @pytest.mark.parametrize("args, said", [(["--today", "next tuesday"], "--today"), (["--cap", "-1"], "negative")])
    def test_the_command_explains_bad_arguments(self, db, args, said):
        with pytest.raises(CommandError, match=said):
            call_command("pmo_steward", *args, stdout=io.StringIO())

    def test_the_daily_task_runs_the_steward(self, acme):
        from plane.bgtasks.pmo_guide_task import pmo_steward
        from plane.celery import app

        issue = w.item(acme.proj, "Draft the brief", group="started", owners=[acme.dev])
        summary = pmo_steward()
        assert summary["raised"] == 1 and open_keys(acme.dev) == [f"gate:{issue.id}"]
        schedule = app.conf.beat_schedule["pmo-steward-daily"]
        assert schedule["task"] == "plane.bgtasks.pmo_guide_task.pmo_steward"
