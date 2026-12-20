# Fork addition: the structural audit, recomputed from live data, and a draft plan from it.
#
#   python manage.py pmo_hierarchy audit   [--workspace <slug>] [--json]
#   python manage.py pmo_hierarchy suggest [--workspace <slug>] > plan.json
#
# The PMO Structural Audit was a snapshot: numbers counted by hand on one day. This recomputes the
# same findings whenever anyone asks, so "are we better than last week?" has an answer:
#
#   §1 baseline         open, in progress, overdue, silent, unassigned, ad-hoc, estimate coverage
#   §2 sprawl           duplicate portfolios, starter templates, empty shells, personal workspaces
#   §3 classification   what isn't placed in the hierarchy yet, and projects that look like folders
#   then                the entry gate, programs, teams, and open work hidden in archived projects
#
# It reads the same way the entry gate and the rollup read (items through Issue.issue_objects,
# owners as live assignees held by active members, profiles with .filter()), and it reuses the
# rollup itself (hierarchy.build_hierarchy) for everything the rollup already knows, so a number
# here is the number on the dashboard.
#
# suggest() turns the findings into a DRAFT plan for a person to edit: every entry carries its
# reason in a "_why" key, and things only a person can supply (an outcome, an owner) are left out
# of the plan's own keys, so the draft dry-runs as it is. It is a starting point, never a decision.
import datetime
import re

from django.conf import settings
from django.db.models import Count, Max, Q
from django.utils import timezone

from plane.db.models import (
    Decision,
    DecisionKind,
    Issue,
    PortfolioKind,
    PortfolioProfile,
    PortfolioStatus,
    Program,
    Project,
    ProjectProfile,
    Team,
    User,
    Workspace,
    WorkspaceMember,
)

from . import gate, guide, hierarchy, rules
from .plan import _reads_as_code, find_workspace

CLOSED = (PortfolioStatus.KILLED, PortfolioStatus.ARCHIVED)
SHOW_REFS = 5
# "[BL] Booking Platforms": a project name that already says which program it belongs to. A bracket
# of ordinary words ("[Draft] …") is not a code (plan._reads_as_code), so it groups nothing.
PREFIX_RE = re.compile(r"^\s*\[([A-Za-z0-9 \-]{1,16})\]")
# Why a project someone already answered "An admin folder" for is proposed for archiving.
MARKED_FOLDER = 'its lead or an admin answered "An admin folder" when the PMO asked: archive it'


def scope_ids(slug=None):
    """None for every workspace, or the workspace and the duplicates folded into it."""
    if not slug:
        return None
    workspace = find_workspace(slug)
    folded = PortfolioProfile.objects.filter(merged_into_id=workspace.id).values_list("workspace_id", flat=True)
    return {workspace.id, *folded}


