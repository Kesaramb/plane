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

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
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
    WorkspaceMember,
)
from plane.pmo import guide, steward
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
        assert [a["id"] for a in nudge.actions] == ["complete", "to_todo", "snooze", "open"]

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
        assert {a["value"] for a in nudge.actions if a["id"] == "set_project_kind"} == {"project", "ops"}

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
    """[BL]: two projects, Booking leading with a running BL-S1; Listing has no cycle yet."""
    booking = w.project(acme.space, "Booking", "BOOK", lead=acme.lead)
    listing = w.project(acme.space, "Listing", "LIST", lead=acme.lead)
    anchor = w.item(booking, "First booking confirmed")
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
        age(Nudge.objects.get(key=f"gate:{issue.id}"), hours=23)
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
