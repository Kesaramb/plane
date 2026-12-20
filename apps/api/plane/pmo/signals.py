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
#
# A moment is queued only when it can lead somewhere, because each one is a worker task:
#   - the item's workspace has the gate on (guide or enforce); "off" — the instance default —
#     queues nothing, so the PMO costs non-pilot workspaces next to nothing;
#   - an edit could have opened a gap: a due date cleared, an owner removed or a second one
#     added. Adding a due date or an owner can only close one (and the guide's own auto-fills
#     write exactly that), so it queues nothing;
#   - it isn't Plane's onboarding seed: items and cycle links a bot user writes with nobody
#     acting, or the starter items of a starter project, are left alone (rules.py).
# Every issue write passes through here, so the item's state and due date before the write come
# from what the gate already noted (gate.guard_issue_write) when it can, not a second read.
import logging

from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from plane.db.models import CycleIssue, Issue, Project, State, User, Workspace

from . import gate, guide, rules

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


def _guiding(workspace_id, mode=None):
    """Whether the gate is on where this happened. `mode` is the gate's own answer for this
    write, when it already looked it up."""
    return (mode or gate.workspace_mode(workspace_id)) != "off"


def _state_group(issue):
    """The group of the item's state now, from the state already loaded on it when there is one."""
    if not issue.state_id:
        return None
    loaded = Issue._meta.get_field("state").get_cached_value(issue, default=None)
    if loaded is not None and loaded.pk == issue.state_id:
        return loaded.group
    return State.objects.filter(pk=issue.state_id).values_list("group", flat=True).first()


def _is_bot(user_id):
    return bool(user_id) and User.objects.filter(id=user_id, is_bot=True).exists()


def _is_seed(issue):
    """Plane's onboarding seed: written by a bot user, or a starter title in a project that holds
    nothing else. Only asked when nobody is acting, so it costs nothing on ordinary writes."""
    if _is_bot(issue.created_by_id):
        return True
    if not rules.is_seed_title(issue.name):
        return False
    items = Issue.issue_objects.filter(project_id=issue.project_id)
    return rules.is_starter_project(items.count(), items.filter(name__in=rules.SEED_ISSUE_TITLES).count())


def _opened_an_owner_gap(before):
    """From the gate's note on an assignee edit: could it have removed the only owner, or added a
    second? Without the count after the edit, assume it could."""
    if not before or "assignee_count" not in before:
        return False
    was, now = before["assignee_count"], before.get("assignee_count_after")
    if now is None:
        return True
    return (was >= 1 and now == 0) or (was <= 1 and now > 1)


@receiver(pre_save, sender=Issue, dispatch_uid="pmo_issue_pre_save")
@_wrapped
def remember_previous(sender, instance, raw=False, update_fields=None, **kwargs):
    """Note the item's state and due date as they were, before this save."""
    if raw or instance._state.adding or not instance.pk:
        return
    if getattr(instance, "_pmo_prev", None) is not None:
        return  # the gate already noted them from the copy it validated (no query)
    if not _touches(update_fields, "state", "state_id", "target_date"):
        return
    instance._pmo_prev = (
        Issue.all_objects.filter(pk=instance.pk).values("state_id", "state__group", "target_date").first() or {}
    )


@receiver(post_save, sender=Issue, dispatch_uid="pmo_issue_post_save")
@_wrapped
def item_saved(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if raw:
        return
    prev = getattr(instance, "_pmo_prev", None)
    before = getattr(instance, "_pmo_before", None)
    mode = getattr(instance, "_pmo_mode", None)
    instance._pmo_prev = None
    instance._pmo_before = None
    instance._pmo_mode = None
    if mode == "off":
        return  # the gate already looked: this workspace isn't guided, so nothing to work out
    if created:
        if _state_group(instance) == rules.STARTED:
            _queue_started(instance, mode)
        return
    if prev is None and before is None:
        return  # nothing the gate cares about changed (e.g. a description edit)
    prev = prev or {}
    if "state_id" in prev and prev["state_id"] != instance.state_id and _state_group(instance) == rules.STARTED:
        if "state__group" in prev:
            was = prev["state__group"]
        else:
            was = State.all_state_objects.filter(pk=prev["state_id"]).values_list("group", flat=True).first()
        if rules.enters_active_work(was, rules.STARTED):
            _queue_started(instance, mode)
            return
    due_before = prev.get("target_date", instance.target_date)
    due_cleared = bool(due_before) and not instance.target_date
    if not due_cleared and not _opened_an_owner_gap(before):
        return
    snapshot = {"target_date": due_before.isoformat() if hasattr(due_before, "isoformat") else due_before}
    if before and "assignee_count" in before:
        snapshot["assignee_count"] = before["assignee_count"]
    actor_id, _ = guide.current_actor()
    if actor_id is None and _is_seed(instance):
        return
    if _guiding(instance.workspace_id, mode):
        guide.later("item_edited", str(instance.pk), str(actor_id) if actor_id else None, snapshot)


def _queue_started(issue, mode):
    actor_id, via_api = guide.current_actor()
    if actor_id is None and _is_seed(issue):
        return
    if _guiding(issue.workspace_id, mode):
        guide.later("item_started", str(issue.pk), str(actor_id) if actor_id else None, via_api)


@receiver(post_save, sender=CycleIssue, dispatch_uid="pmo_cycle_issue_post_save")
@_wrapped
def item_entered_cycle(sender, instance, created, raw=False, **kwargs):
    """One item put into a cycle by a single create: draft conversion, the PMO's commands, the
    public API's single add. (Plane's own cycle views add in bulk and call guide.later().)"""
    if raw or not created or instance.deleted_at:
        return
    actor_id, via_api = guide.current_actor()
    if actor_id is None:
        if _is_bot(instance.created_by_id):
            return
        issue = Issue.all_objects.filter(pk=instance.issue_id).only("id", "name", "project_id", "created_by_id").first()
        if issue is not None and _is_seed(issue):
            return
    if not _guiding(instance.workspace_id):
        return
    actor = str(actor_id) if actor_id else None
    guide.later("items_entered_cycle", [str(instance.issue_id)], str(instance.cycle_id), actor, via_api)


@receiver(post_save, sender=Project, dispatch_uid="pmo_project_post_save")
@_wrapped
def project_created(sender, instance, created, raw=False, **kwargs):
    if raw or not created:
        return
    actor_id, _ = guide.current_actor()
    # a project seeded by a background task has no one to ask; one in a workspace that hasn't
    # opted in to the PMO isn't asked about either
    if actor_id and _guiding(instance.workspace_id):
        guide.later("project_created", str(instance.pk), str(actor_id))


@receiver(post_save, sender=Workspace, dispatch_uid="pmo_workspace_post_save")
@_wrapped
def workspace_created(sender, instance, created, raw=False, **kwargs):
    if raw or not created:
        return
    actor_id, _ = guide.current_actor()
    # a new workspace has no profile yet, so it follows the instance default: with the default
    # "off", nobody is asked what a new workspace is until the operator widens it
    if actor_id and _guiding(instance.pk):
        guide.later("workspace_created", str(instance.pk), str(actor_id))
