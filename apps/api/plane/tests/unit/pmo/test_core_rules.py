# Fork addition: tests for the PMO's first principles as pure functions (plane/pmo/rules.py).
# No database: these are the rules every other part of the PMO asks, so they are pinned here.
import datetime

import pytest

from plane.pmo import rules

PORTFOLIO = {"kind": "portfolio", "status": "active"}


@pytest.mark.unit
class TestGateViolations:
    def test_one_owner_due_date_in_portfolio_passes(self):
        assert rules.gate_violations(1, True, PORTFOLIO) == []

    def test_each_missing_criterion_is_named(self):
        assert rules.gate_violations(0, False, PORTFOLIO) == [rules.NO_ASSIGNEE, rules.NO_DUE_DATE]
        assert rules.gate_violations(2, True, PORTFOLIO) == [rules.MANY_ASSIGNEES]

    def test_unclassified_workspace_is_not_held_against_the_item(self):
        # the person starting work usually can't classify the workspace; its admin is asked instead
        assert rules.placement_violation({"kind": None}) is None

    def test_personal_workspace_may_start_drafts_but_not_commit_them_to_a_cycle(self):
        personal = {"kind": "personal", "status": "active"}
        assert rules.placement_violation(personal, rules.START) is None
        assert rules.placement_violation(personal, rules.CYCLE) == rules.NOT_IN_PORTFOLIO

    @pytest.mark.parametrize("kind", ["intake", "template"])
    def test_intake_and_template_workspaces_are_not_portfolios(self, kind):
        assert rules.placement_violation({"kind": kind}) == rules.NOT_IN_PORTFOLIO

    def test_merged_duplicate_sends_new_work_to_the_canonical_portfolio(self):
        place = {"kind": "portfolio", "merged_into": "x", "merged_into_name": "Acme"}
        assert rules.placement_violation(place) == rules.MERGED_DUPLICATE
        assert "Acme" in rules.describe(rules.MERGED_DUPLICATE, place=place)

    @pytest.mark.parametrize("status", ["paused", "killed", "archived"])
    def test_closed_portfolio_takes_no_new_active_work(self, status):
        assert rules.placement_violation({"kind": "portfolio", "status": status}) == rules.NOT_ACTIVE

    @pytest.mark.parametrize("status", ["paused", "cancelled"])
    def test_closed_program_takes_no_new_active_work(self, status):
        place = {**PORTFOLIO, "program_status": status}
        assert rules.placement_violation(place) == rules.NOT_ACTIVE
        assert status in rules.describe(rules.NOT_ACTIVE, place=place)

    def test_a_done_program_places_nothing(self):
        # the outcome happened; its projects carry on to their own finite end (post-launch fixes)
        place = {**PORTFOLIO, "program_status": "done"}
        assert rules.placement_violation(place, rules.START) is None
        assert rules.placement_violation(place, rules.CYCLE) is None


@pytest.mark.unit
class TestFoldedDuplicates:
    """A duplicate folded into its canonical portfolio sends NEW work there; work that was already
    in flight when it was folded is left to finish where it is."""

    MERGED_AT = datetime.datetime(2026, 12, 1, 12, 0, tzinfo=datetime.timezone.utc)
    PLACE = {"kind": "portfolio", "status": "active", "merged_into": "x", "merged_at": MERGED_AT}

    def test_new_unsaved_work_goes_to_the_canonical_portfolio(self):
        assert rules.placement_violation(self.PLACE) == rules.MERGED_DUPLICATE
        assert rules.placement_violation(self.PLACE, created_at=None) == rules.MERGED_DUPLICATE

    def test_work_created_after_the_fold_goes_there_too(self):
        later = self.MERGED_AT + datetime.timedelta(days=1)
        assert rules.gate_violations(1, True, self.PLACE, created_at=later) == [rules.MERGED_DUPLICATE]

    def test_work_already_there_when_it_was_folded_is_left_alone(self):
        earlier = self.MERGED_AT - datetime.timedelta(days=30)
        assert rules.gate_violations(1, True, self.PLACE, rules.START, created_at=earlier) == []
        assert rules.gate_violations(1, True, self.PLACE, rules.CYCLE, created_at=earlier) == []

    def test_an_unknown_fold_time_never_holds_existing_work_against_it(self):
        place = {**self.PLACE, "merged_at": None}
        assert rules.placement_violation(place, created_at=self.MERGED_AT) is None
        assert rules.placement_violation(place) == rules.MERGED_DUPLICATE


