# Fork addition: the PMO's first-principles hierarchy and the guide that keeps it true.
#
#   rules.py      pure rules, no database: the gate criteria, each layer's checks, duplicate
#                 and starter-template detection. Everything else asks these.
#   gate.py       the "No Orphan Work" entry gate: which mode a workspace is in, what an item
#                 would look like after a change, the safe auto-fixes, and the hard refusal.
#   guide.py      nudges: raising, resolving and acting on them (the buttons).
#   signals.py    hooks the moments people act — an item starts, joins a cycle, a project or
#                 workspace is created — on every write path, not just one form.
#   hierarchy.py  the Portfolio → Program → Project/Desk → Cycle → Work Item rollup the three
#                 review meetings run from.
#   steward.py    the daily pass that finds gaps nobody acted on and asks their owner.
#
# Models are in plane/db/models/pmo.py. Operator docs: deploy/pmo-hierarchy/README.md.
