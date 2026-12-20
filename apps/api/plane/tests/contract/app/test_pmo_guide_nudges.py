# Fork addition: the endpoints behind the banner's guide cards (app/views/pmo_guide.py).
#
#   GET  /api/pmo/nudges/               your open nudges, re-checked against live data
#   POST /api/pmo/nudges/<id>/act/      press one of a nudge's buttons
#   POST /api/pmo/nudges/<id>/dismiss/  "Not now"
#
# What matters most here: a person only ever sees and acts on their own nudges; each button does
# what it says and records it in the item's history; a gap fixed anywhere else makes its card go
# away, and a stale card can never undo that fix; and the list stays cheap enough to poll.
import datetime

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from plane.app.views.pmo_guide import NudgeActionThrottle
from plane.db.models import IssueAssignee, Nudge, ProjectMember, ProjectProfile
from plane.pmo import gate, guide, rules
from plane.tests import pmo_guide_world as world

pytestmark = [pytest.mark.contract, pytest.mark.django_db]

LIST = "/api/pmo/nudges/"


def act_url(nudge):
    return f"/api/pmo/nudges/{nudge.id}/act/"


def dismiss_url(nudge):
    return f"/api/pmo/nudges/{nudge.id}/dismiss/"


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


def gate_nudge(issue, user):
    nudge = guide.raise_gate_nudge(issue, receiver_id=user.id)
    assert nudge is not None
    return nudge


def offered(nudge, action_id):
    return [a for a in nudge.actions if a["id"] == action_id]


# ---------------------------------------------------------------------------------------
# the list
# ---------------------------------------------------------------------------------------
class TestList:
    def test_lists_only_your_own_open_nudges(self, session_client, project, lead, mate):
        mine = gate_nudge(world.item(project, owners=[lead], name="Draft the plan"), lead)
        gate_nudge(world.item(project, owners=[mate], name="Book the venue"), mate)

        response = session_client.get(LIST)

        assert response.status_code == 200
        assert response.data["open"] == 1
        assert response.data["poll_seconds"] == 30
        [shown] = response.data["nudges"]
        assert shown["id"] == str(mine.id)
        assert shown["kind"] == "gate"
        assert shown["level"] == "action"
        assert shown["title"] == "ACM-1 · Draft the plan"
        assert "no due date" in shown["message"]
        assert shown["url"].endswith(f"/issues/{mine.issue_id}")
        assert {a["id"] for a in shown["actions"]} >= {"set_due", "open"}
        # what was shown is now marked seen, so the steward knows the person was told
        assert Nudge.objects.get(pk=mine.pk).seen_at is not None

    def test_signed_out_callers_get_nothing(self, api_client, project, lead):
        gate_nudge(world.item(project, owners=[lead]), lead)
        response = api_client.get(LIST)
        assert response.status_code in (401, 403)
        assert "nudges" not in (response.data or {})

    def test_workspace_narrows_the_list(self, session_client, project, lead):
        nova = world.workspace(lead, slug="nova", name="Nova")
        other = world.project(nova, lead, identifier="NOV")
        gate_nudge(world.item(project, owners=[lead]), lead)
        theirs = gate_nudge(world.item(other, owners=[lead]), lead)

        response = session_client.get(LIST, {"workspace": "nova"})

        assert [n["id"] for n in response.data["nudges"]] == [str(theirs.id)]
        assert response.data["open"] == 1
        assert session_client.get(LIST).data["open"] == 2

    def test_decisions_come_before_notices(self, session_client, project, lead):
        notice = guide.raise_nudge(lead.id, "autofix_owner:x", "autofix", "ACM-9 is yours now", level="info")
        decision = gate_nudge(world.item(project, owners=[lead]), lead)
        ids = [n["id"] for n in session_client.get(LIST).data["nudges"]]
        assert ids == [str(decision.id), str(notice.id)]

    def test_a_gap_fixed_elsewhere_drops_out_on_the_next_poll(self, session_client, project, lead):
        issue = world.item(project, owners=[lead])
        nudge = gate_nudge(issue, lead)
        assert session_client.get(LIST).data["open"] == 1

        # fixed in Plane's own UI: the item is saved with a due date
        issue.target_date = timezone.localdate() + datetime.timedelta(days=2)
        issue.save()

        response = session_client.get(LIST)
        assert response.data == {"nudges": [], "open": 0, "poll_seconds": 30}
        assert Nudge.objects.get(pk=nudge.pk).resolved_at is not None

    def test_a_gap_fixed_without_touching_the_item_drops_out_after_the_recheck_interval(
        self, session_client, project, lead
    ):
        nudge = guide.raise_classify_project(project, lead.id)
        ProjectProfile.objects.create(project=project, kind="ops")  # e.g. set on the PMO dashboard

        # checked moments ago: the poll doesn't pay for another check yet
        assert session_client.get(LIST).data["open"] == 1
        world.age(nudge)
        assert session_client.get(LIST).data["open"] == 0

    def test_with_the_guide_switched_off_only_refusals_are_explained(self, session_client, settings, project, lead):
        settings.PMO_GUIDE_ENABLED = False
        issue = world.item(project, owners=[lead])
        gate_nudge(issue, lead)
        refusal = guide.raise_refusal(lead.id, project, issue, "PMO entry gate: ACM-1 can't start yet.")

        response = session_client.get(LIST)

        assert [n["id"] for n in response.data["nudges"]] == [str(refusal.id)]

    def test_polling_stays_cheap_with_ten_open_nudges(
        self, session_client, project, lead, django_assert_max_num_queries
    ):
        nudges = [gate_nudge(world.item(project, owners=[lead], name=f"Task {n}"), lead) for n in range(10)]
        session_client.get(LIST)  # first poll marks them seen

        # the steady state: every open tab, every 30 seconds (measured: 2)
        with django_assert_max_num_queries(3):
            response = session_client.get(LIST)
        assert response.data["open"] == 10

        # every nudge due a re-check at once (the first poll after a quiet minute): bounded by the
        # batch, not by how many are open (measured: 113, about 11 per gate nudge)
        for nudge in nudges:
            world.age(nudge)
        with django_assert_max_num_queries(4 + guide.RECHECK_BATCH * 15):
            response = session_client.get(LIST)
        assert response.data["open"] == 10


