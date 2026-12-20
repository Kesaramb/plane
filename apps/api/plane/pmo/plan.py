# Fork addition: apply a hierarchy plan — one reviewed file that moves an instance from today's
# sprawl to the audit's Portfolio → Program → Project / Ops Desk → Cycle → Work Item structure.
#
#   python manage.py pmo_hierarchy apply plan.json --actor you@example.com            (dry run)
#   python manage.py pmo_hierarchy apply plan.json --actor you@example.com --commit   (for real)
#
# The plan format is documented in deploy/pmo-hierarchy/README.md; deploy/pmo-hierarchy/
# plan.example.json is a complete generic example.
#
# WHY A PLAN FILE, NOT A SERIES OF CLICKS
# Reorganising 90 workspaces is a set of decisions (which spelling is the real client, which
# project is really an admin folder, who owns what) that leadership should read in one place
# before anything moves. A file can be reviewed, dry-run, corrected and re-run; clicks can't.
# The plan is declarative: it says how things should be, and applying it twice changes nothing
# the second time, so a half-finished rollout is finished by running the same file again.
#
# WHY THE DRY RUN AND THE REAL RUN SHARE CODE
# The dry run does every write inside one transaction and then rolls it back. A separate "what
# would happen" path would drift from the real one, and the first time anyone noticed would be
# on the live instance. Side effects that leave the database (Plane's activity pipeline, the
# guide's moments) are queued with transaction.on_commit, so a rolled-back run sends nothing.
#
# WHAT IT NEVER DOES
#   - Hide live work. An admin folder is archived only when it holds no open items, unless that
#     one entry says "force": true; either way the open items are listed by reference.
#   - Guess about people. A name or email that matches nobody, or more than one person, stops
#     the whole plan with the near matches listed; nothing is written.
#   - Half-apply a broken plan. Every problem in the file is reported together, and if there is
#     any, everything is rolled back.
#
# Writes go through the ORM with the side effects Plane expects: a new lead or anchor owner
# becomes a project member (which also puts the project in their sidebar), a created anchor or
# milestone is recorded in the item's history, an archived project leaves people's favourites,
# and a synced cycle turns the project's cycle view on. The whole run acts through
# guide.acting_as(actor), so the guide treats it as a manager acting through a tool: it never
# makes the operator the owner of anything.
import datetime
import difflib
import json
import re

from crum import impersonate
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q, Value
from django.db.models.functions import Concat
from django.utils import timezone

from plane.db.models import (
    Cycle,
    Decision,
    DecisionKind,
    Issue,
    IssueAssignee,
    IssueRelation,
    PortfolioKind,
    PortfolioProfile,
    PortfolioStatus,
    Program,
    ProgramProject,
    Project,
    ProjectKind,
    ProjectMember,
    ProjectProfile,
    Team,
    TeamMember,
    User,
    UserFavorite,
    WorkGateMode,
    Workspace,
    WorkspaceMember,
)
from plane.utils.timezone_converter import convert_to_utc

from . import gate, guide, hierarchy, rules

SECTIONS = ("portfolios", "projects", "programs", "teams", "decisions")
FIELDS = {
    "portfolios": ("workspace", "kind", "status", "owner", "merged_into", "work_gate", "notes"),
    "projects": (
        "workspace",
        "project",
        "kind",
        "lead",
        "start_date",
        "target_date",
        "deliverable",
        "archive",
        "force",
    ),
    "programs": (
        "workspace",
        "code",
        "name",
        "outcome",
        "outcome_metric",
        "owner",
        "start_date",
        "target_date",
        "cycle_days",
        "lead_project",
        "projects",
        "anchor",
        "cycle",
        "prefix_names",
        "milestones",
    ),
    "teams": ("name", "lead", "members"),
    "decisions": ("workspace", "program", "kind", "note", "target_date"),
}
REQUIRED = {
    "portfolios": ("workspace",),
    "projects": ("workspace", "project"),
    "programs": ("workspace", "code"),
    "teams": ("name",),
    "decisions": ("kind",),
}
FOLDER = "folder"
PROJECT_KINDS = (ProjectKind.PROJECT, ProjectKind.OPS, FOLDER)
# A status reached through the plan is recorded as the decision that would have made it.
STATUS_DECISION = {
    PortfolioStatus.PAUSED: DecisionKind.PAUSE,
    PortfolioStatus.KILLED: DecisionKind.KILL,
    PortfolioStatus.ARCHIVED: DecisionKind.ARCHIVE,
}
CODE_RE = re.compile(r"^[A-Z0-9]{1,12}$")
# "[AC] Web", "[A C] Web", "[ac-2]Web": a bracketed lead-in that reads as a program code.
PREFIX_RE = re.compile(r"^\s*\[([^\]]{1,16})\]\s*")
MEMBER = 15
ADMIN = 20
SHOW_REFS = 8


class PlanError(Exception):
    """A problem with the plan, in words the operator can act on."""


class _Rollback(Exception):
    """Raised inside the transaction to undo a dry run (or a plan with errors)."""


# ---------------------------------------------------------------------------------------
# lookups shared with the audit: strict, and helpful when they fail
# ---------------------------------------------------------------------------------------
def close_matches(key, labelled, limit=4):
    """labelled: [(text to compare, label to show)]. Labels of the closest texts, best first."""
    lowered = {}
    for text, label in labelled:
        if text:
            lowered.setdefault(str(text).lower(), label)
    hits = difflib.get_close_matches(str(key).lower(), list(lowered), n=limit * 2, cutoff=0.6)
    out = []
    for hit in hits:
        if lowered[hit] not in out:
            out.append(lowered[hit])
    return out[:limit]


def _did_you_mean(near):
    return f" Did you mean {rules.join_words([f'{n!s}' for n in near])}?" if near else ""


