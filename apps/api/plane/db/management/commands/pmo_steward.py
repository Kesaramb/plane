# Fork addition: run the PMO steward once, by hand (plane/pmo/steward.py).
#
#   python manage.py pmo_steward                 ask about today's gaps now, print the summary
#   python manage.py pmo_steward --dry-run       print what it would raise and post; change nothing
#   python manage.py pmo_steward --cap 3         at most 3 new nudges per person today, counting
#                                                cards already raised since midnight (PMO calendar)
#   python manage.py pmo_steward --today 2027-01-04 --dry-run
#                                                measure "overdue" against another day (to preview)
#
# Celery beat runs the same pass daily (plane/celery.py, "pmo-steward-daily"). Running it by hand
# is safe at any time: a gap already asked about is not asked twice, a snoozed one stays snoozed,
# the inbox hears about each unanswered nudge only once, and a second run while one is still going
# does nothing (the summary says ok: false, skipped). The cap is per person per day, so running it
# again the same day can't pile more cards on anyone.
import datetime
import json

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Run the PMO steward once: ask about gaps nobody acted on, and escalate unanswered nudges."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Print what would be raised; write nothing.")
        parser.add_argument("--cap", type=int, default=None, help="New nudges per person per day (default 5).")
        parser.add_argument("--today", default=None, help="The date overdue is measured against (YYYY-MM-DD).")

    def handle(self, *args, **options):
        from plane.pmo import steward

        today = None
        if options.get("today"):
            try:
                today = datetime.date.fromisoformat(options["today"])
            except ValueError:
                raise CommandError("--today should look like 2027-01-04")
        cap = options.get("cap")
        if cap is not None and cap < 0:
            raise CommandError("--cap can't be negative")
        summary = steward.run(
            today=today,
            per_user_cap=steward.PER_USER_CAP if cap is None else cap,
            dry_run=options.get("dry_run", False),
        )
        self.stdout.write(json.dumps(summary, indent=2, default=str))
