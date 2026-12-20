# Fork addition: the operator's command for the PMO hierarchy (deploy/pmo-hierarchy/README.md).
#
#   python manage.py pmo_hierarchy audit   [--workspace <slug>] [--json]
#       Recompute the structural audit from live data: the baseline, sprawl, what isn't
#       classified yet, the entry gate, programs, teams, and open work in archived projects.
#
#   python manage.py pmo_hierarchy suggest [--workspace <slug>] > plan.json
#       Print a DRAFT plan from the audit's findings, for a person to edit. Keep it out of the
#       repository: it names real clients and people.
#
#   python manage.py pmo_hierarchy apply plan.json --actor <email> [--commit] [--json]
#       Dry run by default: prints every change it would make and saves nothing. --commit makes
#       them. Applying the same plan twice changes nothing the second time.
#
# The work is in plane/pmo/audit.py and plane/pmo/plan.py; this file parses arguments and prints.
import json

from django.core.management.base import BaseCommand, CommandError

SECTION_TITLES = {
    "portfolios": "Portfolios",
    "projects": "Projects and ops desks",
    "programs": "Programs",
    "teams": "Teams",
    "decisions": "Decisions",
}
SHOW = 12


class Command(BaseCommand):
    help = "Audit the PMO hierarchy, draft a plan from it, or apply a plan (dry run unless --commit)."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True, metavar="{audit,suggest,apply}")

        audit = sub.add_parser("audit", help="Recompute the structural audit from live data.")
        audit.add_argument("--workspace", help="Only this workspace (and the duplicates folded into it).")
        audit.add_argument("--json", action="store_true", help="Print JSON instead of text.")

        suggest = sub.add_parser("suggest", help="Print a DRAFT plan (JSON) for a person to edit.")
        suggest.add_argument("--workspace", help="Only this workspace (and the duplicates folded into it).")

        apply = sub.add_parser("apply", help="Apply a plan. A dry run unless --commit.")
        apply.add_argument("plan", help="Path to the plan JSON file.")
        apply.add_argument("--actor", required=True, help="Who is applying it (email or display name).")
        apply.add_argument("--commit", action="store_true", help="Save the changes (default: dry run).")
        apply.add_argument("--json", action="store_true", help="Print the report as JSON.")

    def handle(self, *args, **options):
        from plane.pmo.plan import PlanError

        try:
            return getattr(self, f"_{options['action']}")(options)
        except PlanError as exc:
            raise CommandError(str(exc))

    # ------------------------------------------------------------------ audit
    def _audit(self, options):
        from plane.pmo import audit

        report = audit.audit(options.get("workspace"))
        if options.get("json"):
            self.stdout.write(json.dumps(report, indent=2, default=str))
            return
        for line in render_audit(report):
            self.stdout.write(line)

    # ---------------------------------------------------------------- suggest
    def _suggest(self, options):
        from plane.pmo import audit

        self.stdout.write(json.dumps(audit.suggest(options.get("workspace")), indent=2, ensure_ascii=False))

    # ------------------------------------------------------------------ apply
    def _apply(self, options):
        from plane.pmo import plan

        data = plan.load(options["plan"])
        actor = plan.find_person(options["actor"])
        report = plan.Plan(data, actor, commit=options.get("commit", False)).run()
        if options.get("json"):
            self.stdout.write(json.dumps(report, indent=2, default=str))
        else:
            for line in render_apply(report, options["plan"]):
                self.stdout.write(line)
        if report["errors"]:
            raise CommandError(
                f"The plan has {len(report['errors'])} problem{'s' if len(report['errors']) != 1 else ''}; "
                "nothing was saved. Fix them and run it again."
            )


# ---------------------------------------------------------------------------------------
# text rendering
# ---------------------------------------------------------------------------------------
def _n(value):
    return f"{value:,}" if isinstance(value, int) else "—" if value is None else str(value)


def _pct(value):
    return "—" if value is None else f"{value}%"


def _capped(rows, render, show=SHOW):
    lines = [render(row) for row in rows[:show]]
    if len(rows) > show:
        lines.append(f"     …and {len(rows) - show} more (--json lists them all)")
    return lines


