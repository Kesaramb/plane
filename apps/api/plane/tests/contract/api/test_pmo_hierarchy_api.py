# Fork addition: contract tests for the PMO hierarchy rollup and decisions on the public API:
# GET /api/v1/pmo/hierarchy/, GET + POST /api/v1/pmo/decisions/ (plane/api/views/pmo.py).
import uuid

import pytest
from django.test import override_settings
from rest_framework import status

from plane.db.models import APIToken, Decision, PortfolioProfile, Team, TeamMember
from plane.tests.unit.pmo import hierarchy_world as w

HIERARCHY = "/api/v1/pmo/hierarchy/"
DECISIONS = "/api/v1/pmo/decisions/"


@pytest.fixture(autouse=True)
def quiet():
    with w.Quiet() as q:
        yield q


@pytest.fixture
def api_token(db, create_user):
    """A token of its own per test. The shared fixture's fixed value shares one rate-limit counter in
    Redis with every other public-API test (and every parallel run), so these could get a 429."""
    return APIToken.objects.create(user=create_user, label="PMO test token", token=f"pmo-{uuid.uuid4().hex}")


@pytest.fixture
def world(db, create_user):
    """The API token's owner administers Acme; Orchid belongs to someone else."""
    riley = w.person("riley", "Riley")
    acme = w.space(create_user, "acme", "Acme", owner=create_user)
    orchid = w.space(riley, "orchid", "Orchid")
    w.item(w.project(acme, "Booking", "BOOK", lead=create_user), "Acme item")
    w.item(w.project(orchid, "Orchid Web", "ORW", lead=riley), "Orchid item")
    return {"acme": acme, "orchid": orchid, "riley": riley}


@pytest.mark.contract
@pytest.mark.django_db
class TestHierarchyAPI:
    def test_requires_an_api_key(self, api_client, world):
        assert api_client.get(HIERARCHY).status_code == status.HTTP_401_UNAUTHORIZED

    def test_member_token_sees_their_workspaces(self, api_key_client, world):
        response = api_key_client.get(HIERARCHY)
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert [p["slug"] for p in data["portfolios"]] == ["acme"]
        assert "Orchid" not in response.content.decode()

    def test_admin_token_sees_everything(self, api_key_client, world, create_user):
        w.make_admin(create_user)
        data = api_key_client.get(HIERARCHY).json()
        assert {p["slug"] for p in data["portfolios"]} == {"acme", "orchid"}

    def test_workspace_token_sees_only_its_workspace(self, api_key_client, api_token, world, create_user):
        w.make_admin(create_user)  # even an admin's token, when issued for one workspace
        api_token.workspace = world["acme"]
        api_token.save()

        data = api_key_client.get(HIERARCHY).json()
        assert [p["slug"] for p in data["portfolios"]] == ["acme"]
        assert "Orchid" not in str(data)
        narrowed = api_key_client.get(HIERARCHY, {"workspace": "orchid"})
        assert narrowed.status_code == status.HTTP_404_NOT_FOUND

    @override_settings(PMO_TEAMS_WORKSPACE="pmo")
    def test_a_workspace_token_is_never_the_pmo_admin(self, api_key_client, api_token, world, create_user):
        # A token issued for one workspace is handed to that workspace's integrations: it reads that
        # workspace as a member would, never the PMO's own view (the teams and who is on them).
        w.make_admin(create_user)
        home = w.space(create_user, "pmo", "PMO", kind=None)
        dana = w.person("dana_staff", "Dana")
        team = Team.objects.create(name="Engineering", workspace=home, lead=dana)
        TeamMember.objects.create(team=team, member=dana, workspace=home)
        api_token.workspace = world["acme"]
        api_token.save()

        response = api_key_client.get(HIERARCHY)

        data = response.json()
        assert data["scope"] == {"admin": False, "workspaces": 1}
        assert data["teams"] == [] and data["team_coverage"]["visible"] is False
        assert "dana_staff" not in response.content.decode()
        # the same admin's token for no one workspace is the PMO's view
        api_token.workspace = None
        api_token.save()
        everything = api_key_client.get(HIERARCHY).json()
        assert everything["scope"]["admin"] is True and [t["name"] for t in everything["teams"]] == ["Engineering"]


@pytest.mark.contract
@pytest.mark.django_db
class TestDecisionsAPI:
    def test_record_and_list(self, api_key_client, world):
        response = api_key_client.post(DECISIONS, {"workspace": "acme", "kind": "pause"}, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert PortfolioProfile.objects.get(workspace=world["acme"]).status == "paused"
        listed = api_key_client.get(DECISIONS).json()["results"]
        assert [d["kind"] for d in listed] == ["pause"]

    def test_workspace_token_cannot_decide_elsewhere(self, api_key_client, api_token, world, create_user):
        w.make_admin(create_user)
        api_token.workspace = world["acme"]
        api_token.save()

        response = api_key_client.post(DECISIONS, {"workspace": "orchid", "kind": "kill"}, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert PortfolioProfile.objects.get(workspace=world["orchid"]).status == "active"
        assert not Decision.objects.exists()

    def test_member_without_rights_is_refused(self, api_key_client, world, create_user):
        w.join(world["orchid"], create_user)  # a plain member of Orchid
        response = api_key_client.post(DECISIONS, {"workspace": "orchid", "kind": "kill"}, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN
