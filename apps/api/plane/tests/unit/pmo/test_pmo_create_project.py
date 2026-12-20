# Fork addition: tests for classifying a project at birth through `manage.py pmo_create --kind project`
# (the dashboard's and the admin connector's create_project). kind "project" or "ops" stores the
# project's ProjectProfile in the same step; without kind the project is left unclassified for the
# guide to ask about, exactly as before. Names are generic on purpose (Acme, Alex): the repo is public.
import datetime
import io
import json

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings

from plane.db.models import Nudge, Project, ProjectMember, ProjectProfile
from plane.tests import pmo_guide_world as g

# What the command printed before the PMO fields existed: callers rely on every one of these.
LEGACY_KEYS = {"ok", "kind", "id", "name", "identifier", "workspace", "lead", "states_seeded", "estimate", "at"}


@pytest.fixture(autouse=True)
def quiet():
    with g.Quiet() as q:
        yield q


@pytest.fixture
def acme(db):
    owner = g.person("owner", "Olive")
    space = g.workspace(owner, "acme", "Acme")
    lead = g.person("lead", "Alex")
    g.join_workspace(space, lead)
    return {"owner": owner, "lead": lead, "workspace": space}


def create(**payload):
    out = io.StringIO()
    call_command("pmo_create", kind="project", payload=json.dumps({"workspace": "acme", **payload}), stdout=out)
    return json.loads(out.getvalue())


@pytest.mark.unit
@pytest.mark.django_db
class TestCreateProjectKind:
    def test_a_finite_project_is_classified_at_birth(self, acme):
        result = create(
            name="Booking Site",
            identifier="WEB",
            lead="lead@example.com",
            kind="project",
            start_date="2027-01-04",
            target_date="2027-03-26",
            deliverable="The booking site takes a real booking.",
        )
        project = Project.objects.get(id=result["id"])
        profile = ProjectProfile.objects.get(project=project)
        assert (profile.kind, profile.start_date, profile.target_date) == (
            "project",
            datetime.date(2027, 1, 4),
            datetime.date(2027, 3, 26),
        )
        assert profile.deliverable == "The booking site takes a real booking."
        assert profile.created_by_id == acme["owner"].id
        assert result["project_kind"] == "project" and result["pmo_needs"] == []
        assert (result["start_date"], result["target_date"]) == ("2027-01-04", "2027-03-26")
        # nothing left to ask, so nobody is asked
        assert not Nudge.objects.filter(project=project).exists()

    def test_an_ops_desk_needs_no_dates(self, acme):
        result = create(name="Content Desk", identifier="OPS", lead="lead@example.com", kind="Ops")
        assert ProjectProfile.objects.get(project_id=result["id"]).kind == "ops"
        assert result["project_kind"] == "ops" and result["pmo_needs"] == []

    def test_without_kind_nothing_changes_for_the_caller(self, acme):
        result = create(name="Listings", identifier="GMB")
        assert LEGACY_KEYS <= set(result)
        assert result["kind"] == "project" and result["identifier"] == "GMB" and result["states_seeded"] > 0
        assert not ProjectProfile.objects.filter(project_id=result["id"]).exists()
        assert result["project_kind"] is None
        assert result["pmo_needs"] == ["a kind (finite project or ops desk)"]
        # the owner and the Hours estimate are still seeded as before
        assert ProjectMember.objects.filter(project_id=result["id"], member=acme["owner"], role=20).exists()
        assert result["estimate"] == "Hours"

    def test_a_project_with_gaps_asks_its_lead_now(self, acme):
        result = create(name="Booking Site", identifier="WEB", lead="lead@example.com", kind="project")
        assert result["pmo_needs"] == ["a start date", "an end date", "a deliverable"]
        nudge = Nudge.objects.get(project_id=result["id"])
        assert (nudge.kind, nudge.user_id) == ("project_setup", acme["lead"].id)
        assert "set_project_setup" in [a["id"] for a in nudge.actions]

    def test_without_a_lead_the_owner_is_asked_for_one(self, acme):
        result = create(name="Booking Site", identifier="WEB", kind="project", deliverable="A live site")
        assert result["pmo_needs"][0] == "an owner"
        nudge = Nudge.objects.get(project_id=result["id"])
        assert nudge.user_id == acme["owner"].id and "an owner" in nudge.title

    def test_the_guide_stays_quiet_when_switched_off(self, acme):
        with override_settings(PMO_GUIDE_ENABLED=False):
            result = create(name="Booking Site", identifier="WEB", kind="project")
        assert result["pmo_needs"]  # still reported to the caller
        assert not Nudge.objects.exists()

    def test_a_folder_is_not_a_kind_of_project(self, acme):
        with pytest.raises(CommandError, match="An admin folder isn't a project"):
            create(name="Invoices", kind="folder")
        assert not Project.objects.filter(name="Invoices").exists()

    def test_dates_without_a_kind_are_refused_before_anything_is_created(self, acme):
        with pytest.raises(CommandError, match="add kind 'project'"):
            create(name="Booking Site", target_date="2027-03-26")
        assert not Project.objects.exists()

    def test_bad_dates_are_refused(self, acme):
        with pytest.raises(CommandError, match="like 2027-01-04"):
            create(name="Booking Site", kind="project", start_date="next week")
        with pytest.raises(CommandError, match="start_date cannot be after target_date"):
            create(name="Booking Site", kind="project", start_date="2027-03-26", target_date="2027-01-04")
        assert not Project.objects.exists()

    def test_the_new_project_moment_does_not_ask_what_it_is(self, acme, quiet):
        """The project_created moment runs after the profile exists, so a classified project is never
        asked "what kind of work is this?"."""
        from plane.pmo import guide

        result = create(name="Content Desk", identifier="OPS", lead="lead@example.com", kind="ops")
        guide.on_project_created(result["id"], str(acme["owner"].id))
        assert not Nudge.objects.filter(kind="classify_project").exists()