@pytest.mark.unit
class TestIntake:
    """Audit §5: nothing is pulled from Ad-Hoc Work without being attached to a Portfolio or
    logged as approved ops. An intake workspace's Ops Desk project holds approved ops."""

    def test_approved_ops_counts(self):
        place = {"kind": "intake", "project_kind": "ops"}
        assert rules.placement_violation(place, rules.START) is None
        assert rules.placement_violation(place, rules.CYCLE) is None

    @pytest.mark.parametrize("project_kind", [None, "project"])
    def test_other_intake_work_is_not_active_work_yet(self, project_kind):
        place = {"kind": "intake", "project_kind": project_kind}
        assert rules.placement_violation(place, rules.START) == rules.NOT_IN_PORTFOLIO
        assert rules.placement_violation(place, rules.CYCLE) == rules.NOT_IN_PORTFOLIO
        assert "Ops Desk" in rules.fix_for(rules.NOT_IN_PORTFOLIO, place)

    def test_an_ops_desk_elsewhere_is_no_exception(self):
        assert rules.placement_violation({"kind": "template", "project_kind": "ops"}) == rules.NOT_IN_PORTFOLIO


@pytest.mark.unit
class TestNewlyBroken:
    def test_only_gaps_the_edit_opened_count(self):
        before = rules.ownership_violations(1, True)
        assert rules.newly_broken(before, rules.ownership_violations(0, True)) == [rules.NO_ASSIGNEE]
        assert rules.newly_broken(before, rules.ownership_violations(2, False)) == [
            rules.MANY_ASSIGNEES,
            rules.NO_DUE_DATE,
        ]

    def test_an_old_gap_left_alone_is_not_this_edits_fault(self):
        before = rules.ownership_violations(1, False)
        assert rules.newly_broken(before, rules.ownership_violations(1, False)) == []

    def test_placement_is_never_newly_broken_by_an_edit(self):
        assert rules.newly_broken([], [rules.NOT_IN_PORTFOLIO]) == []


@pytest.mark.unit
class TestMessages:
    def test_refusal_says_what_is_missing_and_what_to_do(self):
        text = rules.refusal_message("ABC-7", [rules.NO_ASSIGNEE, rules.NO_DUE_DATE], 0, PORTFOLIO)
        assert "ABC-7 can't start yet" in text
        assert "nobody owns it" in text and "no due date" in text
        assert "Give it exactly one owner and set a due date" in text
        assert "No Orphan Work" in text

    def test_cycle_and_keep_wording(self):
        assert "can't join a cycle" in rules.refusal_message("A-1", [rules.NO_DUE_DATE], 1, PORTFOLIO, "cycle")
        keep = rules.refusal_message("A-1", [rules.NO_ASSIGNEE], 0, PORTFOLIO, "keep")
        assert "is active work, so it can't lose that" in keep

    def test_keep_offers_a_way_out_that_really_ends_active_work(self):
        cycle = rules.refusal_message("A-1", [rules.NO_ASSIGNEE], 0, PORTFOLIO, "keep", active_in="cycle")
        assert "or take it out of the cycle first" in cycle
        both = rules.refusal_message("A-1", [rules.NO_ASSIGNEE], 0, PORTFOLIO, "keep", active_in="both")
        assert "or move it out of progress and out of the cycle first" in both

    @pytest.mark.parametrize(
        "place, who",
        [
            ({**PORTFOLIO, "program_status": "paused"}, "Ask the Program Lead to resume the program"),
            ({**PORTFOLIO, "program_status": "cancelled"}, "Ask the Program Lead whether the program should restart"),
            ({"kind": "portfolio", "status": "paused"}, "Ask the Portfolio owner to resume the Portfolio"),
            ({"kind": "portfolio", "status": "killed"}, "Ask the Portfolio owner where this work belongs now"),
        ],
    )
    def test_not_active_names_the_person_who_can_decide(self, place, who):
        text = rules.refusal_message("A-1", [rules.NOT_ACTIVE], 1, place)
        assert who in text

    def test_fixes_are_not_repeated(self):
        text = rules.refusal_message("A-1", [rules.NO_ASSIGNEE, rules.MANY_ASSIGNEES], 0, PORTFOLIO)
        assert text.count("give it exactly one owner".capitalize()) == 1

    def test_join_words(self):
        assert rules.join_words(["a"]) == "a"
        assert rules.join_words(["a", "b", "c"]) == "a, b and c"
        assert rules.join_words(["", "b"]) == "b"