def render_audit(r):
    b = r["baseline"]
    items = b["items"]
    where = f"workspace {r['scope']['workspace']}" if r["scope"]["workspace"] else "all workspaces"
    out = [f"PMO structural audit · {r['today']} · {where}", ""]

    out.append("1. Baseline")
    out.append(
        f"   Workspaces {_n(b['workspaces'])} · Projects {_n(b['projects'])} "
        f"({_n(b['archived_projects'])} archived) · Accounts {_n(b['accounts'])} · Teams {_n(b['teams'])} "
        f"· Programs {_n(b['programs'])}"
    )
    out.append(
        f"   Work items {_n(items['total'])} · open {_n(items['open'])} · in progress {_n(items['in_progress'])} "
        f"· overdue {_n(items['overdue'])} · silent 5+ days {_n(items['silent'])}"
    )
    out.append(
        f"   Unassigned open {_n(items['unassigned_open'])} ({_pct(items['unassigned_pct'])}) · open without a due "
        f"date {_n(items['no_due_date_open'])} · open with an estimate {_pct(b['estimate_coverage']['pct'])}"
    )
    ad_hoc = b["ad_hoc"]
    out.append(
        f"   Ad-hoc intake: {_n(ad_hoc['open'])} open · {_n(ad_hoc['overdue'])} overdue · {_n(ad_hoc['total'])} total"
    )
    clean = b["without_noise"]
    out.append(
        f"   Without starter templates and closed workspaces: open {_n(clean['open'])} · overdue "
        f"{_n(clean['overdue'])} · unassigned {_n(clean['unassigned_open'])} ({_pct(clean['unassigned_pct'])})"
    )

    s = r["sprawl"]
    out += ["", "2. Sprawl"]
    open_clusters = [c for c in s["duplicate_clusters"] if not c["settled"]]
    out.append(
        f"   Duplicate portfolios: {len(s['duplicate_clusters'])} cluster(s), {len(open_clusters)} still to settle"
    )
    out += _capped(
        open_clusters,
        lambda c: "     {}: {} → fold into {}".format(
            "same name" if c["confidence"] == "same_name" else "similar  ",
            ", ".join(f"{w['name']} ({w['slug']})" for w in c["workspaces"]),
            c["suggested_canonical"],
        ),
    )
    out.append(f"   Starter-template workspaces (only Plane's seed items): {len(s['starter_workspaces'])}")
    out += _capped(s["starter_workspaces"], lambda w: f"     {w['name']} ({w['slug']}): {w['open']} open seed items")
    if s["starter_projects"]:
        out.append(f"   Starter projects left inside real workspaces: {len(s['starter_projects'])}")
        out += _capped(s["starter_projects"], lambda p: f"     {p['workspace']}/{p['identifier']} {p['name']}")
    out.append(f"   Empty shells: {len(s['empty_shells'])}")
    out += _capped(s["empty_shells"], lambda w: f"     {w['name']} ({w['slug']}): {w['reason']}")
    out.append(f"   Named after a person: {len(s['personal_looking'])}")
    out += _capped(
        s["personal_looking"],
        lambda w: (
            f"     {w['name']} ({w['slug']}): {w['members']} member(s), {w['open']} open"
            + (f" · classified {w['kind']}" if w["kind"] else "")
        ),
    )

    c = r["classification"]
    wk, pk = c["workspaces"], c["projects"]
    out += ["", "3. Classification"]
    out.append(
        f"   Workspaces: {wk['portfolio']} portfolio · {wk['personal']} personal · {wk['intake']} intake · "
        f"{wk['template']} template · {wk['unclassified']} unclassified · {wk['merged']} folded in · "
        f"{wk['closed']} closed"
    )
    out.append(f"   Projects: {pk['project']} finite · {pk['ops']} ops desks · {pk['unclassified']} unclassified")
    out.append(f"   Unclassified workspaces: {len(c['unclassified_workspaces'])}")
    out += _capped(
        c["unclassified_workspaces"],
        lambda w: f"     {w['name']} ({w['slug']}): looks {w['suggested_kind']} — {w['reason']}",
    )
    out.append(f"   Projects that look like admin folders: {len(c['folder_like_projects'])}")
    out += _capped(
        c["folder_like_projects"],
        lambda p: (
            f"     {p['workspace']}/{p['identifier']} {p['name']}: {p['open']} open"
            + (f" · classified {p['kind']}" if p["kind"] else "")
        ),
    )
    out.append(f"   Unclassified projects: {len(c['unclassified_projects'])} (--json lists them with a suggestion)")

    g = r["gate"]
    out += ["", '4. "No Orphan Work" entry gate']
    out.append(
        f"   Active work passing: {_n(g['passing'])} of {_n(g['active'])} ({_pct(g['pct'])}) · instance default "
        f"{g['default_mode']} · workspaces: "
        + ", ".join(f"{n} {mode}" for mode, n in g["workspace_modes"].items() if n)
    )
    out += _capped(
        g["portfolios"],
        lambda p: f"     {p['name']} ({p['slug']}, {p['mode']}): {p['passing']} of {p['active']} ({_pct(p['pct'])})",
    )

    p = r["programs"]
    out += ["", "5. Programs"]
    out.append(f"   {p['total']} program(s), {p['with_problems']} with something to fix")
    out += _capped(
        p["list"],
        lambda g: (
            f"     [{g['code']}] {g['name']} ({g['workspace']}, {g['status']}): "
            + ("sound" if not g["problems"] else "; ".join(x["text"] for x in g["problems"][:3]))
        ),
    )

    t = r["teams"]
    out += ["", "6. Teams"]
    out.append(f"   {t['total']} team(s) in the {t['workspace']} workspace")
    if t["missing_core_teams"]:
        out.append(f"   Core teams still to create: {', '.join(t['missing_core_teams'])}")
    if t["portfolios_without_team"]:
        out.append(f"   Portfolios no team member works in: {', '.join(t['portfolios_without_team'])}")
    if t["people_over_capacity"]:
        out.append(
            f"   {t['people_over_capacity']} person(s) have more hours due this week than the 8h-a-day budget: "
            "rebalance in the Portfolio Review"
        )
    out += _capped(
        [team for team in t["list"] if team["problems"]],
        lambda team: f"     {team['name']}: " + "; ".join(x["text"] for x in team["problems"]),
    )

    a = r["archived_open"]
    out += ["", "7. Open work inside archived projects"]
    out.append(f"   {a['total']} open item(s) that no board shows")
    out += _capped(
        a["projects"],
        lambda x: (
            f"     {x['workspace']}/{x['identifier']} {x['name']}: {x['open']} open ({', '.join(x['refs'])}"
            + (" …" if x["open"] > len(x["refs"]) else "")
            + ")"
        ),
    )
    out += [
        "",
        "Next: manage.py pmo_hierarchy suggest > plan.json, edit it (privately), then "
        "manage.py pmo_hierarchy apply plan.json --actor <you> to see what it would do.",
    ]
    return out


