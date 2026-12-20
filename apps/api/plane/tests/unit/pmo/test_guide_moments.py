# Fork addition: regression tests for the guide's moments (plane/pmo/guide.py) after review —
# whose items a cycle add may touch, which calendar a date is read on, who hears about a gap in
# where work sits, and Plane's onboarding seed being left alone.
#
# Names are generic on purpose (Acme, Nova, "Alex"): this repository is public.
import datetime
from types import SimpleNamespace
from unittest import mock

import pytest
from django.utils import timezone

from plane.db.models import Cycle, CycleIssue, Issue, IssueAssignee, Notification, Nudge, PortfolioProfile
from plane.pmo import gate, guide, rules
from plane.tests.unit.pmo import hierarchy_world as w

pytestmark = [pytest.mark.django_db]
DAY = datetime.timedelta(days=1)


@pytest.fixture(autouse=True)
def quiet():
    with w.Quiet() as q:
        yield q


def acme(**profile):
    """Alex administers Acme; Sam works in its one project; Olu is a member who may own the Portfolio."""
    lead = w.person("alex", "Alex")
    dev = w.person("sam", "Sam")
    owner = w.person("olu", "Olu")
    space = w.space(lead, "acme", "Acme", owner=None, last_reviewed_at=timezone.now(), **profile)
    w.join(space, dev)
    w.join(space, owner)
    proj = w.project(space, "Acme Launch", "ACM", lead=lead, members=[dev])
    return SimpleNamespace(lead=lead, dev=dev, owner=owner, space=space, proj=proj)


def put_in(cycle, *issues):
    for issue in issues:
        CycleIssue.objects.create(cycle=cycle, issue=issue, project=cycle.project, workspace=cycle.workspace)


def open_cards(**filters):
    return Nudge.objects.filter(resolved_at__isnull=True, dismissed_at__isnull=True, **filters)


def due_buttons(nudge):
    return [(a["label"], a["value"]) for a in nudge.actions if a.get("id") == "set_due"]


# ---------------------------------------------------------------------------------------
# S2 / D12: an item from somewhere else, added to your cycle by id
# ---------------------------------------------------------------------------------------
class TestForeignItems:
    def test_an_item_from_another_workspace_is_neither_dated_nor_named(self):
        mallory = w.person("mallory")
        riley = w.person("riley")
        mine = w.space(mallory, "mine", "Mine", owner=mallory)
        theirs = w.space(riley, "theirs", "Theirs", owner=riley)
        proj = w.project(mine, "Mine", "MIN", lead=mallory)
        other = w.project(theirs, "Their Secret", "SEC", lead=riley)
        foreign = w.item(other, "Confidential acquisition of Nova", group="unstarted")
        today = timezone.localdate()
        sprint = w.cycle(proj, mallory, today - DAY, today + 6 * DAY, "Sprint 1")
        put_in(sprint, foreign)  # what Plane's cycle-add endpoint used to accept

        guide.on_items_entered_cycle([str(foreign.id)], str(sprint.id), str(mallory.id), False)

        foreign.refresh_from_db()
        assert foreign.target_date is None
        assert not Nudge.objects.filter(title__contains="Confidential").exists()
        assert not Nudge.objects.filter(message__contains="SEC-").exists()

    def test_an_item_from_another_project_in_the_same_workspace_is_left_alone(self):
        team = acme()
        other = w.project(team.space, "Acme Ops", "OPS", lead=team.lead)
        stray = w.item(other, "Not this project's", group="unstarted", owners=[team.lead])
        today = timezone.localdate()
        sprint = w.cycle(team.proj, team.lead, today - DAY, today + 6 * DAY, "Sprint 1")
        put_in(sprint, stray)

        guide.on_items_entered_cycle([str(stray.id)], str(sprint.id), str(team.lead.id), False)

        stray.refresh_from_db()
        assert stray.target_date is None
        assert not Nudge.objects.exists()

    def test_an_id_that_never_entered_the_cycle_is_ignored(self):
        team = acme()
        today = timezone.localdate()
        sprint = w.cycle(team.proj, team.lead, today - DAY, today + 6 * DAY, "Sprint 1")
        outside = w.item(team.proj, "Never added", group="unstarted", owners=[team.dev])

        guide.on_items_entered_cycle([str(outside.id)], str(sprint.id), str(team.lead.id), False)

        outside.refresh_from_db()
        assert outside.target_date is None


