# Fork addition: the PMO hierarchy rollup and the review meetings' decisions (session auth).
# See plane/app/views/pmo_hierarchy.py; the public-API twins are in plane/api/urls/pmo.py.
from django.urls import path

from plane.app.views import PMODecisionEndpoint, PMOHierarchyEndpoint

urlpatterns = [
    path("pmo/hierarchy/", PMOHierarchyEndpoint.as_view(), name="pmo-hierarchy"),
    path("pmo/decisions/", PMODecisionEndpoint.as_view(), name="pmo-decisions"),
]
