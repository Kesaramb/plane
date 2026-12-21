# Fork addition: the PMO's first-principles hierarchy as typed facts.
#
#   Portfolio → Program → Project / Ops Desk → Cycle → Work Item
#
# (PMO Structural Audit & Hierarchy Guide, §3.) Plane gives us Workspaces, Projects, Cycles
# and Work Items, but no Portfolio or Program, and no difference between a finite project
# and a recurring desk. The audit found the cost of that: 90 workspaces mixing client
# portfolios with personal lists, starter templates, duplicate spellings and empty shells,
# and 363 "projects" mixing deliverables, program tracks, ops desks and admin folders.
#
# A naming convention cannot fix that, because nothing checks a name. "[BL]" and "[B L]"
# are two programs to a query and one to a person, and the first typo splits a rollup
# without anyone noticing. So each layer here is a stored, typed fact that the rollup,
# the entry gate and the dashboard all read from the same place. Names are still kept in
# step (the plan command can render "[BL] " into project names) because Plane's own UI,
# which this fork does not rebuild, can only show what is in the name.
#
# WHY SIDE TABLES RATHER THAN NEW COLUMNS ON workspaces / projects
# Upstream Plane owns those tables and keeps migrating them. The audit asks for rollups
# "without altering Plane core schemas"; these tables are the closest a stored, checkable
# fact can get to that: nothing is added to or changed in Plane's own tables, the new ones
# never conflict with an upstream migration, and they can be dropped as a unit. Nothing in
# Plane's own code reads them. (A declarative config file, the audit's other suggestion,
# can't be read by the entry gate at the moment someone acts, and can't be edited by the
# people who run the meetings.)
#
# WHY FOREIGN KEYS WITH A CONDITIONAL UNIQUE, NOT ONE-TO-ONE
# Every model here soft-deletes (BaseModel). A one-to-one column is unique across deleted
# rows too, so re-classifying a workspace after its profile was deleted would fail. The
# constraint "one live row per workspace/project" is what we actually mean, and it is the
# pattern the fork already uses for TeamMember.
#
# WHAT IS DELIBERATELY NOT A DATABASE CONSTRAINT
# The audit's rules ("a program has 2+ projects", "a project has an owner and an end
# date", "work enters a cycle only with one assignee and a due date") are checked by the
# rollup (plane/pmo/rules.py) and, where a workspace opts in, by the entry gate — never by
# the database. 4,000 existing items were written before the rules existed, and a rule that
# makes legacy rows unsaveable turns every routine edit into an error Plane's UI cannot
# explain (see the estimate-gate note in app/serializers/issue.py).
from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from .base import BaseModel

# Fork addition: what PortfolioProfile remembers about merged_into as it was read from the database.
# A distinct marker, because None is a real value there ("not folded").
_NOT_READ = object()


class PortfolioKind(models.TextChoices):
    # One per client, venture or core function. The only kind that is a Portfolio.
    PORTFOLIO = "portfolio", "Portfolio"
    # One person's scratchpad and drafts. Never shared deliverables (audit §2).
    PERSONAL = "personal", "Personal"
    # Unsorted incoming work, e.g. "Ad-Hoc Work": items here must be attached to a
    # portfolio or approved as ops before they become active work (audit §5). Approved ops
    # are logged under a project of this workspace classified as an Ops Desk (rules.py).
    INTAKE = "intake", "Intake"
    # Starter boilerplate, tests and empty shells: excluded from every rollup.
    TEMPLATE = "template", "Template or empty"


class PortfolioStatus(models.TextChoices):
    # The Portfolio Review's decisions are start, pause, reallocate or kill (audit §5).
    # Reallocation moves people between portfolios: it is recorded as a Decision, not a state.
    # Anything but active means new work there doesn't belong. What follows depends on the
    # workspace's gate mode: "enforce" refuses to start it or add it to a cycle (and says why),
    # "guide" asks the Portfolio owner about it, "off" changes nothing (plane/pmo/decisions.py).
    ACTIVE = "active", "Active"
    PAUSED = "paused", "Paused"
    KILLED = "killed", "Killed"
    # An empty shell or retired workspace: out of every rollup list, like a killed one, but
    # without implying a decision about live work (audit §7: "archive confirmed empty shells").
    ARCHIVED = "archived", "Archived"