# ---------------------------------------------------------------------------------------
# C4 / D10: a cycle's last day, read on the project's calendar
# ---------------------------------------------------------------------------------------
class TestCycleLastDay:
    @pytest.mark.parametrize("zone", ["America/New_York", "America/Los_Angeles", "Asia/Kolkata", "UTC"])
    def test_is_the_day_the_project_set(self, zone):
        team = acme()
        proj = w.project(team.space, "Zoned", "ZON", lead=team.lead, tz=zone)
        today = timezone.localdate()
        sprint = w.cycle(proj, team.lead, today - DAY, today + 9 * DAY, "S1")
        sprint = Cycle.objects.select_related("project").get(pk=sprint.pk)
        assert sprint.timezone == "UTC"  # Plane never sets it
        assert guide.cycle_last_day(sprint) == today + 9 * DAY

    def test_does_not_shift_with_the_pmo_calendar(self, settings):
        settings.PMO_TIME_ZONE = "Asia/Kolkata"
        team = acme()
        today = timezone.localdate()
        sprint = w.cycle(team.proj, team.lead, today - DAY, today + 9 * DAY, "S1")  # a "UTC" project
        assert guide.cycle_last_day(Cycle.objects.select_related("project").get(pk=sprint.pk)) == today + 9 * DAY

    def test_autofilled_due_date_west_of_utc_is_the_cycles_last_day(self):
        team = acme()
        proj = w.project(team.space, "NY", "NYP", lead=team.lead, tz="America/New_York")
        today = timezone.localdate()
        sprint = w.cycle(proj, team.lead, today - DAY, today + 9 * DAY, "S1")
        issue = w.item(proj, "Undated", group="unstarted", owners=[team.lead])
        put_in(sprint, issue)

        guide.on_items_entered_cycle([str(issue.id)], str(sprint.id), str(team.lead.id), False)

        issue.refresh_from_db()
        assert issue.target_date == today + 9 * DAY


# ---------------------------------------------------------------------------------------
# C8 / D10: "today" is the project's (or the PMO's) date, not the server's
# ---------------------------------------------------------------------------------------
# 20:00 UTC on the 20th: already the 21st at UTC+14, still the 20th in Samoa (UTC-11)
INSTANT = datetime.datetime(2026, 12, 20, 20, 0, tzinfo=datetime.timezone.utc)


@pytest.fixture
def at_instant():
    real = rules.local_today
    with mock.patch.object(rules, "local_today", lambda tz_name=None, now=None: real(tz_name, INSTANT)):
        yield


class TestToday:
    def test_a_projects_own_timezone_decides(self, at_instant):
        assert guide.today_for(SimpleNamespace(timezone="Pacific/Kiritimati")) == datetime.date(2026, 12, 21)
        assert guide.today_for(SimpleNamespace(timezone="Pacific/Pago_Pago")) == datetime.date(2026, 12, 20)

    def test_a_utc_project_follows_the_pmo_calendar(self, at_instant, settings):
        settings.PMO_TIME_ZONE = "Pacific/Kiritimati"
        assert guide.today_for(SimpleNamespace(timezone="UTC")) == datetime.date(2026, 12, 21)
        assert guide.today_for(None) == datetime.date(2026, 12, 21)
        settings.PMO_TIME_ZONE = "UTC"
        assert guide.today_for(SimpleNamespace(timezone="UTC")) == datetime.date(2026, 12, 20)

    def test_the_today_button_is_the_projects_today(self, at_instant):
        team = acme()
        proj = w.project(team.space, "Islands", "ISL", lead=team.lead, tz="Pacific/Kiritimati", members=[team.dev])
        issue = w.item(proj, "Undated", group="started", owners=[team.dev])
        nudge = guide.raise_gate_nudge(issue)
        assert ("Today", "2026-12-21") in due_buttons(nudge)

    def test_overdue_is_judged_on_the_projects_calendar(self, at_instant):
        team = acme()
        ahead = w.project(team.space, "Islands", "ISL", lead=team.lead, tz="Pacific/Kiritimati", members=[team.dev])
        behind = w.project(team.space, "Samoa", "SAM", lead=team.lead, tz="Pacific/Pago_Pago", members=[team.dev])
        cards = {}
        for proj in (ahead, behind):
            issue = w.item(proj, "Due the 20th", group="started", owners=[team.dev], due=datetime.date(2026, 12, 20))
            cards[proj.identifier] = guide.raise_nudge(
                team.dev.id,
                f"overdue:{issue.id}",
                "overdue",
                "Overdue",
                issue_id=issue.id,
                project_id=proj.id,
                workspace_id=team.space.id,
            )
        with mock.patch("plane.pmo.steward.refresh_overdue"):
            assert guide._resolve_overdue(cards["ISL"]) is False  # the 21st there: a day late
            assert guide._resolve_overdue(cards["SAM"]) is True  # still the 20th there: due today


# ---------------------------------------------------------------------------------------
# C9: no due-date button before the item starts
# ---------------------------------------------------------------------------------------
class TestDueButtons:
    def test_no_choice_falls_before_the_start_date(self):
        team = acme()
        issue = w.item(team.proj, "Starts later", group="started", owners=[team.dev])
        start = timezone.localdate() + 5 * DAY
        Issue.objects.filter(pk=issue.pk).update(start_date=start)
        issue = Issue.issue_objects.select_related("project", "workspace", "state").get(pk=issue.pk)

        nudge = guide.raise_gate_nudge(issue)

        assert all(datetime.date.fromisoformat(value) >= start for _, value in due_buttons(nudge))

    def test_every_offered_choice_can_be_pressed(self):
        team = acme()
        today = timezone.localdate()
        sprint = w.cycle(team.proj, team.lead, today - DAY, today + 9 * DAY, "S1")
        issue = w.item(team.proj, "Starts later", group="unstarted", owners=[team.dev])
        Issue.objects.filter(pk=issue.pk).update(start_date=today + 5 * DAY)
        put_in(sprint, issue)
        issue = Issue.issue_objects.select_related("project", "workspace", "state").get(pk=issue.pk)

        nudge = guide.raise_gate_nudge(issue, receiver_id=team.dev.id)

        offered = due_buttons(nudge)
        assert ("End of cycle", (today + 9 * DAY).isoformat()) in offered
        assert "Today" not in [label for label, _ in offered]
        for _, value in offered:
            assert guide._act_set_due(nudge, team.dev, value)  # none is refused


# ---------------------------------------------------------------------------------------
# F5 / D11: Plane's onboarding seed is never touched
# ---------------------------------------------------------------------------------------
class TestSeed:
    def seeded(self, quiet, capture):
        from plane.bgtasks.workspace_seed_task import workspace_seed

        owner = w.person("olive", "Olive")
        space = w.space(owner, "orchid", "Orchid", kind=None)
        with capture(execute=True):
            workspace_seed(space.id)
        return owner, space

    def test_the_seed_gets_no_due_dates_and_no_cards(self, quiet, django_capture_on_commit_callbacks):
        owner, space = self.seeded(quiet, django_capture_on_commit_callbacks)
        for args in list(quiet.moments):
            guide.run_moment(*args)
        # and even if a moment did reach the guide (defence in depth)
        for cycle in Cycle.objects.filter(workspace=space):
            ids = [str(i) for i in CycleIssue.objects.filter(cycle=cycle).values_list("issue_id", flat=True)]
            guide.on_items_entered_cycle(ids, str(cycle.id), None, False)

        assert not Issue.issue_objects.filter(workspace=space, target_date__isnull=False).exists()
        assert not Nudge.objects.filter(kind__in=["gate", "cycle_gaps", "autofix"]).exists()

    def test_starting_a_starter_item_asks_nothing(self, quiet, django_capture_on_commit_callbacks):
        owner, space = self.seeded(quiet, django_capture_on_commit_callbacks)
        seed = Issue.issue_objects.filter(workspace=space).order_by("sequence_id").first()
        assert seed is not None and rules.is_seed_title(seed.name)
        started = w.state(seed.project, "started")
        Issue.objects.filter(pk=seed.pk).update(state=started)
        IssueAssignee.objects.filter(issue=seed).delete()

        guide.on_item_started(str(seed.id), None, False)
        guide.on_item_started(str(seed.id), str(owner.id), False)

        assert not IssueAssignee.objects.filter(issue=seed).exists()
        assert not Nudge.objects.filter(kind__in=["gate", "autofix"]).exists()


