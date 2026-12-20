# Fork addition: the guide's cards and buttons against who may see what (plane/pmo/guide.py,
# app/views/pmo_guide.py). A card shows live titles and names and its buttons change real things,
# so it must never tell someone about a workspace they aren't in, and someone removed from a
# workspace or project must stop seeing and changing what's in it.
#
# Names are generic on purpose (Acme, Nova, Globex, "Alex"): this repository is public.
import datetime

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from plane.db.models import (
    Cycle,
    Decision,
    Issue,
    Nudge,
    PortfolioProfile,
    ProjectMember,
    ProjectProfile,
    WorkspaceMember,
)
from plane.pmo import guide, steward
from plane.tests.unit.pmo import hierarchy_world as w

pytestmark = [pytest.mark.django_db]
DAY = datetime.timedelta(days=1)
LIST = "/api/pmo/nudges/"


@pytest.fixture(autouse=True)
def quiet():
    with w.Quiet() as q:
        yield q


def client(user):
    api = APIClient()
    api.force_authenticate(user=user)
    return api


def act_url(nudge):
    return f"/api/pmo/nudges/{nudge.id}/act/"


def leave(workspace, user):
    """What removing someone from a workspace does in Plane: their memberships go inactive, their
    account and session stay."""
    WorkspaceMember.objects.filter(workspace=workspace, member=user).update(is_active=False)
    ProjectMember.objects.filter(workspace=workspace, member=user).update(is_active=False)


# ---------------------------------------------------------------------------------------
# S3: "What is this workspace?" names only Portfolios the person can already see
# ---------------------------------------------------------------------------------------
class TestLookalikeNames:
    def test_a_new_workspace_is_not_told_other_clients_names(self):
        alex = w.person("alex")
        mallory = w.person("mallory")
        w.space(alex, "globex-corp", "Globex Corp", owner=alex)  # a client Mallory is not in
        probe = w.space(mallory, "globex", "Globex", kind=None)

        guide.on_workspace_created(probe.id, mallory.id)

        nudge = Nudge.objects.get(user=mallory, kind="classify_workspace")
        assert "Globex Corp" not in nudge.message
        assert "a PMO admin can fold this one into it" in nudge.message
        assert "Globex Corp" not in client(mallory).get(LIST).content.decode()

    def test_the_wording_is_the_same_whether_or_not_a_hidden_lookalike_exists(self):
        alex = w.person("alex")
        mallory = w.person("mallory")
        guess = w.space(mallory, "globex", "Globex", kind=None)
        miss = w.space(mallory, "initrode", "Initrode", kind=None)
        w.space(alex, "globex-corp", "Globex Corp", owner=alex)

        hit = guide.raise_classify_workspace(guess, mallory.id).message
        nothing = guide.raise_classify_workspace(miss, mallory.id).message

        assert hit == nothing  # no oracle: guessing a first word learns nothing

    def test_a_member_of_the_lookalike_is_told_its_name(self):
        alex = w.person("alex")
        casey = w.person("casey")
        known = w.space(alex, "globex-corp", "Globex Corp", owner=alex)
        w.join(known, casey)
        probe = w.space(casey, "globex", "Globex", kind=None)

        nudge = guide.raise_classify_workspace(probe, casey.id)

        assert "It looks like Globex Corp" in nudge.message

    def test_a_pmo_admin_is_told_every_name(self):
        alex = w.person("alex")
        boss = w.make_admin(w.person("morgan"))
        w.space(alex, "globex-corp", "Globex Corp", owner=alex)
        probe = w.space(boss, "globex", "Globex", kind=None)

        nudge = guide.raise_classify_workspace(probe, boss.id)

        assert "It looks like Globex Corp" in nudge.message


# ---------------------------------------------------------------------------------------
# S4: buttons that change a program, portfolio or workspace need a current place in it
# ---------------------------------------------------------------------------------------
def program_world():
    alex = w.person("alex")
    pat = w.person("pat")
    acme = w.space(alex, "acme", "Acme", owner=alex, last_reviewed_at=timezone.now())
    w.join(acme, pat)
    web = w.project(acme, "Web", "WEB", lead=alex, members=[pat])
    gmb = w.project(acme, "Listings", "GMB", lead=alex)
    today = timezone.localdate()
    w.cycle(web, alex, today - DAY, today + 12 * DAY, "AC-S1")
    program = w.program(acme, "AC", [web, gmb], lead_project=web, owner=pat)
    nudge = steward.raise_program(program, pat.id)
    assert nudge and any(a["id"] == "sync_cycle" for a in nudge.actions), nudge and nudge.actions
    return alex, pat, acme, gmb, nudge