class WorkGateMode(models.TextChoices):
    # How the "No Orphan Work" entry gate behaves in a workspace (plane/pmo/gate.py).
    #
    # Nobody should have to remember the rules. In "guide" the PMO fills the gaps it safely
    # can at the moment someone acts (whoever starts an unowned item owns it; an undated item
    # put in a cycle is due when the cycle ends) and asks for the rest in a nudge on the page
    # they are already on. "enforce" adds a hard refusal for what could not be filled, and is
    # meant to be switched on per workspace once guiding has worked. "inherit" follows the
    # instance default (settings PMO_WORK_GATE), which is "off": deploying changes nothing
    # until a workspace opts in.
    INHERIT = "inherit", "Instance default"
    OFF = "off", "Off"
    GUIDE = "guide", "Guide"
    ENFORCE = "enforce", "Enforce"


class PortfolioProfile(BaseModel):
    """What a workspace is in the hierarchy. A workspace is a Portfolio only when kind=portfolio.

    merged_into folds a duplicate (two spellings of one client, audit §2) into its canonical
    portfolio for every rollup and for the entry gate. Plane cannot move projects between
    workspaces, so the physical merge can come later; the logical one restores portfolio-level
    visibility on the day it is recorded.

    merged_at is when it was folded: work created before then is the canonical portfolio's to
    finish where it is, work created after is new work that belongs there (plane/pmo/rules.py).
    save() keeps it: set when merged_into is set or points somewhere new, cleared when it is
    cleared, left alone by every other edit.
    """

    workspace = models.ForeignKey("db.Workspace", on_delete=models.CASCADE, related_name="pmo_profiles")
    kind = models.CharField(max_length=12, choices=PortfolioKind.choices)
    status = models.CharField(max_length=12, choices=PortfolioStatus.choices, default=PortfolioStatus.ACTIVE)
    merged_into = models.ForeignKey(
        "db.Workspace", on_delete=models.SET_NULL, null=True, blank=True, related_name="pmo_merged_profiles"
    )
    # Fork addition: a stored time, not one worked out from updated_at or the decision log. Read from
    # updated_at, the fold moved every time anything else on the profile was saved (its work gate, its
    # owner), and work started in the duplicate after the fold stopped counting as new work.
    merged_at = models.DateTimeField(null=True, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pmo_owned_portfolios",
    )
    work_gate = models.CharField(max_length=12, choices=WorkGateMode.choices, default=WorkGateMode.INHERIT)
    notes = models.TextField(blank=True, default="")
    # When the weekly Portfolio Review last looked at it (audit §5). Stale reviews are flagged.
    last_reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "pmo_portfolio_profiles"
        verbose_name = "Portfolio Profile"
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["workspace"],
                condition=Q(deleted_at__isnull=True),
                name="pmo_one_live_profile_per_workspace",
            )
        ]

    def __str__(self):
        return f"{self.workspace_id} · {self.kind}"

    # Fork addition: merged_at follows merged_into without a query of its own. The value read from the
    # database is noted when the row is loaded, so save() can tell a fold (or a new target) from any
    # other edit. QuerySet.update() bypasses this on purpose: re-pointing profiles that were folded
    # into a duplicate at its canonical portfolio keeps the time they were folded.
    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "merged_into_id" in field_names:
            instance._loaded_merged_into_id = values[field_names.index("merged_into_id")]
        else:
            instance._loaded_merged_into_id = _NOT_READ  # deferred: save() leaves merged_at alone
        return instance

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        super().refresh_from_db(using=using, fields=fields, **kwargs)
        if fields is None or "merged_into" in fields or "merged_into_id" in fields:
            self._loaded_merged_into_id = self.__dict__.get("merged_into_id")

    def save(self, *args, **kwargs):
        adding = self._state.adding
        loaded = None if adding else getattr(self, "_loaded_merged_into_id", _NOT_READ)
        current = self.__dict__.get("merged_into_id", _NOT_READ)
        update_fields = kwargs.get("update_fields")
        saving_it = update_fields is None or bool({"merged_into", "merged_into_id"} & set(update_fields))
        known = loaded is not _NOT_READ and current is not _NOT_READ
        if saving_it and known and (str(current) if current else None) != (str(loaded) if loaded else None):
            # a profile created already folded keeps a fold time it was given (an import, a test)
            if not (adding and current and self.merged_at):
                self.merged_at = timezone.now() if current else None
            if update_fields is not None:
                kwargs["update_fields"] = [*update_fields, "merged_at"]
        super().save(*args, **kwargs)
        if saving_it and current is not _NOT_READ:
            self._loaded_merged_into_id = current