def render_apply(r, path):
    mode = "COMMITTED" if r["committed"] else "DRY RUN — nothing was saved"
    out = [f"PMO hierarchy plan {path} · {mode}", f"Acting as {r['actor']['name']} <{r['actor']['email']}>"]
    if r["errors"]:
        out += ["", "Problems (nothing was saved):"]
        out += [f"  {e}" for e in r["errors"]]
        return out
    for section, title in SECTION_TITLES.items():
        changes = [c for c in r["changes"] if c["section"] == section]
        refused = [c for c in r["refused"] if c["section"] == section]
        same = [c for c in r["unchanged"] if c["section"] == section]
        if not (changes or refused or same):
            continue
        out += ["", title]
        out += [f"  {c['target']}: {c['text']}" for c in changes]
        out += [f"  {c['target']}: NOT DONE — {c['text']}" for c in refused]
        if same:
            out.append(f"  unchanged: {', '.join(c['target'] for c in same)}")
    if r["notes"]:
        out += ["", "Notes"]
        out += [f"  {n['target']}: {n['text']}" for n in r["notes"]]
    s = r["summary"]
    tail = "Saved." if r["committed"] else "Dry run: rolled back. Add --commit to make these changes."
    out += [
        "",
        f"{s['changes']} change(s), {s['unchanged']} unchanged, {s['refused']} not done. {tail}",
    ]
    return out