class Facts:
    """Everything the audit and the draft plan read, loaded in a fixed number of queries."""

    def __init__(self, workspace_ids=None, today=None):
        self.scope = workspace_ids
        # Overdue is measured against each project's own today (hierarchy.project_todays), as the
        # rollup does; a given `today` pins every project to it. self.today is the PMO's calendar.
        self.fixed_today = today
        self.today = today or hierarchy.pmo_today()
        self.now = timezone.now()

    def load(self):
        everyone = Workspace.objects.values("id", "slug", "name", "owner_id", "created_at").order_by("name")
        self.all_workspaces = {w["id"]: w for w in everyone}
        # The workspace that holds the five Teams is the PMO's own, not a client's: never an "empty shell".
        teams_slug = getattr(settings, "PMO_TEAMS_WORKSPACE", "pmo")
        self.teams_home = next((ws_id for ws_id, w in self.all_workspaces.items() if w["slug"] == teams_slug), None)
        self.workspaces = {
            ws_id: w for ws_id, w in self.all_workspaces.items() if self.scope is None or ws_id in self.scope
        }
        self.profiles = {p.workspace_id: p for p in PortfolioProfile.objects.all()}

        self.projects, self.archived = {}, {}
        rows = Project.objects.filter(workspace_id__in=list(self.workspaces)).values(
            "id",
            "name",
            "identifier",
            "workspace_id",
            "archived_at",
            "project_lead_id",
            "project_lead__email",
            "timezone",
        )
        for row in rows.order_by("name"):
            (self.archived if row["archived_at"] else self.projects)[row["id"]] = row
        self.project_profiles = {
            p.project_id: p for p in ProjectProfile.objects.filter(project_id__in=list(self.projects))
        }
        # projects someone already called an admin folder when the PMO asked (guide.marked_folders),
        # unless the project was classified after that answer: the later word stands
        self.folders = guide.marked_folders(self.projects)
        reclassified = self.folders & set(self.project_profiles)
        if reclassified:
            answered = dict(
                Decision.objects.filter(
                    kind=DecisionKind.ARCHIVE, project_id__in=list(reclassified), changes__has_key=guide.FOLDER
                )
                .order_by()
                .values("project_id")
                .annotate(at=Max("created_at"))
                .values_list("project_id", "at")
            )
            self.folders -= {pid for pid in reclassified if self.project_profiles[pid].updated_at > answered[pid]}

        open_q = Q(state__group__in=rules.OPEN_GROUPS)
        silent_before = self.now - datetime.timedelta(days=rules.SILENT_DAYS)
        self.counts = {}
        overdue = hierarchy.overdue_q(hierarchy.project_todays(self.projects.values(), self.fixed_today))
        aggregate = (
            Issue.issue_objects.filter(project_id__in=list(self.projects))
            .annotate(owners=hierarchy.live_owner_count())
            .order_by()
            .values("project_id")
            .annotate(
                total=Count("id"),
                open=Count("id", filter=open_q),
                in_progress=Count("id", filter=Q(state__group=rules.STARTED)),
                overdue=Count("id", filter=open_q & overdue),
                silent=Count("id", filter=Q(state__group=rules.STARTED, updated_at__lt=silent_before)),
                unassigned_open=Count("id", filter=open_q & Q(owners=0)),
                no_due_date_open=Count("id", filter=open_q & Q(target_date__isnull=True)),
                estimated_open=Count("id", filter=open_q & Q(estimate_point__isnull=False)),
            )
        )
        for row in aggregate:
            self.counts[row.pop("project_id")] = row

        # Plane's starter project is exactly the seed items, so only small projects can be one.
        small = [pid for pid, c in self.counts.items() if c["total"] <= len(rules.SEED_ISSUE_TITLES)]
        seeds = {}
        for project_id, name in Issue.issue_objects.filter(project_id__in=small).values_list("project_id", "name"):
            seeds[project_id] = seeds.get(project_id, 0) + int(rules.is_seed_title(name))
        self.starter = {pid for pid in small if rules.is_starter_project(self.counts[pid]["total"], seeds.get(pid, 0))}

        # open items left in archived projects: invisible on every board, counted nowhere
        self.archived_open = {}
        for project_id, sequence in (
            Issue.objects.filter(
                project_id__in=list(self.archived),
                archived_at__isnull=True,
                is_draft=False,
                state__group__in=rules.OPEN_GROUPS,
            )
            .order_by("project_id", "sequence_id")
            .values_list("project_id", "sequence_id")
        ):
            self.archived_open.setdefault(project_id, []).append(sequence)

        self.members = {}
        for row in WorkspaceMember.objects.filter(
            workspace_id__in=list(self.workspaces), is_active=True, member__is_bot=False
        ).values("workspace_id", "member_id", "member__first_name", "member__last_name", "member__display_name"):
            self.members.setdefault(row["workspace_id"], []).append(row)
        if self.scope is None:
            self.accounts = User.objects.filter(is_active=True, is_bot=False).count()
        else:
            self.accounts = len({m["member_id"] for rows in self.members.values() for m in rows})
        self.programs = list(
            Program.objects.filter(workspace_id__in=list(self.workspaces)).values("workspace_id", "code")
        )
        return self

    # ---------------------------------------------------------------- per workspace
    def ws_projects(self, ws_id):
        return [pid for pid, row in self.projects.items() if row["workspace_id"] == ws_id]

    def ws_count(self, ws_id, key):
        return sum((self.counts.get(pid) or {}).get(key, 0) for pid in self.ws_projects(ws_id))

    def person_names(self, ws_id):
        names = []
        for m in self.members.get(ws_id, []):
            first, last = m["member__first_name"] or "", m["member__last_name"] or ""
            names += [first, m["member__display_name"] or "", f"{first} {last}".strip()]
        return names

    def is_starter_workspace(self, ws_id):
        """Has projects with items, and every one of them is only Plane's starter items."""
        busy = [pid for pid in self.ws_projects(ws_id) if (self.counts.get(pid) or {}).get("total")]
        return bool(busy) and all(pid in self.starter for pid in busy)

    def suggested_kind(self, ws_id):
        """(kind, reason). kind is None for the Teams' own workspace while it holds no work: it is
        the PMO's home, and archiving it as an empty template would only confuse the next reader."""
        workspace = self.workspaces[ws_id]
        kind, why = rules.suggest_workspace_kind(
            workspace["name"],
            len(self.ws_projects(ws_id)),
            self.ws_count(ws_id, "total"),
            self.is_starter_workspace(ws_id),
            self.person_names(ws_id),
        )
        if ws_id == self.teams_home and kind == PortfolioKind.TEMPLATE:
            return None, "holds the five Teams (PMO_TEAMS_WORKSPACE): leave it be unless it also holds client work"
        return kind, why

    def standing(self, ws_id):
        """Still a candidate for being the client's portfolio: unclassified, or a portfolio that
        isn't folded into another."""
        profile = self.profiles.get(ws_id)
        return profile is None or (
            profile.kind == PortfolioKind.PORTFOLIO
            and not (profile.merged_into_id and profile.merged_into_id != ws_id)
            and profile.status not in CLOSED
        )

    def clusters(self):
        """Duplicate clusters (rules.duplicate_clusters across the whole instance) that touch the scope."""
        everyone = [(w["id"], w["name"]) for w in self.all_workspaces.values()]
        out = []
        for cluster in rules.duplicate_clusters(everyone):
            if self.scope is not None and not set(cluster["ids"]) & set(self.workspaces):
                continue
            standing = [ws_id for ws_id in cluster["ids"] if self.standing(ws_id)]
            out.append({**cluster, "standing": standing, "settled": len(standing) <= 1})
        return out

    def canonical(self, cluster):
        """The workspace a cluster's duplicates should fold into: the one already a portfolio, else
        the one holding the most open work, then the most projects, then the oldest."""
        ids = cluster["standing"] or cluster["ids"]
        portfolios = [i for i in ids if self.profiles.get(i) and self.profiles[i].kind == PortfolioKind.PORTFOLIO]
        pool = portfolios or ids

        def weight(ws_id):
            created = self.all_workspaces[ws_id]["created_at"]
            return (
                -self.ws_count(ws_id, "open") if ws_id in self.workspaces else 0,
                -len(self.ws_projects(ws_id)) if ws_id in self.workspaces else 0,
                created,
            )

        return min(pool, key=weight)

    def ws_brief(self, ws_id):
        w = self.all_workspaces[ws_id]
        profile = self.profiles.get(ws_id)
        return {
            "slug": w["slug"],
            "name": w["name"],
            "kind": profile.kind if profile else None,
            "merged_into": self.all_workspaces.get(profile.merged_into_id, {}).get("slug")
            if profile and profile.merged_into_id
            else None,
        }

    def project_brief(self, pid, archived=False):
        row = (self.archived if archived else self.projects)[pid]
        workspace = self.all_workspaces[row["workspace_id"]]
        profile = self.project_profiles.get(pid)
        return {
            "workspace": workspace["slug"],
            "identifier": row["identifier"],
            "name": row["name"],
            "kind": profile.kind if profile else None,
            "open": (self.counts.get(pid) or {}).get("open", 0),
        }

    def noise(self, ws_id):
        """Out of the classification lists: starter templates and closed workspaces."""
        profile = self.profiles.get(ws_id)
        return bool(profile and (profile.kind == PortfolioKind.TEMPLATE or profile.status in CLOSED))