# ---------------------------------------------------------------------------------------
# F2 / D2: a gap in where work sits goes to whoever can settle it, never to the worker
# ---------------------------------------------------------------------------------------
class TestPlacementGaps:
    def start(self, team, issue):
        Issue.objects.filter(pk=issue.pk).update(state=w.state(team.proj, "started"))
        guide.on_item_started(str(issue.id), str(team.dev.id), False)

    def test_a_paused_portfolio_asks_its_owner_not_the_worker(self):
        team = acme(status="paused")
        PortfolioProfile.objects.filter(workspace=team.space).update(owner=team.owner)
        issue = w.item(team.proj, "Real work", owners=[team.dev], due=timezone.localdate() + 3 * DAY)

        self.start(team, issue)

        card = Nudge.objects.get(key=f"gate:{issue.id}")
        assert card.user_id == team.owner.id
        assert "paused" in card.message and "until it's resumed" in card.message
        assert not open_cards(user=team.dev, kind="gate").exists()

    def test_intake_work_asks_the_workspace_admin_how_to_place_it(self):
        team = acme(kind="intake")
        issue = w.item(team.proj, "Ad-hoc ask", owners=[team.dev], due=timezone.localdate() + 3 * DAY)

        self.start(team, issue)

        card = Nudge.objects.get(key=f"gate:{issue.id}")
        assert card.user_id == team.lead.id  # the workspace's admin
        assert "Ops Desk" in card.message
        assert not open_cards(user=team.dev, kind="gate").exists()

    def test_a_mixed_gap_tells_the_worker_only_what_they_can_fix(self):
        team = acme(status="paused")
        PortfolioProfile.objects.filter(workspace=team.space).update(owner=team.owner)
        issue = w.item(team.proj, "Undated", owners=[team.dev])

        self.start(team, issue)

        card = Nudge.objects.get(key=f"gate:{issue.id}")
        assert card.user_id == team.dev.id
        assert "due date" in card.message
        assert "paused" not in card.message and "resumed" not in card.message

    def test_a_placement_card_never_goes_to_an_inbox(self):
        team = acme(status="paused")
        PortfolioProfile.objects.filter(workspace=team.space).update(owner=team.owner)
        issue = w.item(team.proj, "Real work", owners=[team.dev], due=timezone.localdate() + 3 * DAY)
        self.start(team, issue)
        card = Nudge.objects.get(key=f"gate:{issue.id}")

        assert guide.post_to_inbox(card) is False
        assert not Notification.objects.exists()

    def test_an_old_placement_card_held_by_the_worker_settles(self):
        team = acme(status="paused")
        PortfolioProfile.objects.filter(workspace=team.space).update(owner=team.owner)
        issue = w.item(team.proj, "Real work", group="started", owners=[team.dev], due=timezone.localdate() + DAY)
        legacy = guide.raise_gate_nudge(issue, receiver_id=team.dev.id, route=False)
        assert legacy.user_id == team.dev.id

        assert guide.refresh(legacy) is True

    def test_the_deciders_card_stays_until_the_portfolio_resumes(self):
        team = acme(status="paused")
        PortfolioProfile.objects.filter(workspace=team.space).update(owner=team.owner)
        issue = w.item(team.proj, "Real work", group="started", owners=[team.dev], due=timezone.localdate() + DAY)
        card = guide.raise_gate_nudge(issue)
        assert card.user_id == team.owner.id

        assert guide.refresh(card) is False
        PortfolioProfile.objects.filter(workspace=team.space).update(status="active")
        assert guide.refresh(card) is True

    def test_a_decider_who_cant_see_the_project_is_passed_over_for_an_admin(self):
        team = acme(status="paused")
        PortfolioProfile.objects.filter(workspace=team.space).update(owner=team.owner)
        secret = w.project(team.space, "Private", "PRV", lead=team.lead, members=[team.dev])
        secret.network = 0
        secret.save()
        issue = w.item(secret, "Real work", group="started", owners=[team.dev], due=timezone.localdate() + DAY)

        card = guide.raise_gate_nudge(issue)

        assert card.user_id == team.lead.id  # Olu isn't in the private project; Alex administers Acme

    def test_a_small_batch_into_a_cycle_asks_the_decider_per_item(self):
        team = acme(status="paused")
        PortfolioProfile.objects.filter(workspace=team.space).update(owner=team.owner)
        today = timezone.localdate()
        sprint = w.cycle(team.proj, team.lead, today - DAY, today + 9 * DAY, "S1")
        items = [w.item(team.proj, f"Task {n}", owners=[team.dev], due=today + DAY) for n in range(2)]
        put_in(sprint, *items)

        guide.on_items_entered_cycle([str(i.id) for i in items], str(sprint.id), str(team.dev.id), False)

        assert sorted(open_cards(kind="gate").values_list("user_id", flat=True)) == [team.owner.id] * 2
        assert not open_cards(user=team.dev).exists()

    def test_a_mixed_batch_splits_into_an_owner_card_and_a_placement_card(self):
        team = acme(status="paused")
        PortfolioProfile.objects.filter(workspace=team.space).update(owner=team.owner)
        today = timezone.localdate()
        sprint = w.cycle(team.proj, team.lead, today - DAY, today + 9 * DAY, "S1")
        placed = [w.item(team.proj, f"Owned {n}", owners=[team.dev], due=today + DAY) for n in range(4)]
        unowned = [w.item(team.proj, f"Unowned {n}") for n in range(4)]
        put_in(sprint, *placed, *unowned)

        guide.on_items_entered_cycle([str(i.id) for i in placed + unowned], str(sprint.id), str(team.lead.id), False)

        owner_card = Nudge.objects.get(key=f"cycle_gaps:{sprint.id}")
        place_card = Nudge.objects.get(key=f"cycle_gaps:{sprint.id}:place")
        assert owner_card.user_id == team.lead.id and "paused" not in owner_card.message
        assert "owner" in owner_card.message
        assert place_card.user_id == team.owner.id and "paused" in place_card.message