# ---------------------------------------------------------------------------------------
# acting
# ---------------------------------------------------------------------------------------
class TestOwnNudgesOnly:
    def test_someone_elses_nudge_is_not_found(self, session_client, project, mate):
        theirs = gate_nudge(world.item(project, owners=[mate]), mate)
        friday = offered(theirs, "set_due")[-1]["value"]

        assert (
            session_client.post(act_url(theirs), {"action": "set_due", "value": friday}, format="json").status_code
            == 404
        )
        assert session_client.post(dismiss_url(theirs), {}, format="json").status_code == 404
        theirs.refresh_from_db()
        assert theirs.is_open and theirs.issue.target_date is None

    def test_an_unknown_nudge_is_not_found(self, session_client):
        missing = "/api/pmo/nudges/00000000-0000-4000-8000-000000000000/act/"
        assert session_client.post(missing, {"action": "snooze"}, format="json").status_code == 404


class TestButtons:
    def test_assign_me(self, project, mate, quiet):
        issue = world.item(project, due=timezone.localdate() + datetime.timedelta(days=3))
        nudge = gate_nudge(issue, mate)
        assert offered(nudge, "assign_me")

        response = client_for(mate).post(act_url(nudge), {"action": "assign_me"}, format="json")

        assert response.status_code == 200
        assert response.data == {"ok": True, "message": "ACM-1 is yours."}
        assert gate.live_assignee_ids(issue.id, project.id) == [mate.id]
        assert Nudge.objects.get(pk=nudge.pk).resolved_at is not None
        assert quiet.activities[-1]["requested_data"] == f'{{"assignee_ids": ["{mate.id}"]}}'
        assert quiet.activities[-1]["actor_id"] == str(mate.id)

    def test_set_due(self, session_client, project, lead, quiet):
        issue = world.item(project, owners=[lead])
        nudge = gate_nudge(issue, lead)
        label, day = rules.due_choices(timezone.localdate())[-1]
        assert label == "Friday"

        response = session_client.post(act_url(nudge), {"action": "set_due", "value": day.isoformat()}, format="json")

        assert response.status_code == 200
        assert response.data["message"] == f"ACM-1 is due {day:%a %d %b}."
        issue.refresh_from_db()
        assert issue.target_date == day
        assert Nudge.objects.get(pk=nudge.pk).resolved_at is not None
        assert quiet.activities[-1]["requested_data"] == f'{{"target_date": "{day.isoformat()}"}}'

    def test_keep_only(self, session_client, project, lead, mate, quiet):
        issue = world.item(project, owners=[lead, mate], due=timezone.localdate() + datetime.timedelta(days=1))
        nudge = gate_nudge(issue, lead)
        assert {a["value"] for a in offered(nudge, "keep_only")} == {str(lead.id), str(mate.id)}

        response = session_client.post(act_url(nudge), {"action": "keep_only", "value": str(mate.id)}, format="json")

        assert response.status_code == 200
        assert response.data["message"] == "sam owns ACM-1."
        assert gate.live_assignee_ids(issue.id, project.id) == [mate.id]
        assert Nudge.objects.get(pk=nudge.pk).resolved_at is not None
        assert quiet.activities[-1]["requested_data"] == f'{{"assignee_ids": ["{mate.id}"]}}'

    def test_keep_only_someone_who_was_never_offered_is_refused(self, session_client, project, lead, mate):
        issue = world.item(project, owners=[lead, mate], due=timezone.localdate())
        nudge = gate_nudge(issue, lead)
        stranger = world.person("alex", "Alex")

        response = session_client.post(
            act_url(nudge), {"action": "keep_only", "value": str(stranger.id)}, format="json"
        )

        assert response.status_code == 400
        assert response.data == {"error": "That isn't one of this nudge's options."}
        assert len(gate.live_assignee_ids(issue.id, project.id)) == 2

    def test_set_project_kind(self, session_client, project, lead):
        nudge = guide.raise_classify_project(project, lead.id)

        response = session_client.post(act_url(nudge), {"action": "set_project_kind", "value": "ops"}, format="json")

        assert response.status_code == 200
        assert response.data["message"] == "Project ACM is an Ops Desk."
        assert ProjectProfile.objects.get(project=project).kind == "ops"
        assert Nudge.objects.get(pk=nudge.pk).resolved_at is not None

    def test_set_project_kind_then_the_setup_form(self, session_client, project, lead):
        nudge = guide.raise_classify_project(project, lead.id)
        session_client.post(act_url(nudge), {"action": "set_project_kind", "value": "project"}, format="json")
        setup = Nudge.objects.get(user=lead, key=f"project_setup:{project.id}")
        [form] = offered(setup, "set_project_setup")
        assert form["form"] == {"start_date": "", "target_date": "", "deliverable": ""}

        value = {"start_date": "2027-01-04", "target_date": "2027-02-26", "deliverable": "The new booking site, live"}
        response = session_client.post(act_url(setup), {"action": "set_project_setup", "value": value}, format="json")

        assert response.status_code == 200
        profile = ProjectProfile.objects.get(project=project)
        assert (profile.start_date.isoformat(), profile.target_date.isoformat()) == ("2027-01-04", "2027-02-26")
        assert profile.deliverable == "The new booking site, live"
        assert Nudge.objects.get(pk=setup.pk).resolved_at is not None

    def test_snooze_by_button_and_by_dismiss(self, session_client, project, lead):
        first = gate_nudge(world.item(project, owners=[lead], name="One"), lead)
        second = gate_nudge(world.item(project, owners=[lead], name="Two"), lead)

        by_button = session_client.post(act_url(first), {"action": "snooze"}, format="json")
        by_dismiss = session_client.post(dismiss_url(second), {}, format="json")

        assert by_button.status_code == by_dismiss.status_code == 200
        assert by_dismiss.data["message"] == "Okay — the PMO will ask again in a few days."
        assert Nudge.objects.filter(pk__in=[first.pk, second.pk], dismissed_at__isnull=False).count() == 2
        assert session_client.get(LIST).data["open"] == 0

    def test_dismissing_a_settled_nudge_changes_nothing(self, session_client, project, lead):
        issue = world.item(project, owners=[lead])
        nudge = gate_nudge(issue, lead)
        Nudge.objects.filter(pk=nudge.pk).update(resolved_at=timezone.now())

        response = session_client.post(dismiss_url(nudge), {}, format="json")

        assert response.status_code == 200
        assert response.data["message"] == "That's already settled."
        assert Nudge.objects.get(pk=nudge.pk).dismissed_at is None
        # and so the same gap, if it comes back, is asked about at once rather than "snoozed"
        assert guide.raise_gate_nudge(issue, receiver_id=lead.id) is not None


