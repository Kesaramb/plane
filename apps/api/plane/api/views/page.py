# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from plane.api.middleware.api_authentication import APIKeyAuthentication
from plane.api.rate_limit import ApiKeyRateThrottle, ServiceTokenRateThrottle
from plane.app.views.page.base import PageViewSet, PagesDescriptionViewSet
from plane.db.models.api import APIToken


class APIKeyPageMixin:
    """Enable API-key auth and public API throttling for page endpoints."""

    authentication_classes = [APIKeyAuthentication]

    def get_throttles(self):
        api_key = self.request.headers.get("X-Api-Key")
        if api_key:
            service_token = APIToken.objects.filter(token=api_key, is_service=True).first()
            if service_token:
                return [ServiceTokenRateThrottle()]
        return [ApiKeyRateThrottle()]


class ProjectPageAPIEndpoint(APIKeyPageMixin, PageViewSet):
    """Public project page endpoint backed by the existing page business logic."""


class ProjectPageDescriptionAPIEndpoint(APIKeyPageMixin, PagesDescriptionViewSet):
    """Public page description endpoint backed by the existing page business logic."""
