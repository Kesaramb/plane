-- Fork addition: a read-only extract of the PMO hierarchy for the dashboard extractor.
--
--   psql "$DATABASE_URL" -X -q -A -F $'\t' -P footer=off -f extract_hierarchy.sql > hierarchy.tsv
--
-- Plane has workspaces, projects, cycles and work items, but no Portfolio or Program. This fork
-- keeps those layers as typed facts in side tables (pmo_portfolio_profiles, pmo_programs,
-- pmo_program_projects, pmo_project_profiles; see apps/api/plane/db/models/pmo.py), so a
-- dashboard can roll work up Portfolio → Program → Project / Ops Desk → Cycle → Work Item
-- without parsing names. This file joins them to Plane's own tables. It only reads: it runs in
-- a READ ONLY transaction and changes nothing.
--
-- The live rollup (GET /api/pmo/hierarchy/, apps/api/plane/pmo/hierarchy.py) applies the
-- audit's rules on top of the same facts; this extract gives the raw facts for a dashboard that
-- wants to do its own aggregation.
--
-- ONE ROW per project (archived ones flagged in project_archived), plus one row with empty project
-- columns for each workspace that has no projects, so every workspace appears. Deleted rows are
-- never included.
--
-- Items are counted the way Plane's board and the PMO entry gate count them: not deleted, not
-- archived, not drafts, not in triage. An item's "owner" is a live assignee who is an active member
-- (role Member or Admin) of its project — an assignee who left the project owns nothing.
--
-- OUTPUT COLUMNS
--   workspace_id, workspace_slug, workspace_name
--   workspace_kind           portfolio | personal | intake | template; empty = not classified yet
--   workspace_status         active | paused | killed | archived; empty = not classified yet
--   merged_into_slug         the canonical portfolio this workspace (a duplicate) is folded into
--   portfolio_slug           the Portfolio this workspace's work rolls up to: its own slug when it is
--                            a portfolio, the canonical one's when it is a folded duplicate, empty
--                            for personal / intake / template / unclassified workspaces
--   portfolio_owner          display name of the Portfolio owner
--   portfolio_last_reviewed_at  when the weekly Portfolio Review last recorded a decision on it
--   work_gate                the "No Orphan Work" gate mode: inherit | off | guide | enforce
--   project_id, project_identifier, project_name
--   project_archived         true when Plane has archived the project (its open items are invisible
--                            to every board: worth closing or moving)
--   project_kind             project (finite) | ops (a recurring desk, never in completion %);
--                            empty = not classified yet
--   project_lead             display name of the project's single owner (Plane's project lead)
--   project_start_date, project_target_date, project_deliverable   the finite project's dates and
--                            what has to exist for it to be done
--   program_id, program_code, program_name
--   program_status           active | paused | done | cancelled
--   program_owner            display name of the Program Lead
--   program_outcome_metric   what proves the program's shared outcome happened
--   program_target_date
--   is_lead_project          true for the program's lead project (the one holding the anchor)
--   anchor_ref               the program's anchor item, e.g. BOOK-12: the single item that tracks the
--                            outcome itself; program progress is its state, not tasks closed
--   anchor_name, anchor_state_group (backlog | unstarted | started | completed | cancelled)
--   anchor_done              true when the anchor item is completed
--   current_cycle_name, current_cycle_start, current_cycle_end   the project's running cycle (UTC
--                            timestamps); programs keep these on the same dates, named <CODE>-S<n>
--   items_total              every countable item in the project
--   items_open               backlog + unstarted + started
--   items_in_progress        started
--   items_completed, items_cancelled
--   items_overdue            open, with a due date before today
--   items_silent             started, and not updated for 5 days or more
--   items_unassigned_open    open, with no owner
--   items_no_due_date_open   open, with no due date
--   items_active             in progress or in a running / upcoming cycle: "active work"
--   items_active_passing     active work with exactly one owner and a due date (the gate's
--                            ownership half; where the item sits is in the workspace columns)
BEGIN TRANSACTION READ ONLY;