class ProgramStatus(models.TextChoices):
    ACTIVE = "active", "Active"
    PAUSED = "paused", "Paused"
    DONE = "done", "Done"
    CANCELLED = "cancelled", "Cancelled"


class Program(BaseModel):
    """Two or more projects that must succeed together to deliver one business outcome (audit §3).

    Lives inside one portfolio. Its truth is the outcome, not the task count: anchor_issue is
    the single tracking item in the lead project that measures the outcome itself (audit §4,
    Part 3 — "Maintain One Program Anchor"), so "done" means the outcome happened, not that
    enough tickets closed.
    """

    workspace = models.ForeignKey("db.Workspace", on_delete=models.CASCADE, related_name="pmo_programs")
    # Short code shared by the program's cycles (BL-S1) and, optionally, its project names ([BL] …).
    code = models.CharField(max_length=12)
    name = models.CharField(max_length=255)
    outcome = models.TextField(blank=True, default="")
    outcome_metric = models.TextField(blank=True, default="")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pmo_owned_programs",
    )
    start_date = models.DateField(null=True, blank=True)
    target_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=ProgramStatus.choices, default=ProgramStatus.ACTIVE)
    lead_project = models.ForeignKey(
        "db.Project", on_delete=models.SET_NULL, null=True, blank=True, related_name="pmo_led_programs"
    )
    anchor_issue = models.ForeignKey(
        "db.Issue", on_delete=models.SET_NULL, null=True, blank=True, related_name="pmo_anchored_programs"
    )
    # The shared sprint length, so the next synchronized cycle (BL-S2 after BL-S1) can be
    # planned without anyone working the dates out again.
    cycle_days = models.PositiveSmallIntegerField(null=True, blank=True)
    # When the weekly Program Sync last looked at it (audit §5).
    last_reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "pmo_programs"
        verbose_name = "Program"
        ordering = ("code",)
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "code"],
                condition=Q(deleted_at__isnull=True),
                name="pmo_program_code_unique_per_workspace",
            )
        ]

    def __str__(self):
        return f"[{self.code}] {self.name}"


class ProgramProject(BaseModel):
    """A project's membership of a program. A project belongs to at most one live program:
    counting it under two would double its work in every program rollup."""

    program = models.ForeignKey(Program, on_delete=models.CASCADE, related_name="program_projects")
    project = models.ForeignKey("db.Project", on_delete=models.CASCADE, related_name="pmo_program_links")

    class Meta:
        db_table = "pmo_program_projects"
        verbose_name = "Program Project"
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["project"],
                condition=Q(deleted_at__isnull=True),
                name="pmo_project_in_one_live_program",
            )
        ]

    def __str__(self):
        return f"{self.program_id} ← {self.project_id}"


class ProjectKind(models.TextChoices):
    # Finite: a start, an end, one owner and a concrete deliverable that says when it is done.
    PROJECT = "project", "Project"
    # Recurring operations or a retainer ("Ops Desk", type:ops). Kept out of every completion
    # percentage, because a desk is never "done" and averaging it in drags finite projects down.
    OPS = "ops", "Ops Desk"


class ProjectProfile(BaseModel):
    """What a project is in the hierarchy. The owner is Plane's own project_lead, not a copy of it."""

    project = models.ForeignKey("db.Project", on_delete=models.CASCADE, related_name="pmo_profiles")
    kind = models.CharField(max_length=12, choices=ProjectKind.choices)
    start_date = models.DateField(null=True, blank=True)
    target_date = models.DateField(null=True, blank=True)
    # The concrete deliverable — what has to exist for this project to be done.
    deliverable = models.TextField(blank=True, default="")

    class Meta:
        db_table = "pmo_project_profiles"
        verbose_name = "Project Profile"
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["project"],
                condition=Q(deleted_at__isnull=True),
                name="pmo_one_live_profile_per_project",
            )
        ]

    def __str__(self):
        return f"{self.project_id} · {self.kind}"


class DecisionKind(models.TextChoices):
    START = "start", "Start"
    PAUSE = "pause", "Pause"
    RESUME = "resume", "Resume"
    KILL = "kill", "Kill"
    REALLOCATE = "reallocate", "Reallocate"
    DONE = "done", "Done"
    ARCHIVE = "archive", "Archive"
    MERGE = "merge", "Merge"
    RETARGET = "retarget", "Change target date"
    REVIEWED = "reviewed", "Reviewed, no change"