# ---------------------------------------------------------------------------------------
# the audit
# ---------------------------------------------------------------------------------------
def audit(workspace_slug=None, today=None):
    """The structural audit as a dict (the command prints it, or dumps it with --json)."""
    ids = scope_ids(workspace_slug)
    facts = Facts(ids, today).load()
    rollup = hierarchy.build_hierarchy(viewer=None, workspace_ids=ids, today=facts.fixed_today)
    return {
        "generated_at": facts.now.isoformat(),
        "today": facts.today.isoformat(),
        "scope": {"workspace": workspace_slug, "workspaces": len(facts.workspaces)},
        "baseline": _baseline(facts, rollup),
        "sprawl": _sprawl(facts),
        "classification": _classification(facts, rollup),
        "gate": _gate(facts, rollup),
        "programs": _programs(rollup),
        "teams": _teams(rollup),
        "archived_open": _archived_open(facts),
    }


def _sum(facts, key, project_ids=None):
    ids = facts.projects if project_ids is None else project_ids
    return sum((facts.counts.get(pid) or {}).get(key, 0) for pid in ids)


def _baseline(facts, rollup):
    """§1, counted the way the audit counted it: every live project, starter boilerplate included.
    "without_noise" is the rollup's own baseline, with templates and closed workspaces left out."""
    keys = ("total", "open", "in_progress", "overdue", "silent", "unassigned_open", "no_due_date_open")
    items = {key: _sum(facts, key) for key in keys}
    items["unassigned_pct"] = rules.completion_pct(items["unassigned_open"], items["open"])
    counted = rollup["baseline"]
    return {
        "workspaces": len(facts.workspaces),
        "projects": len(facts.projects),
        "archived_projects": len(facts.archived),
        "accounts": facts.accounts,
        "teams": counted["teams"],
        "programs": counted["programs"],
        "items": items,
        "estimate_coverage": {
            "open": items["open"],
            "estimated": _sum(facts, "estimated_open"),
            "pct": rules.completion_pct(_sum(facts, "estimated_open"), items["open"]),
        },
        "ad_hoc": {k: rollup["ad_hoc"][k] for k in ("open", "overdue", "total")}
        | {"workspaces": [w["slug"] for w in rollup["ad_hoc"]["workspaces"]]},
        "without_noise": {
            **{k: counted[k] for k in (*keys, "unassigned_pct")},
            "excluded_open": counted["excluded_open"],
        },
    }