@pytest.mark.unit
class TestModesAndMoments:
    def test_mode_resolution(self):
        assert rules.resolve_mode("enforce") == "enforce"
        assert rules.resolve_mode("inherit", "off") == "off"
        assert rules.resolve_mode("inherit", "guide") == "guide"
        # the shipped default is off: nothing changes for a workspace until it opts in, and a
        # mistyped setting falls back to off too
        assert rules.DEFAULT_MODE == "off"
        assert rules.resolve_mode(None) == "off"
        assert rules.resolve_mode("nonsense", "nonsense") == "off"

    def test_entering_started_is_the_moment(self):
        assert rules.enters_active_work("unstarted", "started")
        assert rules.enters_active_work(None, "started")
        assert not rules.enters_active_work("started", "started")
        assert not rules.enters_active_work("started", "completed")


@pytest.mark.unit
class TestDueChoices:
    def test_friday_is_this_weeks_or_next(self):
        wednesday = datetime.date(2026, 12, 16)
        assert rules.next_friday(wednesday) == datetime.date(2026, 12, 18)
        friday = datetime.date(2026, 12, 18)
        assert rules.next_friday(friday) == datetime.date(2026, 12, 25)

    def test_choices_are_deduplicated_and_cycle_end_offered(self):
        thursday = datetime.date(2026, 12, 17)
        choices = rules.due_choices(thursday, cycle_end=datetime.date(2026, 12, 18))
        # Tomorrow and Friday are the same day: offered once
        assert [day for _, day in choices] == [thursday, datetime.date(2026, 12, 18)]

    def test_past_cycle_end_is_not_offered(self):
        today = datetime.date(2026, 12, 20)
        labels = [label for label, _ in rules.due_choices(today, cycle_end=datetime.date(2026, 12, 1))]
        assert "End of cycle" not in labels


@pytest.mark.unit
class TestDuplicateClusters:
    """The audit's five kinds of split portfolio, with made-up names."""

    def _cluster_names(self, names):
        return [sorted(c["names"]) for c in rules.duplicate_clusters(list(enumerate(names)))]

    def test_spacing_variant_is_same_name(self):
        clusters = rules.duplicate_clusters([(1, "NovaOS"), (2, "Nova OS")])
        assert clusters == [{"confidence": "same_name", "ids": [1, 2], "names": ["NovaOS", "Nova OS"]}]

    @pytest.mark.parametrize(
        "pair",
        [
            ("AcmeX", "Acme-X Computers"),  # suffix / sub-brand
            ("Fullmark", "Fullmrk - com"),  # typo plus a suffix
            ("ravi", "ravi2"),  # digit suffix
        ],
    )
    def test_near_variants_are_similar(self, pair):
        clusters = rules.duplicate_clusters([(1, pair[0]), (2, pair[1])])
        assert len(clusters) == 1 and clusters[0]["confidence"] == "similar"

    def test_one_client_spelled_five_ways_is_one_cluster(self):
        names = [
            "Orchida Group",
            "Orchida Book Shop",
            "Orchida Bookstore and Bookshop",
            "Orcida Bookshop",
            "Orchida Bookshop Stationery",
        ]
        assert self._cluster_names(names) == [sorted(names)]

    def test_unrelated_names_do_not_cluster(self):
        assert rules.duplicate_clusters([(1, "Nova OS"), (2, "Zenith Labs"), (3, "Harbor")]) == []

    def test_ignored_keys(self):
        assert rules.duplicate_clusters([(1, "Acme One"), (2, "Acme Two")], ignore_keys={"acme"}) == []


