# Fork addition: the steward's nudges as the banner sees them (plane/pmo/steward.py, through
# app/views/pmo_guide.py).
#
#   GET  /api/pmo/nudges/            lists what the daily steward raised for you
#   POST /api/pmo/nudges/<id>/act/   its buttons: mark_reviewed, set_portfolio_owner, the silent
#                                    card's "Still on it" (still_on_it: an answer, not a snooze),
#                                    a late project's "New end" (retarget_project), and a paused
#                                    portfolio's "Let them finish" (let_finish)
#
# The steward only raises nudges; everything a person does with them goes through the same
# endpoints as the guide's own cards, so these check that the new buttons work end to end.
import datetime

import pytest
from django.utils import timezone

from plane.db.models import Decision, Nudge, PortfolioProfile, ProjectProfile
from plane.pmo import steward
from plane.tests.unit.pmo import hierarchy_world as w

pytestmark = [pytest.mark.contract, pytest.mark.django_db]

LIST = "/api/pmo/nudges/"
DAY = datetime.timedelta(days=1)


def act_url(nudge):
    return f"/api/pmo/nudges/{nudge.id}/act/"


@pytest.fixture(autouse=True)
def quiet():
    with w.Quiet() as queues:
        yield queues


@pytest.fixture
def acme(create_user):
    """Acme, which create_user (the session's user) runs and owns, but has never reviewed."""
    return w.space(create_user, "acme", "Acme", owner=create_user)