def _sprawl(facts):
    """§2: duplicates, starter templates, empty shells, and workspaces named after a person."""
    duplicates = []
    for cluster in facts.clusters():
        duplicates.append(
            {
                "confidence": cluster["confidence"],
                "settled": cluster["settled"],
                "suggested_canonical": None
                if cluster["settled"]
                else facts.all_workspaces[facts.canonical(cluster)]["slug"],
                "workspaces": [facts.ws_brief(ws_id) for ws_id in cluster["ids"]],
            }
        )
    starter_workspaces, starter_projects, empty, personal = [], [], [], []
    for ws_id, w in facts.workspaces.items():
        projects = facts.ws_projects(ws_id)
        profile = facts.profiles.get(ws_id)
        brief = {"slug": w["slug"], "name": w["name"], "kind": profile.kind if profile else None}
        if facts.is_starter_workspace(ws_id):
            starter_workspaces.append({**brief, "projects": len(projects), "open": facts.ws_count(ws_id, "open")})
        else:
            for pid in projects:
                if pid in facts.starter:
                    starter_projects.append(facts.project_brief(pid))
        if ws_id == facts.teams_home and not facts.ws_count(ws_id, "total"):
            pass  # the Teams' home: empty of projects on purpose
        elif not projects:
            empty.append({**brief, "reason": "no projects"})
        elif not facts.ws_count(ws_id, "total"):
            empty.append({**brief, "reason": f"{len(projects)} project{'s' if len(projects) != 1 else ''}, no items"})
        kind, why = facts.suggested_kind(ws_id)
        if kind == PortfolioKind.PERSONAL:
            personal.append(
                {
                    **brief,
                    "reason": why,
                    "members": len(facts.members.get(ws_id, [])),
                    "open": facts.ws_count(ws_id, "open"),
                }
            )
    return {
        "duplicate_clusters": duplicates,
        "starter_workspaces": starter_workspaces,
        "starter_projects": starter_projects,
        "empty_shells": empty,
        "personal_looking": personal,
    }


def _classification(facts, rollup):
    """§3: what isn't placed in the hierarchy yet, and projects that look like admin folders."""
    unclassified_ws = []
    for ws_id, w in facts.workspaces.items():
        if ws_id in facts.profiles:
            continue
        kind, why = facts.suggested_kind(ws_id)
        unclassified_ws.append(
            {
                "slug": w["slug"],
                "name": w["name"],
                "suggested_kind": kind,
                "reason": why,
                "open": facts.ws_count(ws_id, "open"),
            }
        )
    unclassified_projects, folders = [], []
    for pid, row in facts.projects.items():
        kind, why = ("folder", MARKED_FOLDER) if pid in facts.folders else rules.suggest_project_kind(row["name"])
        if kind == "folder":
            folders.append({**facts.project_brief(pid), "reason": why})
        if pid in facts.project_profiles or facts.noise(row["workspace_id"]):
            continue
        unclassified_projects.append({**facts.project_brief(pid), "suggested_kind": kind, "reason": why})
    return {
        "workspaces": rollup["baseline"]["workspaces"],
        "projects": rollup["baseline"]["projects"],
        "unclassified_workspaces": unclassified_ws,
        "unclassified_projects": unclassified_projects,
        "folder_like_projects": folders,
    }


def _gate(facts, rollup):
    """The "No Orphan Work" gate (audit §6.2): how much active work already passes it, and the mode
    each workspace runs in."""
    conformance = rollup["baseline"]["gate_conformance"]
    modes = {"inherit": 0, "off": 0, "guide": 0, "enforce": 0}
    for ws_id in facts.workspaces:
        profile = facts.profiles.get(ws_id)
        modes[profile.work_gate if profile else "inherit"] += 1
    return {
        "default_mode": gate.default_mode(),
        "workspace_modes": modes,
        "active": conformance["active"],
        "passing": conformance["passing"],
        "pct": conformance["pct"],
        "portfolios": [
            {
                "slug": p["slug"],
                "name": p["name"],
                "mode": p["work_gate"],
                "active": p["counts"]["active_work"],
                "passing": p["counts"]["active_passing_gate"],
                "pct": p["gate_conformance_pct"],
            }
            for p in rollup["portfolios"]
        ],
    }


def _programs(rollup):
    entries = [
        {
            "code": g["code"],
            "name": g["name"],
            "workspace": g["workspace"]["slug"],
            "status": g["status"],
            "projects": g["project_count"],
            "anchor_done": (g["progress"]["anchor"] or {}).get("done"),
            "problems": g["problems"],
        }
        for g in rollup["programs"]
    ]
    return {"total": len(entries), "with_problems": sum(1 for g in entries if g["problems"]), "list": entries}


def _teams(rollup):
    """Team coverage (audit §6.1). People over capacity are counted, never listed: the audit is
    about structure, and nobody is ranked."""
    coverage = rollup["team_coverage"]
    return {
        "total": len(rollup["teams"]),
        "workspace": coverage["workspace"],
        "missing_core_teams": coverage["missing_core_teams"],
        "portfolios_without_team": [p["slug"] for p in coverage["portfolios_without_team"]],
        "people_over_capacity": len(coverage["people_over_capacity"]),
        "list": [
            {
                "name": t["name"],
                "lead": (t["lead"] or {}).get("name"),
                "members": len(t["members"]),
                "problems": t["problems"],
            }
            for t in rollup["teams"]
        ],
    }


