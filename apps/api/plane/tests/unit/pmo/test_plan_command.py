# Fork addition: tests for `manage.py pmo_hierarchy apply` (plane/pmo/plan.py), run against the
# generic example plan in deploy/pmo-hierarchy/plan.example.json. Names are generic on purpose
# (Acme, "Alex Lead"): this repository is public.
import copy
import datetime
import io
import json
import pathlib
import re

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings

from plane.db.models import (
    Cycle,
    Decision,
    Issue,
    IssueAssignee,
    IssueRelation,
    PortfolioProfile,
    Program,
    ProgramProject,
    Project,
    ProjectMember,
    ProjectProfile,
    Team,
    TeamMember,
)
from plane.pmo import decisions, gate, hierarchy, plan
from plane.tests.pmo_guide_world import Quiet
from plane.tests.unit.pmo import hierarchy_world as w

EXAMPLE = pathlib.Path(__file__).resolve().parents[6] / "deploy" / "pmo-hierarchy" / "plan.example.json"
README = EXAMPLE.parent / "README.md"
PEOPLE = ("lead", "growth", "ops", "eng", "dev1", "dev2", "design", "designer", "content", "writer", "outreach")


@pytest.fixture(autouse=True)
def quiet():
    with Quiet() as q, override_settings(PMO_TEAMS_WORKSPACE="pmo"):
        yield q


@pytest.fixture
def example():
    return json.loads(EXAMPLE.read_text())


@pytest.fixture
def world(db):
    """What the example plan expects to find: an unclassified Acme with four projects, a duplicate
    "Acme Co", a personal-looking "Alex", the teams workspace, and the people it names."""
    operator = w.make_admin(w.person("operator", "Olive"))
    people = {handle: w.person(handle) for handle in PEOPLE}
    lead = people["lead"]
    acme = w.space(lead, "acme", "Acme", kind=None)
    for handle in ("growth", "ops"):
        w.join(acme, people[handle])
    w.space(lead, "acme-co", "Acme Co", kind=None)
    w.space(lead, "alex", "Alex", kind=None)
    w.space(operator, "pmo", "PMO", kind=None)
    web = w.project(acme, "Booking Site", "WEB", kind=None)
    gmb = w.project(acme, "Listings", "GMB", kind=None)
    w.project(acme, "Content Desk", "OPS", kind=None)
    admin = w.project(acme, "Invoices and Reports", "ADMIN", kind=None)
    for n in range(3):
        w.item(web, f"Site task {n + 1}")
    for n in range(2):
        w.item(gmb, f"Listing task {n + 1}")
    for n in range(2):
        w.item(admin, f"Invoice {n + 1}")
    return {"operator": operator, "people": people, "acme": acme, "web": web, "gmb": gmb, "admin": admin}


def write_plan(tmp_path, data, name="plan.json"):
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return str(path)


def apply(path, *flags, actor="operator@example.com"):
    """Run apply --json and return the report. Raises CommandError when the plan has problems."""
    out = io.StringIO()
    try:
        call_command("pmo_hierarchy", "apply", path, "--actor", actor, "--json", *flags, stdout=out)
    except CommandError as exc:
        exc.report = json.loads(out.getvalue()) if out.getvalue() else None
        raise
    return json.loads(out.getvalue())


def snapshot():
    """Everything a plan can touch, in a comparable form."""

    def rows(qs, *fields):
        return sorted(qs.values_list(*fields), key=str)

    return {
        "portfolios": rows(
            PortfolioProfile.all_objects,
            "workspace__slug",
            "kind",
            "status",
            "merged_into__slug",
            "owner__email",
            "work_gate",
            "notes",
            "last_reviewed_at",
            "deleted_at",
        ),
        "project_profiles": rows(
            ProjectProfile.all_objects, "project__identifier", "kind", "start_date", "target_date", "deliverable"
        ),
        "projects": rows(Project.all_objects, "identifier", "name", "archived_at", "project_lead__email", "cycle_view"),
        "programs": rows(
            Program.all_objects, "code", "name", "owner__email", "lead_project__identifier", "anchor_issue_id"
        ),
        "links": rows(ProgramProject.all_objects, "program__code", "project__identifier", "deleted_at"),
        "issues": rows(Issue.all_objects, "project__identifier", "sequence_id", "name", "target_date"),
        "assignees": rows(IssueAssignee.all_objects, "issue_id", "assignee__email", "deleted_at"),
        "relations": rows(IssueRelation.all_objects, "issue_id", "related_issue_id", "relation_type"),
        "cycles": rows(Cycle.all_objects, "project__identifier", "name", "start_date", "end_date"),
        "teams": rows(Team.all_objects, "name", "lead__email", "deleted_at"),
        "team_members": rows(TeamMember.all_objects, "team__name", "member__email", "role", "deleted_at"),
        "decisions": rows(Decision.all_objects, "workspace__slug", "kind", "note", "changes"),
        "project_members": rows(ProjectMember.all_objects, "project__identifier", "member__email", "role", "is_active"),
    }


