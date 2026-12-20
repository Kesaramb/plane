# Fork addition: tests for `manage.py pmo_hierarchy audit` and `suggest` (plane/pmo/audit.py).
#
# The audit recomputes the PMO Structural Audit's findings from live data; suggest turns them into
# a DRAFT plan a person edits before `apply`. The world below holds one of each thing the audit
# looks for: a client portfolio, a second spelling of it, a personal scratchpad, a workspace that is
# only Plane's starter items, an empty shell, an admin-folder project and an archived project still
# holding open work. Names are generic on purpose (Acme, Alex): this repository is public.
import datetime
import io
import json

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone

from plane.db.models import Decision, Issue, PortfolioProfile, Project, ProjectProfile, Workspace
from plane.pmo import audit, rules
from plane.tests.pmo_guide_world import Quiet
from plane.tests.unit.pmo import hierarchy_world as w

SEEDS = sorted(rules.SEED_ISSUE_TITLES)[:3]


@pytest.fixture(autouse=True)
def quiet():
    with Quiet() as q, override_settings(PMO_TEAMS_WORKSPACE="pmo"):
        yield q


@pytest.fixture
def world(db):
    operator = w.make_admin(w.person("operator", "Olive"))
    lead = w.person("lead")
    alex = w.person("alex", "Alex")
    acme = w.space(lead, "acme", "Acme", kind=None)
    web = w.project(acme, "Booking Site", "WEB", lead=lead, kind=None)
    gmb = w.project(acme, "Listings", "GMB", kind=None)
    admin = w.project(acme, "Invoices and Reports", "ADMIN", kind=None)
    old = w.project(acme, "Old Launch", "OLD", kind=None)
    yesterday = timezone.localdate() - datetime.timedelta(days=1)
    w.item(web, "Site task 1")
    w.item(web, "Site task 2", group="started", owners=[lead], due=yesterday)
    w.item(web, "Site task 3", group="completed", owners=[lead])
    w.item(gmb, "Listing task 1")
    w.item(gmb, "Listing task 2")
    w.item(admin, "Invoice 1")
    w.item(admin, "Invoice 2")
    w.item(old, "Left behind")
    Project.objects.filter(id=old.id).update(archived_at=timezone.now())

    w.space(lead, "acme-co", "Acme Co", kind=None)
    scratch = w.space(alex, "alex", "Alex", kind=None)
    drafts = w.project(scratch, "Drafts", "DRF", lead=alex, kind=None)
    w.item(drafts, "A rough idea", owners=[alex])
    sandbox = w.space(lead, "sandbox", "Sandbox", kind=None)
    demo = w.project(sandbox, "Plane Demo", "DEMO", kind=None)
    for title in SEEDS:
        w.item(demo, title)
    w.space(lead, "empty-shell", "Empty Shell", kind=None)
    w.space(operator, "pmo", "PMO", kind=None)
    return {"operator": operator, "lead": lead, "acme": acme, "web": web, "admin": admin}


def run_audit(*flags):
    out = io.StringIO()
    call_command("pmo_hierarchy", "audit", *flags, stdout=out)
    return out.getvalue()


def audit_json(*flags):
    return json.loads(run_audit("--json", *flags))


def suggest_json(*flags):
    out = io.StringIO()
    call_command("pmo_hierarchy", "suggest", *flags, stdout=out)
    return json.loads(out.getvalue())


def _answer_folder(project, user):
    """The "An admin folder" answer, as the guide keeps it (guide._mark_folder)."""
    return Decision.objects.create(
        workspace_id=project.workspace_id,
        project=project,
        kind="archive",
        note="The lead says this is an admin folder, not a project.",
        changes={"folder": [None, True]},
        decided_by=user,
    )


def by_slug(rows):
    return {row["slug"]: row for row in rows}