def _archived_open(facts):
    projects = []
    for pid, sequences in facts.archived_open.items():
        row = facts.archived[pid]
        projects.append(
            {
                **{k: v for k, v in facts.project_brief(pid, archived=True).items() if k != "open"},
                "open": len(sequences),
                "refs": [f"{row['identifier']}-{n}" for n in sequences[:SHOW_REFS]],
            }
        )
    return {"total": sum(p["open"] for p in projects), "projects": projects}


# ---------------------------------------------------------------------------------------
# the draft plan
# ---------------------------------------------------------------------------------------
def suggest(workspace_slug=None, today=None):
    """A DRAFT plan (the apply schema) from what the data looks like. For a person to edit."""
    ids = scope_ids(workspace_slug)
    facts = Facts(ids, today).load()
    portfolios, projects, programs_to_consider, left_out = [], [], [], []
    template_like = set()

    merges = {}
    for cluster in facts.clusters():
        if cluster["settled"]:
            continue
        canonical = facts.canonical(cluster)
        for ws_id in cluster["standing"]:
            if ws_id != canonical and ws_id in facts.workspaces:
                merges[ws_id] = (canonical, cluster["confidence"])

    # The workspaces duplicates fold into come first: a merge needs its target to be a portfolio.
    for canonical in dict.fromkeys(c for c, _ in merges.values()):
        if canonical not in facts.profiles:
            portfolios.append(
                {
                    "workspace": facts.all_workspaces[canonical]["slug"],
                    "kind": PortfolioKind.PORTFOLIO,
                    "_why": "the spelling its duplicates fold into",
                    "_todo": "name the owner (email or display name)",
                }
            )
    canonicals = {c for c, _ in merges.values()}
    for ws_id, w in facts.workspaces.items():
        if ws_id in merges:
            canonical, confidence = merges[ws_id]
            entry = {
                "workspace": w["slug"],
                "merged_into": facts.all_workspaces[canonical]["slug"],
                "_why": f"looks like the same client as {facts.all_workspaces[canonical]['name']} "
                f"({'same name' if confidence == 'same_name' else 'similar name'})",
            }
            if confidence != "same_name":
                entry["_check"] = "the names are only similar: confirm it's the same client before folding it in"
            portfolios.append(entry)
            continue
        if ws_id in facts.profiles or ws_id in canonicals:
            continue
        kind, why = facts.suggested_kind(ws_id)
        if kind is None:
            left_out.append({"workspace": w["slug"], "_why": why})
            continue
        entry = {"workspace": w["slug"], "kind": kind, "_why": why}
        if kind == PortfolioKind.TEMPLATE:
            entry["status"] = PortfolioStatus.ARCHIVED
            template_like.add(ws_id)
        elif kind == PortfolioKind.PORTFOLIO:
            entry["_todo"] = "name the owner (email or display name)"
        elif kind == PortfolioKind.PERSONAL:
            shared = len(facts.members.get(ws_id, []))
            if shared > 1 or facts.ws_count(ws_id, "open"):
                entry["_check"] = (
                    f"{shared} member{'s' if shared != 1 else ''} and {facts.ws_count(ws_id, 'open')} open items: "
                    "shared client work here belongs in that client's Portfolio"
                )
        portfolios.append(entry)

    for pid, row in facts.projects.items():
        ws_id = row["workspace_id"]
        if ws_id in template_like or facts.noise(ws_id):
            continue
        workspace = facts.all_workspaces[ws_id]
        counts = facts.counts.get(pid) or {}
        if pid in facts.starter and not facts.is_starter_workspace(ws_id):
            projects.append(
                {
                    "workspace": workspace["slug"],
                    "project": row["identifier"],
                    "archive": True,
                    "force": True,
                    "_why": f"only Plane's starter items ({counts.get('open', 0)} open): boilerplate",
                    "_check": "remove force if anyone actually uses these items",
                }
            )
            continue
        marked = pid in facts.folders
        if pid in facts.project_profiles and not marked:
            continue
        # Fork addition: an "An admin folder" answer is a person's word, and outranks a guess from the name.
        kind, why = ("folder", MARKED_FOLDER) if marked else rules.suggest_project_kind(row["name"])
        entry = {
            "workspace": workspace["slug"],
            "project": row["identifier"],
            "kind": kind,
            "_name": row["name"],
            "_why": why,
        }
        if kind == "folder" and counts.get("open"):
            entry["_check"] = (
                f"{counts['open']} open items inside: move or close them first. Archiving is refused while it "
                'holds open work, unless you add "force": true.'
            )
        elif kind == "project":
            todo = [] if row["project_lead_id"] else ["lead"]
            todo += ["start_date", "target_date", "deliverable"]
            entry["_todo"] = "add " + rules.join_words(todo)
        elif not row["project_lead_id"]:
            entry["_todo"] = "add a lead"
        projects.append(entry)

    # Projects already sharing a "[CODE] " prefix are a program somebody has in their head.
    existing = {(p["workspace_id"], p["code"].upper()) for p in facts.programs}
    grouped = {}
    for pid, row in facts.projects.items():
        match = PREFIX_RE.match(row["name"] or "")
        if not match or not _reads_as_code(match.group(1)):
            continue
        code = re.sub(r"[^A-Z0-9]", "", match.group(1).upper())
        home = facts.profiles.get(row["workspace_id"])
        ws_id = home.merged_into_id if home and home.merged_into_id else row["workspace_id"]
        if code and (ws_id, code) not in existing:
            grouped.setdefault((ws_id, code), []).append(row)
    for (ws_id, code), rows in sorted(grouped.items(), key=lambda kv: kv[0][1]):
        if len(rows) < 2 or ws_id not in facts.all_workspaces:
            continue
        programs_to_consider.append(
            {
                "workspace": facts.all_workspaces[ws_id]["slug"],
                "code": code,
                "projects": [r["identifier"] for r in rows],
                "_why": f'{len(rows)} projects already share the "[{code}]" prefix',
                "_todo": "add name, outcome, outcome_metric, owner, target_date, lead_project and anchor, then move "
                "this into programs",
            }
        )

    teams, teams_note = _missing_teams()
    return {
        "_draft": (
            f"Suggestions from pmo_hierarchy suggest on {facts.today.isoformat()}, for a person to check. Every entry "
            "is a guess from names and counts: edit what's wrong, delete what you don't want, fill in each _todo, "
            "then dry-run it with: manage.py pmo_hierarchy apply <file> --actor <you>. Keys starting with _ are "
            "notes and are ignored. Keep this file out of the repository."
        ),
        "portfolios": portfolios,
        "projects": projects,
        "programs": [],
        "_programs_to_consider": programs_to_consider,
        "teams": teams if teams_note is None else [],
        **({"_teams_to_create": teams, "_teams_note": teams_note} if teams_note else {}),
        **({"_left_out": left_out} if left_out else {}),
        "decisions": [],
    }


def _missing_teams():
    """The five core teams (audit §6.1) not created yet, as plan entries. When the teams workspace
    itself is missing they are set aside with a note, so the draft still dry-runs as it is."""
    slug = getattr(settings, "PMO_TEAMS_WORKSPACE", "pmo")
    workspace = Workspace.objects.filter(slug=slug).first()
    names = set()
    if workspace:
        names = {
            hierarchy.core_team_key(n) for n in Team.objects.filter(workspace=workspace).values_list("name", flat=True)
        }
    teams = [
        {"name": label, "_todo": "add the lead and members (email or display name)"}
        for key, label in hierarchy.CORE_TEAMS
        if key not in names
    ]
    if workspace is None and teams:
        return teams, (
            f'The teams live in the "{slug}" workspace (PMO_TEAMS_WORKSPACE), which doesn\'t exist yet: create it in '
            "Plane, then move these into teams."
        )
    return teams, None