def texts(report, section=None, bucket="changes"):
    return [f"{c['target']}: {c['text']}" for c in report[bucket] if section is None or c["section"] == section]


# ---------------------------------------------------------------------------------------
# dry run and commit
# ---------------------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
class TestDryRunAndCommit:
    def test_example_plan_dry_runs_and_changes_nothing(self, world, django_capture_on_commit_callbacks):
        before = snapshot()
        with django_capture_on_commit_callbacks() as callbacks:
            report = apply(str(EXAMPLE))
        assert report["errors"] == []
        assert report["dry_run"] is True and report["committed"] is False
        assert report["summary"]["changes"] > 20
        assert snapshot() == before
        assert callbacks == []  # no activity, no guide moment leaves a rolled-back run

    def test_dry_run_prints_every_change_in_words(self, world):
        out = io.StringIO()
        call_command("pmo_hierarchy", "apply", str(EXAMPLE), "--actor", "operator@example.com", stdout=out)
        text = out.getvalue()
        assert "DRY RUN" in text
        assert "acme: classify: kind portfolio" in text
        assert "acme-co:" in text and "folded into acme" in text
        assert "NOT DONE" in text and "ADMIN-1, ADMIN-2" in text
        assert "Add --commit" in text

    def test_commit_applies_the_example(self, world, quiet, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            report = apply(str(EXAMPLE), "--commit")
        assert report["committed"] is True and report["errors"] == []
        lead = world["people"]["lead"]

        acme = PortfolioProfile.objects.get(workspace__slug="acme")
        assert (acme.kind, acme.status, acme.owner_id, acme.work_gate) == ("portfolio", "active", lead.id, "guide")
        assert acme.last_reviewed_at is not None  # the "reviewed" decision
        duplicate = PortfolioProfile.objects.get(workspace__slug="acme-co")
        assert duplicate.merged_into_id == world["acme"].id and duplicate.kind == "portfolio"
        assert PortfolioProfile.objects.get(workspace__slug="alex").kind == "personal"

        kinds = dict(ProjectProfile.objects.values_list("project__identifier", "kind"))
        assert kinds == {"WEB": "project", "GMB": "project", "OPS": "ops"}
        web = ProjectProfile.objects.get(project=world["web"])
        assert web.start_date == datetime.date(2027, 1, 4) and web.target_date == datetime.date(2027, 3, 26)
        assert Project.objects.get(identifier="OPS").project_lead.email == "ops@example.com"

        program = Program.objects.get(code="AC")
        assert program.lead_project_id == world["web"].id and program.owner_id == lead.id
        assert set(program.program_projects.values_list("project__identifier", flat=True)) == {"WEB", "GMB"}
        assert Project.objects.get(id=world["web"].id).name == "[AC] Booking Site"
        assert Project.objects.get(id=world["gmb"].id).name == "[AC] Listings"
        cycles = sorted(Cycle.objects.filter(name="AC-S1").values_list("project__identifier", flat=True))
        assert cycles == ["GMB", "WEB"]
        assert Project.objects.get(id=world["gmb"].id).cycle_view is True

        assert IssueRelation.objects.filter(
            issue__project=world["gmb"], issue__sequence_id=2, related_issue__sequence_id=3, relation_type="blocked_by"
        ).exists()
        # the admin folder still holds open work: refused, and the items are named
        assert Project.objects.get(id=world["admin"].id).archived_at is None
        assert report["refused"][0]["open_items"] == ["ADMIN-1", "ADMIN-2"]

        assert sorted(Team.objects.filter(workspace__slug="pmo").values_list("name", flat=True)) == [
            "Content/Community",
            "Design/Brand",
            "Engineering",
            "Growth/Outreach",
            "Operations",
        ]
        types = [a["type"] for a in quiet.activities]
        assert "issue.activity.created" in types and "issue_relation.activity.created" in types

    def test_the_committed_example_reads_as_sound_in_the_rollup(self, world):
        apply(str(EXAMPLE), "--commit")
        program = Program.objects.get(code="AC")
        problems = {p["code"] for p in hierarchy.build_hierarchy()["programs"][0]["problems"]}
        assert program.anchor_issue_id
        assert not problems & {"no_anchor", "no_owner", "no_outcome_metric", "too_few_projects", "no_lead_project"}

    def test_actor_must_be_a_real_person(self, world):
        with pytest.raises(CommandError, match="Nobody active"):
            apply(str(EXAMPLE), actor="ghost@example.com")


# ---------------------------------------------------------------------------------------
# idempotence
# ---------------------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
class TestIdempotence:
    def test_applying_twice_changes_nothing_the_second_time(self, world):
        first = apply(str(EXAMPLE), "--commit")
        assert first["summary"]["changes"] > 20
        after_first = snapshot()
        second = apply(str(EXAMPLE), "--commit")
        assert second["errors"] == []
        assert second["changes"] == []
        assert snapshot() == after_first
        # the refusal is reported again — the open items are still there — but nothing is written
        assert len(second["refused"]) == 1
        assert {c["section"] for c in second["unchanged"]} == {
            "portfolios",
            "projects",
            "programs",
            "teams",
            "decisions",
        }

    def test_a_dry_run_after_commit_has_nothing_to_do(self, world):
        apply(str(EXAMPLE), "--commit")
        assert apply(str(EXAMPLE))["changes"] == []


# ---------------------------------------------------------------------------------------
# folders: never hide live work
# ---------------------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
class TestFolderArchive:
    def plan(self, **entry):
        return {"projects": [{"workspace": "acme", "project": "ADMIN", "kind": "folder", **entry}]}

    def test_refused_while_open_items_remain(self, world, tmp_path):
        report = apply(write_plan(tmp_path, self.plan()), "--commit")
        assert report["changes"] == []
        refused = report["refused"][0]
        assert refused["open_items"] == ["ADMIN-1", "ADMIN-2"]
        assert 'add "force": true' in refused["text"]
        assert Project.objects.get(id=world["admin"].id).archived_at is None

    def test_force_archives_and_still_names_the_open_items(self, world, tmp_path):
        report = apply(write_plan(tmp_path, self.plan(force=True)), "--commit")
        assert Project.objects.get(id=world["admin"].id).archived_at is not None
        assert "ADMIN-1, ADMIN-2" in texts(report, "projects")[0] and "forced" in texts(report, "projects")[0]
        decision = Decision.objects.get(project=world["admin"], kind="archive")
        assert "ADMIN-1, ADMIN-2" in decision.note and decision.decided_by == world["operator"]

    def test_an_empty_folder_archives_without_force(self, world, tmp_path):
        Issue.objects.filter(project=world["admin"]).update(state=w.state(world["admin"], "completed"))
        report = apply(write_plan(tmp_path, self.plan()), "--commit")
        assert texts(report, "projects") == ["acme/ADMIN: archive (no open items inside)"]
        assert Project.objects.get(id=world["admin"].id).archived_at is not None
        # archived projects drop out of the rollup's live lists
        assert apply(write_plan(tmp_path, self.plan()), "--commit")["changes"] == []

    def test_archive_flag_on_a_finite_project_follows_the_same_rule(self, world, tmp_path):
        data = {"projects": [{"workspace": "acme", "project": "GMB", "archive": True}]}
        report = apply(write_plan(tmp_path, data), "--commit")
        assert report["refused"][0]["open_items"] == ["GMB-1", "GMB-2"]


# ---------------------------------------------------------------------------------------
# programs: anchor, prefixes, cycles, milestones
# ---------------------------------------------------------------------------------------
def acme_program(**overrides):
    program = {
        "workspace": "acme",
        "code": "AC",
        "name": "Acme booking launch",
        "outcome_metric": "First real booking confirmed",
        "owner": "lead@example.com",
        "target_date": "2027-03-26",
        "lead_project": "WEB",
        "projects": ["WEB", "GMB"],
        "anchor": {"create": {"title": "All booking channels live"}},
    }
    program.update(overrides)
    return {"portfolios": [{"workspace": "acme", "kind": "portfolio"}], "programs": [program]}


@pytest.mark.unit
@pytest.mark.django_db
class TestPrograms:
    def test_created_anchor_is_not_orphan_work(self, world, tmp_path):
        stranger = w.person("stranger")
        w.join(world["acme"], stranger)
        data = acme_program(owner="stranger@example.com")
        apply(write_plan(tmp_path, data), "--commit")
        program = Program.objects.get(code="AC")
        anchor = program.anchor_issue
        assert anchor.project_id == world["web"].id
        assert anchor.name == "All booking channels live"
        assert anchor.target_date == datetime.date(2027, 3, 26)
        assert gate.live_assignee_ids(anchor.id, anchor.project_id) == [stranger.id]
        # the owner had to become a project member to count as the anchor's owner
        assert ProjectMember.objects.filter(project=world["web"], member=stranger, is_active=True).exists()
        assert anchor.state.group in ("backlog", "unstarted")

    def test_created_anchor_needs_owner_and_target_date(self, world, tmp_path):
        data = acme_program(owner=None, target_date=None)
        with pytest.raises(CommandError) as caught:
            apply(write_plan(tmp_path, data), "--commit")
        assert "isn't orphan work itself" in " ".join(caught.value.report["errors"])
        assert not Program.objects.exists()

    def test_anchor_ref_must_sit_in_the_lead_project(self, world, tmp_path):
        with pytest.raises(CommandError) as caught:
            apply(write_plan(tmp_path, acme_program(anchor={"ref": "GMB-1"})), "--commit")
        assert "must sit in the lead project, WEB" in " ".join(caught.value.report["errors"])
        apply(write_plan(tmp_path, acme_program(anchor={"ref": "WEB-2"})), "--commit")
        assert Program.objects.get(code="AC").anchor_issue.sequence_id == 2

    def test_prefix_names_is_idempotent_and_fixes_near_misses(self, world, tmp_path):
        Project.objects.filter(id=world["gmb"].id).update(name="[A C] Listings")
        Project.objects.filter(id=world["web"].id).update(name="[Draft] Booking Site")
        path = write_plan(tmp_path, acme_program(prefix_names=True))
        report = apply(path, "--commit")
        assert Project.objects.get(id=world["gmb"].id).name == "[AC] Listings"
        assert Project.objects.get(id=world["web"].id).name == "[AC] [Draft] Booking Site"
        assert any("renames" in t for t in texts(report, "programs"))
        again = apply(path, "--commit")
        assert not any("renames" in t for t in texts(again, "programs"))

    def test_projects_named_in_the_plan_are_still_found_after_their_prefix(self, world, tmp_path):
        data = acme_program(projects=["Booking Site", "Listings"], lead_project="booking site", prefix_names=True)
        path = write_plan(tmp_path, data)
        apply(path, "--commit")
        assert Project.objects.get(id=world["web"].id).name == "[AC] Booking Site"
        again = apply(path, "--commit")
        assert again["errors"] == [] and again["changes"] == []

    def test_cycle_conflict_is_reported_not_stacked(self, world, tmp_path):
        w.cycle(
            world["gmb"], world["people"]["lead"], datetime.date(2027, 1, 10), datetime.date(2027, 1, 20), "Sprint 9"
        )
        data = acme_program(cycle={"start": "2027-01-04", "end": "2027-01-17"})
        report = apply(write_plan(tmp_path, data), "--commit")
        assert list(Cycle.objects.filter(name__startswith="AC-S").values_list("project__identifier", flat=True)) == [
            "WEB"
        ]
        assert "already has Sprint 9 on overlapping dates" in texts(report, "programs", "refused")[0]

    def test_cycle_reuses_the_lead_projects_number(self, world, tmp_path):
        w.cycle(world["web"], world["people"]["lead"], datetime.date(2027, 1, 4), datetime.date(2027, 1, 17), "AC-S3")
        apply(write_plan(tmp_path, acme_program(cycle={"start": "2027-01-04", "end": "2027-01-17"})), "--commit")
        assert Cycle.objects.get(project=world["gmb"]).name == "AC-S3"

    def test_milestone_is_created_once(self, world, tmp_path):
        path = write_plan(tmp_path, acme_program(milestones=[{"blocked": "GMB-2", "by": "WEB-3"}]))
        apply(path, "--commit")
        apply(path, "--commit")
        assert IssueRelation.objects.filter(relation_type="blocked_by").count() == 1

    def test_a_project_moves_between_programs_in_one_plan(self, world, tmp_path):
        ops = Project.objects.get(identifier="OPS")
        w.program(world["acme"], "XY", [world["gmb"], ops], lead_project=ops, owner=world["people"]["lead"])
        data = acme_program()
        data["programs"].append({"workspace": "acme", "code": "XY", "projects": ["OPS"], "lead_project": "OPS"})
        data["programs"][1]["anchor"] = {"ref": "OPS-1"} if Issue.objects.filter(project=ops).exists() else None
        w.item(ops, "Desk anchor")
        data["programs"][1]["anchor"] = {"ref": "OPS-1"}
        report = apply(write_plan(tmp_path, data), "--commit")
        assert report["errors"] == []
        links = dict(ProgramProject.objects.values_list("project__identifier", "program__code"))
        assert links == {"WEB": "AC", "GMB": "AC", "OPS": "XY"}

    def test_program_needs_a_portfolio_workspace(self, world, tmp_path):
        data = acme_program()
        data["portfolios"] = []
        with pytest.raises(CommandError) as caught:
            apply(write_plan(tmp_path, data))
        assert "classify acme as a portfolio first" in " ".join(caught.value.report["errors"])


# ---------------------------------------------------------------------------------------
# portfolios: merges and status changes are decisions
# ---------------------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
class TestPortfolios:
    def test_merge_records_a_decision_and_repoints_the_chain(self, world, tmp_path):
        older = w.space(world["people"]["lead"], "acme-old", "Acme Old", kind="portfolio")
        PortfolioProfile.objects.filter(workspace=older).update(
            merged_into=w.space(world["people"]["lead"], "acme-x", "Acme X", kind="portfolio")
        )
        data = {
            "portfolios": [
                {"workspace": "acme", "kind": "portfolio"},
                {"workspace": "acme-x", "merged_into": "acme", "notes": "Same client, second spelling."},
            ]
        }
        report = apply(write_plan(tmp_path, data), "--commit")
        decision = Decision.objects.get(kind="merge")
        assert decision.workspace.slug == "acme-x"
        assert decision.changes == {"merged_into": [None, "acme"]}
        assert decision.decided_by == world["operator"] and decision.note == "Same client, second spelling."
        assert PortfolioProfile.objects.get(workspace=older).merged_into_id == world["acme"].id
        assert any("re-points acme-old at acme" in t for t in texts(report, "portfolios"))

    def test_the_default_merge_note_names_no_workspace(self, world, tmp_path):
        # The duplicate's own members read its decisions, and may not see the Portfolio it went into:
        # the target is kept in changes, which only PMO admins are shown (hierarchy.decision_changes).
        data = {
            "portfolios": [{"workspace": "acme", "kind": "portfolio"}, {"workspace": "acme-co", "merged_into": "acme"}]
        }
        apply(write_plan(tmp_path, data), "--commit")
        decision = Decision.objects.get(kind="merge")
        assert decision.note == "Folded into its canonical Portfolio."
        assert decision.changes == {"merged_into": [None, "acme"]}
        member_view = decisions.serialize(decision, admin=False)
        assert member_view["changes"] == {} and "acme" not in member_view["note"].lower()
        assert decisions.serialize(decision)["changes"] == {"merged_into": [None, "acme"]}

    def test_merge_into_something_that_isnt_a_portfolio_is_refused(self, world, tmp_path):
        data = {"portfolios": [{"workspace": "acme-co", "merged_into": "alex"}]}
        with pytest.raises(CommandError) as caught:
            apply(write_plan(tmp_path, data))
        assert "isn't classified as a portfolio" in " ".join(caught.value.report["errors"])

    def test_status_change_is_recorded_once(self, world, tmp_path):
        path = write_plan(tmp_path, {"portfolios": [{"workspace": "acme", "kind": "portfolio", "status": "paused"}]})
        apply(path, "--commit")
        decision = Decision.objects.get()
        assert (decision.kind, decision.changes) == ("pause", {"status": [None, "paused"]})
        apply(path, "--commit")
        assert Decision.objects.count() == 1
        resume = write_plan(tmp_path, {"portfolios": [{"workspace": "acme", "status": "active"}]}, "resume.json")
        apply(resume, "--commit")
        assert Decision.objects.order_by("-created_at").first().kind == "resume"

    def test_decisions_section_is_recorded_once(self, world, tmp_path):
        data = {
            "portfolios": [{"workspace": "acme", "kind": "portfolio"}],
            "decisions": [{"workspace": "acme", "kind": "reallocate", "note": "Two designers move to Acme."}],
        }
        path = write_plan(tmp_path, data)
        apply(path, "--commit")
        apply(path, "--commit")
        assert Decision.objects.filter(kind="reallocate").count() == 1

    def test_a_one_line_plan_switches_a_workspaces_gate(self, world, tmp_path):
        """The README's way to move one workspace to enforce (and back)."""
        PortfolioProfile.objects.create(workspace=world["acme"], kind="portfolio")
        apply(write_plan(tmp_path, {"portfolios": [{"workspace": "acme", "work_gate": "enforce"}]}), "--commit")
        assert gate.place_context(world["acme"].id)["mode"] == "enforce"
        apply(write_plan(tmp_path, {"portfolios": [{"workspace": "acme", "work_gate": "guide"}]}, "b.json"), "--commit")
        assert gate.place_context(world["acme"].id)["mode"] == "guide"
        assert PortfolioProfile.objects.get(workspace=world["acme"]).kind == "portfolio"

    def test_switching_an_unclassified_workspace_asks_what_it_is(self, world, tmp_path):
        with pytest.raises(CommandError) as caught:
            apply(write_plan(tmp_path, {"portfolios": [{"workspace": "alex", "work_gate": "enforce"}]}))
        assert "Say what it is" in caught.value.report["errors"][0]


# ---------------------------------------------------------------------------------------
# teams
# ---------------------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
class TestTeams:
    def test_teams_are_created_with_lead_and_members(self, world, tmp_path):
        data = {"teams": [{"name": "Engineering", "lead": "eng@example.com", "members": ["dev1", "dev2@example.com"]}]}
        apply(write_plan(tmp_path, data), "--commit")
        team = Team.objects.get(name="Engineering")
        assert team.workspace.slug == "pmo" and team.lead.email == "eng@example.com"
        members = dict(TeamMember.objects.filter(team=team).values_list("member__email", "role"))
        assert members == {"eng@example.com": "lead", "dev1@example.com": "member", "dev2@example.com": "member"}

    def test_the_member_list_is_the_whole_team(self, world, tmp_path):
        apply(
            write_plan(tmp_path, {"teams": [{"name": "Design/Brand", "members": ["design", "designer"]}]}), "--commit"
        )
        report = apply(
            write_plan(tmp_path, {"teams": [{"name": "design/brand", "members": ["designer"]}]}, "two.json"), "--commit"
        )
        assert list(TeamMember.objects.filter(team__name="Design/Brand").values_list("member__email", flat=True)) == [
            "designer@example.com"
        ]
        assert texts(report, "teams") == ["design/brand: removes design"]

    def test_missing_teams_workspace_says_how_to_fix_it(self, world, tmp_path):
        with override_settings(PMO_TEAMS_WORKSPACE="no-such-place"):
            with pytest.raises(CommandError) as caught:
                apply(write_plan(tmp_path, {"teams": [{"name": "Engineering"}]}))
        assert "PMO_TEAMS_WORKSPACE" in caught.value.report["errors"][0]


# ---------------------------------------------------------------------------------------
# people, typos and the shape of the file
# ---------------------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
class TestResolution:
    def test_a_misspelt_person_stops_everything_and_names_the_near_match(self, world, example, tmp_path):
        broken = copy.deepcopy(example)
        broken["programs"][0]["owner"] = "laed@example.com"
        before = snapshot()
        with pytest.raises(CommandError, match="nothing was saved"):
            apply(write_plan(tmp_path, broken), "--commit")
        assert snapshot() == before

    def test_near_match_is_listed(self, world, tmp_path):
        data = {"portfolios": [{"workspace": "acme", "kind": "portfolio", "owner": "laed@example.com"}]}
        with pytest.raises(CommandError) as caught:
            apply(write_plan(tmp_path, data))
        error = caught.value.report["errors"][0]
        assert 'Nobody active is "laed@example.com"' in error and "lead@example.com" in error

    def test_an_ambiguous_name_is_refused(self, world, tmp_path):
        for handle in ("sam1", "sam2"):
            user = w.person(handle)
            user.display_name = "Sam"
            user.save()
        data = {"portfolios": [{"workspace": "acme", "kind": "portfolio", "owner": "Sam"}]}
        with pytest.raises(CommandError) as caught:
            apply(write_plan(tmp_path, data))
        error = caught.value.report["errors"][0]
        assert "more than one person" in error and "sam1@example.com" in error and "sam2@example.com" in error

    def test_every_problem_is_reported_together(self, world, tmp_path):
        data = {
            "portfolios": [{"workspace": "acmee", "kind": "portfolio"}],
            "projects": [{"workspace": "acme", "project": "WBE", "kind": "project"}],
            "teams": [{"name": "Engineering", "lead": "nobody-at-all"}],
        }
        with pytest.raises(CommandError, match="3 problems"):
            apply(write_plan(tmp_path, data))

    def test_typos_in_field_names_are_caught_before_anything_runs(self, world, tmp_path):
        data = {"portfolio": [], "projects": [{"workspace": "acme", "project": "WEB", "kind": "project", "lede": "x"}]}
        with pytest.raises(CommandError) as caught:
            apply(write_plan(tmp_path, data))
        errors = " ".join(caught.value.report["errors"])
        assert 'Unknown section "portfolio". Did you mean portfolios?' in errors
        assert 'unknown field "lede". Did you mean lead?' in errors

    def test_notes_starting_with_an_underscore_are_ignored(self, world, tmp_path):
        data = {"_about": "x", "projects": [{"workspace": "acme", "project": "OPS", "kind": "ops", "_why": "desk"}]}
        assert apply(write_plan(tmp_path, data))["errors"] == []

    def test_unknown_project_lists_the_near_matches(self, world, tmp_path):
        data = {"projects": [{"workspace": "acme", "project": "WBE", "kind": "project"}]}
        with pytest.raises(CommandError) as caught:
            apply(write_plan(tmp_path, data))
        assert "Did you mean WEB" in caught.value.report["errors"][0]

    def test_a_lead_becomes_a_project_member(self, world, tmp_path):
        growth = world["people"]["growth"]
        data = {"projects": [{"workspace": "acme", "project": "WEB", "kind": "project", "lead": "growth"}]}
        apply(write_plan(tmp_path, data), "--commit")
        assert Project.objects.get(id=world["web"].id).project_lead_id == growth.id
        assert ProjectMember.objects.get(project=world["web"], member=growth).role == 20

    def test_a_lead_from_outside_the_workspace_is_refused(self, world, tmp_path):
        data = {"projects": [{"workspace": "acme", "project": "WEB", "kind": "project", "lead": "writer"}]}
        with pytest.raises(CommandError) as caught:
            apply(write_plan(tmp_path, data))
        assert "invite them there first" in caught.value.report["errors"][0]

    def test_invalid_json_points_at_the_line(self, world, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text('{\n  "portfolios": [,]\n}')
        with pytest.raises(CommandError, match="line 2"):
            apply(str(path))


@pytest.mark.unit
class TestDocumentation:
    def test_the_readme_documents_exactly_the_fields_apply_reads(self):
        """deploy/pmo-hierarchy/README.md gives each section's fields as `{a, b?, c | d}`: keep it true."""
        text = README.read_text(encoding="utf-8")
        for section, fields in plan.FIELDS.items():
            match = re.search(rf"### {section}\n\n`\{{([^`]*)\}}`", text)
            assert match, f"README has no field line for {section}"
            documented = {name.strip().rstrip("?") for name in re.split(r"[,|]", match.group(1))}
            assert documented == set(fields), section

    def test_the_example_uses_only_documented_sections_and_fields(self, example):
        assert plan.validate_shape(example) == []