# ---------------------------------------------------------------------------------------
# C7: a batched card settles when its own items do, by the kind of gap it is about
# ---------------------------------------------------------------------------------------
class TestCycleGapsCard:
    def test_a_placement_card_stays_while_the_gap_stands(self):
        team = acme(status="paused")
        today = timezone.localdate()
        sprint = w.cycle(team.proj, team.lead, today - DAY, today + 9 * DAY, "S1")
        items = [w.item(team.proj, f"Item {n}", owners=[team.lead], due=today + DAY) for n in range(4)]
        put_in(sprint, *items)
        guide.on_items_entered_cycle([str(i.id) for i in items], str(sprint.id), str(team.lead.id), False)

        card = Nudge.objects.get(key=f"cycle_gaps:{sprint.id}:place")
        assert "paused" in card.message
        assert all(gate.evaluate(i)["violations"] for i in items)
        assert guide.refresh(card) is False

        PortfolioProfile.objects.filter(workspace=team.space).update(status="active")
        assert guide.refresh(card) is True

    def test_an_owner_card_settles_with_its_batch_not_with_older_items(self):
        team = acme()
        today = timezone.localdate()
        sprint = w.cycle(team.proj, team.lead, today - DAY, today + 9 * DAY, "S1")
        older = w.item(team.proj, "Already there, unowned", due=today + DAY)
        put_in(sprint, older)
        batch = [w.item(team.proj, f"Task {n}") for n in range(4)]
        put_in(sprint, *batch)
        guide.on_items_entered_cycle([str(i.id) for i in batch], str(sprint.id), str(team.lead.id), False)
        card = Nudge.objects.get(key=f"cycle_gaps:{sprint.id}")
        assert guide.refresh(card) is False

        for issue in batch:
            IssueAssignee.objects.create(issue=issue, assignee=team.dev, project=team.proj, workspace=team.space)

        assert guide.refresh(card) is True  # the older item is the steward's business, not this card's

    def test_the_batch_stays_on_the_server(self):
        team = acme()
        today = timezone.localdate()
        sprint = w.cycle(team.proj, team.lead, today - DAY, today + 9 * DAY, "S1")
        batch = [w.item(team.proj, f"Task {n}") for n in range(4)]
        put_in(sprint, *batch)
        guide.on_items_entered_cycle([str(i.id) for i in batch], str(sprint.id), str(team.lead.id), False)
        card = Nudge.objects.get(key=f"cycle_gaps:{sprint.id}")

        ids, about = guide.cycle_card_items(card)
        assert sorted(ids) == sorted(str(i.id) for i in batch) and about == "owner"
        shown = guide.serialize(card)["actions"]
        assert shown == [{"id": "open", "label": "Open the cycle", "url": guide.cycle_url(sprint)}]

    def test_a_card_from_before_the_batch_was_kept_falls_back_to_the_cycle(self):
        team = acme()
        today = timezone.localdate()
        sprint = w.cycle(team.proj, team.lead, today - DAY, today + 9 * DAY, "S1")
        put_in(sprint, w.item(team.proj, "Unowned", due=today + DAY))
        legacy = guide.raise_nudge(
            team.lead.id,
            f"cycle_gaps:{sprint.id}",
            "cycle_gaps",
            "1 item in S1 can't count yet",
            actions=[{"id": "open", "label": "Open the cycle", "url": guide.cycle_url(sprint)}],
            workspace_id=team.space.id,
            project_id=team.proj.id,
        )
        assert guide.refresh(legacy) is False
