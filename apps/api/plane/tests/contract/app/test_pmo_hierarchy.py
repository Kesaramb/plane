# Fork addition: contract tests for the PMO hierarchy rollup and decisions (session auth):
# GET /api/pmo/hierarchy/, GET + POST /api/pmo/decisions/ (plane/app/views/pmo_hierarchy.py).
import datetime

import pytest
from django.utils import timezone
from rest_framework import status

from plane.app.views.pmo_hierarchy import DecisionThrottle
from plane.db.models import Decision, Nudge, PortfolioProfile, Program, Project, ProjectProfile, State
from plane.pmo import gate, guide
from plane.tests.unit.pmo import hierarchy_world as w

HIERARCHY = "/api/pmo/hierarchy/"
DECISIONS = "/api/pmo/decisions/"
DAY = datetime.timedelta(days=1)


@pytest.fixture(autouse=True)
def quiet():
    with w.Quiet() as q:
        yield q


@pytest.fixture
def world(db):
    """Acme (owned by Alex, with member Casey) and Orchid (someone else's)."""
    alex = w.person("alex", "Alex")
    casey = w.person("casey", "Casey")
    riley = w.person("riley", "Riley")
    acme = w.space(alex, "acme", "Acme", owner=alex)
    w.join(acme, casey)
    orchid = w.space(riley, "orchid", "Orchid", owner=riley)
    booking = w.project(acme, "Booking", "BOOK", lead=alex, members=[casey])
    listing = w.project(acme, "Listing", "LIST", lead=alex)
    anchor = w.item(booking, "All engines live", owners=[alex])
    program = w.program(acme, "BL", [booking, listing], lead_project=booking, anchor=anchor, owner=casey)
    w.item(w.project(orchid, "Orchid Web", "ORW", lead=riley), "Private item")
    return {
        "alex": alex,
        "casey": casey,
        "riley": riley,
        "acme": acme,
        "orchid": orchid,
        "booking": booking,
        "anchor": anchor,
        "program": program,
    }