WITH profile AS (
    SELECT workspace_id, kind, status, merged_into_id, owner_id, work_gate, last_reviewed_at
    FROM pmo_portfolio_profiles
    WHERE deleted_at IS NULL
),
countable AS (
    SELECT i.id, i.project_id, s."group" AS state_group, i.target_date, i.updated_at
    FROM issues i
    JOIN states s ON s.id = i.state_id
    WHERE i.deleted_at IS NULL
      AND i.archived_at IS NULL
      AND i.is_draft = FALSE
      AND s."group" <> 'triage'
),
owners AS (
    SELECT ia.issue_id, COUNT(*) AS n
    FROM issue_assignees ia
    JOIN project_members pm
      ON pm.project_id = ia.project_id
     AND pm.member_id = ia.assignee_id
     AND pm.is_active
     AND pm.role >= 15
     AND pm.deleted_at IS NULL
    WHERE ia.deleted_at IS NULL
    GROUP BY ia.issue_id
),
in_live_cycle AS (
    SELECT DISTINCT ci.issue_id
    FROM cycle_issues ci
    JOIN cycles c ON c.id = ci.cycle_id
    WHERE ci.deleted_at IS NULL
      AND c.deleted_at IS NULL
      AND c.archived_at IS NULL
      AND c.end_date >= now()
),
counts AS (
    SELECT
        ci.project_id,
        COUNT(*) AS items_total,
        COUNT(*) FILTER (WHERE ci.state_group IN ('backlog', 'unstarted', 'started')) AS items_open,
        COUNT(*) FILTER (WHERE ci.state_group = 'started') AS items_in_progress,
        COUNT(*) FILTER (WHERE ci.state_group = 'completed') AS items_completed,
        COUNT(*) FILTER (WHERE ci.state_group = 'cancelled') AS items_cancelled,
        COUNT(*) FILTER (
            WHERE ci.state_group IN ('backlog', 'unstarted', 'started') AND ci.target_date < CURRENT_DATE
        ) AS items_overdue,
        COUNT(*) FILTER (
            WHERE ci.state_group = 'started' AND ci.updated_at < now() - INTERVAL '5 days'
        ) AS items_silent,
        COUNT(*) FILTER (
            WHERE ci.state_group IN ('backlog', 'unstarted', 'started') AND COALESCE(o.n, 0) = 0
        ) AS items_unassigned_open,
        COUNT(*) FILTER (
            WHERE ci.state_group IN ('backlog', 'unstarted', 'started') AND ci.target_date IS NULL
        ) AS items_no_due_date_open,
        COUNT(*) FILTER (
            WHERE ci.state_group IN ('backlog', 'unstarted', 'started')
              AND (ci.state_group = 'started' OR lc.issue_id IS NOT NULL)
        ) AS items_active,
        COUNT(*) FILTER (
            WHERE ci.state_group IN ('backlog', 'unstarted', 'started')
              AND (ci.state_group = 'started' OR lc.issue_id IS NOT NULL)
              AND COALESCE(o.n, 0) = 1
              AND ci.target_date IS NOT NULL
        ) AS items_active_passing
    FROM countable ci
    LEFT JOIN owners o ON o.issue_id = ci.id
    LEFT JOIN in_live_cycle lc ON lc.issue_id = ci.id
    GROUP BY ci.project_id
),
membership AS (
    SELECT pp.project_id, g.*
    FROM pmo_program_projects pp
    JOIN pmo_programs g ON g.id = pp.program_id AND g.deleted_at IS NULL
    WHERE pp.deleted_at IS NULL
)
SELECT
    w.id AS workspace_id,
    w.slug AS workspace_slug,
    w.name AS workspace_name,
    wp.kind AS workspace_kind,
    wp.status AS workspace_status,
    mw.slug AS merged_into_slug,
    CASE
        WHEN wp.merged_into_id IS NOT NULL AND wp.merged_into_id <> w.id
            THEN CASE WHEN tp.kind = 'portfolio' THEN mw.slug END
        WHEN wp.kind = 'portfolio' THEN w.slug
    END AS portfolio_slug,
    po.display_name AS portfolio_owner,
    wp.last_reviewed_at AS portfolio_last_reviewed_at,
    wp.work_gate,
    p.id AS project_id,
    p.identifier AS project_identifier,
    p.name AS project_name,
    (p.archived_at IS NOT NULL) AS project_archived,
    jp.kind AS project_kind,
    pl.display_name AS project_lead,
    jp.start_date AS project_start_date,
    jp.target_date AS project_target_date,
    jp.deliverable AS project_deliverable,
    g.id AS program_id,
    g.code AS program_code,
    g.name AS program_name,
    g.status AS program_status,
    gl.display_name AS program_owner,
    g.outcome_metric AS program_outcome_metric,
    g.target_date AS program_target_date,
    (g.lead_project_id IS NOT NULL AND g.lead_project_id = p.id) AS is_lead_project,
    CASE WHEN a.id IS NOT NULL THEN ap.identifier || '-' || a.sequence_id END AS anchor_ref,
    a.name AS anchor_name,
    ast."group" AS anchor_state_group,
    (ast."group" = 'completed') AS anchor_done,
    cc.name AS current_cycle_name,
    cc.start_date AS current_cycle_start,
    cc.end_date AS current_cycle_end,
    COALESCE(c.items_total, 0) AS items_total,
    COALESCE(c.items_open, 0) AS items_open,
    COALESCE(c.items_in_progress, 0) AS items_in_progress,
    COALESCE(c.items_completed, 0) AS items_completed,
    COALESCE(c.items_cancelled, 0) AS items_cancelled,
    COALESCE(c.items_overdue, 0) AS items_overdue,
    COALESCE(c.items_silent, 0) AS items_silent,
    COALESCE(c.items_unassigned_open, 0) AS items_unassigned_open,
    COALESCE(c.items_no_due_date_open, 0) AS items_no_due_date_open,
    COALESCE(c.items_active, 0) AS items_active,
    COALESCE(c.items_active_passing, 0) AS items_active_passing
