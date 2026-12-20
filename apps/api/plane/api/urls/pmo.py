# Fork addition: the PMO hierarchy rollup and the review meetings' decisions (API key auth).
# See plane/api/views/pmo.py; the session twins are in plane/app/urls/pmo_hierarchy.py.
from django.urls import path

from plane.api.views import PMODecisionAPIEndpoint, PMOHierarchyAPIEndpoint

urlpatterns = [
    path(
        "pmo/hierarchy/",
        PMOHierarchyAPIEndpoint.as_view(http_method_names=["get"]),
        name="pmo-hierarchy-api",
    ),
    path(
        "pmo/decisions/",
        PMODecisionAPIEndpoint.as_view(http_method_names=["get", "post"]),
        name="pmo-decisions-api",
    ),
]
