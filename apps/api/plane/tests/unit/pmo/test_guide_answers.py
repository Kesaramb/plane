# Fork addition: regression tests for answers the guide keeps (plane/pmo/guide.py) and for what a
# banner poll costs: "Still on it" is an answer, not a snooze; "An admin folder" is a third answer
# to "What kind of work is X?"; and re-checking a card that hasn't changed writes nothing.
#
# Names are generic on purpose (Acme, Nova, "Alex"): this repository is public.
import datetime
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from plane.bgtasks import issue_activities_task
from plane.db.models import Decision, Issue, IssueComment, Nudge, Project, ProjectProfile, WorkspaceMember
from plane.pmo import guide, rules, steward
from plane.tests.unit.pmo import hierarchy_world as w

pytestmark = [pytest.mark.django_db]
DAY = datetime.timedelta(days=1)


@pytest.fixture(autouse=True)
def quiet():
    with w.Quiet() as q:
        yield q


def acme():
    lead = w.person("alex", "Alex")
    dev = w.person("sam", "Sam")
    other = w.person("kim", "Kim")
    space = w.space(lead, "acme", "Acme", owner=lead, last_reviewed_at=timezone.now())
    w.join(space, dev)
    w.join(space, other)
    proj = w.project(space, "Acme Launch", "ACM", lead=lead, members=[dev, other])
    return SimpleNamespace(lead=lead, dev=dev, other=other, space=space, proj=proj)


def writes_to_nudges(queries):
    return [
        q["sql"]
        for q in queries
        if q["sql"].startswith(("UPDATE", "INSERT")) and '"pmo_nudges"' in q["sql"].split(" SET ")[0]
    ]


# ---------------------------------------------------------------------------------------
# F7 / D8: "Still on it" answers the question
# ---------------------------------------------------------------------------------------
class TestStillOnIt:
    def silent_card(self, team):
        issue = w.item(
            team.proj, "Long edit", "started", owners=[team.dev], due=timezone.localdate() + 20 * DAY, silent_days=6
        )
        nudge = guide.raise_nudge(
            team.dev.id,
            f"silent:{issue.id}",
            "silent",
            f"Still on ACM-{issue.sequence_id}?",
            "It has been in progress with no update for a while.",
            [{"id": "still_on_it", "label": "Still on it"}, {"id": "snooze", "label": "Not now"}],
            workspace_id=team.space.id,
            project_id=team.proj.id,
            issue_id=issue.id,
        )
        return issue, nudge

    def test_the_answer_is_kept_on_the_item_and_settles_the_card(self, quiet):
        team = acme()
        issue, nudge = self.silent_card(team)
        quiet_since = issue.updated_at
        moments = list(quiet.moments)

        said = guide.act(nudge, team.dev, "still_on_it")

        assert said.startswith("Noted.") and str(rules.SILENT_DAYS) in said
        issue.refresh_from_db()
        assert issue.updated_at > quiet_since
        comment = IssueComment.objects.get(issue=issue)
        assert comment.actor_id == team.dev.id and comment.created_by_id == team.dev.id
        assert "Still on it." in comment.comment_html
        kinds = [c.kwargs.get("type") for c in issue_activities_task.issue_activity.delay.call_args_list]
        assert kinds == ["comment.activity.created"]
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None and nudge.dismissed_at is None
        assert quiet.moments == moments  # a plain row update: no signal, no other check set off

    def test_the_steward_does_not_ask_again(self):
        team = acme()
        issue, nudge = self.silent_card(team)
        guide.act(nudge, team.dev, "still_on_it")

        steward.run()

        assert not Nudge.objects.filter(
            key=f"silent:{issue.id}", resolved_at__isnull=True, dismissed_at__isnull=True
        ).exists()

    def test_not_now_still_only_snoozes(self):
        team = acme()
        issue, nudge = self.silent_card(team)
        quiet_since = issue.updated_at

        guide.act(nudge, team.dev, "snooze")

        issue.refresh_from_db()
        nudge.refresh_from_db()
        assert issue.updated_at == quiet_since and nudge.dismissed_at is not None
        assert not IssueComment.objects.filter(issue=issue).exists()