@pytest.mark.unit
@pytest.mark.django_db
class TestAuditJson:
    def test_every_section_is_there(self, world):
        report = audit_json()
        assert set(report) == {
            "generated_at",
            "today",
            "scope",
            "baseline",
            "sprawl",
            "classification",
            "gate",
            "programs",
            "teams",
            "archived_open",
        }
        assert set(report["baseline"]) == {
            "workspaces",
            "projects",
            "archived_projects",
            "accounts",
            "teams",
            "programs",
            "items",
            "estimate_coverage",
            "ad_hoc",
            "without_noise",
        }
        assert set(report["baseline"]["items"]) == {
            "total",
            "open",
            "in_progress",
            "overdue",
            "silent",
            "unassigned_open",
            "no_due_date_open",
            "unassigned_pct",
        }
        assert set(report["sprawl"]) == {
            "duplicate_clusters",
            "starter_workspaces",
            "starter_projects",
            "empty_shells",
            "personal_looking",
        }
        assert set(report["classification"]) == {
            "workspaces",
            "projects",
            "unclassified_workspaces",
            "unclassified_projects",
            "folder_like_projects",
        }
        assert set(report["gate"]) == {"default_mode", "workspace_modes", "active", "passing", "pct", "portfolios"}
        assert set(report["programs"]) == {"total", "with_problems", "list"}
        assert {"total", "workspace", "missing_core_teams", "portfolios_without_team", "list"} <= set(report["teams"])
        assert set(report["archived_open"]) == {"total", "projects"}

    def test_baseline_counts_the_way_the_audit_did(self, world):
        b = audit_json()["baseline"]
        # the 5 live projects' items: WEB 3, GMB 2, ADMIN 2, DRF 1, DEMO 3 (the archived OLD isn't counted here)
        items = b["items"]
        assert (items["total"], items["open"], items["in_progress"], items["overdue"]) == (11, 10, 1, 1)
        # owned: WEB-2 (lead) and DRF-1 (alex); everything else open has nobody
        assert (items["unassigned_open"], items["unassigned_pct"]) == (8, 80)
        assert b["workspaces"] == 6 and b["projects"] == 5 and b["archived_projects"] == 1
        assert b["estimate_coverage"] == {"open": 10, "estimated": 0, "pct": 0}
        # without the starter template (DEMO's 3 seed items) — the rollup's own, cleaner baseline
        assert b["without_noise"]["open"] <= items["open"]

    def test_sprawl_finds_duplicates_starters_shells_and_people(self, world):
        sprawl = audit_json()["sprawl"]
        [cluster] = sprawl["duplicate_clusters"]
        assert {ws["slug"] for ws in cluster["workspaces"]} == {"acme", "acme-co"}
        assert cluster["confidence"] == "similar" and cluster["settled"] is False
        assert cluster["suggested_canonical"] == "acme"  # the one holding the open work
        assert [ws["slug"] for ws in sprawl["starter_workspaces"]] == ["sandbox"]
        shells = by_slug(sprawl["empty_shells"])
        assert shells["empty-shell"]["reason"] == "no projects"
        assert "pmo" not in shells  # the Teams' own workspace is empty on purpose
        assert [ws["slug"] for ws in sprawl["personal_looking"]] == ["alex"]

    def test_classification_lists_what_is_not_placed_yet(self, world):
        c = audit_json()["classification"]
        unclassified = by_slug(c["unclassified_workspaces"])
        assert unclassified["acme"]["suggested_kind"] == "portfolio"
        assert unclassified["alex"]["suggested_kind"] == "personal"
        assert unclassified["sandbox"]["suggested_kind"] == "template"
        assert unclassified["pmo"]["suggested_kind"] is None
        folders = {p["identifier"]: p for p in c["folder_like_projects"]}
        assert set(folders) == {"ADMIN"} and folders["ADMIN"]["open"] == 2
        projects = {p["identifier"]: p["suggested_kind"] for p in c["unclassified_projects"]}
        assert projects["WEB"] == "project" and projects["ADMIN"] == "folder"

    def test_overdue_is_on_each_projects_calendar(self, world):
        # A due date is a calendar date: "overdue" is read on the project's own today (its time zone),
        # not the server's. These two zones are 25 hours apart.
        west = rules.local_today("Pacific/Pago_Pago")
        east = rules.local_today("Pacific/Kiritimati")
        Project.objects.filter(id=world["web"].id).update(timezone="Pacific/Pago_Pago")
        Issue.objects.filter(name="Site task 2").update(target_date=west)  # due today in the west
        Project.objects.filter(id=world["admin"].id).update(timezone="Pacific/Kiritimati")
        Issue.objects.filter(name="Invoice 1").update(target_date=east - datetime.timedelta(days=1))
        assert audit_json()["baseline"]["items"]["overdue"] == 1

    def test_classified_things_leave_the_lists(self, world):
        PortfolioProfile.objects.create(workspace=world["acme"], kind="portfolio")
        ProjectProfile.objects.create(project=world["web"], kind="project")
        c = audit_json()["classification"]
        assert "acme" not in by_slug(c["unclassified_workspaces"])
        assert "WEB" not in {p["identifier"] for p in c["unclassified_projects"]}
        assert c["workspaces"]["portfolio"] == 1

    def test_open_work_in_archived_projects_is_named(self, world):
        archived = audit_json()["archived_open"]
        assert archived["total"] == 1
        assert archived["projects"][0]["identifier"] == "OLD" and archived["projects"][0]["refs"] == ["OLD-1"]

    def test_gate_and_teams_sections(self, world):
        report = audit_json()
        assert report["gate"]["default_mode"] == "guide"
        assert report["gate"]["workspace_modes"]["inherit"] == 6
        assert report["teams"]["total"] == 0 and len(report["teams"]["missing_core_teams"]) == 5

    def test_workspace_scope_includes_the_duplicates_folded_into_it(self, world):
        assert audit_json("--workspace", "acme")["scope"] == {"workspace": "acme", "workspaces": 1}
        PortfolioProfile.objects.create(workspace=world["acme"], kind="portfolio")
        PortfolioProfile.objects.create(
            workspace=Workspace.objects.get(slug="acme-co"), kind="portfolio", merged_into=world["acme"]
        )
        report = audit_json("--workspace", "acme")
        assert report["scope"]["workspaces"] == 2
        assert report["baseline"]["items"]["total"] == 7  # only Acme's projects

    def test_unknown_workspace_names_the_near_match(self, world):
        with pytest.raises(CommandError, match="Did you mean acme"):
            run_audit("--workspace", "acmee")

    def test_text_report_reads_in_sections(self, world):
        text = run_audit()
        for heading in (
            "1. Baseline",
            "2. Sprawl",
            "3. Classification",
            '4. "No Orphan Work" entry gate',
            "5. Programs",
            "6. Teams",
            "7. Open work inside archived projects",
        ):
            assert heading in text
        assert "→ fold into acme" in text and "Sandbox (sandbox): 3 open seed items" in text
        assert "pmo_hierarchy suggest" in text

    def test_the_audit_names_nobody_over_capacity(self, world):
        """Structure, not people: capacity is a count, never a list of names."""
        teams = audit_json()["teams"]
        assert isinstance(teams["people_over_capacity"], int)