class TestRemovedDeciders:
    def test_a_removed_program_lead_cannot_create_cycles(self):
        alex, pat, acme, gmb, nudge = program_world()
        leave(acme, pat)
        before = Cycle.objects.filter(project=gmb).count()

        response = client(pat).post(act_url(nudge), {"action": "sync_cycle"}, format="json")

        assert response.status_code == 403
        assert response.json()["error"] == "You're no longer a member of this workspace, so this is closed."
        assert Cycle.objects.filter(project=gmb).count() == before
        nudge.refresh_from_db()
        assert nudge.resolved_at is not None

    def test_the_handler_itself_checks_too(self):
        alex, pat, acme, gmb, nudge = program_world()
        leave(acme, pat)

        with pytest.raises(guide.ActionError) as refused:
            guide._act_sync_cycle(nudge, pat, None)

        assert refused.value.status == 403
        assert not Cycle.objects.filter(project=gmb).exists()

    def test_a_current_program_lead_still_can(self):
        alex, pat, acme, gmb, nudge = program_world()

        response = client(pat).post(act_url(nudge), {"action": "sync_cycle"}, format="json")

        assert response.status_code == 200, response.content
        assert Cycle.objects.filter(project=gmb).count() == 1

    def test_a_removed_project_lead_cannot_classify_the_project(self):
        alex = w.person("alex")
        lee = w.person("lee")
        acme = w.space(alex, "acme", "Acme", owner=alex)
        w.join(acme, lee)
        proj = w.project(acme, "Invoices", "INV", lead=lee, kind=None)
        card = guide.raise_classify_project(proj, lee.id)
        leave(acme, lee)  # still named the project's lead in Plane

        with pytest.raises(guide.ActionError) as refused:
            guide._act_set_project_kind(card, lee, "ops")

        assert refused.value.status == 403
        assert not ProjectProfile.objects.filter(project=proj).exists()
        response = client(lee).post(act_url(card), {"action": "set_project_kind", "value": "ops"}, format="json")
        assert response.status_code == 403

    def owner_card(self, acme, *people):
        return Nudge.objects.create(
            user=people[0],
            key=f"portfolio:{acme.id}",
            kind="portfolio",
            title="Who owns Acme in leadership?",
            message="m",
            actions=[{"id": "set_portfolio_owner", "label": f"{p.first_name}", "value": str(p.id)} for p in people],
            workspace=acme,
        )

    def test_a_removed_admin_cannot_name_the_portfolio_owner(self):
        alex = w.person("alex")
        acme = w.space(alex, "acme", "Acme")  # nobody owns it in leadership yet
        card = self.owner_card(acme, alex)
        leave(acme, alex)

        with pytest.raises(guide.ActionError) as refused:
            guide._act_set_portfolio_owner(card, alex, str(alex.id))

        assert refused.value.status == 403
        assert PortfolioProfile.objects.get(workspace=acme).owner_id is None

    def test_nobody_outside_the_workspace_is_named_owner(self):
        alex = w.person("alex")
        kim = w.person("kim")
        acme = w.space(alex, "acme", "Acme")
        w.join(acme, kim, role=20)
        card = self.owner_card(acme, alex, kim)
        leave(acme, kim)

        with pytest.raises(guide.ActionError) as refused:
            guide._act_set_portfolio_owner(card, alex, str(kim.id))

        assert refused.value.status == 409
        assert PortfolioProfile.objects.get(workspace=acme).owner_id is None

    def test_a_removed_program_lead_cannot_mark_a_review(self):
        alex, pat, acme, gmb, sync = program_world()
        review = Nudge.objects.create(
            user=pat,
            key=f"review:{sync.program_id}",
            kind="review",
            title="Review AC",
            message="m",
            actions=[{"id": "mark_reviewed", "label": "Reviewed, no change"}],
            workspace=acme,
            program_id=sync.program_id,
        )
        leave(acme, pat)

        response = client(pat).post(act_url(review), {"action": "mark_reviewed"}, format="json")

        assert response.status_code == 403
        assert not Decision.objects.filter(program_id=sync.program_id).exists()


