# Fork addition: when a folded duplicate was folded, as a stored field (PortfolioProfile.merged_at).
#
# Until now the fold time was worked out on every read: the latest "merge" decision for the
# workspace, else the profile's updated_at. A fold made with the guide's button recorded no decision,
# so any later save of the profile (its work gate, its owner) moved the fold time forward, and work
# started in the duplicate after the fold stopped being flagged as new work. Only a new nullable
# column is added, so it is instant and safe to run while Plane serves requests.
#
# Profiles already folded get their time from their latest "merge" decision, else from their last
# change (the best that was known before). Unfolded profiles stay empty. Rolling back drops the
# column and changes nothing else.
from django.db import migrations, models
from django.db.models import Max


def fill_merged_at(apps, schema_editor):
    PortfolioProfile = apps.get_model("db", "PortfolioProfile")
    Decision = apps.get_model("db", "Decision")
    # historical models have plain managers, so soft-deleted rows are left out by hand
    folded = PortfolioProfile.objects.filter(merged_into__isnull=False, merged_at__isnull=True, deleted_at__isnull=True)
    workspace_ids = list(folded.values_list("workspace_id", flat=True))
    if not workspace_ids:
        return
    decided = dict(
        Decision.objects.filter(kind="merge", workspace_id__in=workspace_ids, deleted_at__isnull=True)
        .order_by()
        .values("workspace_id")
        .annotate(latest=Max("created_at"))
        .values_list("workspace_id", "latest")
    )
    for pk, workspace_id, updated_at in folded.values_list("pk", "workspace_id", "updated_at"):
        # .update(), not save(): the fill must not touch updated_at or anything else
        PortfolioProfile.objects.filter(pk=pk).update(merged_at=decided.get(workspace_id) or updated_at)


class Migration(migrations.Migration):
    dependencies = [
        ("db", "0130_pmo_hierarchy"),
    ]

    operations = [
        migrations.AddField(
            model_name="portfolioprofile",
            name="merged_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(fill_merged_at, migrations.RunPython.noop),
    ]
