# Fork addition: the PMO's first-principles hierarchy and the guide that keeps it true.
#
#   rules.py            pure rules, no database: the gate criteria, where work may sit, each
#                       layer's checks, duplicate and starter-template detection, the calendar
#                       (a project's own timezone, else PMO_TIME_ZONE). Everything else asks these.
#   gate.py             the "No Orphan Work" entry gate: which mode a workspace is in (off by
#                       default; guide or enforce once it opts in), what an item would look like
#                       after a change, the safe auto-fixes, and the hard refusal.
#   routing.py          who hears about a gap the person doing the work can't fix (where the work
#                       sits): the Program Lead, the Portfolio owner, or a workspace admin.
#   guide.py            nudges: raising, resolving and acting on them (the buttons).
#   signals.py          hooks the moments people act — an item starts, joins a cycle, a project or
#                       workspace is created — on every write path, not just one form.
#   steward.py          the daily pass that finds gaps nobody acted on and asks their owner.
#   steward_actions.py  the steward's own cards and buttons: a finite project past its end date,
#                       the five core teams, and work still under way in a paused portfolio or
#                       program (one card per pause, "Let them finish").
#   hierarchy.py        the Portfolio → Program → Project/Desk → Cycle → Work Item rollup the
#                       three review meetings run from, and who may see which part of it.
#   decisions.py        recording the meetings' decisions (pause, kill, retarget, …) and applying
#                       them.
#   audit.py            the structural audit and the draft plan (pmo_hierarchy audit / suggest).
#   plan.py             applying a reviewed plan file (pmo_hierarchy apply).
#
# Models are in plane/db/models/pmo.py. Operator docs: deploy/pmo-hierarchy/README.md.
