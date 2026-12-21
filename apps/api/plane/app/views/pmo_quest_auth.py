# Fork addition: who may call the Quest Board endpoints (views/backlog.py).
#
# The Quest Board was built for the signed-in browser, so it took Plane's session cookie
# and nothing else. The member connector (pmo_mcp_user.py at my.gobrandfactory.com) acts
# for one person with that person's own Plane API token — the "Claude connector" token
# pmo_member_connector.py mints — and needs to reach the same board, so the staff app
# and AI apps show the same level, XP and focus blocks as /quest/.
#
# ONLY THE CONNECTOR TOKEN
# Plane's APIKeyAuthentication would accept any personal token. People hold many (n8n,
# scripts, other apps), and none of them was made to start, land or finish work on the
# owner's behalf. So this class accepts exactly the tokens the connector uses: label
# "Claude connector", not a service token, active, unexpired, and owned by an active user.
# Deleting "Claude connector" in Plane's API tokens still cuts the connection off.
#
# A REFUSED TOKEN IS AN ERROR, NOT A STRANGER
# A request that carries X-Api-Key but no acceptable token fails with AuthenticationFailed
# rather than falling through as anonymous. DRF answers 403 {"detail": "..."} (session
# auth comes first and offers no WWW-Authenticate challenge), which the connector reads
# as "the connection lapsed". Falling through would answer 401 "credentials were not
# provided", which is untrue when a token was sent. One message for every refusal, so the
# answer does not reveal whether a key is a real token of another kind.
#
# YOUR OWN BOARD ONLY
# A token caller never reads someone else's board, admin or not: ?as= is for an instance
# admin at the browser, where the look is logged against a signed-in session.
#
# RATE LIMITED PER TOKEN
# The app default throttle (AnonRateThrottle) never applies to a signed-in caller, so a
# looping connector or a leaked token could start, end and finish work without limit.
# Token calls get their own budget per token, QUEST_API_KEY_RATE_LIMIT (default 60/minute),
# kept apart from the same token's /api/v1 budget (ApiKeyRateThrottle, "api_key:<key>") so
# neither starves the other. The browser session is not throttled, as before.
import hashlib
import os
import re

from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed

from plane.api.middleware.api_authentication import APIKeyAuthentication
from plane.api.rate_limit import ApiKeyRateThrottle
from plane.app.views.base import BaseAPIView
from plane.app.views.pmo_member_connector import TOKEN_LABEL
from plane.authentication.session import BaseSessionAuthentication
from plane.db.models import APIToken

REFUSED = "Given API token is not valid"

DEFAULT_RATE = "60/minute"
_RATE = re.compile(r"^[1-9][0-9]{0,5}/(s|sec|second|m|min|minute|h|hour|d|day)$")


def quest_rate(value):
    """A DRF rate ("<n>/<period>") from the environment, or the default when it is unset or
    malformed: a bad value must not turn every token call into a 500 at request time."""
    value = (value or "").strip()
    return value if _RATE.match(value) else DEFAULT_RATE


def live_connector_tokens():
    """Connector tokens that may act right now — the same test the connector's own
    lookup applies (pmo_member_connector._connector_token), plus an active owner."""
    return APIToken.objects.filter(
        Q(expired_at__isnull=True) | Q(expired_at__gt=timezone.now()),
        label=TOKEN_LABEL,
        is_active=True,
        is_service=False,
        user__is_active=True,
    )


class ConnectorTokenAuthentication(APIKeyAuthentication):
    """X-Api-Key, narrowed to the member's own "Claude connector" token."""

    def validate_api_token(self, token):
        if not isinstance(token, str) or not token.strip():
            raise AuthenticationFailed(REFUSED)
        api_token = live_connector_tokens().select_related("user").filter(token=token).first()
        if api_token is None:
            raise AuthenticationFailed(REFUSED)
        api_token.last_used = timezone.now()
        api_token.save(update_fields=["last_used"])
        return api_token.user, api_token.token


QUEST_AUTHENTICATION = [BaseSessionAuthentication, ConnectorTokenAuthentication]


class QuestKeyRateThrottle(ApiKeyRateThrottle):
    """Plane's per-key throttle, in a bucket of its own and only for token callers.

    Throttles run after authentication, so request.auth is the accepted connector token
    here. The cache key holds a digest of it, not the token itself.
    """

    scope = "quest_api_key"
    rate = quest_rate(os.environ.get("QUEST_API_KEY_RATE_LIMIT"))

    def get_cache_key(self, request, view):
        if not is_token_request(request):
            return None  # the browser session: unthrottled, as before
        digest = hashlib.sha256(str(request.auth).encode()).hexdigest()
        return f"{self.scope}:{digest}"

    def allow_request(self, request, view):
        # ApiKeyRateThrottle reads the cache and stamps rate headers even when there is no
        # key; a session caller should cost neither.
        if self.get_cache_key(request, view) is None:
            return True
        return super().allow_request(request, view)


class QuestAPIView(BaseAPIView):
    """BaseAPIView for the Quest Board: the session first, so /quest/ in the browser works
    exactly as before, then the connector token, rate limited per token."""

    authentication_classes = QUEST_AUTHENTICATION
    throttle_classes = [QuestKeyRateThrottle]


def is_token_request(request):
    """True when the caller came in with a token rather than the browser session.

    Session authentication leaves request.auth as None; every token class sets it.
    """
    return getattr(request, "auth", None) is not None
