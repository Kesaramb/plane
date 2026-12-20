# Fork addition: the dashboard's read-only SQL extract (deploy/pmo-hierarchy/extract_hierarchy.sql)
# runs against the real schema and agrees with the live rollup on the numbers both report.
import datetime
from pathlib import Path

import pytest
from django.db import connection
from django.utils import timezone

from plane.db.models import CycleIssue, Project
from plane.pmo import hierarchy
from plane.tests.unit.pmo import hierarchy_world as w

SQL = Path(__file__).resolve().parents[6] / "deploy" / "pmo-hierarchy" / "extract_hierarchy.sql"
DAY = datetime.timedelta(days=1)


def run_extract():
    """The file's single SELECT, without its own BEGIN/COMMIT (the test already runs in a transaction)."""
    lines = [
        line for line in SQL.read_text().splitlines() if line.strip() not in ("BEGIN TRANSACTION READ ONLY;", "COMMIT;")
    ]
    with connection.cursor() as cursor:
        cursor.execute("\n".join(lines))
        names = [col[0] for col in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]


@pytest.fixture(autouse=True)
def quiet():
    with w.Quiet() as q:
        yield q


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.skipif(not SQL.exists(), reason="deploy/ is not shipped with the API image")
def test_extract_matches_the_rollup():
    today = timezone.localdate()
    alex = w.person("alex", "Alex")
    acme = w.space(alex, "acme", "Acme", owner=alex)
    duplicate = w.space(alex, "acme-2", "Acme 2", merged_into=acme)
    w.space(alex, "empty", "Empty", kind=None)
    booking = w.project(acme, "Booking", "BOOK", lead=alex)
    listing = w.project(duplicate, "Listing", "LIST", lead=alex)
    desk = w.project(acme, "Weekly Desk", "DESK", lead=alex, kind="ops")
    anchor = w.item(booking, "Outcome", group="completed", owners=[alex])
    w.item(booking, "Late", owners=[alex], due=today - DAY)
    w.item(booking, "Stalled", group="started", owners=[alex], due=today, silent_days=6)
    in_cycle = w.item(listing, "Planned", owners=[alex])
    cycle = w.cycle(listing, alex, today - DAY, today + 7 * DAY, "BL-S1")
    CycleIssue.objects.create(cycle=cycle, issue=in_cycle, project=listing, workspace=duplicate)
    w.item(desk, "Post")
    program = w.program(acme, "BL", [booking, listing], lead_project=booking, anchor=anchor, owner=alex)
    shelf = w.project(acme, "Shelf", "SHF", lead=alex)
    Project.objects.filter(pk=shelf.pk).update(archived_at=timezone.now())

    rows = run_extract()
    by_project = {r["project_identifier"]: r for r in rows if r["project_id"]}

    assert {r["workspace_slug"] for r in rows if r["project_id"] is None} == {"empty"}
    assert by_project["LIST"]["portfolio_slug"] == "acme"  # the folded duplicate rolls up to Acme
    assert by_project["LIST"]["merged_into_slug"] == "acme"
    assert by_project["BOOK"]["is_lead_project"] is True and by_project["LIST"]["is_lead_project"] is False
    assert by_project["BOOK"]["program_code"] == "BL" and by_project["LIST"]["program_id"] == program.id
    assert by_project["BOOK"]["anchor_ref"] == f"BOOK-{anchor.sequence_id}"
    assert by_project["BOOK"]["anchor_done"] is True
    assert by_project["DESK"]["project_kind"] == "ops" and by_project["DESK"]["program_id"] is None
    assert by_project["LIST"]["current_cycle_name"] == "BL-S1"
    assert by_project["SHF"]["project_archived"] is True

    live = {p["identifier"]: p for p in hierarchy.build_hierarchy()["projects"]}
    for ident in ("BOOK", "LIST", "DESK"):
        counts = live[ident]["counts"]
        row = by_project[ident]
        for key in ("total", "open", "in_progress", "completed", "overdue", "silent", "unassigned_open"):
            assert row[f"items_{key}"] == counts[key], (ident, key)
        assert row["items_no_due_date_open"] == counts["no_due_date_open"]
        assert row["items_active"] == counts["active_work"]
        assert row["items_active_passing"] == counts["active_passing_gate"]