class TestStewardButtons:
    def test_a_stale_review_is_listed_and_one_click_records_it(self, session_client, create_user, acme):
        steward.run()
        listed = session_client.get(LIST).json()["nudges"]
        assert [n["kind"] for n in listed] == ["review"]
        assert listed[0]["actions"][0] == {"id": "mark_reviewed", "label": "Reviewed, no change"}

        nudge = Nudge.objects.get(user=create_user, kind="review")
        response = session_client.post(act_url(nudge), {"action": "mark_reviewed"}, format="json")
        assert response.status_code == 200
        assert response.json() == {"ok": True, "message": "Acme marked as reviewed."}
        assert Decision.objects.get(workspace=acme).kind == "reviewed"
        assert PortfolioProfile.objects.get(workspace=acme).last_reviewed_at is not None
        assert session_client.get(LIST).json()["nudges"] == []

    def test_naming_a_portfolio_owner_takes_only_an_offered_person(self, session_client, create_user, acme):
        PortfolioProfile.objects.filter(workspace=acme).update(owner=None, last_reviewed_at=timezone.now())
        outsider = w.person("rio", "Rio")
        steward.run()  # no PMO admins on this instance: whoever runs the workspace is asked
        nudge = Nudge.objects.get(user=create_user, kind="portfolio")

        refused = session_client.post(
            act_url(nudge), {"action": "set_portfolio_owner", "value": str(outsider.id)}, format="json"
        )
        assert refused.status_code == 400 and "options" in refused.json()["error"]

        taken = session_client.post(
            act_url(nudge), {"action": "set_portfolio_owner", "value": str(create_user.id)}, format="json"
        )
        assert taken.status_code == 200 and taken.json()["message"] == "You own Acme."
        assert PortfolioProfile.objects.get(workspace=acme).owner_id == create_user.id

    def test_still_on_it_answers_the_silent_card(self, session_client, create_user, acme):
        PortfolioProfile.objects.filter(workspace=acme).update(last_reviewed_at=timezone.now())
        proj = w.project(acme, "Acme Launch", "ACM", lead=create_user)
        issue = w.item(proj, "Edit the video", "started", owners=[create_user], due=timezone.localdate(), silent_days=6)
        steward.run()
        nudge = Nudge.objects.get(user=create_user, key=f"silent:{issue.id}")
        listed = session_client.get(LIST).json()["nudges"]
        assert {"id": "still_on_it", "label": "Still on it"} in listed[0]["actions"]
        response = session_client.post(act_url(nudge), {"action": "still_on_it"}, format="json")
        assert response.status_code == 200 and response.json()["message"].startswith("Noted.")
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None and nudge.dismissed_at is None
        # answered, not snoozed: the next run neither asks again nor counts it as snoozed
        summary = steward.run()
        assert summary["raised"] == 0 and summary["snoozed"] == 0
        assert not Nudge.objects.filter(key=f"silent:{issue.id}", resolved_at__isnull=True).exists()

    def test_not_now_still_snoozes_the_silent_card(self, session_client, create_user, acme):
        PortfolioProfile.objects.filter(workspace=acme).update(last_reviewed_at=timezone.now())
        proj = w.project(acme, "Acme Launch", "ACM", lead=create_user)
        issue = w.item(proj, "Edit the video", "started", owners=[create_user], due=timezone.localdate(), silent_days=6)
        steward.run()
        nudge = Nudge.objects.get(user=create_user, key=f"silent:{issue.id}")
        response = session_client.post(f"/api/pmo/nudges/{nudge.id}/dismiss/", {}, format="json")
        assert response.status_code == 200
        assert steward.run()["snoozed"] == 1
        assert not Nudge.objects.filter(key=f"silent:{issue.id}", dismissed_at__isnull=True).exists()

    def test_a_late_project_gets_a_new_end_date_in_one_click(self, session_client, create_user, acme):
        PortfolioProfile.objects.filter(workspace=acme).update(last_reviewed_at=timezone.now())
        today = timezone.localdate()
        proj = w.project(
            acme, "Acme Web", "WEB", lead=create_user, start_date=today - 40 * DAY, target_date=today - 3 * DAY
        )
        w.item(proj, "Contact page")
        steward.run()
        nudge = Nudge.objects.get(user=create_user, key=f"project_late:{proj.id}")
        choice = next(a for a in nudge.actions if a["id"] == "retarget_project")

        response = session_client.post(
            act_url(nudge), {"action": "retarget_project", "value": choice["value"]}, format="json"
        )

        assert response.status_code == 200
        assert response.json()["message"] == f"Acme Web now ends {choice['value']}."
        assert ProjectProfile.objects.get(project=proj).target_date.isoformat() == choice["value"]
        decision = Decision.objects.get(project=proj)
        assert decision.kind == "retarget" and decision.decided_by_id == create_user.id
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None

    def test_let_them_finish_settles_a_paused_portfolio_card_for_this_pause(self, session_client, create_user, acme):
        PortfolioProfile.objects.filter(workspace=acme).update(status="paused", last_reviewed_at=timezone.now())
        pause = Decision.objects.create(workspace=acme, kind="pause", decided_by=create_user)
        proj = w.project(acme, "Acme Launch", "ACM", lead=create_user)
        items = [
            w.item(proj, f"Task {n}", "started", owners=[create_user], due=timezone.localdate() + DAY) for n in range(2)
        ]
        steward.run()
        listed = [n for n in session_client.get(LIST).json()["nudges"] if n["kind"] == "paused_work"]
        assert [n["title"] for n in listed] == ["Acme is paused, but 2 items there are still in progress"]
        assert [a["id"] for a in listed[0]["actions"]] == ["let_finish", "open"]
        nudge = Nudge.objects.get(user=create_user, kind="paused_work")
        assert nudge.key == f"paused_work:portfolio:{acme.id}:{pause.id}"

        response = session_client.post(act_url(nudge), {"action": "let_finish"}, format="json")

        assert response.status_code == 200
        assert response.json()["message"] == (
            "Okay: the work already under way there can finish, and the PMO won't ask about it again."
        )
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None
        assert not Decision.objects.exclude(pk=pause.pk).exists()  # nothing recorded, nothing blocked
        for issue in items:
            issue.refresh_from_db()
            assert issue.state.group == "started"
        steward.run()  # the next night: not asked again for this pause
        assert not Nudge.objects.filter(kind="paused_work", resolved_at__isnull=True).exists()
        assert Nudge.objects.filter(kind="paused_work").count() == 1