# ---------------------------------------------------------------------------------------
# F11 / D9: "An admin folder (archive it)"
# ---------------------------------------------------------------------------------------
class TestAdminFolder:
    def bucket(self, lead_is_admin=False):
        admin = w.person("alex", "Alex")
        lee = w.person("lee", "Lee")
        space = w.space(admin, "acme", "Acme", owner=admin, last_reviewed_at=timezone.now())
        w.join(space, lee, role=20 if lead_is_admin else 15)
        proj = w.project(space, "Invoices and Reports", "INV", lead=lee, kind=None)
        for n in range(2):
            w.item(proj, f"Invoice {n}", group="started", owners=[lee], due=timezone.localdate() + DAY)
        return SimpleNamespace(admin=admin, lee=lee, space=space, proj=proj)

    def test_the_question_offers_three_answers(self):
        team = self.bucket()
        nudge = guide.raise_classify_project(team.proj, team.lee.id)
        assert [a["value"] for a in nudge.actions] == ["project", "ops", "folder"]
        assert nudge.actions[-1]["label"] == "An admin folder (archive it)"

    def test_the_answer_is_recorded_and_an_admin_is_asked_to_archive_it(self):
        team = self.bucket()
        nudge = guide.raise_classify_project(team.proj, team.lee.id)

        said = guide.act(nudge, team.lee, "set_project_kind", "folder")

        assert said == "Noted: Invoices and Reports is an admin folder. A workspace admin will be asked to archive it."
        decision = Decision.objects.get(project=team.proj)
        assert decision.kind == "archive" and decision.changes == {"folder": [None, True]}
        assert decision.decided_by_id == team.lee.id and decision.workspace_id == team.space.id
        assert decision.note == "The lead says this is an admin folder, not a project."
        assert not ProjectProfile.objects.filter(project=team.proj).exists()  # not laundered into a desk
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None
        folder = Nudge.objects.get(key=f"folder:{team.proj.id}")
        assert folder.user_id == team.admin.id and folder.kind == "folder"
        assert "2 open items" in folder.message and "archive Invoices and Reports" in folder.message
        assert [a["id"] for a in folder.actions] == ["open"]
        # the question isn't asked again, by the guide or the steward's re-ask
        assert guide.raise_classify_project(team.proj, team.lee.id) is None
        assert guide.marked_folders([team.proj.id]) == {team.proj.id}

    def test_an_admin_lead_is_told_to_do_it_themselves(self):
        team = self.bucket(lead_is_admin=True)
        WorkspaceMember.objects.filter(workspace=team.space, member=team.admin).update(is_active=False)
        nudge = guide.raise_classify_project(team.proj, team.lee.id)

        said = guide.act(nudge, team.lee, "set_project_kind", "folder")

        assert said.endswith("Move or close its open items, then archive it.")
        assert Nudge.objects.get(key=f"folder:{team.proj.id}").user_id == team.lee.id

    def test_the_folder_card_settles_once_the_folder_is_empty_or_archived(self):
        team = self.bucket()
        guide.act(guide.raise_classify_project(team.proj, team.lee.id), team.lee, "set_project_kind", "folder")
        folder = Nudge.objects.get(key=f"folder:{team.proj.id}")
        assert guide.refresh(folder) is False

        done = w.state(team.proj, "completed")
        Issue.objects.filter(project=team.proj).update(state=done)
        assert guide.refresh(folder) is True

    def test_archiving_settles_it_too(self):
        team = self.bucket()
        guide.act(guide.raise_classify_project(team.proj, team.lee.id), team.lee, "set_project_kind", "folder")
        folder = Nudge.objects.get(key=f"folder:{team.proj.id}")
        team.proj.archived_at = timezone.now()
        team.proj.save()
        assert guide.refresh(folder) is True

    def test_a_card_from_before_the_third_answer_gains_it(self):
        team = self.bucket()
        old = guide.raise_nudge(
            team.lee.id,
            f"classify_project:{team.proj.id}",
            "classify_project",
            "What kind of work is Invoices and Reports?",
            actions=guide.KIND_ACTIONS[:2],
            workspace_id=team.space.id,
            project_id=team.proj.id,
        )
        assert guide.refresh(old) is False
        old.refresh_from_db()
        assert [a["value"] for a in old.actions] == ["project", "ops", "folder"]


