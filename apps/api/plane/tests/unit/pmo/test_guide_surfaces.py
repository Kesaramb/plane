# Fork addition: the parts of the guide the cards and the Quest Board lean on (plane/pmo/guide.py
# open_nudges / act / dismiss, and app/views/backlog.py's batched gate rules).
#
# The list is polled every ~30 seconds by every open tab, so open_nudges re-checks a nudge only
# when it is due: last checked over a minute ago, or the item or project it is about has changed
# since. These tests pin that down, along with the promises a button makes (it never acts on a
# stale card, and its change is all-or-nothing) and that the Quest Board's batched reading of the
# hierarchy says exactly what gate.place_context says.
import datetime

import pytest
from django.utils import timezone

from plane.app.views import backlog
from plane.db.models import Nudge, PortfolioProfile, Program, ProgramProject
from plane.pmo import gate, guide
from plane.tests import pmo_guide_world as world

pytestmark = [pytest.mark.unit, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def quiet():
    with world.Quiet() as queues:
        yield queues


@pytest.fixture
def lead(db):
    return world.person("alex", "Alex")


@pytest.fixture
def project(lead):
    return world.project(world.workspace(lead), lead)


@pytest.fixture
def checks(monkeypatch):
    """Counts how often each kind of nudge is re-checked against live data."""
    seen = []
    for kind, resolver in list(guide.RESOLVERS.items()):

        def counted(nudge, _resolver=resolver):
            seen.append(nudge.pk)
            return _resolver(nudge)

        monkeypatch.setitem(guide.RESOLVERS, kind, counted)
    return seen


def gate_nudge(proj, owner, name="Write the brief"):
    return guide.raise_gate_nudge(world.item(proj, owners=[owner], name=name), receiver_id=owner.id)


class TestRechecks:
    def test_a_nudge_checked_moments_ago_is_not_checked_again(self, project, lead, checks):
        nudge = gate_nudge(project, lead)
        shown, total = guide.open_nudges(lead, throttle=True)
        assert [n.pk for n in shown] == [nudge.pk] and total == 1
        assert checks == []

    def test_after_the_recheck_interval_it_is(self, project, lead, checks):
        nudge = gate_nudge(project, lead)
        world.age(nudge)
        guide.open_nudges(lead, throttle=True)
        assert checks == [nudge.pk]
        # and the check counts as the last one: the next poll doesn't repeat it
        guide.open_nudges(lead, throttle=True)
        assert checks == [nudge.pk]

    def test_a_change_to_its_item_is_checked_at_once(self, project, lead, checks):
        nudge = gate_nudge(project, lead)
        nudge.issue.name = "Write the brief (v2)"
        nudge.issue.save()
        guide.open_nudges(lead, throttle=True)
        assert checks == [nudge.pk]

    def test_a_change_to_its_project_is_checked_at_once(self, project, lead, checks):
        nudge = guide.raise_classify_project(project, lead.id)
        project.name = "Project ACM (renamed)"
        project.save()
        guide.open_nudges(lead, throttle=True)
        assert checks == [nudge.pk]

    def test_one_poll_rechecks_a_bounded_batch_oldest_first(self, project, lead, checks):
        nudges = [gate_nudge(project, lead, name=f"Task {n}") for n in range(guide.RECHECK_BATCH + 4)]
        for n, nudge in enumerate(nudges):
            # the first raised was checked longest ago
            world.age(nudge, seconds=guide.RECHECK_AFTER.total_seconds() + 600 - n)
        guide.open_nudges(lead, throttle=True)
        assert checks == [n.pk for n in nudges[: guide.RECHECK_BATCH]]
        checks.clear()
        guide.open_nudges(lead, throttle=True)
        assert checks == [n.pk for n in nudges[guide.RECHECK_BATCH :]]

    def test_a_resolved_nudge_leaves_the_list_and_the_count(self, project, lead):
        keep = gate_nudge(project, lead, name="Still open")
        fixed = gate_nudge(project, lead, name="Fixed elsewhere")
        fixed.issue.target_date = timezone.localdate()
        fixed.issue.save()
        shown, total = guide.open_nudges(lead, throttle=True)
        assert [n.pk for n in shown] == [keep.pk] and total == 1
        assert Nudge.objects.get(pk=fixed.pk).resolved_at is not None

    def test_without_the_throttle_every_open_nudge_is_checked(self, project, lead, checks):
        # callers off the hot path (the steward, commands) want the whole list settled now,
        # including a fix that never touched the item's own row (a bulk update, a new assignee)
        nudges = [gate_nudge(project, lead, name=f"Task {n}") for n in range(guide.RECHECK_BATCH + 2)]
        guide.open_nudges(lead)
        assert sorted(checks) == sorted(n.pk for n in nudges)


class TestListing:
    def test_decisions_first_then_newest(self, project, lead):
        older = gate_nudge(project, lead, name="Older")
        notice = guide.raise_nudge(lead.id, "autofix_owner:x", "autofix", "ACM-7 is yours now", level="info")
        newer = gate_nudge(project, lead, name="Newer")
        shown, _ = guide.open_nudges(lead)
        assert [n.pk for n in shown] == [newer.pk, older.pk, notice.pk]

    def test_the_list_is_capped_but_the_count_is_not(self, project, lead, monkeypatch):
        monkeypatch.setattr(guide, "LIST_LIMIT", 3)
        for n in range(5):
            gate_nudge(project, lead, name=f"Task {n}")
        shown, total = guide.open_nudges(lead)
        assert (len(shown), total) == (3, 5)

    def test_narrowed_to_a_workspace_and_to_kinds(self, project, lead):
        nova = world.project(world.workspace(lead, slug="nova", name="Nova"), lead, "NOV")
        here = gate_nudge(project, lead)
        there = gate_nudge(nova, lead)
        refusal = guide.raise_refusal(lead.id, nova, None, "PMO entry gate: stopped.")
        assert {n.pk for n in guide.open_nudges(lead, workspace_slug="nova")[0]} == {there.pk, refusal.pk}
        assert [n.pk for n in guide.open_nudges(lead, kinds=("refused",))[0]] == [refusal.pk]
        assert here.pk in {n.pk for n in guide.open_nudges(lead)[0]}


class TestButtons:
    def test_a_change_that_fails_half_way_is_undone(self, project, lead, monkeypatch):
        nudge = gate_nudge(project, lead)
        day = timezone.localdate() + datetime.timedelta(days=1)

        def half_done(nudge, user, value):
            guide._set_due(nudge.issue, day, user.id)
            raise guide.ActionError("Something else was wrong.")

        monkeypatch.setitem(guide.ACTIONS, "set_due", half_done)
        with pytest.raises(guide.ActionError):
            guide.act(nudge, lead, "set_due", day.isoformat())
        nudge.issue.refresh_from_db()
        assert nudge.issue.target_date is None

    def test_snooze_needs_no_check(self, project, lead, checks):
        nudge = gate_nudge(project, lead)
        assert guide.act(nudge, lead, "snooze") == "Okay — the PMO will ask again in a few days."
        assert checks == []
        assert Nudge.objects.get(pk=nudge.pk).dismissed_at is not None

    def test_dismissing_a_settled_nudge_does_not_snooze_its_key(self, project, lead):
        nudge = gate_nudge(project, lead)
        Nudge.objects.filter(pk=nudge.pk).update(resolved_at=timezone.now())
        nudge.refresh_from_db()
        assert guide.dismiss(nudge) is False
        assert Nudge.objects.get(pk=nudge.pk).dismissed_at is None
        assert guide.raise_gate_nudge(nudge.issue, receiver_id=lead.id) is not None


class TestBoardPlaces:
    """backlog._places reads the hierarchy for a whole board at once; it must agree with
    gate.place_context, which the entry gate and the cards use, for every kind of place."""

    def test_agrees_with_the_gate(self, lead, settings):
        settings.PMO_WORK_GATE = "guide"
        canonical = world.workspace(lead, slug="nova", name="Nova", mode="enforce")
        spaces = [
            canonical,
            world.workspace(lead, slug="nova-2", name="Nova 2", merged_into=canonical),
            world.workspace(lead, slug="alex", name="Alex", kind="personal", mode="inherit"),
            world.workspace(lead, slug="orchid", name="Orchid", status="paused", mode="off"),
            world.workspace(lead, slug="loose", name="Loose", kind=None),
            world.workspace(lead, slug="self", name="Self"),
        ]
        PortfolioProfile.objects.filter(workspace=spaces[-1]).update(merged_into=spaces[-1])
        items = []
        for n, space in enumerate(spaces):
            proj = world.project(space, lead, identifier=f"P{n}")
            items.append(world.item(proj, owners=[lead]))
        program = Program.objects.create(workspace=canonical, code="NV", name="Launch", status="done")
        ProgramProject.objects.create(program=program, project=items[0].project)

        places = backlog._places(items)

        for issue in items:
            assert places[(issue.workspace_id, issue.project_id)] == gate.place_context(
                issue.workspace_id, issue.project_id
            ), issue.workspace.slug