@pytest.mark.unit
@pytest.mark.django_db
class TestSuggest:
    def test_draft_is_marked_and_says_why(self, world):
        draft = suggest_json()
        assert "for a person to check" in draft["_draft"] and "out of the repository" in draft["_draft"]
        portfolios = {p["workspace"]: p for p in draft["portfolios"]}
        assert portfolios["acme"]["kind"] == "portfolio"
        assert portfolios["acme-co"]["merged_into"] == "acme" and "_check" in portfolios["acme-co"]
        assert portfolios["alex"]["kind"] == "personal"
        assert (portfolios["sandbox"]["kind"], portfolios["sandbox"]["status"]) == ("template", "archived")
        assert portfolios["empty-shell"]["kind"] == "template"
        assert "pmo" not in portfolios and draft["_left_out"][0]["workspace"] == "pmo"
        projects = {p["project"]: p for p in draft["projects"]}
        assert projects["ADMIN"]["kind"] == "folder" and "2 open items" in projects["ADMIN"]["_check"]
        assert projects["WEB"]["kind"] == "project" and "_todo" in projects["WEB"]
        assert "DEMO" not in projects  # inside a workspace the draft archives as a template
        assert [t["name"] for t in draft["teams"]] == [
            "Engineering",
            "Design/Brand",
            "Content/Community",
            "Growth/Outreach",
            "Operations",
        ]

    def test_an_admin_folder_answer_is_proposed_for_archiving(self, world):
        # "Booking Site" reads like a project; the person who answered the PMO said otherwise.
        _answer_folder(world["web"], world["lead"])
        projects = {p["project"]: p for p in suggest_json()["projects"]}
        assert projects["WEB"]["kind"] == "folder" and projects["WEB"]["_why"] == audit.MARKED_FOLDER
        assert "2 open items" in projects["WEB"]["_check"]
        folders = {p["identifier"]: p for p in audit_json()["classification"]["folder_like_projects"]}
        assert folders["WEB"]["reason"] == audit.MARKED_FOLDER

    def test_the_answer_outranks_an_earlier_classification(self, world):
        profile = ProjectProfile.objects.create(project=world["web"], kind="project")
        ProjectProfile.objects.filter(pk=profile.pk).update(updated_at=timezone.now() - datetime.timedelta(days=2))
        _answer_folder(world["web"], world["lead"])
        assert {p["project"]: p["kind"] for p in suggest_json()["projects"]}["WEB"] == "folder"

    def test_a_later_classification_outranks_the_answer(self, world):
        answer = _answer_folder(world["web"], world["lead"])
        Decision.objects.filter(pk=answer.pk).update(created_at=timezone.now() - datetime.timedelta(days=2))
        ProjectProfile.objects.create(project=world["web"], kind="project")
        assert "WEB" not in {p["project"] for p in suggest_json()["projects"]}
        assert "WEB" not in {p["identifier"] for p in audit_json()["classification"]["folder_like_projects"]}

    def test_a_shared_prefix_is_offered_as_a_program_to_consider(self, world):
        Project.objects.filter(identifier="WEB").update(name="[AC] Booking Site")
        Project.objects.filter(identifier="GMB").update(name="[A C] Listings")
        for n in (1, 2):  # words in brackets aren't a program code
            w.project(world["acme"], f"[Draft] Idea {n}", f"DR{n}", kind=None)
        draft = suggest_json()
        assert draft["programs"] == []
        [program] = draft["_programs_to_consider"]
        assert (program["workspace"], program["code"], sorted(program["projects"])) == ("acme", "AC", ["GMB", "WEB"])

    def test_the_draft_dry_runs_as_it_is(self, world, tmp_path):
        path = tmp_path / "draft.json"
        path.write_text(json.dumps(suggest_json()))
        out = io.StringIO()
        call_command("pmo_hierarchy", "apply", str(path), "--actor", "operator@example.com", "--json", stdout=out)
        report = json.loads(out.getvalue())
        assert report["errors"] == [] and report["committed"] is False
        assert [r["open_items"] for r in report["refused"]] == [["ADMIN-1", "ADMIN-2"]]
        assert not PortfolioProfile.objects.exists()  # a dry run saves nothing

    def test_once_applied_there_is_little_left_to_suggest(self, world, tmp_path):
        path = tmp_path / "draft.json"
        path.write_text(json.dumps(suggest_json()))
        call_command(
            "pmo_hierarchy", "apply", str(path), "--actor", "operator@example.com", "--commit", stdout=io.StringIO()
        )
        again = suggest_json()
        assert again["portfolios"] == []
        # the folder is still there (archiving it was refused while it holds open work), so it is still suggested
        assert [p["project"] for p in again["projects"]] == ["ADMIN"]
        assert again["teams"] == []

    def test_without_a_teams_workspace_the_teams_are_set_aside(self, world):
        with override_settings(PMO_TEAMS_WORKSPACE="no-such-place"):
            draft = suggest_json()
        assert draft["teams"] == [] and len(draft["_teams_to_create"]) == 5
        assert "PMO_TEAMS_WORKSPACE" in draft["_teams_note"]
