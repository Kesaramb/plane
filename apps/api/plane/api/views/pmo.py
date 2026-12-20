# Fork addition: the PMO hierarchy rollup and the review meetings' decisions on the public API.
#
#   GET  /api/v1/pmo/hierarchy/[?workspace=<slug>]
#   GET  /api/v1/pmo/decisions/[?workspace=<slug>&program=<id>&limit=<n>]
#   POST /api/v1/pmo/decisions/
#
# For the dashboard extractor and the connectors, with an API key (X-Api-Key) and the public
# API's usual throttling. The answers are the same as the session endpoints' (plane/app/views/
# pmo_hierarchy.py): both wrap plane/pmo/hierarchy.py and plane/pmo/decisions.py.
#
# A token issued for one workspace (APIToken.workspace) sees only that workspace, whoever owns
# it: an integration set up for one client must not read the others. It is never treated as a PMO
# admin either (no admin flag, no Teams section), even when its owner is one. A token without one
# sees what its owner would see signed in.
from rest_framework import status
from rest_framework.response import Response

from plane.api.views.base import BaseAPIView
from plane.db.models import APIToken, Decision
from plane.pmo import decisions, hierarchy


def _token_workspace_id(request):
    token = request.auth if isinstance(request.auth, str) else request.headers.get("X-Api-Key")
    if not token:
        return None
    return APIToken.objects.filter(token=token).values_list("workspace_id", flat=True).first()


def _scope(request, slug=None):
    return hierarchy.scope_for(request.user, slug=slug, token_workspace_id=_token_workspace_id(request))


class PMOHierarchyAPIEndpoint(BaseAPIView):
    """The Portfolio → Program → Project / Ops Desk → Cycle → Work Item rollup."""

    def get(self, request):
        try:
            scope = _scope(request, request.query_params.get("workspace") or None)
        except hierarchy.ScopeError as error:
            return Response({"error": error.message}, status=error.status)
        return Response(hierarchy.build_hierarchy(viewer=request.user, scope=scope))


class PMODecisionAPIEndpoint(BaseAPIView):
    """What the Portfolio Review and the Program Sync decided: list, and record."""

    def get(self, request):
        try:
            items = decisions.recent(
                _scope(request),
                workspace_slug=request.query_params.get("workspace") or None,
                program_id=request.query_params.get("program") or None,
                limit=request.query_params.get("limit", 50),
            )
        except decisions.DecisionError as error:
            return Response({"error": error.message}, status=error.status)
        return Response({"results": items})

    def post(self, request):
        scope = _scope(request)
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