def client_for(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


@pytest.mark.contract
@pytest.mark.django_db
class TestHierarchyEndpoint:
    def test_requires_sign_in(self, api_client, world):
        response = api_client.get(HIERARCHY)
        assert response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

    def test_member_sees_only_their_workspaces(self, api_client, world):
        response = client_for(api_client, world["casey"]).get(HIERARCHY)

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert [p["slug"] for p in data["portfolios"]] == ["acme"]
        assert data["scope"]["admin"] is False
        text = response.content.decode()
        assert "Orchid" not in text and "Private item" not in text and "riley" not in text
        assert data["programs"][0]["code"] == "BL"
        assert data["programs"][0]["can_decide"] is True  # Casey leads the program

    def test_member_cannot_narrow_to_a_workspace_they_cant_see(self, api_client, world):
        response = client_for(api_client, world["casey"]).get(HIERARCHY, {"workspace": "orchid"})
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json() == {"error": "No workspace you can see has that address."}

    def test_admin_sees_everything_and_can_narrow(self, api_client, world):
        boss = w.make_admin(w.person("morgan"))
        client = client_for(api_client, boss)

        everything = client.get(HIERARCHY).json()
        assert {p["slug"] for p in everything["portfolios"]} == {"acme", "orchid"}
        assert everything["scope"]["admin"] is True

        narrowed = client.get(HIERARCHY, {"workspace": "orchid"}).json()
        assert [p["slug"] for p in narrowed["portfolios"]] == ["orchid"]
        assert narrowed["programs"] == []


@pytest.mark.contract
@pytest.mark.django_db
class TestPortfolioDecisions:
    def test_owner_pauses_and_the_change_is_recorded(self, api_client, world):
        PortfolioProfile.objects.filter(workspace=world["acme"]).update(owner=world["casey"])

        response = client_for(api_client, world["casey"]).post(
            DECISIONS, {"workspace": "acme", "kind": "pause", "note": "Client on hold"}, format="json"
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()
        assert "paused" in body["message"]
        assert body["decision"]["changes"]["status"] == ["active", "paused"]
        assert body["decision"]["decided_by"]["name"] == "casey"
        profile = PortfolioProfile.objects.get(workspace=world["acme"])
        assert profile.status == "paused"
        assert profile.last_reviewed_at is not None
        decision = Decision.objects.get()
        assert decision.decided_by_id == world["casey"].id and decision.note == "Client on hold"

    def test_plain_member_may_not_and_outsider_sees_nothing(self, api_client, world):
        refused = client_for(api_client, world["casey"]).post(
            DECISIONS, {"workspace": "acme", "kind": "kill"}, format="json"
        )
        assert refused.status_code == status.HTTP_403_FORBIDDEN
        hidden = client_for(api_client, world["casey"]).post(
            DECISIONS, {"workspace": "orchid", "kind": "kill"}, format="json"
        )
        assert hidden.status_code == status.HTTP_404_NOT_FOUND
        assert not Decision.objects.exists()
        assert PortfolioProfile.objects.get(workspace=world["orchid"]).status == "active"

    def test_workspace_admin_kills_and_it_moves_to_closed(self, api_client, world):
        client = client_for(api_client, world["alex"])
        assert client.post(DECISIONS, {"workspace": "acme", "kind": "kill"}, format="json").status_code == 201
        data = client.get(HIERARCHY).json()
        assert [c["slug"] for c in data["closed"]] == ["acme"]
        assert data["portfolios"] == []

    def test_reviewed_archive_and_nothing_to_change(self, api_client, world):
        client = client_for(api_client, world["alex"])
        reviewed = client.post(DECISIONS, {"workspace": "acme", "kind": "reviewed"}, format="json")
        assert reviewed.status_code == 201
        assert set(reviewed.json()["decision"]["changes"]) == {"last_reviewed_at"}
        again = client.post(DECISIONS, {"workspace": "acme", "kind": "resume"}, format="json")
        assert again.status_code == status.HTTP_409_CONFLICT
        assert "already active" in again.json()["error"]
        archived = client.post(DECISIONS, {"workspace": "acme", "kind": "archive"}, format="json")
        assert archived.status_code == 201
        assert PortfolioProfile.objects.get(workspace=world["acme"]).status == "archived"

    def test_status_must_agree_with_the_kind(self, api_client, world):
        response = client_for(api_client, world["alex"]).post(
            DECISIONS, {"workspace": "acme", "kind": "pause", "status": "active"}, format="json"
        )
        assert response.status_code == 400
        assert "sets the status to paused" in response.json()["error"]

    def test_unclassified_workspace_needs_its_kind(self, api_client, world):
        bare = w.space(world["alex"], "nova", "Nova", kind=None)
        client = client_for(api_client, world["alex"])
        refused = client.post(DECISIONS, {"workspace": "nova", "kind": "pause"}, format="json")
        assert refused.status_code == 400
        assert "isn't classified yet" in refused.json()["error"]
        assert not PortfolioProfile.objects.filter(workspace=bare).exists()

        accepted = client.post(
            DECISIONS, {"workspace": "nova", "kind": "pause", "portfolio_kind": "portfolio"}, format="json"
        )
        assert accepted.status_code == 201
        profile = PortfolioProfile.objects.get(workspace=bare)
        assert (profile.kind, profile.status) == ("portfolio", "paused")
        assert accepted.json()["decision"]["changes"]["kind"] == [None, "portfolio"]

    def test_bad_requests_say_what_to_do(self, api_client, world):
        client = client_for(api_client, world["alex"])
        assert "Say what was decided" in client.post(DECISIONS, {"workspace": "acme"}, format="json").json()["error"]
        both = client.post(
            DECISIONS, {"workspace": "acme", "program": str(world["program"].id), "kind": "pause"}, format="json"
        )
        assert "one workspace, program or project" in both.json()["error"]
        wrong = client.post(DECISIONS, {"workspace": "acme", "kind": "done"}, format="json")
        assert wrong.status_code == 400 and "For a Portfolio" in wrong.json()["error"]
        bare = client.post(DECISIONS, {"workspace": "acme", "kind": "reallocate"}, format="json")
        assert bare.status_code == 400 and "who or what moves where" in bare.json()["error"]
        moved = client.post(
            DECISIONS, {"workspace": "acme", "kind": "reallocate", "note": "Casey moves to Nova"}, format="json"
        )
        assert moved.status_code == 201


@pytest.mark.contract
@pytest.mark.django_db
class TestProgramDecisions:
    def test_done_requires_the_anchor_to_be_done(self, api_client, world):
        client = client_for(api_client, world["casey"])  # the Program Lead
        program = world["program"]

        refused = client.post(DECISIONS, {"program": str(program.id), "kind": "done"}, format="json")

        assert refused.status_code == 400
        error = refused.json()["error"]
        assert f"BOOK-{world['anchor'].sequence_id}" in error and "complete the anchor first" in error
        assert Program.objects.get(pk=program.pk).status == "active"
        assert not Decision.objects.exists()

        done_state = State.objects.get(project=world["booking"], group="completed")
        world["anchor"].state = done_state
        world["anchor"].save()
        accepted = client.post(DECISIONS, {"program": str(program.id), "kind": "done"}, format="json")
        assert accepted.status_code == 201, accepted.json()
        assert Program.objects.get(pk=program.pk).status == "done"
        assert accepted.json()["decision"]["program"]["code"] == "BL"

    def test_done_without_an_anchor(self, api_client, world):
        Program.objects.filter(pk=world["program"].pk).update(anchor_issue=None)
        response = client_for(api_client, world["casey"]).post(
            DECISIONS, {"program": str(world["program"].id), "kind": "done"}, format="json"
        )
        assert response.status_code == 400
        assert "no anchor item yet" in response.json()["error"]

    def test_pause_resume_kill_and_review(self, api_client, world):
        client = client_for(api_client, world["casey"])
        pid = str(world["program"].id)
        assert client.post(DECISIONS, {"program": pid, "kind": "pause"}, format="json").status_code == 201
        assert Program.objects.get(pk=pid).status == "paused"
        assert client.post(DECISIONS, {"program": pid, "kind": "resume"}, format="json").status_code == 201
        reviewed = client.post(DECISIONS, {"program": pid, "kind": "reviewed"}, format="json")
        assert reviewed.status_code == 201
        assert Program.objects.get(pk=pid).last_reviewed_at is not None
        killed = client.post(
            DECISIONS, {"program": pid, "kind": "kill", "note": "Outcome no longer wanted"}, format="json"
        )
        assert killed.status_code == 201
        assert Program.objects.get(pk=pid).status == "cancelled"

    def test_retarget(self, api_client, world):
        client = client_for(api_client, world["casey"])
        pid = str(world["program"].id)
        new_day = timezone.localdate() + 90 * DAY
        old_day = world["program"].target_date
        missing = client.post(DECISIONS, {"program": pid, "kind": "retarget"}, format="json")
        assert missing.status_code == 400 and "target_date" in missing.json()["error"]
        bad = client.post(DECISIONS, {"program": pid, "kind": "retarget", "target_date": "soon"}, format="json")
        assert bad.status_code == 400
        moved = client.post(
            DECISIONS, {"program": pid, "kind": "retarget", "target_date": new_day.isoformat()}, format="json"
        )
        assert moved.status_code == 201
        assert Program.objects.get(pk=pid).target_date == new_day
        assert moved.json()["decision"]["changes"]["target_date"] == [old_day.isoformat(), new_day.isoformat()]

    def test_who_may_decide_a_program(self, api_client, world):
        pid = str(world["program"].id)
        bo = w.person("bo")
        w.join(world["acme"], bo)
        refused = client_for(api_client, bo).post(DECISIONS, {"program": pid, "kind": "pause"}, format="json")
        assert refused.status_code == 403
        outsider = client_for(api_client, world["riley"]).post(
            DECISIONS, {"program": pid, "kind": "pause"}, format="json"
        )
        assert outsider.status_code == 404
        admin = client_for(api_client, world["alex"]).post(DECISIONS, {"program": pid, "kind": "pause"}, format="json")
        assert admin.status_code == 201  # Alex administers the workspace


@pytest.mark.contract
@pytest.mark.django_db
class TestProjectDecisionsAndListing:
    def test_project_retarget_by_its_lead(self, api_client, world):
        day = timezone.localdate() + 45 * DAY
        response = client_for(api_client, world["alex"]).post(
            DECISIONS,
            {"project": str(world["booking"].id), "kind": "retarget", "target_date": day.isoformat()},
            format="json",
        )
        assert response.status_code == 201
        assert ProjectProfile.objects.get(project=world["booking"]).target_date == day
        kill = client_for(api_client, world["alex"]).post(
            DECISIONS, {"project": str(world["booking"].id), "kind": "kill"}, format="json"
        )
        assert kill.status_code == 400 and "Plane itself" in kill.json()["error"]

    def test_listing_is_scoped_and_newest_first(self, api_client, world):
        alex = client_for(api_client, world["alex"])
        alex.post(DECISIONS, {"workspace": "acme", "kind": "reviewed"}, format="json")
        alex.post(DECISIONS, {"workspace": "acme", "kind": "pause"}, format="json")
        riley = w.person("riley-2")
        w.join(world["orchid"], riley, role=20)
        client_for(api_client, world["riley"]).post(
            DECISIONS, {"workspace": "orchid", "kind": "reviewed"}, format="json"
        )

        mine = client_for(api_client, world["casey"]).get(DECISIONS).json()["results"]
        assert [d["kind"] for d in mine] == ["pause", "reviewed"]
        assert all(d["workspace"]["slug"] == "acme" for d in mine)
        narrowed = client_for(api_client, world["alex"]).get(DECISIONS, {"workspace": "orchid"})
        assert narrowed.status_code == 404

        hierarchy = client_for(api_client, world["alex"]).get(HIERARCHY).json()
        assert [d["kind"] for d in hierarchy["portfolios"][0]["decisions"]] == ["pause", "reviewed"]


@pytest.mark.contract
@pytest.mark.django_db
class TestDecisionsAreJsonAndRateLimited:
    """Recording a decision can close a whole Portfolio, and session auth in this fork skips
    Django's CSRF check: a cross-site HTML form can only send form encodings, so only JSON is taken."""

    def test_a_form_post_records_nothing(self, api_client, world):
        client = client_for(api_client, world["alex"])
        assert client.post(DECISIONS, {"workspace": "acme", "kind": "kill"}).status_code == 415
        urlencoded = client.post(
            DECISIONS, "workspace=acme&kind=kill", content_type="application/x-www-form-urlencoded"
        )
        assert urlencoded.status_code == 415 and urlencoded.json() == {"error": "Send JSON."}
        plain = client.post(DECISIONS, '{"workspace": "acme", "kind": "kill"}', content_type="text/plain")
        assert plain.status_code == 415
        assert not Decision.objects.exists()
        assert PortfolioProfile.objects.get(workspace=world["acme"]).status == "active"

    def test_a_json_body_that_is_not_an_object_is_a_400(self, api_client, world):
        response = client_for(api_client, world["alex"]).post(DECISIONS, ["acme"], format="json")
        assert response.status_code == 400 and not Decision.objects.exists()

    def test_recording_is_rate_limited_and_reading_is_not(self, api_client, world, monkeypatch):
        monkeypatch.setattr(DecisionThrottle, "rate", "2/minute")
        client = client_for(api_client, world["alex"])
        codes = [
            client.post(DECISIONS, {"workspace": "acme", "kind": "reviewed"}, format="json").status_code
            for _ in range(3)
        ]
        assert codes == [201, 201, 429]
        assert all(client.get(DECISIONS).status_code == 200 for _ in range(3))


@pytest.mark.contract
@pytest.mark.django_db
class TestWhatAPauseSays:
    """The confirmation says what will happen, which depends on the work gate's mode."""

    def _pause_then_try_a_cycle(self, api_client, world, target):
        boss = w.make_admin(w.person("morgan"))
        response = client_for(api_client, boss).post(DECISIONS, {**target, "kind": "pause"}, format="json")
        assert response.status_code == 201, response.json()
        today = timezone.localdate()
        sprint = w.cycle(world["booking"], world["alex"], today - DAY, today + 9 * DAY, "Sprint 1")
        issue = w.item(world["booking"], "New work", owners=[world["casey"]], due=today + DAY)
        return response.json()["message"], gate.guard_cycle_add(sprint, [issue.id])

    def test_in_guide_mode_nothing_is_blocked_and_it_says_so(self, api_client, world):
        message, refused = self._pause_then_try_a_cycle(api_client, world, {"workspace": "acme"})
        assert refused is None
        assert message == (
            "Acme is paused. Nothing is blocked: when someone starts or plans new work there, "
            "the PMO asks the Portfolio owner about it."
        )

    def test_in_enforce_mode_new_work_is_stopped_and_it_says_so(self, api_client, world):
        PortfolioProfile.objects.filter(workspace=world["acme"]).update(work_gate="enforce")
        message, refused = self._pause_then_try_a_cycle(api_client, world, {"workspace": "acme"})
        assert refused is not None
        assert message == "Acme is paused. New work there can't start or join a cycle until it's resumed."

    def test_with_the_gate_off_it_is_a_record_only(self, api_client, world, settings):
        settings.PMO_WORK_GATE = "off"
        message, refused = self._pause_then_try_a_cycle(api_client, world, {"workspace": "acme"})
        assert refused is None
        assert "record only" in message and "can't" not in message

    def test_a_guide_that_is_switched_off_asks_nobody(self, api_client, world, settings):
        settings.PMO_GUIDE_ENABLED = False
        assert not guide.guidance_enabled()
        message, _ = self._pause_then_try_a_cycle(api_client, world, {"workspace": "acme"})
        assert "record only" in message

    def test_work_already_under_way_is_counted_and_may_finish(self, api_client, world):
        today = timezone.localdate()
        for n in range(2):
            w.item(world["booking"], f"Under way {n}", group="started", owners=[world["casey"]], due=today + DAY)
        boss = w.make_admin(w.person("morgan"))
        paused = client_for(api_client, boss).post(DECISIONS, {"workspace": "acme", "kind": "pause"}, format="json")
        assert paused.json()["message"] == (
            "Acme is paused. Nothing is blocked: when someone starts or plans new work there, the PMO asks the "
            "Portfolio owner about it. 2 items there are still in progress or in a cycle: they can finish, and "
            "the PMO will ask the Portfolio owner about them once."
        )
        # a closed Portfolio leaves the PMO's lists, so the confirmation promises no card
        killed = client_for(api_client, boss).post(DECISIONS, {"workspace": "acme", "kind": "kill"}, format="json")
        assert killed.json()["message"].endswith(
            "2 items there are still in progress or in a cycle. They can finish; a closed Portfolio leaves the "
            "PMO's lists, so nobody is asked about them."
        )

    def test_work_still_missing_an_owner_or_a_date_is_asked_about_first(self, api_client, world):
        # the Portfolio's card comes once something there is owned and dated (routing.paused_only), so
        # the confirmation doesn't promise it for work that still needs an owner or a due date
        for n in range(3):
            w.item(world["booking"], f"Undated {n}", group="started", owners=[world["casey"]])
        boss = w.make_admin(w.person("morgan"))
        paused = client_for(api_client, boss).post(DECISIONS, {"workspace": "acme", "kind": "pause"}, format="json")
        assert paused.json()["message"] == (
            "Acme is paused. Nothing is blocked: when someone starts or plans new work there, the PMO asks the "
            "Portfolio owner about it. 3 items there are still in progress or in a cycle: they can finish. They "
            "still need an owner or a due date, so the PMO asks for that first, then asks the Portfolio owner "
            "about them once."
        )

    def test_when_only_some_still_miss_an_owner_or_a_date_it_says_how_many(self, api_client, world):
        today = timezone.localdate()
        w.item(world["booking"], "Dated", group="started", owners=[world["casey"]], due=today + DAY)
        w.item(world["booking"], "Undated", group="started", owners=[world["casey"]])
        boss = w.make_admin(w.person("morgan"))
        paused = client_for(api_client, boss).post(DECISIONS, {"workspace": "acme", "kind": "pause"}, format="json")
        assert paused.json()["message"].endswith(
            "2 items there are still in progress or in a cycle: they can finish, and the PMO will ask the "
            "Portfolio owner about them once. 1 of them still needs an owner or a due date; the PMO asks for "
            "that first."
        )

    def _under_way_then_pause(self, api_client, world, target):
        w.item(world["booking"], "Under way", group="started", owners=[world["casey"]], due=timezone.localdate() + DAY)
        boss = w.make_admin(w.person("morgan"))
        response = client_for(api_client, boss).post(DECISIONS, {**target, "kind": "pause"}, format="json")
        assert response.status_code == 201, response.json()
        return response.json()["message"]

    def test_in_enforce_mode_a_program_counts_its_work_under_way_too(self, api_client, world):
        PortfolioProfile.objects.filter(workspace=world["acme"]).update(work_gate="enforce")
        message = self._under_way_then_pause(api_client, world, {"program": str(world["program"].id)})
        assert message == (
            "[BL] BL launch is paused. New work in its projects can't start or join a cycle until it's resumed. "
            "1 item in its projects is still in progress or in a cycle: it can finish, and the PMO will ask the "
            "Program Lead about it once."
        )

    def test_a_program_in_a_closed_portfolio_promises_no_card(self, api_client, world):
        # the steward is quiet in a killed Portfolio, so nobody will be asked
        PortfolioProfile.objects.filter(workspace=world["acme"]).update(status="killed")
        message = self._under_way_then_pause(api_client, world, {"program": str(world["program"].id)})
        assert message.endswith(
            "1 item in its projects is still in progress or in a cycle. It can finish; a closed Portfolio leaves "
            "the PMO's lists, so nobody is asked about it."
        )

    def test_a_workspace_that_isnt_a_portfolio_counts_nothing(self, api_client, world):
        # only a Portfolio's status holds its work back, so no card about work under way follows
        PortfolioProfile.objects.filter(workspace=world["acme"]).update(kind="intake")
        message = self._under_way_then_pause(api_client, world, {"workspace": "acme"})
        assert message == (
            "Acme is paused. Nothing is blocked: when someone starts or plans new work there, "
            "the PMO asks the Portfolio owner about it."
        )

    def test_a_paused_or_cancelled_program_says_the_same(self, api_client, world):
        pid = str(world["program"].id)
        message, refused = self._pause_then_try_a_cycle(api_client, world, {"program": pid})
        assert refused is None
        assert "Nothing is blocked" in message and "the Program Lead" in message
        PortfolioProfile.objects.filter(workspace=world["acme"]).update(work_gate="enforce")
        boss = w.make_admin(w.person("pat"))
        killed = client_for(api_client, boss).post(DECISIONS, {"program": pid, "kind": "kill"}, format="json")
        assert killed.json()["message"].endswith("New work in its projects can't start or join a cycle.")


@pytest.mark.contract
@pytest.mark.django_db
class TestDecisionsListPrivacy:
    def test_ids_of_other_workspaces_are_for_pmo_admins_only(self, api_client, world):
        boss = w.make_admin(w.person("morgan"))
        holdings = w.space(boss, "acme-holdings", "Acme Holdings", owner=boss)
        nudge = Nudge.objects.create(
            user=boss,
            key=f"duplicates:{world['acme'].id}",
            kind="duplicates",
            title="Same client?",
            message="These look alike.",
            actions=[{"id": "merge_into", "label": "Fold", "value": str(holdings.id)}, {"id": "not_duplicates"}],
            workspace=world["acme"],
        )
        guide._act_not_duplicates(nudge, boss, None)

        for url in (DECISIONS, HIERARCHY):
            text = client_for(api_client, world["casey"]).get(url).content.decode()
            assert str(holdings.id) not in text and "Acme Holdings" not in text and "acme-holdings" not in text
        mine = client_for(api_client, world["casey"]).get(DECISIONS).json()["results"]
        assert mine[0]["note"].startswith("A PMO admin checked") and "distinct_from" not in mine[0]["changes"]

        admin = client_for(api_client, boss).get(DECISIONS, {"workspace": "acme"}).json()["results"]
        assert admin[0]["changes"]["distinct_from"] == [[], [str(holdings.id)]]

    def test_a_private_projects_decisions_stay_with_its_members(self, api_client, world):
        payroll = w.project(world["acme"], "Payroll", "PAY", lead=world["alex"])
        Project.objects.filter(pk=payroll.pk).update(network=0)
        alex = client_for(api_client, world["alex"])
        day = (timezone.localdate() + 45 * DAY).isoformat()
        assert (
            alex.post(
                DECISIONS, {"project": str(payroll.id), "kind": "retarget", "target_date": day}, format="json"
            ).status_code
            == 201
        )

        casey = client_for(api_client, world["casey"])
        assert casey.get(DECISIONS).json()["results"] == []
        assert "Payroll" not in casey.get(HIERARCHY).content.decode()
        refused = casey.post(DECISIONS, {"project": str(payroll.id), "kind": "reviewed"}, format="json")
        assert refused.status_code == 404
        listed = client_for(api_client, world["alex"]).get(DECISIONS).json()["results"]
        assert [d["kind"] for d in listed] == ["retarget"]

    def test_a_workspace_guest_sees_no_rollup(self, api_client, world):
        guest = w.person("gina")
        w.join(world["acme"], guest, role=5)
        response = client_for(api_client, guest).get(HIERARCHY)
        assert response.status_code == 200
        text = response.content.decode()
        assert "Booking" not in text and "All engines live" not in text
        assert response.json()["portfolios"] == []
        assert client_for(api_client, guest).get(HIERARCHY, {"workspace": "acme"}).status_code == 404
