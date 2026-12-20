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
# (instance) admins see every workspace, everyone else only the workspaces they belong to.
from rest_framework import status
from rest_framework.response import Response

from plane.app.views.base import BaseAPIView
from plane.db.models import Decision
from plane.pmo import decisions, hierarchy


def _scope(request):
    return hierarchy.scope_for(request.user, slug=request.query_params.get("workspace") or None)


class PMOHierarchyEndpoint(BaseAPIView):
    """The Portfolio → Program → Project / Ops Desk → Cycle → Work Item rollup."""

    def get(self, request):
        try:
            scope = _scope(request)
        except hierarchy.ScopeError as error:
            return Response({"error": error.message}, status=error.status)
        return Response(hierarchy.build_hierarchy(viewer=request.user, workspace_ids=scope["workspace_ids"]))


class PMODecisionEndpoint(BaseAPIView):
    """What the Portfolio Review and the Program Sync decided: list, and record."""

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
        scope = hierarchy.scope_for(request.user)
        try:
            decision, message = decisions.record(request.user, request.data, scope)
        except decisions.DecisionError as error:
            return Response({"error": error.message}, status=error.status)
        decision = Decision.objects.select_related("workspace", "program", "project", "decided_by").get(pk=decision.pk)
        return Response({"message": message, "decision": decisions.serialize(decision)}, status=status.HTTP_201_CREATED)
