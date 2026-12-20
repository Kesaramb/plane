# Fork addition: routes for the PMO guide's cards (see app/views/pmo_guide.py).
from django.urls import path

from plane.app.views import PmoNudgeActEndpoint, PmoNudgeDismissEndpoint, PmoNudgeListEndpoint

urlpatterns = [
    path("pmo/nudges/", PmoNudgeListEndpoint.as_view(), name="pmo-nudges"),
    path("pmo/nudges/<uuid:pk>/act/", PmoNudgeActEndpoint.as_view(), name="pmo-nudge-act"),
    path("pmo/nudges/<uuid:pk>/dismiss/", PmoNudgeDismissEndpoint.as_view(), name="pmo-nudge-dismiss"),
]
