# Fork addition: the hierarchy rollup and the review meetings' decisions, for signed-in people.
#
#   GET  /api/pmo/hierarchy/[?workspace=<slug>]   the rollup the three meetings run from
#   GET  /api/pmo/decisions/[?workspace=<slug>&program=<id>&limit=<n>]   recent decisions
#   POST /api/pmo/decisions/                       record one decision and apply it
#
# The same rollup and the same decisions are on the public API (plane/api/views/pmo.py) for the
# dashboard and the connectors; both are thin wrappers over plane/pmo/hierarchy.py and
# plane/pmo/decisions.py, so the two can't drift apart.
#
# Session-authed and same-origin, like the Quest Board: the banner and the Quest Board read it
# with the browser's own Plane session. What anyone sees is decided by hierarchy.scope_for: PMO
# (instance) admins see every workspace, everyone else only the workspaces they belong to and,
# inside them, the projects they may read.
#
# Recording a decision can pause or close a whole Portfolio, so the POST is guarded like the
# guide's buttons (app/views/pmo_guide.py): JSON only, which a cross-site HTML form cannot send
# (session auth in this fork skips Django's CSRF check), and rate-limited per person.
from rest_framework import status
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from plane.app.views.base import BaseAPIView
from plane.app.views.pmo_guide import not_json
from plane.db.models import Decision
from plane.pmo import decisions, hierarchy


class DecisionThrottle(UserRateThrottle):
    """A review meeting records a handful of decisions; this only stops a script or a stuck tab."""

    scope = "pmo_decision"
    rate = "30/minute"


def _scope(request):
    return hierarchy.scope_for(request.user, slug=request.query_params.get("workspace") or None)


class PMOHierarchyEndpoint(BaseAPIView):
    """The Portfolio → Program → Project / Ops Desk → Cycle → Work Item rollup."""

    def get(self, request):
        try:
            scope = _scope(request)
        except hierarchy.ScopeError as error:
            return Response({"error": error.message}, status=error.status)
        return Response(hierarchy.build_hierarchy(viewer=request.user, scope=scope))


class PMODecisionEndpoint(BaseAPIView):
    """What the Portfolio Review and the Program Sync decided: list, and record."""

    parser_classes = [JSONParser]

    def get_throttles(self):
        # only the write is limited: reading the list is as cheap as any other page
        if self.request.method == "POST":
            return [DecisionThrottle()]
        return super().get_throttles()

    def get(self, request):
        try:
            scope = hierarchy.scope_for(request.user)
            items = decisions.recent(
                scope,
                workspace_slug=request.query_params.get("workspace") or None,
                program_id=request.query_params.get("program") or None,
                limit=request.query_params.get("limit", 50),
            )
        except decisions.DecisionError as error:
            return Response({"error": error.message}, status=error.status)
        return Response({"results": items})

    def post(self, request):
        refused = not_json(request)
        if refused:
            return refused
        scope = hierarchy.scope_for(request.user)
        data = request.data if isinstance(request.data, dict) else {}
        try:
            decision, message = decisions.record(request.user, data, scope)
        except decisions.DecisionError as error:
            return Response({"error": error.message}, status=error.status)
        decision = Decision.objects.select_related("workspace", "program", "project", "decided_by").get(pk=decision.pk)
        return Response(
            {"message": message, "decision": decisions.serialize(decision, admin=scope["admin"])},
            status=status.HTTP_201_CREATED,
        )