class TestRefusals:
    def test_a_member_who_left_the_project_cannot_change_its_work(self, project, lead, mate):
        issue = world.item(project, owners=[lead])
        nudge = gate_nudge(issue, mate)
        ProjectMember.objects.filter(project=project, member=mate).update(is_active=False)
        day = offered(nudge, "set_due")[0]["value"]

        response = client_for(mate).post(act_url(nudge), {"action": "set_due", "value": day}, format="json")

        assert response.status_code == 403
        assert response.data == {"error": "You need to be a member of this project to change its work."}
        issue.refresh_from_db()
        assert issue.target_date is None

    def test_only_a_project_owner_or_admin_classifies_it(self, project, mate):
        nudge = guide.raise_classify_project(project, mate.id)

        response = client_for(mate).post(act_url(nudge), {"action": "set_project_kind", "value": "ops"}, format="json")

        assert response.status_code == 403
        assert response.data == {"error": "Only the project's owner or an admin can set this."}
        assert not ProjectProfile.objects.filter(project=project).exists()

    def test_a_stale_card_never_undoes_a_fix_made_elsewhere(self, session_client, project, lead):
        issue = world.item(project, owners=[lead])
        nudge = gate_nudge(issue, lead)
        today = offered(nudge, "set_due")[0]["value"]
        chosen = timezone.localdate() + datetime.timedelta(days=9)
        issue.target_date = chosen  # someone sets the date in Plane while the card is on screen
        issue.save()

        response = session_client.post(act_url(nudge), {"action": "set_due", "value": today}, format="json")

        assert response.status_code == 409
        issue.refresh_from_db()
        assert issue.target_date == chosen

    def test_a_button_the_card_no_longer_offers_is_refused(self, session_client, project, lead, mate):
        issue = world.item(project, due=timezone.localdate())
        nudge = gate_nudge(issue, lead)
        IssueAssignee.objects.create(issue=issue, assignee=mate, project=project, workspace=project.workspace)
        IssueAssignee.objects.create(issue=issue, assignee=lead, project=project, workspace=project.workspace)

        response = session_client.post(act_url(nudge), {"action": "assign_me"}, format="json")

        assert response.status_code == 409
        assert response.data == {"error": "That option isn't available any more."}
        assert len(gate.live_assignee_ids(issue.id, project.id)) == 2

    def test_a_settled_nudge_answers_409(self, session_client, project, lead):
        nudge = gate_nudge(world.item(project, owners=[lead]), lead)
        Nudge.objects.filter(pk=nudge.pk).update(dismissed_at=timezone.now())
        response = session_client.post(act_url(nudge), {"action": "snooze"}, format="json")
        assert response.status_code == 409

    @pytest.mark.parametrize("payload", [{}, {"action": ""}, {"action": 7}, {"action": "x" * 65}])
    def test_a_missing_action_is_a_400(self, session_client, project, lead, payload):
        nudge = gate_nudge(world.item(project, owners=[lead]), lead)
        response = session_client.post(act_url(nudge), payload, format="json")
        assert response.status_code == 400

    def test_an_action_the_guide_does_not_know_is_a_400(self, session_client, project, lead):
        nudge = gate_nudge(world.item(project, owners=[lead]), lead)
        response = session_client.post(act_url(nudge), {"action": "open"}, format="json")
        assert response.status_code == 400
        assert response.data == {"error": "That isn't one of this nudge's options."}

    def test_only_json_is_accepted(self, session_client, project, lead):
        # a cross-site HTML form can only send form encodings; the buttons always send JSON
        nudge = gate_nudge(world.item(project, owners=[lead]), lead)
        assert session_client.post(act_url(nudge), {"action": "snooze"}).status_code == 415
        assert session_client.post(dismiss_url(nudge), {"x": "1"}).status_code == 415
        empty_form = session_client.post(dismiss_url(nudge), "", content_type="application/x-www-form-urlencoded")
        assert empty_form.status_code == 415
        assert session_client.post(dismiss_url(nudge), "{}", content_type="text/plain").status_code == 415
        assert Nudge.objects.get(pk=nudge.pk).is_open

    def test_buttons_are_rate_limited(self, session_client, project, lead, monkeypatch):
        monkeypatch.setattr(NudgeActionThrottle, "rate", "2/minute")
        nudge = gate_nudge(world.item(project, owners=[lead]), lead)
        codes = [session_client.post(dismiss_url(nudge), {}, format="json").status_code for _ in range(3)]
        assert codes == [200, 200, 429]