def find_workspace(ref):
    """A workspace by slug, or by its exact name when exactly one has it."""
    key = str(ref or "").strip()
    if not key:
        raise PlanError("Name the workspace by its slug (the part after the domain in its address).")
    workspace = Workspace.objects.filter(slug=key).first()
    if workspace:
        return workspace
    named = list(Workspace.objects.filter(name__iexact=key)[:2])
    if len(named) == 1:
        return named[0]
    if len(named) > 1:
        raise PlanError(f'Several workspaces are called "{key}": use the slug instead.')
    rows = Workspace.objects.values_list("slug", "name")
    near = close_matches(key, [(slug, slug) for slug, _ in rows] + [(name, slug) for slug, name in rows])
    raise PlanError(f'No workspace has the address "{key}".{_did_you_mean(near)}')


def find_person(ref):
    """An active, human account by email, display name, or "First Last" — exactly one, or an error
    that lists who was nearly meant. People are never guessed: the plan names owners."""
    key = str(ref or "").strip()
    if not key:
        raise PlanError("A person is missing: use their email address or display name.")
    people = User.objects.filter(is_active=True, is_bot=False)
    if "@" in key:
        found = list(people.filter(email__iexact=key)[:2])
    else:
        found = list(people.filter(display_name__iexact=key)[:3])
        if not found:
            found = list(
                people.annotate(full=Concat("first_name", Value(" "), "last_name")).filter(full__iexact=key)[:3]
            )
    if len(found) == 1:
        return found[0]
    if found:
        emails = rules.join_words([u.email for u in found])
        raise PlanError(f'"{key}" matches more than one person ({emails}): use the email address.')
    rows = list(people.values_list("email", "display_name", "first_name", "last_name"))
    labelled = []
    for email, display, first, last in rows:
        label = f"{display or first or email} <{email}>"
        labelled += [(email, label), (display, label), (f"{first} {last}".strip(), label)]
    near = close_matches(key, labelled)
    raise PlanError(f'Nobody active is "{key}".{_did_you_mean(near) or " Check the spelling, or use their email."}')


def label(user):
    if user is None:
        return "nobody"
    return user.display_name or f"{user.first_name} {user.last_name}".strip() or user.email


def _date(value, field):
    if value in (None, ""):
        return None
    try:
        return datetime.date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise PlanError(f'{field} should be a date like 2027-01-04, not "{value}".')


def _day(value):
    return f"{value:%d %b %Y}" if value else "no date"


def _has(entry, key):
    return key in entry


def validate_shape(data):
    """Problems with the plan's shape, before anything is looked up. Keys starting with "_" are
    notes for people and are ignored everywhere, so a draft can carry its reasons."""
    if not isinstance(data, dict):
        return ["The plan must be a JSON object with portfolios, projects, programs, teams and decisions."]
    problems = []
    for key in data:
        if str(key).startswith("_") or key in SECTIONS:
            continue
        problems.append(f'Unknown section "{key}".{_did_you_mean(close_matches(key, [(s, s) for s in SECTIONS]))}')
    for section in SECTIONS:
        entries = data.get(section, [])
        if entries is None:
            continue
        if not isinstance(entries, list):
            problems.append(f"{section} should be a list.")
            continue
        for i, entry in enumerate(entries):
            where = f"{section}[{i}]"
            if not isinstance(entry, dict):
                problems.append(f"{where} should be an object.")
                continue
            for key in entry:
                if str(key).startswith("_") or key in FIELDS[section]:
                    continue
                hint = _did_you_mean(close_matches(key, [(f, f) for f in FIELDS[section]]))
                problems.append(f'{where}: unknown field "{key}".{hint}')
            for key in REQUIRED[section]:
                if entry.get(key) in (None, ""):
                    problems.append(f'{where}: "{key}" is required.')
    return problems


def load(path):
    """Read a plan file. Raises PlanError with the line and column of a JSON mistake."""
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        raise PlanError(f"No plan file at {path}.")
    except json.JSONDecodeError as exc:
        raise PlanError(f"{path} isn't valid JSON: {exc.msg} at line {exc.lineno}, column {exc.colno}.")


