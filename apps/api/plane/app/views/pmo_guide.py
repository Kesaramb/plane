# Fork addition: the guide's surfaces — the endpoints behind the banner's guide cards.
#
# The PMO keeps the first principles true by asking at the moment people act (plane/pmo/guide.py).
# Plane's web UI is not rebuilt in this fork and shows only a generic toast for a server error, so
# the asking happens in cards the injected banner script draws on whatever page the person is on
# (deploy/pmo-banner/banner.js). These three endpoints are all it needs:
#
#   GET  /api/pmo/nudges/                 your open nudges, each re-checked against live data
#   POST /api/pmo/nudges/<id>/act/        press one of a nudge's buttons {action, value}
#   POST /api/pmo/nudges/<id>/dismiss/    "Not now": snooze it for a few days
#
# A person only ever sees and acts on their own nudges: another person's id answers 404, exactly
# as a nudge that doesn't exist, so ids can't be probed. Authentication is the same as the
# announcement banner's (session cookie, BaseAPIView), so the script works on every Plane page
# with no token. The two write endpoints accept JSON only, which a cross-site HTML form cannot
# send (that is this fork's CSRF guard for them), and are rate-limited per person.
from django.conf import settings
from rest_framework import status
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from plane.app.views.base import BaseAPIView
from plane.db.models import Nudge
from plane.pmo import guide

# How often the banner asks. Every open, visible tab polls, so the list endpoint is built to cost
# a few queries in the steady state (with throttle=True, guide.open_nudges re-checks a nudge only
# when its item or project changed since the last check, or every guide.RECHECK_AFTER, 15 minutes).
POLL_SECONDS = 30


class NudgeActionThrottle(UserRateThrottle):
    """Buttons are pressed by people, a few a minute at most. This only stops a stuck script or a
    runaway loop in an open tab from hammering the writes behind the buttons."""

    scope = "pmo_nudge_action"
    rate = "60/minute"


def _own_nudge(request, pk):
    return Nudge.objects.filter(pk=pk, user=request.user).first()


def _not_found():
    return Response({"error": "That nudge isn't here any more."}, status=status.HTTP_404_NOT_FOUND)


def not_json(request):
    """A cross-site HTML form can post here with the person's cookie, but only form-encoded or
    plain text, even with an empty body; the cards always send JSON. So anything else is refused
    before it is looked at (session auth in this fork skips Django's CSRF check). The fork's other
    session-authed PMO writes (decisions, the Quest Board's due date) use the same guard."""
    if (request.content_type or "").split(";")[0].strip().lower() == "application/json":
        return None
    return Response({"error": "Send JSON."}, status=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE)


class PmoNudgeListEndpoint(BaseAPIView):
    """The signed-in person's open nudges for the guide cards.

    {"nudges": [...], "open": <total open>, "poll_seconds": 30}. Each nudge due a check is
    re-checked first, so a gap fixed anywhere — in Plane, through the API, with a button — drops
    out on its own. ?workspace=<slug> narrows the list to one workspace. With the guide switched
    off (PMO_GUIDE_ENABLED=0) only the explanations of enforced refusals are listed: Plane's UI
    shows those refusals as a bare "failed" toast, and the card is the only place that says why.
    """

    def get(self, request):
        slug = (request.GET.get("workspace") or "").strip() or None
        kinds = None if getattr(settings, "PMO_GUIDE_ENABLED", True) else ("refused",)
        shown, total = guide.open_nudges(request.user, workspace_slug=slug, kinds=kinds, throttle=True)
        guide.mark_seen(shown)
        return Response(
            {"nudges": [guide.serialize(n) for n in shown], "open": total, "poll_seconds": POLL_SECONDS},
            status=status.HTTP_200_OK,
        )


class PmoNudgeActEndpoint(BaseAPIView):
    """Press one of a nudge's buttons: {"action": "<id>", "value": <the button's value>}.

    200 {"ok": true, "message": "..."} with a short confirmation to show on the card; otherwise
    the guide's own plain-language reason as {"error": "..."} with its status (403 not allowed,
    404 gone, 409 already settled, 400 not one of the nudge's options).
    """

    parser_classes = [JSONParser]
    throttle_classes = [NudgeActionThrottle]

    def post(self, request, pk):
        refused = not_json(request)
        if refused:
            return refused
        nudge = _own_nudge(request, pk)
        if nudge is None:
            return _not_found()
        data = request.data if isinstance(request.data, dict) else {}
        action = data.get("action")
        if not isinstance(action, str) or not action.strip() or len(action) > 64:
            return Response({"error": "Pick one of the nudge's buttons."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            message = guide.act(nudge, request.user, action.strip(), data.get("value"))
        except guide.ActionError as error:
            return Response({"error": error.message}, status=error.status)
        return Response({"ok": True, "message": message}, status=status.HTTP_200_OK)


class PmoNudgeDismissEndpoint(BaseAPIView):
    """Not now: snoozes the nudge. The daily steward asks again once the snooze lapses, because
    dismissing a nudge does not make its gap stop being a gap."""

    parser_classes = [JSONParser]
    throttle_classes = [NudgeActionThrottle]

    def post(self, request, pk):
        refused = not_json(request)
        if refused:
            return refused
        nudge = _own_nudge(request, pk)
        if nudge is None:
            return _not_found()
        if not guide.dismiss(nudge):
            return Response({"ok": True, "message": "That's already settled."}, status=status.HTTP_200_OK)
        return Response(
            {"ok": True, "message": "Okay — the PMO will ask again in a few days."}, status=status.HTTP_200_OK
        )