class Decision(BaseModel):
    """What a review meeting decided, by whom and when (audit §5: "Decisions: start, pause,
    reallocate, or kill").

    A status field says where things stand; it can't say who moved it or why, and a weekly
    review that leaves no trace can't be checked next week. Each decision also applies its
    effect (a portfolio's or program's status, which the entry gate reads; a done program needs
    its anchor done), so recording the decision is the same act as making it.
    """

    workspace = models.ForeignKey("db.Workspace", on_delete=models.CASCADE, related_name="pmo_decisions")
    program = models.ForeignKey(Program, on_delete=models.CASCADE, null=True, blank=True, related_name="decisions")
    project = models.ForeignKey(
        "db.Project", on_delete=models.CASCADE, null=True, blank=True, related_name="pmo_decisions"
    )
    kind = models.CharField(max_length=16, choices=DecisionKind.choices)
    note = models.TextField(blank=True, default="")
    # e.g. {"status": ["active", "paused"]} or {"target_date": ["2027-01-03", "2027-01-17"]}
    changes = models.JSONField(default=dict, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="pmo_decisions"
    )

    class Meta:
        db_table = "pmo_decisions"
        verbose_name = "PMO Decision"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.kind} · {self.workspace_id}"


class NudgeLevel(models.TextChoices):
    INFO = "info", "Info"  # the PMO did something on your behalf, or a suggestion
    ACTION = "action", "Needs you"  # something only you can decide


class Nudge(BaseModel):
    """One prompt from the PMO to one person: what is missing, why it matters, and the
    one-click fixes that settle it.

    This is how the first principles stay true without anyone having to keep them in mind.
    A nudge is raised at the moment someone acts (starts an item, adds it to a cycle,
    creates a project or a workspace) or by the daily steward pass, and is shown by the
    banner script on whatever Plane page the person is on, and on the Quest Board.

    It resolves itself: every time the list is read, each open nudge's condition is checked
    against the live data, so fixing the gap anywhere — in Plane's UI, through the API, or
    with a button on the nudge — makes it disappear. Dismissing one snoozes it (the steward
    asks again after a few days); it does not make the gap stop being a gap.

    `key` identifies the gap ("gate:<issue>", "classify_project:<project>"), so the same gap
    raised twice updates one open nudge rather than stacking duplicates.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="pmo_nudges")
    workspace = models.ForeignKey(
        "db.Workspace", on_delete=models.CASCADE, null=True, blank=True, related_name="pmo_nudges"
    )
    project = models.ForeignKey(
        "db.Project", on_delete=models.CASCADE, null=True, blank=True, related_name="pmo_nudges"
    )
    issue = models.ForeignKey("db.Issue", on_delete=models.CASCADE, null=True, blank=True, related_name="pmo_nudges")
    program = models.ForeignKey(Program, on_delete=models.CASCADE, null=True, blank=True, related_name="nudges")
    kind = models.CharField(max_length=32)
    key = models.CharField(max_length=255)
    level = models.CharField(max_length=12, choices=NudgeLevel.choices, default=NudgeLevel.ACTION)
    title = models.CharField(max_length=255)
    message = models.TextField(blank=True, default="")
    # [{"id": "assign_me", "label": "Assign to me"}, {"id": "set_due", "label": "Fri", "value": "2026-12-25"}]
    actions = models.JSONField(default=list, blank=True)
    url = models.CharField(max_length=1024, blank=True, default="")
    seen_at = models.DateTimeField(null=True, blank=True)
    dismissed_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    # when the steward also posted it to the person's Plane inbox, so it does so once
    notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "pmo_nudges"
        verbose_name = "PMO Nudge"
        ordering = ("-created_at",)
        indexes = [models.Index(fields=["user", "resolved_at", "dismissed_at"], name="pmo_nudge_open_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "key"],
                condition=Q(deleted_at__isnull=True, resolved_at__isnull=True, dismissed_at__isnull=True),
                name="pmo_one_open_nudge_per_user_key",
            )
        ]

    def __str__(self):
        return f"{self.user_id} · {self.key}"

    @property
    def is_open(self):
        return self.resolved_at is None and self.dismissed_at is None
