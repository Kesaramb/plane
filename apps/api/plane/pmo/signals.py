# Fork addition: the moments the PMO guide listens for.
#
# Signals rather than hooks in each view, because work enters active work through many doors:
# the web app, the public API, the member and manager connectors, intake acceptance, draft
# conversion, the PMO's own commands. A post_save on the model hears all of them. The few
# doors that write in bulk (bulk_create / bulk_update fire no signals — the cycle-add views and
# the end-of-cycle transfer) call guide.later() themselves.
#
# Each handler only notes what changed and hands it to guide.later(), which runs the moment in
# the worker a few seconds after the transaction commits. Nothing here can fail the user's
# write: every handler is wrapped, and the real work happens after the write is finished.
import logging

from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from plane.db.models import CycleIssue, Issue, Project, State, Workspace

from . import guide, rules

log = logging.getLogger("plane.api")


def _wrapped(fn):
    def handler(*args, **kwargs):
        try:
            fn(*args, **kwargs)
        except Exception:
            log.exception("pmo signals: %s failed", fn.__name__)

    handler.__name__ = fn.__name__
    return handler


def _touches(update_fields, *names):
    return update_fields is None or any(name in update_fields for name in names)


@receiver(pre_save, sender=Issue, dispatch_uid="pmo_issue_pre_save")
@_wrapped
def remember_previous(sender, instance, raw=False, update_fields=None, **kwargs):
    """Note the item's state group and due date as they were, before this save."""
    if raw or instance._state.adding or not instance.pk:
        return
    if not _touches(update_fields, "state", "state_id", "target_date"):
        return
    instance._pmo_prev = (
        Issue.all_objects.filter(pk=instance.pk).values("state__group", "target_date").first() or {}
    )


@receiver(post_save, sender=Issue, dispatch_uid="pmo_issue_post_save")
@_wrapped
def item_saved(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if raw:
        return
    prev = getattr(instance, "_pmo_prev", None)
    before = getattr(instance, "_pmo_before", None)
    instance._pmo_prev = None
    instance._pmo_before = None
    if not created and prev is None and before is None:
        return  # nothing the gate cares about changed (e.g. a description edit)
    new_group = State.objects.filter(pk=instance.state_id).values_list("group", flat=True).first()
    prev_group = None if created else (prev or {}).get("state__group", new_group)
    actor_id, via_api = guide.current_actor()
    actor = str(actor_id) if actor_id else None
    if rules.enters_active_work(prev_group, new_group):
        guide.later("item_started", str(instance.pk), actor, via_api)
        return
    if created:
        return
    due_before = (prev or {}).get("target_date", instance.target_date)
    snapshot = {"target_date": due_before.isoformat() if due_before else None}
    if before and "assignee_count" in before:
        snapshot["assignee_count"] = before["assignee_count"]
    changed_due = bool(due_before) != bool(instance.target_date)
    if changed_due or "assignee_count" in snapshot:
        guide.later("item_edited", str(instance.pk), actor, snapshot)


@receiver(post_save, sender=CycleIssue, dispatch_uid="pmo_cycle_issue_post_save")
@_wrapped
def item_entered_cycle(sender, instance, created, raw=False, **kwargs):
    """One item put into a cycle by a single create: draft conversion, the PMO's commands, the
    public API's single add. (Plane's own cycle views add in bulk and call guide.later().)"""
    if raw or not created or instance.deleted_at:
        return
    actor_id, via_api = guide.current_actor()
    guide.later(
        "items_entered_cycle", [str(instance.issue_id)], str(instance.cycle_id), str(actor_id) if actor_id else None, via_api
    )


@receiver(post_save, sender=Project, dispatch_uid="pmo_project_post_save")
@_wrapped
def project_created(sender, instance, created, raw=False, **kwargs):
    if raw or not created:
        return
    actor_id, _ = guide.current_actor()
    if actor_id:  # a project seeded by a background task has no one to ask
        guide.later("project_created", str(instance.pk), str(actor_id))


@receiver(post_save, sender=Workspace, dispatch_uid="pmo_workspace_post_save")
@_wrapped
def workspace_created(sender, instance, created, raw=False, **kwargs):
    if raw or not created:
        return
    actor_id, _ = guide.current_actor()
    if actor_id:
        guide.later("workspace_created", str(instance.pk), str(actor_id))
