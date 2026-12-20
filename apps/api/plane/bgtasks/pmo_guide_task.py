# Fork addition: the PMO guide's worker tasks.
#
#   pmo_guide    one moment (an item started, edited, put in a cycle; a project or workspace
#                created), run a few seconds after the write that caused it (pmo/guide.later).
#   pmo_steward  the daily pass that asks about gaps nobody acted on (pmo/steward.py).
#
# Listed in CELERY_IMPORTS: autodiscover_tasks() only finds modules named tasks.py, and a
# worker that never imported this module would receive the message and silently drop it.
from celery import shared_task


@shared_task(ignore_result=True)
def pmo_guide(name, *args):
    from plane.pmo import guide

    guide.run_moment(name, *args)


@shared_task(ignore_result=True)
def pmo_steward():
    from plane.pmo import steward

    return steward.run()