@pytest.mark.unit
class TestSuggestions:
    def test_project_kinds(self):
        assert rules.suggest_project_kind("Invoices and Reports")[0] == "folder"
        assert rules.suggest_project_kind("Weekly Social Posting")[0] == "ops"
        assert rules.suggest_project_kind("Website Relaunch")[0] == "project"

    def test_workspace_kinds(self):
        assert rules.suggest_workspace_kind("Anything", 0, 0, False)[0] == "template"
        assert rules.suggest_workspace_kind("Acme", 1, 7, True)[0] == "template"
        assert rules.suggest_workspace_kind("Ad-Hoc Work", 3, 40, False)[0] == "intake"
        assert rules.suggest_workspace_kind("Alex", 2, 9, False, person_names=["Alex"])[0] == "personal"
        assert rules.suggest_workspace_kind("Acme", 4, 90, False)[0] == "portfolio"

    def test_seed_items(self):
        assert rules.is_seed_title("Welcome to Plane 👋")
        assert not rules.is_seed_title("Launch the site")
        assert rules.is_starter_project(7, 7) and not rules.is_starter_project(8, 7)
        assert not rules.is_starter_project(0, 0)


@pytest.mark.unit
class TestLayerChecks:
    def test_program_needs_two_projects_an_owner_metric_target_lead_and_anchor(self):
        codes = {p["code"] for p in rules.program_problems({"project_count": 1})}
        assert {"too_few_projects", "no_owner", "no_outcome_metric", "no_target_date", "no_lead_project",
                "no_anchor"} <= codes

    def test_sound_program(self):
        sound = {
            "project_count": 2,
            "owner": "x",
            "outcome_metric": "signed-off launch",
            "target_date": datetime.date(2027, 1, 3),
            "lead_project_in_program": True,
            "anchor": {"in_lead_project": True},
        }
        assert rules.program_problems(sound) == []

    def test_ops_desk_needs_only_an_owner(self):
        assert rules.project_problems({"kind": "ops", "lead": "x"}) == []

    def test_finite_project_needs_dates_and_deliverable(self):
        codes = {p["code"] for p in rules.project_problems({"kind": "project", "lead": "x"})}
        assert codes == {"no_end_date", "no_start_date", "no_deliverable"}

    def test_portfolio_merge_problems(self):
        assert rules.portfolio_problems({"kind": None})[0]["code"] == "unclassified"
        chain = {
            "kind": "portfolio",
            "merged_into": "b",
            "merged_into_kind": "portfolio",
            "merged_into_is_merged": True,
        }
        assert rules.portfolio_problems(chain)[0]["code"] == "merge_chain"

    def test_cycle_sync(self):
        d = datetime.date
        same = [{"project": "A", "start": d(2026, 12, 21), "end": d(2027, 1, 3)}] * 2
        assert rules.cycle_sync(same)["ok"]
        apart = [same[0], {"project": "B", "start": d(2026, 12, 22), "end": d(2027, 1, 3)}]
        assert not rules.cycle_sync(apart)["ok"]
        missing = [same[0], {"project": "B", "start": None, "end": None}]
        assert rules.cycle_sync(missing)["problems"][0]["code"] == "no_current_cycle"

    def test_completion_pct(self):
        assert rules.completion_pct(1, 3) == 33
        assert rules.completion_pct(0, 0) is None