FROM workspaces w
LEFT JOIN profile wp ON wp.workspace_id = w.id
LEFT JOIN profile tp ON tp.workspace_id = wp.merged_into_id
LEFT JOIN workspaces mw ON mw.id = wp.merged_into_id AND mw.deleted_at IS NULL
LEFT JOIN users po ON po.id = wp.owner_id
LEFT JOIN projects p ON p.workspace_id = w.id AND p.deleted_at IS NULL
LEFT JOIN pmo_project_profiles jp ON jp.project_id = p.id AND jp.deleted_at IS NULL
LEFT JOIN users pl ON pl.id = p.project_lead_id
LEFT JOIN membership g ON g.project_id = p.id
LEFT JOIN users gl ON gl.id = g.owner_id
LEFT JOIN issues a ON a.id = g.anchor_issue_id AND a.deleted_at IS NULL
LEFT JOIN states ast ON ast.id = a.state_id
LEFT JOIN projects ap ON ap.id = a.project_id
LEFT JOIN LATERAL (
    SELECT cy.name, cy.start_date, cy.end_date
    FROM cycles cy
    WHERE cy.project_id = p.id
      AND cy.deleted_at IS NULL
      AND cy.archived_at IS NULL
      AND cy.start_date <= now()
      AND cy.end_date >= now()
    ORDER BY cy.start_date
    LIMIT 1
) cc ON TRUE
LEFT JOIN counts c ON c.project_id = p.id
WHERE w.deleted_at IS NULL
ORDER BY w.name, w.slug, p.name;

COMMIT;