# ---------------------------------------------------------------------------------------
# O1: what a re-check and a banner poll cost
# ---------------------------------------------------------------------------------------
class TestPollCost:
    def gaps(self, team, count):
        """Items in progress with two owners and no due date: gaps that stay open."""
        cards = []
        for n in range(count):
            issue = w.item(team.proj, f"Task {n}", group="started", owners=[team.dev, team.other])
            issue = Issue.issue_objects.select_related("project", "workspace", "state").get(pk=issue.pk)
            cards.append(guide.raise_gate_nudge(issue, receiver_id=team.dev.id))
        return cards

    def test_an_unchanged_card_is_not_written_again(self):
        team = acme()
        (card,) = self.gaps(team, 1)
        stamp = Nudge.objects.get(pk=card.pk).updated_at

        with CaptureQueriesContext(connection) as ctx:
            assert guide._resolve_gate(card) is False  # the gap stands: wording re-derived from live data

        assert writes_to_nudges(ctx.captured_queries) == []
        assert Nudge.objects.get(pk=card.pk).updated_at == stamp

    def test_a_changed_card_is(self):
        team = acme()
        (card,) = self.gaps(team, 1)
        Issue.objects.filter(pk=card.issue_id).update(name="Task 0 (renamed)")

        assert guide._resolve_gate(card) is False

        assert Nudge.objects.get(pk=card.pk).title.endswith("Task 0 (renamed)")

    def test_twenty_open_cards_cost_a_steady_poll_three_queries_and_no_writes(self, django_assert_max_num_queries):
        team = acme()
        self.gaps(team, 20)
        guide.mark_seen(guide.open_nudges(team.dev, throttle=True)[0])

        for _ in range(3):
            with CaptureQueriesContext(connection) as ctx:
                shown, total = guide.open_nudges(team.dev, throttle=True)
            assert total == 20 and len(shown) == 20
            assert len(ctx.captured_queries) <= 3
            assert writes_to_nudges(ctx.captured_queries) == []

    def test_a_card_checked_a_minute_ago_is_not_checked_again(self):
        team = acme()
        cards = self.gaps(team, 20)
        now = timezone.now()
        Issue.objects.filter(project=team.proj).update(updated_at=now - datetime.timedelta(minutes=5))
        Project.objects.filter(pk=team.proj.pk).update(updated_at=now - datetime.timedelta(minutes=5))
        Nudge.objects.filter(pk__in=[c.pk for c in cards]).update(updated_at=now - datetime.timedelta(seconds=61))

        with CaptureQueriesContext(connection) as ctx:
            guide.open_nudges(team.dev, throttle=True)

        assert len(ctx.captured_queries) <= 3  # it used to re-check ten of them, ~130 queries

    def test_a_due_recheck_is_bounded_and_writes_once(self):
        team = acme()
        cards = self.gaps(team, 20)
        past = timezone.now() - guide.RECHECK_AFTER - datetime.timedelta(minutes=1)
        Nudge.objects.filter(pk__in=[c.pk for c in cards]).update(updated_at=past)

        for _ in range(2):  # the oldest ten, then the other ten
            with CaptureQueriesContext(connection) as ctx:
                guide.open_nudges(team.dev, throttle=True)
            # one bulk "checked now" stamp; no card is rewritten, because none changed
            assert len(writes_to_nudges(ctx.captured_queries)) == 1
            assert len(ctx.captured_queries) <= 4 + guide.RECHECK_BATCH * 15

        with CaptureQueriesContext(connection) as ctx:
            guide.open_nudges(team.dev, throttle=True)
        assert len(ctx.captured_queries) <= 3  # all twenty checked: quiet until RECHECK_AFTER again
        assert guide.RECHECK_AFTER >= datetime.timedelta(minutes=10)