# ---------------------------------------------------------------------------------------
# S6: "Different clients" names no other workspace
# ---------------------------------------------------------------------------------------
class TestDifferentClients:
    def test_the_decision_note_names_no_other_workspace(self):
        boss = w.make_admin(w.person("morgan"))
        alex = w.person("alex")
        casey = w.person("casey")
        acme = w.space(alex, "acme", "Acme", owner=alex)
        w.join(acme, casey)
        hidden = w.space(boss, "acme-holdings", "Acme Holdings", owner=boss)
        nudge = Nudge.objects.create(
            user=boss,
            key=f"duplicates:{acme.id}",
            kind="duplicates",
            title="t",
            message="m",
            actions=[
                {"id": "merge_into", "label": "Fold into Acme Holdings", "value": str(hidden.id)},
                {"id": "not_duplicates", "label": "Different clients"},
            ],
            workspace=acme,
        )

        guide._act_not_duplicates(nudge, boss, None)

        decision = Decision.objects.get(workspace=acme)
        assert "Acme Holdings" not in decision.note
        assert decision.note == "A PMO admin checked: this is a different client from the Portfolio it looked like."
        assert decision.changes == {"distinct_from": [[], [str(hidden.id)]]}  # what the steward reads
        assert "Acme Holdings" not in client(casey).get("/api/pmo/decisions/").content.decode()


# ---------------------------------------------------------------------------------------
# S7: someone removed from a workspace or project stops seeing what's in it
# ---------------------------------------------------------------------------------------
def booking():
    alex = w.person("alex")
    casey = w.person("casey")
    acme = w.space(alex, "acme", "Acme", owner=alex)
    w.join(acme, casey)
    proj = w.project(acme, "Booking", "BOOK", lead=alex, members=[casey])
    issue = w.item(proj, "Old name", group="started", owners=[casey])  # no due date: a gate gap
    card = guide.raise_gate_nudge(issue, receiver_id=casey.id)
    assert card is not None and card.user_id == casey.id
    return alex, casey, acme, proj, issue, card


class TestRemovedMembers:
    def test_their_card_closes_without_showing_new_titles(self):
        alex, casey, acme, proj, issue, card = booking()
        leave(acme, casey)
        Issue.objects.filter(pk=issue.pk).update(name="Renamed after they left", updated_at=timezone.now())

        response = client(casey).get(LIST)

        assert response.status_code == 200
        assert response.data["nudges"] == [] and response.data["open"] == 0
        assert "Renamed after they left" not in response.content.decode()
        card.refresh_from_db()
        assert card.resolved_at is not None
        assert "Renamed after they left" not in card.title  # closed as it stood, never re-worded

    def test_removed_from_a_private_project_alone_is_enough(self):
        alex, casey, acme, proj, issue, card = booking()
        proj.network = 0
        proj.save()
        ProjectMember.objects.filter(project=proj, member=casey).update(is_active=False)

        assert guide.refresh(card) is True

    def test_a_member_of_a_public_project_they_didnt_join_still_sees_it(self):
        alex, casey, acme, proj, issue, card = booking()
        ProjectMember.objects.filter(project=proj, member=casey).update(is_active=False)

        assert guide.can_see_nudge(card) is True  # workspace members see public projects in Plane too

    def test_a_button_says_why_and_changes_nothing(self):
        alex, casey, acme, proj, issue, card = booking()
        friday = [a for a in card.actions if a["id"] == "set_due"][-1]["value"]
        leave(acme, casey)

        response = client(casey).post(act_url(card), {"action": "set_due", "value": friday}, format="json")

        assert response.status_code == 403
        assert response.json()["error"] == "You need to be a member of this project to change its work."
        issue.refresh_from_db()
        assert issue.target_date is None

    def test_a_pmo_admin_keeps_seeing_everything(self):
        boss = w.make_admin(w.person("morgan"))
        alex, casey, acme, proj, issue, card = booking()
        theirs = guide.raise_gate_nudge(issue, receiver_id=boss.id, route=False)

        assert guide.refresh(theirs) is False


# ---------------------------------------------------------------------------------------
# O1: the banner's poll, end to end, with a full list
# ---------------------------------------------------------------------------------------
def test_polling_twenty_open_cards_stays_cheap(django_assert_max_num_queries):
    alex = w.person("alex")
    sam = w.person("sam")
    kim = w.person("kim")
    acme = w.space(alex, "acme", "Acme", owner=alex)
    w.join(acme, sam)
    w.join(acme, kim)
    proj = w.project(acme, "Acme Launch", "ACM", lead=alex, members=[sam, kim])
    for n in range(20):
        issue = w.item(proj, f"Task {n}", group="started", owners=[sam, kim])
        guide.raise_gate_nudge(issue, receiver_id=sam.id)
    api = client(sam)
    api.get(LIST)  # the first poll marks them seen

    # the steady state, every open tab every 30 seconds: no re-check is due, nothing is written
    with django_assert_max_num_queries(3):
        response = api.get(LIST)
    assert response.data["open"] == 20