# ---------------------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------------------
class Plan:
    """One run of a plan. run() returns the report; nothing is kept unless commit=True and the
    plan had no errors."""

    def __init__(self, data, actor, commit=False, today=None):
        self.data = data
        self.actor = actor
        self.commit = commit
        self.today = today or timezone.localdate()
        self.now = timezone.now()
        self.changes = []
        self.unchanged = []
        self.refused = []
        self.notes = []
        self.errors = []
        self.committed = False
        self._people = {}

    # ---------------------------------------------------------------- reporting
    def _record(self, bucket, section, target, text, **extra):
        bucket.append({"section": section, "target": target, "text": text, **extra})

    def change(self, section, target, text):
        self._record(self.changes, section, target, text)

    def refuse(self, section, target, text, **extra):
        self._record(self.refused, section, target, text, **extra)

    def note(self, section, target, text):
        self._record(self.notes, section, target, text)

    def report(self):
        return {
            "committed": self.committed,
            "dry_run": not self.commit,
            "actor": {"id": str(self.actor.id), "name": label(self.actor), "email": self.actor.email},
            "changes": self.changes,
            "unchanged": self.unchanged,
            "refused": self.refused,
            "notes": self.notes,
            "errors": self.errors,
            "summary": {
                "changes": len(self.changes),
                "unchanged": len(self.unchanged),
                "refused": len(self.refused),
                "notes": len(self.notes),
                "errors": len(self.errors),
            },
        }

    # ---------------------------------------------------------------- running
    def run(self):
        self.errors = validate_shape(self.data)
        if self.errors:
            return self.report()
        try:
            # impersonate: every save in the run is attributed to the actor, as if they made it in
            # Plane (a command has no request user, and BaseModel would otherwise blank created_by).
            with transaction.atomic(), impersonate(self.actor), guide.acting_as(self.actor.id):
                self._portfolios()
                self._each("projects", self._project)
                self._each("teams", self._team)
                self._programs()
                self._each("decisions", self._decision)
                if self.errors or not self.commit:
                    raise _Rollback()
            self.committed = True
        except _Rollback:
            pass
        return self.report()

    def _entries(self, section):
        return list(enumerate(self.data.get(section) or []))

    def _each(self, section, handler, entries=None):
        for i, entry in entries if entries is not None else self._entries(section):
            self._attempt(section, i, handler, entry)

    def _attempt(self, section, i, handler, entry, *args, track=True):
        """Run one entry in its own savepoint, so one bad entry is reported and the rest are still
        checked: the operator sees every problem in the file at once."""
        before = self._done()
        target = self._target(section, entry)
        try:
            with transaction.atomic():
                result = handler(entry, target, *args)
        except PlanError as exc:
            self.errors.append(f"{section}[{i}] {target}: {exc}")
            return None
        except IntegrityError as exc:
            self.errors.append(f"{section}[{i}] {target}: the database refused it ({str(exc).splitlines()[0]}).")
            return None
        if track and self._done() == before and result is not None:
            self.unchanged.append({"section": section, "target": target})
        return result

    def _done(self):
        return len(self.changes) + len(self.refused)

    @staticmethod
    def _target(section, entry):
        if section == "projects":
            return f"{entry.get('workspace')}/{entry.get('project')}"
        if section == "programs":
            return f"{entry.get('workspace')}/[{str(entry.get('code') or '').upper()}]"
        if section == "teams":
            return str(entry.get("name"))
        if section == "decisions":
            if entry.get("program"):
                return f"[{str(entry['program']).upper()}]"
            return str(entry.get("workspace"))
        return str(entry.get("workspace"))

    # ---------------------------------------------------------------- shared helpers
    def person(self, ref):
        key = str(ref).strip().lower()
        if key not in self._people:
            self._people[key] = find_person(ref)
        return self._people[key]

    def project_in(self, workspace, ref):
        """A project of the workspace by identifier, or by its exact name."""
        key = str(ref or "").strip()
        projects = Project.objects.filter(workspace=workspace)
        found = projects.filter(identifier__iexact=key).first()
        if found:
            return found
        named = list(projects.filter(name__iexact=key)[:2])
        if not named:
            # "Booking Site" after an earlier run of prefix_names renamed it "[AC] Booking Site": the same
            # plan must still find it, or applying it twice would fail the second time.
            named = [
                p for p in projects.filter(name__iendswith=key)[:20] if _without_prefix(p.name).lower() == key.lower()
            ][:2]
        if len(named) == 1:
            return named[0]
        if len(named) > 1:
            raise PlanError(f'Several projects in {workspace.slug} are called "{key}": use the identifier instead.')
        rows = projects.values_list("identifier", "name")
        near = close_matches(key, [(i, i) for i, _ in rows] + [(n, f"{i} ({n})") for i, n in rows])
        raise PlanError(f'{workspace.slug} has no project "{key}".{_did_you_mean(near)}')

    def item(self, ref, workspace_ids):
        """A live work item by its reference ("WEB-12"), among the given workspaces."""
        text = str(ref or "").strip()
        identifier, _, number = text.rpartition("-")
        if not identifier or not number.isdigit():
            raise PlanError(f'"{text}" isn\'t a work item reference like WEB-12.')
        found = list(
            Issue.issue_objects.filter(
                project__workspace_id__in=workspace_ids, project__identifier__iexact=identifier, sequence_id=int(number)
            ).select_related("project", "workspace", "state")[:2]
        )
        if len(found) == 1:
            return found[0]
        if found:
            raise PlanError(f"{text} exists in more than one workspace of this Portfolio: name the project instead.")
        raise PlanError(f"No live work item {text} here (it may be deleted, archived, a draft or in triage).")

    def is_workspace_member(self, user, workspace_id):
        return WorkspaceMember.objects.filter(workspace_id=workspace_id, member=user, is_active=True).exists()

    def ensure_project_member(self, project, user, role, section, target, why):
        """Make `user` an active member of `project` with at least `role`, the way Plane's own
        membership does it (ProjectMember.save also adds the project to their sidebar)."""
        if not self.is_workspace_member(user, project.workspace_id):
            raise PlanError(
                f"{label(user)} isn't a member of the {project.workspace.slug} workspace: invite them there first."
            )
        membership = ProjectMember.objects.filter(project=project, member=user).first()
        if membership and membership.is_active and membership.role >= role:
            return
        if membership:
            membership.is_active = True
            membership.role = max(membership.role, role)
            self._save(membership, ["is_active", "role"])
        else:
            self._create(ProjectMember, project=project, member=user, workspace=project.workspace, role=role)
        self.change(section, target, f"adds {label(user)} to {project.identifier} as a member, {why}")

    def _create(self, model, **fields):
        obj = model(**fields)
        obj.save(created_by_id=self.actor.id)
        return obj

    def _save(self, obj, fields):
        """Save named fields only, stamped with the actor. (A full save from a command would blank
        created_by: BaseModel reads the request's user, and a command has none.)"""
        obj.updated_by_id = self.actor.id
        obj.save(update_fields=[*fields, "updated_at", "updated_by"], disable_auto_set_user=True)

    def _write_decision(self, workspace_id, kind, changes, note, program=None, project=None):
        return self._create(
            Decision,
            workspace_id=workspace_id,
            program=program,
            project=project,
            kind=kind,
            note=note,
            changes=changes,
            decided_by=self.actor,
        )

    def _activity(self, **kwargs):
        """Record a change in an item's history through Plane's pipeline, once the plan commits."""

        def send():
            from plane.bgtasks.issue_activities_task import issue_activity

            try:
                issue_activity.delay(
                    actor_id=str(self.actor.id),
                    epoch=int(timezone.now().timestamp()),
                    notification=True,
                    **kwargs,
                )
            except Exception:  # history is worth having, not worth failing the plan for
                guide.log.exception("pmo plan: could not record activity")

        transaction.on_commit(send)

    # ---------------------------------------------------------------- portfolios
    def _portfolios(self):
        # Standing portfolios first, so a duplicate can be folded into one the same plan creates.
        entries = self._entries("portfolios")
        first = [(i, e) for i, e in entries if not e.get("merged_into")]
        then = [(i, e) for i, e in entries if e.get("merged_into")]
        self._each("portfolios", self._portfolio, first + then)

    def _portfolio(self, e, target):
        workspace = find_workspace(e["workspace"])
        profile = PortfolioProfile.objects.select_for_update().filter(workspace=workspace).first()
        merge_target = find_workspace(e["merged_into"]) if e.get("merged_into") else None

        kind = e.get("kind") or (profile.kind if profile else None)
        if not kind and merge_target:
            kind = PortfolioKind.PORTFOLIO  # a duplicate is a second spelling of a portfolio
        if kind not in PortfolioKind.values:
            raise PlanError(f"Say what it is: kind is one of {rules.join_words(PortfolioKind.values)}.")
        status = e.get("status")
        if status is not None and status not in PortfolioStatus.values:
            raise PlanError(f"status is one of {rules.join_words(PortfolioStatus.values)}.")
        work_gate = e.get("work_gate")
        if work_gate is not None and work_gate not in WorkGateMode.values:
            raise PlanError(f"work_gate is one of {rules.join_words(WorkGateMode.values)}.")
        owner = self.person(e["owner"]) if e.get("owner") else None

        created = profile is None
        if created:
            profile = PortfolioProfile(workspace=workspace, kind="")
        said = []
        fields = []

        def put(field, value, text):
            if getattr(profile, field) != value:
                setattr(profile, field, value)
                fields.append(field)
                said.append(text)

        put("kind", kind, f"kind {kind}")
        if _has(e, "owner"):
            put("owner_id", owner.id if owner else None, f"owner {label(owner)}")
        if work_gate is not None:
            put("work_gate", work_gate, f"work gate {work_gate}")
        if _has(e, "notes"):
            put("notes", str(e.get("notes") or "").strip(), "notes")
        old_status = None if created else profile.status
        if status is not None:
            put("status", status, f"status {status}")
        status_changed = status is not None and status != (old_status or PortfolioStatus.ACTIVE)
        if status_changed:
            profile.last_reviewed_at = self.now
            fields.append("last_reviewed_at")

        old_target = profile.merged_into_id
        if merge_target is not None:
            self._check_merge_target(workspace, merge_target)
            put("merged_into_id", merge_target.id, f"folded into {merge_target.slug}")
        elif _has(e, "merged_into") and old_target:
            put("merged_into_id", None, "no longer folded into another workspace")

        if created:
            self._create_profile(profile)
            self.change("portfolios", target, "classify: " + ", ".join(said))
        elif fields:
            self._save(profile, [f[:-3] if f.endswith("_id") else f for f in dict.fromkeys(fields)])
            self.change("portfolios", target, "update: " + ", ".join(said))

        if status_changed:
            kind_of = STATUS_DECISION.get(status) or (
                DecisionKind.RESUME if old_status == PortfolioStatus.PAUSED else DecisionKind.START
            )
            self._write_decision(
                workspace.id,
                kind_of,
                {"status": [old_status, status]},
                str(e.get("notes") or "").strip() or "Recorded by the hierarchy plan.",
            )
            self.change("portfolios", target, f'records a "{kind_of}" decision ({old_status or "new"} → {status})')
        if profile.merged_into_id != old_target:
            old_slug = Workspace.objects.filter(id=old_target).values_list("slug", flat=True).first()
            new_slug = merge_target.slug if merge_target else None
            self._write_decision(
                workspace.id,
                DecisionKind.MERGE,
                {"merged_into": [old_slug, new_slug]},
                # The default note names no workspace: the duplicate's own members read its decisions
                # and may not see the target (changes keeps the slugs, shown to PMO admins only).
                str(e.get("notes") or "").strip()
                or (
                    "Folded into its canonical Portfolio."
                    if merge_target
                    else "No longer folded into another workspace."
                ),
            )
            self.change("portfolios", target, 'records a "merge" decision')
            if merge_target is not None:
                self._repoint_chain(workspace, merge_target, target)
        if owner and not guide.is_instance_admin(owner.id) and not self.is_workspace_member(owner, workspace.id):
            self.note("portfolios", target, f"{label(owner)} owns it but isn't a member, so can't open it in Plane.")
        return True

    def _create_profile(self, profile):
        profile.save(created_by_id=self.actor.id)

    def _check_merge_target(self, workspace, merge_target):
        if merge_target.id == workspace.id:
            raise PlanError("A workspace can't be folded into itself.")
        canonical = PortfolioProfile.objects.filter(workspace=merge_target).first()
        if canonical is None or canonical.kind != PortfolioKind.PORTFOLIO:
            raise PlanError(
                f"Fold it into a standing Portfolio: {merge_target.slug} isn't classified as a portfolio "
                "(classify it in this plan's portfolios first)."
            )
        if canonical.merged_into_id and canonical.merged_into_id != merge_target.id:
            raise PlanError(f"{merge_target.slug} is itself folded into another workspace: point at the canonical one.")
        if canonical.status not in (PortfolioStatus.ACTIVE, PortfolioStatus.PAUSED):
            raise PlanError(f"{merge_target.slug} is {canonical.status}: fold into an active Portfolio.")

    def _repoint_chain(self, workspace, merge_target, target):
        """Anything folded into this workspace now points straight at the canonical portfolio."""
        chained = PortfolioProfile.objects.filter(merged_into_id=workspace.id).exclude(workspace_id=workspace.id)
        slugs = list(chained.values_list("workspace__slug", flat=True))
        if slugs:
            chained.update(merged_into_id=merge_target.id, updated_by_id=self.actor.id, updated_at=self.now)
            self.change("portfolios", target, f"re-points {rules.join_words(slugs)} at {merge_target.slug} too")

    # ---------------------------------------------------------------- projects
    def _project(self, e, target):
        workspace = find_workspace(e["workspace"])
        project = self.project_in(workspace, e["project"])
        kind = e.get("kind")
        if kind is not None and kind not in PROJECT_KINDS:
            raise PlanError(f"kind is one of {rules.join_words(PROJECT_KINDS)} (an admin bucket to archive).")
        archive = bool(e.get("archive")) or kind == FOLDER
        details = [k for k in ("start_date", "target_date", "deliverable") if _has(e, k)]
        if kind is None and not archive and not e.get("lead") and not details:
            raise PlanError("Say what it is: kind is project (finite), ops (a recurring desk) or folder (to archive).")
        start = _date(e.get("start_date"), "start_date")
        end = _date(e.get("target_date"), "target_date")
        lead = self.person(e["lead"]) if e.get("lead") else None

        if kind == FOLDER and (details or lead):
            self.note("projects", target, "a folder is archived, so its lead, dates and deliverable were ignored.")
        elif kind in (ProjectKind.PROJECT, ProjectKind.OPS):
            self._project_profile(project, kind, e, start, end, target)
        elif details and kind is None:
            profile = ProjectProfile.objects.filter(project=project).first()
            if profile is None:
                raise PlanError("Dates and a deliverable belong to a classified project: add kind project or ops.")
            self._project_profile(project, profile.kind, e, start, end, target)

        if lead and kind != FOLDER and project.project_lead_id != lead.id:
            self.ensure_project_member(project, lead, ADMIN, "projects", target, "so they can lead it")
            old = project.project_lead
            project.project_lead = lead
            self._save(project, ["project_lead"])
            self.change("projects", target, f"lead {label(old)} → {label(lead)}")

        if archive:
            self._archive(project, e, target)
        elif kind == ProjectKind.PROJECT:
            profile = ProjectProfile.objects.filter(project=project).first()
            project.refresh_from_db(fields=["project_lead"])
            gaps = guide.setup_gaps(project, profile)
            if gaps:
                who = "its lead" if project.project_lead_id else "an admin"
                self.note("projects", target, f"still needs {rules.join_words(gaps)}; the PMO will ask {who}.")
        return True

    def _project_profile(self, project, kind, e, start, end, target):
        profile = ProjectProfile.objects.select_for_update().filter(project=project).first()
        created = profile is None
        if created:
            profile = ProjectProfile(project=project, kind="")
        said, fields = [], []

        def put(field, value, text):
            if getattr(profile, field) != value:
                setattr(profile, field, value)
                fields.append(field)
                said.append(text)

        put("kind", kind, "finite project" if kind == ProjectKind.PROJECT else "ops desk")
        if _has(e, "start_date"):
            put("start_date", start, f"starts {_day(start)}")
        if _has(e, "target_date"):
            put("target_date", end, f"ends {_day(end)}")
        if _has(e, "deliverable"):
            put("deliverable", str(e.get("deliverable") or "").strip()[:2000], "deliverable set")
        if profile.start_date and profile.target_date and profile.start_date > profile.target_date:
            raise PlanError(f"It would start ({_day(profile.start_date)}) after it ends ({_day(profile.target_date)}).")
        if created:
            profile.save(created_by_id=self.actor.id)
            self.change("projects", target, "classify: " + ", ".join(said))
        elif fields:
            self._save(profile, fields)
            self.change("projects", target, "update: " + ", ".join(said))

    def _archive(self, project, e, target):
        if project.archived_at:
            return
        rows = list(
            Issue.issue_objects.filter(project=project, state__group__in=rules.OPEN_GROUPS)
            .order_by("sequence_id")
            .values_list("sequence_id", flat=True)
        )
        refs = [f"{project.identifier}-{n}" for n in rows]
        shown = ", ".join(refs[:SHOW_REFS]) + (f" and {len(refs) - SHOW_REFS} more" if len(refs) > SHOW_REFS else "")
        count = f"{len(refs)} open item{'s' if len(refs) != 1 else ''}"
        if refs and not e.get("force"):
            self.refuse(
                "projects",
                target,
                f'not archived: {count} still inside ({shown}). Move or close them, or add "force": true '
                "to archive it with them inside.",
                open_items=refs,
            )
            return
        project.archived_at = self.now
        self._save(project, ["archived_at"])
        UserFavorite.objects.filter(project=project).delete()  # as Plane's archive endpoint does
        note = "Archived by the hierarchy plan: an admin bucket, not a deliverable."
        if refs:
            note += f" Archived with {count} inside: {', '.join(refs)}."
        self._write_decision(
            project.workspace_id,
            DecisionKind.ARCHIVE,
            {"archived_at": [None, self.now.isoformat()]},
            note,
            project=project,
        )
        if refs:
            self.change("projects", target, f"archive, with {count} inside it ({shown}) — forced")
        else:
            self.change("projects", target, "archive (no open items inside)")

    # ---------------------------------------------------------------- teams
    def _team(self, e, target):
        slug = getattr(settings, "PMO_TEAMS_WORKSPACE", "pmo")
        workspace = Workspace.objects.filter(slug=slug).first()
        if workspace is None:
            raise PlanError(
                f'The teams workspace "{slug}" doesn\'t exist. Create it in Plane, or set PMO_TEAMS_WORKSPACE.'
            )
        name = str(e["name"]).strip()
        lead = self.person(e["lead"]) if e.get("lead") else None
        members = e.get("members")
        if members is not None and not isinstance(members, list):
            raise PlanError("members should be a list of email addresses or display names.")
        people = [self.person(m) for m in members or []]

        team = Team.objects.filter(workspace=workspace, name__iexact=name).first()
        if team is None:
            team = self._create(Team, workspace=workspace, name=name, lead=lead)
            self.change("teams", target, f"create team, lead {label(lead)}")
        elif _has(e, "lead") and team.lead_id != (lead.id if lead else None):
            old = team.lead
            team.lead = lead
            self._save(team, ["lead"])
            self.change("teams", target, f"lead {label(old)} → {label(lead)}")

        wanted = {}
        if lead:
            wanted[lead.id] = (lead, "lead")
        for user in people:
            wanted.setdefault(user.id, (user, "member"))
        current = {m.member_id: m for m in TeamMember.objects.filter(team=team).select_related("member")}
        for user_id, (user, role) in wanted.items():
            row = current.get(user_id)
            if row is None:
                self._create(TeamMember, team=team, member=user, workspace=workspace, role=role)
                self.change("teams", target, f"adds {label(user)} as {role}")
            elif row.role != role:
                row.role = role
                self._save(row, ["role"])
                self.change("teams", target, f"{label(user)} is now {role}")
        if members is not None:  # the plan lists the whole team: anyone else leaves it
            for user_id, row in current.items():
                if user_id not in wanted:
                    TeamMember.objects.filter(pk=row.pk).delete()
                    self.change("teams", target, f"removes {label(row.member)}")
        return True

    # ---------------------------------------------------------------- programs
    def _programs(self):
        """Two passes: first every program's own fields and the links it drops, then the links it
        adds. A project moving from one program to another in the same plan is therefore free
        before it is claimed (a project belongs to at most one live program)."""
        entries = self._entries("programs")
        seen = {}
        for i, e in entries:
            if not isinstance(e.get("projects"), list):
                continue
            for ref in e["projects"]:
                key = (str(e.get("workspace")), json.dumps(ref, sort_keys=True).lower())
                if key in seen and seen[key] != i:
                    self.errors.append(
                        f"programs[{i}]: {ref} is also listed in programs[{seen[key]}]; a project belongs to "
                        "at most one program."
                    )
                seen[key] = i
        prepared, before = {}, {}
        for i, e in entries:
            before[i] = self._done()
            ctx = self._attempt("programs", i, self._program_fields, e, track=False)
            if ctx:
                prepared[i] = ctx
                ctx["done"] = self._done() - before[i]
        for i, e in entries:
            if i not in prepared:
                continue
            start = self._done()
            if self._attempt("programs", i, self._program_links, e, prepared[i], track=False):
                if prepared[i]["done"] == 0 and self._done() == start:
                    self.unchanged.append({"section": "programs", "target": self._target("programs", e)})

    def _program_fields(self, e, target):
        workspace = find_workspace(e["workspace"])
        place = PortfolioProfile.objects.filter(workspace=workspace).first()
        if place is None or place.kind != PortfolioKind.PORTFOLIO:
            raise PlanError(f"Programs live inside a Portfolio: classify {workspace.slug} as a portfolio first.")
        if place.merged_into_id and place.merged_into_id != workspace.id:
            raise PlanError(f"{workspace.slug} is folded into another workspace: put the program in the canonical one.")
        code = str(e["code"]).strip().upper()
        if not CODE_RE.match(code):
            raise PlanError(
                f'code "{e["code"]}" should be 1–12 letters or digits, like BL: it names cycles ({code}-S1).'
            )
        program = Program.objects.select_for_update().filter(workspace=workspace, code=code).first()
        created = program is None

        owner = self.person(e["owner"]) if e.get("owner") else None
        start = _date(e.get("start_date"), "start_date")
        end = _date(e.get("target_date"), "target_date")
        cycle_days = e.get("cycle_days")
        if cycle_days is not None and (not isinstance(cycle_days, int) or not 1 <= cycle_days <= 90):
            raise PlanError("cycle_days should be a whole number of days between 1 and 90.")
        if created and not str(e.get("name") or "").strip():
            raise PlanError("A new program needs a name.")
        if created and not isinstance(e.get("projects"), list):
            raise PlanError("A new program needs its projects (2 or more that must succeed together).")
        if created and not e.get("lead_project"):
            raise PlanError("A new program needs a lead_project: the one that holds the anchor item.")

        allowed = {workspace.id} | set(
            PortfolioProfile.objects.filter(merged_into_id=workspace.id).values_list("workspace_id", flat=True)
        )
        members = None
        if isinstance(e.get("projects"), list):
            members = [self._program_project(workspace, allowed, ref) for ref in e["projects"]]
            if len({p.id for p in members}) != len(members):
                raise PlanError("A project is listed twice.")
        elif e.get("projects") is not None:
            raise PlanError("projects should be a list of project identifiers.")

        if created:
            program = Program(workspace=workspace, code=code)
        said, fields = [], []

        def put(field, value, text):
            if getattr(program, field) != value:
                setattr(program, field, value)
                fields.append(field)
                said.append(text)

        if _has(e, "name"):
            put("name", str(e["name"]).strip()[:255], f'name "{str(e["name"]).strip()}"')
        for field in ("outcome", "outcome_metric"):
            if _has(e, field):
                put(field, str(e.get(field) or "").strip(), field.replace("_", " "))
        if _has(e, "owner"):
            put("owner_id", owner.id if owner else None, f"Program Lead {label(owner)}")
        if _has(e, "start_date"):
            put("start_date", start, f"starts {_day(start)}")
        if _has(e, "target_date"):
            put("target_date", end, f"targets {_day(end)}")
        if _has(e, "cycle_days"):
            put("cycle_days", cycle_days, f"{cycle_days}-day cycles")
        if program.start_date and program.target_date and program.start_date > program.target_date:
            raise PlanError(
                f"It would start ({_day(program.start_date)}) after its target ({_day(program.target_date)})."
            )

        lead_project = None
        if e.get("lead_project"):
            lead_project = self._program_project(workspace, allowed, e["lead_project"])
            pool = members if members is not None else hierarchy._program_projects(program) if not created else []
            if lead_project.id not in {p.id for p in pool}:
                raise PlanError(f"The lead project {lead_project.identifier} must be one of the program's projects.")
            put("lead_project_id", lead_project.id, f"lead project {lead_project.identifier}")

        if created:
            program.save(created_by_id=self.actor.id)
            self.change("programs", target, "create: " + ", ".join(said))
        elif fields:
            self._save(program, [f[:-3] if f.endswith("_id") else f for f in fields])
            self.change("programs", target, "update: " + ", ".join(said))

        if members is not None:
            keep = {p.id for p in members}
            for link in ProgramProject.objects.filter(program=program).select_related("project"):
                if link.project_id not in keep:
                    ProgramProject.objects.filter(pk=link.pk).delete()
                    self.change("programs", target, f"takes {link.project.identifier} out of the program")
            if len(members) < 2:
                self.note(
                    "programs",
                    target,
                    "has fewer than 2 projects: a program is 2+ projects that must "
                    "succeed together. The rollup will flag it.",
                )
        return {"program": program, "workspace": workspace, "allowed": allowed, "members": members}

    def _program_project(self, workspace, allowed, ref):
        if isinstance(ref, dict):
            home = find_workspace(ref.get("workspace") or workspace.slug)
            if home.id not in allowed:
                raise PlanError(
                    f"{home.slug} isn't {workspace.slug} or a duplicate folded into it: "
                    "a program stays in one Portfolio."
                )
            return self.project_in(home, ref.get("project"))
        return self.project_in(workspace, ref)

    def _program_links(self, e, target, ctx):
        program, members = ctx["program"], ctx["members"]
        if members is not None:
            linked = set(ProgramProject.objects.filter(program=program).values_list("project_id", flat=True))
            for project in members:
                if project.id in linked:
                    continue
                other = (
                    ProgramProject.objects.filter(project=project, program__deleted_at__isnull=True)
                    .exclude(program=program)
                    .select_related("program")
                    .first()
                )
                if other:
                    raise PlanError(
                        f"{project.identifier} is already in program [{other.program.code}]: take it out there "
                        "first (a project belongs to at most one program)."
                    )
                self._create(ProgramProject, program=program, project=project)
                self.change("programs", target, f"adds {project.identifier} to the program")
            for project in members:
                kind = ProjectProfile.objects.filter(project=project).values_list("kind", flat=True).first()
                if kind == ProjectKind.OPS:
                    self.note(
                        "programs", target, f"{project.identifier} is an Ops Desk: programs group finite projects."
                    )
        projects = hierarchy._program_projects(program)
        lead = next((p for p in projects if p.id == program.lead_project_id), None)
        if lead is None:
            raise PlanError("The program has no lead project among its live projects.")
        self._anchor(e, target, program, lead, ctx)
        if e.get("prefix_names"):
            for project in projects:
                self._prefix(project, program.code, target)
        if e.get("cycle"):
            self._cycle(e["cycle"], program, lead, projects, target)
        for i, milestone in enumerate(e.get("milestones") or []):
            self._milestone(milestone, i, ctx, projects, target)
        return True

    def _anchor(self, e, target, program, lead, ctx):
        anchor = e.get("anchor")
        current = Issue.objects.filter(id=program.anchor_issue_id).first() if program.anchor_issue_id else None
        if anchor is None:
            if current is None:
                raise PlanError(
                    'A program needs an anchor: the one item that tracks the outcome itself. Give "anchor": '
                    '{"ref": "WEB-12"} for an item that exists, or {"create": {"title": "..."}}.'
                )
            return
        if not isinstance(anchor, dict) or len([k for k in ("ref", "create") if anchor.get(k)]) != 1:
            raise PlanError('anchor is {"ref": "WEB-12"} or {"create": {"title": "..."}} — one of the two.')
        if anchor.get("ref"):
            issue = self.item(anchor["ref"], ctx["allowed"])
            if issue.project_id != lead.id:
                raise PlanError(f"The anchor {anchor['ref']} must sit in the lead project, {lead.identifier}.")
            if program.anchor_issue_id != issue.id:
                program.anchor_issue = issue
                self._save(program, ["anchor_issue"])
                self.change("programs", target, f"anchor {anchor['ref']}")
            return
        if current is not None:
            return  # created on an earlier run (or set by hand): never a second anchor
        spec = anchor["create"] if isinstance(anchor["create"], dict) else {}
        title = str(spec.get("title") or "").strip()
        if not title:
            raise PlanError('anchor.create needs a title: the outcome, e.g. "First real booking confirmed".')
        owner = program.owner
        if owner is None or program.target_date is None:
            raise PlanError(
                "A created anchor gets the Program Lead as its owner and the program's target date as its due "
                "date, so it isn't orphan work itself: give the program an owner and a target_date."
            )
        self.ensure_project_member(lead, owner, MEMBER, "programs", target, "so they can own the anchor")
        issue = Issue(
            name=title[:255],
            description_html=(
                f"<p>Program anchor for [{program.code}] {_escape(program.name)}: this one item tracks the outcome "
                f"itself{': ' + _escape(program.outcome_metric) if program.outcome_metric else ''}. The program is "
                "done when this is done, not when enough tasks close.</p>"
            ),
            project=lead,
            workspace=lead.workspace,
            state=gate.default_state(lead.id),
            target_date=program.target_date,
        )
        issue.save(created_by_id=self.actor.id)
        self._create(IssueAssignee, issue=issue, assignee=owner, project=lead, workspace=lead.workspace)
        self._activity(
            type="issue.activity.created",
            requested_data=json.dumps(
                {"name": issue.name, "assignee_ids": [str(owner.id)], "target_date": issue.target_date.isoformat()}
            ),
            issue_id=str(issue.id),
            project_id=str(lead.id),
            current_instance=None,
        )
        program.anchor_issue = issue
        self._save(program, ["anchor_issue"])
        self.change(
            "programs",
            target,
            f'create anchor {lead.identifier}-{issue.sequence_id} "{title}", owned by {label(owner)}, '
            f"due {_day(program.target_date)}",
        )

    def _prefix(self, project, code, target):
        name = project.name
        wanted = f"[{code}] {_without_prefix(name)}".strip()
        if wanted == name:
            return
        if len(wanted) > 255:
            raise PlanError(f'"{wanted[:40]}…" would be longer than Plane allows for a project name.')
        if Project.objects.filter(workspace_id=project.workspace_id, name=wanted).exclude(id=project.id).exists():
            raise PlanError(f'Another project is already called "{wanted}".')
        project.name = wanted
        self._save(project, ["name"])
        self.change("programs", target, f'renames "{name}" → "{wanted}"')

    def _cycle(self, window, program, lead, projects, target):
        """One cycle on the same local dates in every program project, named <CODE>-S<n> (audit §4
        Part 2). The lead project goes first so its number is the one the others share. A project
        with a cycle already overlapping those dates gets none: that's for a person to settle."""
        if not isinstance(window, dict):
            raise PlanError('cycle is {"start": "2027-01-04", "end": "2027-01-17"}.')
        start, end = _date(window.get("start"), "cycle.start"), _date(window.get("end"), "cycle.end")
        if not start or not end or start > end:
            raise PlanError("cycle needs a start and an end, and the start can't be after the end.")
        if program.cycle_days and (end - start).days + 1 != program.cycle_days:
            self.note(
                "programs", target, f"the cycle is {(end - start).days + 1} days; cycle_days says {program.cycle_days}."
            )
        if end < self.today:
            self.note("programs", target, f"the cycle ended {_day(end)}: it is created as history.")
        owner_id = self.actor.id
        preferred = None
        pattern = hierarchy.cycle_name_pattern(program.code)
        for project in [lead] + [p for p in projects if p.id != lead.id]:
            cycles = list(
                Cycle.objects.filter(project=project, archived_at__isnull=True).values("name", "start_date", "end_date")
            )
            same = next(
                (
                    c
                    for c in cycles
                    if hierarchy.local_date(c["start_date"], project.timezone) == start
                    and hierarchy.local_date(c["end_date"], project.timezone) == end
                ),
                None,
            )
            if same:
                match = pattern.match(same["name"] or "")
                if project.id == lead.id and match:
                    preferred = int(match.group(1))
                continue
            start_utc = convert_to_utc(date=start.isoformat(), project_id=project.id, is_start_date=True)
            end_utc = convert_to_utc(date=end.isoformat(), project_id=project.id)
            clash = list(hierarchy.overlapping_cycles(project.id, start_utc, end_utc).values_list("name", flat=True))
            if clash:
                self.refuse(
                    "programs",
                    target,
                    f"no cycle added to {project.identifier}: it already has {rules.join_words(clash)} on overlapping "
                    f"dates. Line it up with {start:%d %b}–{end:%d %b} or end it, then apply again.",
                )
                continue
            all_names = Cycle.all_objects.filter(project=project, deleted_at__isnull=True).values_list(
                "name", flat=True
            )
            name = hierarchy.next_cycle_name(program.code, list(all_names), preferred)
            if project.id == lead.id:
                preferred = int(pattern.match(name).group(1))
            cycle = Cycle(
                name=name,
                description=f"Synchronized cycle for program [{program.code}] {program.name}.",
                project=project,
                workspace_id=project.workspace_id,
                start_date=start_utc,
                end_date=end_utc,
                owned_by_id=owner_id,
                timezone=project.timezone or "UTC",
            )
            cycle.save(created_by_id=self.actor.id)
            if not project.cycle_view:
                Project.objects.filter(id=project.id).update(cycle_view=True)
            self.change(
                "programs", target, f"create cycle {name} in {project.identifier}, {start:%d %b}–{end:%d %b %Y}"
            )

    def _milestone(self, milestone, i, ctx, projects, target):
        if not isinstance(milestone, dict) or not milestone.get("blocked") or not milestone.get("by"):
            raise PlanError(f'milestones[{i}] is {{"blocked": "GMB-3", "by": "WEB-7"}}.')
        blocked = self.item(milestone["blocked"], ctx["allowed"])
        by = self.item(milestone["by"], ctx["allowed"])
        ids = {p.id for p in projects}
        for issue, ref in ((blocked, milestone["blocked"]), (by, milestone["by"])):
            if issue.project_id not in ids:
                raise PlanError(f"{ref} isn't in one of the program's projects: a milestone joins two of them.")
        if blocked.id == by.id:
            raise PlanError(f"milestones[{i}] joins {milestone['blocked']} to itself.")
        label_ = f"{milestone['blocked']} blocked by {milestone['by']}"
        existing = IssueRelation.objects.filter(
            Q(issue=blocked, related_issue=by) | Q(issue=by, related_issue=blocked)
        ).first()
        if existing:
            if existing.issue_id == blocked.id and existing.relation_type == "blocked_by":
                return
            self.refuse(
                "programs",
                target,
                f"milestone {label_} not added: those items are already related ({existing.relation_type}).",
            )
            return
        IssueRelation(
            issue=blocked,
            related_issue=by,
            relation_type="blocked_by",
            project=blocked.project,
            workspace=blocked.workspace,
        ).save(created_by_id=self.actor.id)
        self._activity(
            type="issue_relation.activity.created",
            requested_data=json.dumps({"relation_type": "blocked_by", "issues": [str(by.id)]}),
            issue_id=str(blocked.id),
            project_id=str(blocked.project_id),
            current_instance=None,
        )
        self.change("programs", target, f"milestone: {label_}")

    # ---------------------------------------------------------------- decisions
    def _decision_about(self, e):
        if e.get("program"):
            code = str(e["program"]).strip().upper()
            programs = Program.objects.filter(code=code)
            if e.get("workspace"):
                programs = programs.filter(workspace=find_workspace(e["workspace"]))
            found = list(programs.select_related("workspace")[:2])
            if len(found) != 1:
                raise PlanError(
                    f"No program [{code}] here."
                    if not found
                    else f"[{code}] exists in several workspaces: add workspace."
                )
            return {"program": str(found[0].id)}, Decision.objects.filter(program=found[0])
        if not e.get("workspace"):
            raise PlanError("Say what the decision is about: a workspace or a program.")
        workspace = find_workspace(e["workspace"])
        return {"workspace": workspace.slug}, Decision.objects.filter(
            workspace=workspace, program__isnull=True, project__isnull=True
        )

    def _decision(self, e, target):
        from . import decisions

        about, previous = self._decision_about(e)
        kind = str(e["kind"]).strip().lower()
        note = str(e.get("note") or "").strip()
        earlier = previous.filter(kind=kind, note=note).order_by("-created_at").first()
        if earlier:
            return True  # recorded on an earlier run
        data = {**about, "kind": kind, "note": note}
        if e.get("target_date"):
            data["target_date"] = e["target_date"]
        try:
            _, message = decisions.record(self.actor, data, {"workspace_ids": None, "admin": True})
        except decisions.DecisionError as exc:
            if exc.status == 409:
                return True  # it already stands: nothing to decide
            raise PlanError(exc.message)
        self.change("decisions", target, f'records "{kind}": {message}')
        return True


def _reads_as_code(token):
    """Whether a bracketed lead-in is a program code ("BL", "B L", "AC-2") rather than words
    someone put there ("Draft"): letters, digits, spaces and hyphens, and no lower case."""
    return bool(re.fullmatch(r"[A-Za-z0-9 \-]{1,16}", token)) and token == token.upper()


def _without_prefix(name):
    """A project name without a leading program code: "[AC] Booking Site" → "Booking Site".
    Words in brackets that aren't a code ("[Draft] …") are kept."""
    match = PREFIX_RE.match(name or "")
    if match and _reads_as_code(match.group(1)):
        return name[match.end() :].strip()
    return (name or "").strip()


def _escape(text):
    return guide._escape(text)
