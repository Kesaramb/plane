# Fork addition: the steward's nudges as the banner sees them (plane/pmo/steward.py, through
# app/views/pmo_guide.py).
#
#   GET  /api/pmo/nudges/            lists what the daily steward raised for you
#   POST /api/pmo/nudges/<id>/act/   its buttons: mark_reviewed, set_portfolio_owner, the silent
#                                    card's "Still on it" (snooze)
#
# The steward only raises nudges; everything a person does with them goes through the same
# endpoints as the guide's own cards, so these check that the new buttons work end to end.
import pytest
from django.utils import timezone

from plane.db.models import Decision, Nudge, PortfolioProfile
from plane.pmo import steward
from plane.tests.unit.pmo import hierarchy_world as w

pytestmark = [pytest.mark.contract, pytest.mark.django_db]

LIST = "/api/pmo/nudges/"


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

    def test_still_on_it_snoozes_the_silent_card(self, session_client, create_user, acme):
        PortfolioProfile.objects.filter(workspace=acme).update(last_reviewed_at=timezone.now())
        proj = w.project(acme, "Acme Launch", "ACM", lead=create_user)
        issue = w.item(proj, "Edit the video", "started", owners=[create_user], due=timezone.localdate(), silent_days=6)
        steward.run()
        nudge = Nudge.objects.get(user=create_user, key=f"silent:{issue.id}")
        response = session_client.post(act_url(nudge), {"action": "snooze"}, format="json")
        assert response.status_code == 200 and "ask again in a few days" in response.json()["message"]
        assert steward.run()["snoozed"] == 1
        assert not Nudge.objects.filter(key=f"silent:{issue.id}", dismissed_at__isnull=True).exists()
